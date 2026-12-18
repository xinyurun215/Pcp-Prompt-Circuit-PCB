"""One ChatGPT-authenticated Codex turn. Only the PCP host executes tools."""

import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile

from pcp_requirements.chat_producer import ChatError, strict_object
from pcp_requirements.sol import MODEL
from .registry import obj, STRING

# An item of type "error" is diagnostic. Top-level error/turn.failed still abort.
PASSIVE_ITEMS = {"agent_message", "reasoning", "todo_list", "warning", "error", "context_compaction"}

ERRORS = {
    "codex_missing": "找不到 Codex CLI，请检查本机安装。",
    "codex_login": "请先在 Codex 使用 ChatGPT 账号登录。",
    "codex_access": "Codex 启动被拒绝，请从 Windows 桌面直接打开主仓工作台。",
    "codex_timeout": "Codex 调用超时，已停止。",
    "codex_failed": "Codex 未完成本轮，请检查客户端、网络和账号额度。",
    "codex_activity": "Codex 返回了未获授权的客户端操作，已停止。",
    "codex_model_mismatch": "Codex 报告的模型与所选模型不一致，已停止。",
    "codex_fallback": "Codex 日志提示可能发生模型回退，已停止。",
    "codex_multiple_replies": "Codex 返回了多条助手消息，本轮未执行工具。",
}


def executable():
    resources = os.environ.get("CODEX_ELECTRON_RESOURCES_PATH")
    if resources and (Path(resources) / "codex.exe").is_file():
        return str(Path(resources) / "codex.exe")
    if os.name == "nt":
        # Explorer-launched pythonw does not inherit the desktop app's environment.
        import winreg

        packages = (r"Software\Classes\Local Settings\Software\Microsoft\Windows"
                    r"\CurrentVersion\AppModel\Repository\Packages")
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, packages) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    name = winreg.EnumKey(key, i)
                    if name.startswith("OpenAI.Codex_") and name.endswith("__2p2nqsd0c76g0"):
                        with winreg.OpenKey(key, name) as pkg:
                            root = winreg.QueryValueEx(pkg, "PackageRootFolder")[0]
                        path = Path(root) / "app/resources/codex.exe"
                        if path.is_file():
                            return str(path)
        except OSError:
            pass
    path = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if not path:
        raise ChatError("codex_missing")
    return path


def invoke(command, directory, prompt=None):
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("OPENAI_") and k.upper() not in {
               "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "PCP_DEEPSEEK_TEST_KEY"}}
    try:
        return subprocess.run(
            command, cwd=directory, env=env, input=prompt, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=900 if prompt else 20,
        )
    except subprocess.TimeoutExpired:
        raise ChatError("codex_timeout") from None
    except PermissionError:
        raise ChatError("codex_access") from None
    except FileNotFoundError:
        raise ChatError("codex_missing") from None


def send(request, folder):
    cli = executable()
    with tempfile.TemporaryDirectory(prefix="pcp-design-") as directory:
        login = invoke([cli, "login", "status"], directory)
        if login.returncode or b"Logged in using ChatGPT" not in (login.stdout + login.stderr).splitlines():
            raise ChatError("codex_login")
        schema = Path(directory) / "call.json"
        schema.write_text(json.dumps(obj(name=STRING, arguments=STRING)), encoding="utf8")
        prompt = (
            request["messages"][0]["content"]
            + "\n仅返回一个 JSON 对象。name 是所选函数名，arguments 是参数对象的 JSON 字符串。"
            + "宿主负责执行，禁止使用客户端工具。\n可用函数："
            + json.dumps(request["tools"], ensure_ascii=False)
            + "\n工单与本轮记录：" + request["messages"][1]["content"]
        ).encode()
        (folder / "prompt.txt").write_bytes(prompt)
        flags = [arg for feature in ("shell_tool", "multi_agent_v2", "apps", "plugins", "memories")
                 for arg in ("--disable", feature)]
        command = [
            cli, "-a", "never", *flags, "-c", 'web_search="disabled"',
            "-c", 'model_provider="openai"', "-c", 'forced_login_method="chatgpt"',
            "-c", "project_doc_max_bytes=0", "-c", "sqlite_home=" + json.dumps(schema.parent.as_posix()),
            "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "read-only", "--model", MODEL, "--json", "--color", "never",
            "--output-schema", str(schema), "-",
        ]
        result = invoke(command, directory, prompt)
    return decode(result, folder)


def decode(result, folder):
    messages, turns = [], []
    trace = dict(exit_code=result.returncode, requested_model=MODEL, items=[], reported_models=[])
    error = None
    for line in result.stdout.splitlines():
        event = strict_object(line.decode(), "invalid_response")
        kind = event.get("type")
        if kind in ("item.started", "item.updated", "item.completed"):
            item = event["item"]
            label = item["type"]
            trace["items"].append(label if re.fullmatch(r"[a-z_]{1,50}", label) else "unknown")
            if label not in PASSIVE_ITEMS:
                error = "codex_activity"
            elif kind == "item.completed" and item["type"] == "agent_message":
                messages.append(item["text"])
                (folder / f"reply-{len(messages)}.txt").write_bytes(item["text"].encode())
        elif kind == "turn.completed":
            turns.append(event.get("usage") or {})
        elif kind in ("error", "turn.failed"):
            error = "codex_failed"
        reported = event.get("model")
        if reported:
            trace["reported_models"].append(
                reported if isinstance(reported, str) and re.fullmatch(r"gpt-[a-zA-Z0-9._-]{1,50}", reported) else "other"
            )
            if reported != MODEL:
                error = "codex_model_mismatch"
    # Keep the exact assistant text, never persist client diagnostics or account data.
    logs = result.stderr.lower().splitlines()
    for line in logs:
        # Transport and catalog fallbacks do not establish a model change.
        if b"fallback metadata" in line:
            trace["metadata_fallback"] = True
        if re.search(rb"\b(?:model fallback(?! metadata)|fallback (?:to )?model|(?:falling back|fallback) to [`'\"]?gpt-|model switched to)\b", line):
            error = "codex_fallback"
    if result.returncode and any(b"os error 5" in line and line.startswith(b"error:") for line in logs):
        error = "codex_access"
    if len(messages) > 1:
        error = error or "codex_multiple_replies"
    if result.returncode or len(turns) != 1 or not messages:
        error = error or "codex_failed"
    trace.update(messages=len(messages), completed_turns=len(turns), blocked=error)
    (folder / "codex-status.json").write_text(json.dumps(trace), encoding="utf8")
    if not messages:
        raise ChatError(error)
    usage = turns[0] if len(turns) == 1 else {}
    stats = {}
    if all(type(usage.get(k)) is int for k in ("input_tokens", "output_tokens")):
        stats = dict(prompt_tokens=usage["input_tokens"], completion_tokens=usage["output_tokens"],
                     total_tokens=usage["input_tokens"] + usage["output_tokens"])
    return dict(model=MODEL, text=messages[0], usage=stats, codex_usage=usage, blocked=error)


def tool_reply(reply):
    # The runtime records the raw response and usage before enforcing this gate.
    if reply.get("blocked"):
        raise ChatError(reply["blocked"])
    call = strict_object(reply["text"], "require_single_tool")
    if set(call) != {"name", "arguments"} or not all(isinstance(v, str) for v in call.values()):
        raise ChatError("require_single_tool")
    message = dict(role="assistant", tool_calls=[dict(type="function", function=call)])
    return dict(model=reply["model"], choices=[dict(message=message, finish_reason="tool_calls")])

"""Trusted JLCEDA Pro transport. Each lookup owns one blank, hidden session."""

import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

SETTINGS = Path(__file__).resolve().parents[2] / "PCP-local-settings/eda-profile.txt"


def configured_profile():
    if os.environ.get("PCP_EDA_CLI") or not SETTINGS.is_file():
        return None
    value = SETTINGS.read_text(encoding="utf-8-sig").strip()
    if not Path(value).is_absolute():
        raise CliError("profile", "invalid_profile_path")
    return Path(value)


class CliError(Exception):
    def __init__(self, stage, reason):
        self.stage = stage
        self.reason = reason
        super().__init__(stage, reason)


class EdaCli:
    def __init__(self, executable=None, *, directory=None):
        self.executable = executable or os.environ.get("PCP_EDA_CLI", "lceda-pro")
        self.env = None
        if directory is None and not executable:
            directory = configured_profile()
        self.profile = None
        if directory is not None:
            root = Path(directory).resolve()
            self.profile = profile = root / "editor-profile"
            self.executable = str(root / "client/lceda-pro.exe")
            self.env = dict(os.environ, TEMP=str(profile / "temp"), TMP=str(profile / "temp"),
                            APPDATA=str(profile / "appData"), LOCALAPPDATA=str(profile / "local"))

    def _check_profile(self):
        app = Path(self.executable).parent / "resources/app"
        try:
            if not (app / "paths.cjs").is_file() or not Path(self.executable).is_file():
                raise CliError("profile", "missing_local_editor")
            if json.loads((app / "package.json").read_bytes()).get("main") != "./pcp-entry.js":
                raise CliError("profile", "missing_path_redirect")
            for sub in ("temp", "logs", "documents/LCEDA-Pro/logs"):
                directory = self.profile / sub
                directory.mkdir(parents=True,exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=directory):
                    pass
                log = directory / "logs"
                if log.is_file():
                    with log.open("r+b"):
                        pass
        except (OSError,ValueError,AttributeError) as exc:
            raise CliError("profile", "profile_unavailable") from exc

    def _call(self, stage, *args):
        if stage == "doctor" and self.profile is not None:
            self._check_profile()
        try:
            proc = subprocess.run(
                [self.executable, *args], capture_output=True, timeout=60, shell=False,
                env=self.env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise CliError(stage, "timeout") from exc
        except OSError as exc:
            raise CliError(stage, type(exc).__name__) from exc
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise CliError(stage, "invalid_json") from exc
        if not isinstance(data, dict):
            raise CliError(stage, "invalid_envelope")
        if proc.returncode or data.get("ok") is not True or "value" not in data:
            error = data.get("error")
            error = error if isinstance(error, dict) else {}
            cause = error.get("cause")
            code = cause.get("code") if isinstance(cause, dict) else None
            code = str(code or error.get("code") or "cli_failed")
            if stage == "search" and "Unexpected end of JSON input" in str(error.get("message")):
                raise CliError(stage, "incomplete_library_response")
            raise CliError(stage, code if re.fullmatch(r"\w{1,64}", code) else "cli_failed")
        return data["value"]

    @contextmanager
    def blank_session(self):
        info = self._call("doctor", "doctor")
        if not isinstance(info, dict) or info.get("connected") is not True:
            raise CliError("doctor", "not_connected")
        if info.get("versionMatch") is not True:
            raise CliError("doctor", "version_mismatch")
        if not isinstance(info.get("bridgeVersion"), str) or not info["bridgeVersion"]:
            raise CliError("doctor", "missing_version")
        if self.profile is not None and self._call("mode", "mode", "query").get("mode") != "HALF_OFFLINE":
            raise CliError("mode", "existing_client_not_half_offline")
        opened = self._call("open", "open", "--headless", "true")
        sid = opened.get("sessionId") if isinstance(opened, dict) else None
        if not (
            (type(sid) is int and sid > 0)
            or (isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9_][\w-]*", sid))
        ):
            raise CliError("open", "invalid_session")
        try:
            yield str(sid), info.get("bridgeVersion")
        finally:
            closed = self._call(
                "close", "session", "close", "--session", str(sid), "--destroy", "true"
            )
            if (
                not isinstance(closed, dict)
                or closed.get("sessionId") != sid
                or closed.get("status") != "closed"
            ):
                raise CliError("close", "close_unconfirmed")

    def _read(self, sid, stage, source, args):
        # Source is a repository constant. User strings travel only in --args.
        for attempt in range(3):
            try:
                return self._call(
                    stage,
                    "invoke",
                    "--session",
                    sid,
                    "--code",
                    source,
                    "--args",
                    json.dumps(args, ensure_ascii=True),
                    "--timeout",
                    "45000",
                )
            except CliError as exc:
                if exc.reason != "DOCUMENT_NOT_READY" or attempt == 2:
                    raise
                time.sleep(1 + attempt)


@contextmanager
def local_editor(directory):
    """Opt-in host profile. Never change the parent or the model's environment."""
    cli = EdaCli(directory=directory)
    info = cli._call("doctor", "doctor")
    if info.get("connected") is True:
        if info.get("versionMatch") is not True:
            raise CliError("doctor", "version_mismatch")
        if cli._call("mode", "mode", "query").get("mode") != "HALF_OFFLINE":
            raise CliError("mode", "existing_client_not_half_offline")
        yield cli
        return
    if info.get("connected") is not False:
        raise CliError("doctor", "invalid_envelope")
    data = cli.profile / "home/AppData/Local/LCEDA-Pro/cache.x64.3"
    owner = subprocess.Popen(
        [cli.executable, "--owner", "--userData=" + str(data)], env=cli.env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(12):
        time.sleep(1)
        info = cli._call("doctor", "doctor")
        if info.get("connected") or owner.poll() is not None:
            break
    if owner.poll() is not None or info.get("connected") is not True:
        raise CliError("doctor", "not_connected")
    try:
        if info.get("versionMatch") is not True:
            raise CliError("doctor", "version_mismatch")
        mode = cli._call("mode", "mode", "query").get("mode")
        if mode == "OFFLINE" and not cli._call("sessions", "session", "list") and owner.poll() is None:
            cli._call("mode", "mode", "switch", "--target", "half_offline")
            mode = cli._call("mode", "mode", "query").get("mode")
        if mode != "HALF_OFFLINE":
            raise CliError("mode", "half_offline_unavailable")
        yield cli
    finally:
        # Leave other sessions alone, even if opened after this workbench started.
        if owner.poll() is None:
            rows = cli._call("sessions", "session", "list")
            if all(row.get("status") == "closed" for row in rows) and owner.poll() is None:
                cli._call("stop", "stop")
                try:
                    owner.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    raise CliError("stop", "stop_unconfirmed") from None

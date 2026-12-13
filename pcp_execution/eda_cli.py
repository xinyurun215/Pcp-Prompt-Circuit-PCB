"""Trusted JLCEDA Pro transport. Each lookup owns one blank, hidden session."""

import json
import os
import re
import subprocess
import time
from contextlib import contextmanager


class CliError(Exception):
    def __init__(self, stage, reason):
        self.stage = stage
        self.reason = reason
        super().__init__(stage, reason)


class EdaCli:
    def __init__(self, executable=None):
        self.executable = executable or os.environ.get("PCP_EDA_CLI", "lceda-pro")

    def _call(self, stage, *args):
        try:
            proc = subprocess.run(
                [self.executable, *args], capture_output=True, timeout=60, shell=False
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

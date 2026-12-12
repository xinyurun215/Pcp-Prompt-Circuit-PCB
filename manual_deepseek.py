"""One manual request. Run from the isolated project root."""
import argparse
import local_key
import os
from pathlib import Path
from uuid import uuid4
from pcp_requirements.chat import main

def run():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--configure", action="store_true", help="Save or replace key only")
    modes.add_argument("--status", action="store_true", help="Check local key only")
    modes.add_argument("--gui", action="store_true", help="Save via masked dialog only")
    modes.add_argument("--sample", action="store_true", help="Send the original hold sample once")
    args = parser.parse_args()
    if not any(vars(args).values()):
        from order_window import launch
        return launch()
    try:
        if args.gui:
            if not local_key.configure_window():
                print("Cancelled. No request sent.")
                return 1
            return 0
        if args.configure:
            local_key.configure()
            return 0
        if args.status:
            if not local_key.STORE.exists():
                print("No saved key. No request sent.")
                return 1
            local_key.load()
            print("Saved key readable. No request sent.")
            return 0
        secret = local_key.resolve()
    except local_key.KeyInputError as exc:
        print(str(exc), "No request sent.")
        return 2
    except (KeyboardInterrupt, EOFError):
        print("Input cancelled. No request sent.")
        return 2
    except Exception as exc:
        print("Local key operation failed:", type(exc).__name__, "Windows error", getattr(exc,"winerror","-"), "No request sent.")
        return 2
    src = Path(__file__).resolve().parent / "examples/hold"
    out = Path(__file__).resolve().parent / ("deepseek-" + uuid4().hex + ".json")
    key = local_key.ENV
    temporary = not os.environ.get(key)
    try:
        if temporary:
            os.environ[key] = secret
        print("Report:", out.resolve())
        return main(["--order-id", "hold", "--goal-file", str(src/"goal.txt"),
                     "--supplement", (src/"supplement.txt").read_bytes().decode("utf8"),
                     "--review", str(src/"review.json"),
                     "--endpoint", "https://api.deepseek.com/chat/completions",
                     "--model", "deepseek-flash", "--key-env", key,
                     "--timeout", "120", "--out", str(out)])
    finally:
        if temporary:
            os.environ.pop(key, None)

if __name__ == "__main__":
    raise SystemExit(run())

"""DeepSeek credentials for local PCP launchers. Windows current-user DPAPI."""
from getpass import getpass
from pathlib import Path
import os
import re
import sys
import tempfile
import win32crypt

STORE = Path(__file__).resolve().parent.parent / "PCP-local-settings" / "deepseek.dpapi"
ENV = "PCP_DEEPSEEK_TEST_KEY"


class KeyInputError(ValueError):
    pass


def validate(value):
    if not value:
        raise KeyInputError("Empty input. Paste the key in the --gui window.")
    if not re.fullmatch(r"[!-~]+", value):
        raise KeyInputError("Invalid characters. Paste only the key, without spaces or quotes.")
    return value


def load():
    blob = STORE.read_bytes()
    raw = win32crypt.CryptUnprotectData(blob, None, None, None, 1)[1]
    return validate(raw.decode("ascii"))


def configure():
    if not sys.stdin.isatty():
        raise KeyInputError("Use --gui for masked input.")
    return save(getpass("DeepSeek API key (saved for this Windows user): "))


def save(text):
    value = validate(text.strip())
    STORE.parent.mkdir(exist_ok=True)
    blob = win32crypt.CryptProtectData(value.encode("ascii"), "PCP DeepSeek", None, None, None, 1)
    if win32crypt.CryptUnprotectData(blob, None, None, None, 1)[1] != value.encode("ascii"):
        raise ValueError("DPAPI verification failed")
    with tempfile.NamedTemporaryFile(dir=STORE.parent, delete=False) as tmp:
        tmp.write(blob)
    try:
        os.replace(tmp.name, STORE)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    print("Saved encrypted DeepSeek key.")
    return value


def resolve():
    if os.environ.get(ENV):
        return validate(os.environ[ENV])
    return load() if STORE.exists() else configure()

def configure_window():
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title("PCP  |  DeepSeek")
    root.resizable(False, False)
    root.attributes("-topmost", True)
    box = ttk.Frame(root, padding=22)
    box.pack()
    ttk.Label(box, text="粘贴 DeepSeek API Key", font=("Microsoft YaHei UI", 13)).pack(anchor="w")
    ttk.Label(box, text="仅加密保存到当前 Windows 用户，不发送请求。").pack(anchor="w", pady=8)
    entry = ttk.Entry(box, show="*", width=50, font=("Consolas", 13))
    entry.pack()
    feedback = ttk.Label(box, text="按 Ctrl + V 粘贴，输入后会显示星号。")
    feedback.pack(anchor="w", pady=10)
    saved = False

    def submit(event=None):
        nonlocal saved
        try:
            save(entry.get())
        except KeyInputError:
            feedback.configure(text="未收到密钥。" if not entry.get().strip() else "请只粘贴密钥，检查空格、换行或中文字符。")
            entry.focus_set()
            return
        except Exception as exc:
            feedback.configure(text=f"加密或写入失败，{type(exc).__name__}，错误码 {getattr(exc, 'winerror', '-')}")
            return
        saved = True
        entry.delete(0, "end")
        root.destroy()

    ttk.Button(box, text="加密保存", command=submit).pack(anchor="e")
    root.bind("<Return>", submit)
    root.bind("<Escape>", lambda e: root.destroy())
    root.after(100, entry.focus_force)
    root.mainloop()
    return saved

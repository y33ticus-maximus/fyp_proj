"""Install the PPE Telegram reliability upgrade with backups.

Run this from your PPE project root or backend directory:
    py <path-to-extracted-update>/install_telegram_reliability.py

Does not read or modify backend/.env or send Telegram messages.
Stop FastAPI before installation.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import os
import re
import shutil
import sys

UPDATE_DIR = Path(__file__).resolve().parent
SOURCE = UPDATE_DIR / "telegram_notifier.py"


def find_backend() -> Path:
    here = Path.cwd().resolve()
    candidates = [
        here / "backend",
        here,
        here.parent / "backend",
        here.parent,
    ]
    for path in candidates:
        if (path / "main.py").is_file() and (path / "storage.py").is_file():
            return path
    raise SystemExit(
        "ERROR: Backend not found. In PowerShell, 'cd' into your PPE project "
        "root (or backend folder) and run the installer again."
    )


def read_text_preserve(path: Path):
    original = path.read_bytes()
    bom = original.startswith(b"\xef\xbb\xbf")
    text = original.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    return original, text.replace("\r\n", "\n"), newline, bom


def encoded(text: str, newline: str, bom: bool):
    return text.replace("\n", newline).encode(
        "utf-8-sig" if bom else "utf-8"
    )


def main():
    backend = find_backend()
    target = backend / "telegram_notifier.py"
    main_file = backend / "main.py"

    if not SOURCE.is_file() or not target.is_file():
        raise SystemExit("ERROR: Existing notifier or update source not found.")

    if SOURCE.resolve() == target.resolve():
        raise SystemExit(
            "ERROR: Update is in backend and may have overwritten the "
            "original notifier. Do not run installer in-place."
        )

    raw_main, main_text, main_newline, main_bom = read_text_preserve(main_file)

    # Require the existing integration to keep its current lifecycle handling.
    if not re.search(r"\bTELEGRAM_NOTIFIER\b", main_text):
        raise SystemExit(
            "ERROR: main.py does not contain TELEGRAM_NOTIFIER. "
            "No changes made. Please share your current main.py."
        )

    route_call = "install_telegram_status_routes(app, TELEGRAM_NOTIFIER)"
    if route_call not in main_text:
        route = (
            "\n\n# Read-only delivery diagnostics (localhost only).\n"
            "from telegram_notifier import install_telegram_status_routes\n"
            + route_call + "\n"
        )
        main_text = main_text.rstrip("\n") + route

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    notifier_backup = backend / f"telegram_notifier_before_reliability_{stamp}.py.bak"
    main_backup = backend / f"main_before_telegram_status_{stamp}.py.bak"

    # Back up both code files before changing either.
    shutil.copy2(target, notifier_backup)
    main_backup.write_bytes(raw_main)

    # Write with a temporary file to avoid a truncated notifier.
    temporary = backend / "telegram_notifier.update_tmp"
    try:
        shutil.copyfile(SOURCE, temporary)
        os.replace(temporary, target)
        main_file.write_bytes(encoded(main_text, main_newline, main_bom))
    except Exception:
        shutil.copyfile(notifier_backup, target)
        main_file.write_bytes(raw_main)
        temporary.unlink(missing_ok=True)
        raise

    print("SUCCESS: Telegram reliability update installed.")
    print("Backend:", backend)
    print("Notifier backup:", notifier_backup.name)
    print("main.py backup:", main_backup.name)
    print("Restart FastAPI and visit:")
    print("  http://127.0.0.1:8000/api/telegram/deliveries")
    print("Existing incidents and bot credentials were not changed.")


if __name__ == "__main__":
    main()

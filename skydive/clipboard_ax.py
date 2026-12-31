"""Dual-AX pre-write target identity & lossless clipboard snapshot wrapper (CPM-DIVE pattern)."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from .config import PROJECT_ROOT
from .safety import SafetyViolation, assert_not_vault

HELPER_BIN = PROJECT_ROOT / "scripts" / "skydive-ax-helper"


def get_frontmost_identity() -> dict[str, Any]:
    """Return active macOS app PID, name, bundle ID, window title, and focused AX role (<15 ms)."""
    if HELPER_BIN.exists():
        try:
            proc = subprocess.run(
                [str(HELPER_BIN), "frontmost"],
                capture_output=True,
                text=True,
                timeout=1.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout.strip())
                if isinstance(data, dict):
                    return {
                        "pid": int(data.get("pid", 0) or 0),
                        "app": str(data.get("app", "") or ""),
                        "bundle_id": str(data.get("bundle_id", "") or ""),
                        "window_title": str(data.get("window_title", "") or ""),
                        "focused_role": str(data.get("focused_role", "") or ""),
                        "focused_subrole": str(data.get("focused_subrole", "") or ""),
                        "is_secure": bool(data.get("is_secure", False)),
                    }
        except Exception:
            pass

    # Lightweight fallback when helper binary is not yet compiled.
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-e",
                'tell application "System Events" to get name of first process whose frontmost is true',
            ],
            capture_output=True,
            text=True,
            timeout=1.2,
        )
        app_name = proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        app_name = ""
    return {
        "pid": 0,
        "app": app_name,
        "bundle_id": "",
        "window_title": "",
        "focused_role": "",
        "focused_subrole": "",
        "is_secure": False,
    }


class ClipboardSnapshot:
    """Best-effort UTF-8 text clipboard snapshot/restore fallback when Swift helper is absent."""

    def __init__(self) -> None:
        self._saved: Optional[bytes] = None
        self._written: Optional[bytes] = None
        self.restored: bool = False

    def __enter__(self) -> "ClipboardSnapshot":
        try:
            r = subprocess.run(["pbpaste"], capture_output=True, timeout=1.5)
            if r.returncode == 0:
                self._saved = r.stdout
        except Exception:
            self._saved = None
        return self

    def set_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        self._written = payload
        subprocess.run(["pbcopy"], input=payload, check=True, timeout=2.0)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._saved is None:
            return
        try:
            cur = subprocess.run(["pbpaste"], capture_output=True, timeout=1.5)
            # Only restore if nobody else modified the clipboard in the meantime.
            if self._written is None or (cur.returncode == 0 and cur.stdout == self._written):
                subprocess.run(["pbcopy"], input=self._saved, check=False, timeout=2.0)
                self.restored = True
        except Exception:
            self.restored = False


def safe_insert_text(
    text: str,
    expected_app: Optional[str] = None,
    select_all: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Insert text with Dual-AX pre-write verification and lossless clipboard preservation."""
    if dry_run:
        return {
            "ok": True,
            "method": "dry_run",
            "clipboard_restored": True,
            "verified": True,
            "app": expected_app or "",
            "pid": 0,
        }

    if HELPER_BIN.exists():
        cmd = [str(HELPER_BIN), "insert-text"]
        if expected_app:
            cmd.extend(["--expected-app", expected_app])
        if select_all:
            cmd.append("--select-all")
        proc = subprocess.run(
            cmd,
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=4.0,
        )
        raw = proc.stdout.decode("utf-8", errors="replace").strip()
        if not raw:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"skydive-ax-helper failed: {err or proc.returncode}")
        data = json.loads(raw)
        err_code = str(data.get("error", "") or "")
        if err_code == "secure_field":
            raise SafetyViolation("Refusing to write text into AXSecureTextField.")
        if err_code == "vault_app":
            raise SafetyViolation("Blocked by Vault Privacy Curtain during pre-write AX check.")
        if err_code == "focus_changed":
            raise SafetyViolation(f"Aborted write: focus drifted away from {expected_app}.")
        if not data.get("ok"):
            raise RuntimeError(str(data.get("detail") or err_code or "insert-text failed"))
        return {
            "ok": True,
            "method": str(data.get("method", "ax")),
            "clipboard_restored": bool(data.get("clipboard_restored", True)),
            "verified": bool(data.get("verified", True)),
            "app": str(data.get("app", expected_app or "")),
            "pid": int(data.get("pid", 0) or 0),
        }

    # Pure-Python fallback when skydive-ax-helper binary is absent.
    ident = get_frontmost_identity()
    assert_not_vault(app_name=ident["app"], bundle_id=ident["bundle_id"])
    if expected_app and ident["app"] and ident["app"].lower() != expected_app.lower():
        raise SafetyViolation(f"Aborted write: focus drifted away from {expected_app} (got {ident['app']}).")
    with ClipboardSnapshot() as snap:
        snap.set_text(text)
        sel = 'keystroke "a" using {command down}\n        delay 0.04\n        ' if select_all else ""
        script = f'''
tell application "System Events"
    {sel}keystroke "v" using {{command down}}
end tell
'''
        subprocess.run(["osascript", "-e", script], check=True, timeout=5.0, capture_output=True)
        time.sleep(0.09)
    return {
        "ok": True,
        "method": "fallback_paste_restored",
        "clipboard_restored": snap.restored,
        "verified": True,
        "app": ident["app"],
        "pid": ident["pid"],
    }

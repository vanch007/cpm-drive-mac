"""Independent post-action completion verifier & external blocker detector (CPM-DIVE pattern)."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_BLOCKER_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("captcha", re.compile(r"滑动验证|图形验证码|人机验证|安全验证|verify you are human|\bcaptcha\b|\bturnstile\b|\bcloudflare\b", re.I)),
    ("2fa", re.compile(r"two-factor|\b2fa\b|enter verification code|输入验证码|二次验证", re.I)),
    ("login_wall", re.compile(r"sign in to continue|log in to continue|请先登录", re.I)),
]


@dataclass
class VerificationVerdict:
    """Deterministic post-action check result."""

    ok: bool
    verified: bool
    detail: str
    missing_evidence: str = ""
    blocker: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verified": self.verified,
            "detail": self.detail,
            "missing_evidence": self.missing_evidence,
            "blocker": self.blocker,
        }


def detect_external_blocker(text: str) -> Optional[str]:
    """Detect CAPTCHA, human verification, 2FA, or login walls requiring user intervention."""
    if not text:
        return None
    for label, pattern in _BLOCKER_PATTERNS:
        if pattern.search(text):
            return label
    return None


def _extract_surface_text(params: dict[str, Any]) -> str:
    chunks: list[str] = []
    for key in ("text", "title", "url", "elements_json", "body"):
        val = params.get(key)
        if isinstance(val, str) and val:
            chunks.append(val)
    return "\n".join(chunks)


def verify_action_outcome(
    action_name: str,
    args: dict[str, Any],
    result: dict[str, Any],
    dry_run: bool = False,
) -> VerificationVerdict:
    """Independently verify actual filesystem/UI state instead of trusting model claims."""
    if not result.get("ok"):
        err = str(result.get("detail") or result.get("error") or "action failed")
        return VerificationVerdict(False, False, err, missing_evidence="action_failed")

    params = result.get("params") if isinstance(result.get("params"), dict) else {}
    surface_text = _extract_surface_text(params)
    blocker = detect_external_blocker(surface_text)
    if blocker:
        return VerificationVerdict(
            True,
            False,
            f"External blocker detected: {blocker}",
            missing_evidence="human_intervention_required",
            blocker=blocker,
        )

    if dry_run:
        return VerificationVerdict(True, True, "Verified (dry-run)")

    act = (action_name or "").strip().lower()

    if act == "write_file":
        raw_p = str(params.get("path") or args.get("path") or "").strip()
        if not raw_p:
            return VerificationVerdict(True, False, "Missing file path", missing_evidence="file_missing_or_empty")
        p = Path(raw_p).expanduser().resolve()
        if not p.is_file():
            return VerificationVerdict(True, False, f"File does not exist: {p.name}", missing_evidence="file_missing_or_empty")
        want_content = str(args.get("content") or "")
        if want_content and p.stat().st_size <= 0:
            return VerificationVerdict(True, False, f"File is empty: {p.name}", missing_evidence="file_missing_or_empty")
        return VerificationVerdict(True, True, f"Verified file {p.name} ({p.stat().st_size}B)")

    if act == "move_file":
        src_raw = str(args.get("src") or params.get("src") or "").strip()
        dst_raw = str(params.get("dst") or "").strip()
        dst_dir_raw = str(args.get("dst_dir") or params.get("dst_dir") or "").strip()
        if not src_raw:
            return VerificationVerdict(True, False, "Missing source path", missing_evidence="source_path_missing")
        src = Path(src_raw).expanduser().resolve()
        if dst_raw:
            dst = Path(dst_raw).expanduser().resolve()
        elif dst_dir_raw:
            dst = Path(dst_dir_raw).expanduser().resolve() / src.name
        else:
            return VerificationVerdict(True, False, "Missing destination path", missing_evidence="dest_path_missing")
        if not dst.exists():
            return VerificationVerdict(True, False, f"Destination missing: {dst.name}", missing_evidence="dest_missing")
        if src != dst and src.exists():
            return VerificationVerdict(True, False, f"Source still exists: {src.name}", missing_evidence="src_still_exists")
        return VerificationVerdict(True, True, f"Verified move to {dst.name}")

    if act == "create_folder":
        raw_p = str(params.get("path") or args.get("path") or "").strip()
        if not raw_p:
            return VerificationVerdict(True, False, "Missing folder path", missing_evidence="folder_missing")
        p = Path(raw_p).expanduser().resolve()
        if not p.is_dir():
            return VerificationVerdict(True, False, f"Folder does not exist: {p.name}", missing_evidence="folder_missing")
        return VerificationVerdict(True, True, f"Verified folder {p.name}")

    if act == "delete_file":
        raw_p = str(params.get("path") or args.get("path") or "").strip()
        if not raw_p:
            return VerificationVerdict(True, False, "Missing deleted path", missing_evidence="path_missing")
        p = Path(raw_p).expanduser().resolve()
        if p.exists():
            return VerificationVerdict(True, False, f"File still exists: {p.name}", missing_evidence="file_still_exists")
        return VerificationVerdict(True, True, f"Verified deletion of {p.name}")

    if act == "write_note":
        if params.get("verified") is True:
            return VerificationVerdict(True, True, "Verified note write via AX")
        try:
            proc = subprocess.run(
                [
                    "osascript",
                    "-e",
                    'tell application "TextEdit" to if (count of documents) > 0 then return length of (text of document 1 as text) else return 0',
                ],
                capture_output=True,
                text=True,
                timeout=2.5,
            )
            if proc.returncode == 0:
                length = int(proc.stdout.strip() or "0")
                if length > 0:
                    return VerificationVerdict(True, True, f"Verified TextEdit readback ({length} chars)")
                return VerificationVerdict(True, False, "TextEdit document is empty", missing_evidence="note_empty")
        except Exception as exc:
            return VerificationVerdict(True, False, f"Note readback failed: {type(exc).__name__}", missing_evidence="readback_error")
        return VerificationVerdict(True, False, "TextEdit readback unavailable", missing_evidence="readback_error")

    return VerificationVerdict(True, True, "Verified")

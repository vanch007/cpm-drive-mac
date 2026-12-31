"""Tier 0 <10ms Reflex Grammar (Skyfall + TerpPilot pattern).

Handles unambiguous single-clause OS commands directly with zero AI latency.
Strictly refuses multi-step sentences and NEVER hijacks prompts starting with 'Type ...'
(explicitly avoiding Opensky's greedy `^type ` regex bug).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from .safety import SafetyViolation, resolve_safe_app

_MULTI_STEP_RE = re.compile(
    r"(\b(and|then|after|also|into|search|calculate|compute|type|write|send|compose|draft|check|read|summarize)\b"
    r"|然后|并且|再|把|算|搜|发|写|总结|顺便|打开并|查)",
    re.I,
)

_OPEN_EN_RE = re.compile(r"^(?:please\s+)?(?:open|launch|switch to|focus)\s+([A-Za-z0-9 .+\-_]{2,28})[.!?]?$", re.I)
_OPEN_ZH_RE = re.compile(r"^(?:请|帮我|给我)?(?:打开|启动|切换到)\s*([^\s，。！？,!?]{1,18})[。！？.!?]?$")
_CANCEL_RE = re.compile(r"^(?:stop|cancel|abort|halt|never mind|停止|取消|停下|算了)[。！？.!?]?$", re.I)
_MUTE_RE = re.compile(r"^(?:mute|mute mic|静音|闭麦)[。！？.!?]?$", re.I)
_UNMUTE_RE = re.compile(r"^(?:unmute|resume mic|取消静音|开麦)[。！？.!?]?$", re.I)


def match_reflex(text: str) -> Optional[dict[str, Any]]:
    """Return an instant Tier 0 action dict if `text` is a clean single-clause reflex, else None."""
    clean = (text or "").strip()
    if not clean or len(clean) > 36:
        return None
    if _CANCEL_RE.match(clean):
        return {"action": "cancel"}
    if _MUTE_RE.match(clean):
        return {"action": "mute"}
    if _UNMUTE_RE.match(clean):
        return {"action": "unmute"}

    # Bail out on any multi-step / compound clause so the full-duplex model handles it cleanly.
    if _MULTI_STEP_RE.search(clean):
        return None

    m = _OPEN_EN_RE.match(clean) or _OPEN_ZH_RE.match(clean)
    if not m:
        return None
    raw_app = m.group(1).strip()
    try:
        canonical = resolve_safe_app(raw_app)
        return {"action": "open_app", "app": canonical, "raw": raw_app}
    except SafetyViolation:
        return None

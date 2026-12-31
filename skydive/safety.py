"""3-Layer safety policy: Vaults privacy curtain, negative-constraint Gate,
ToolIdempotencyGuard (DeskDive pattern), TakeoverMonitor, kill-switch, and tiers."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any, Callable, Optional

from .config import (
    APP_ALIASES,
    APP_SEARCH_DIRS,
    BLOCKED_SYSTEM_APPS,
    SAFE_DEMO_APPS,
    SAFE_WORKSPACE_ROOTS,
    TIER2_COMPOSE_APPS,
    TIER3_CONFIRM_ACTIONS,
    VAULT_APPS,
    VAULT_BUNDLE_IDS,
    VAULT_URL_KEYWORDS,
)


class SafetyViolation(RuntimeError):
    """Raised when an action violates kill-switch, vault curtain, gate, allowlist, path guard, or bounds."""


class PermissionTier(IntEnum):
    """3-tier action permission model."""

    TIER1_AUTO = 1       # Read-only / navigation / safe app controls -> auto-execute
    TIER2_WORKSPACE = 2  # File creation/move inside safe workspace roots & mail drafts -> auto-execute
    TIER3_CONFIRM = 3    # External send, deletion, shell -> ALWAYS pause for explicit user confirmation


TIER2_ACTIONS: set[str] = {
    "organize_files",
    "create_folder",
    "move_file",
    "write_file",
    "write_note",
    "compose_mail_draft",
}

# Multilingual code-level negative constraint gate (EN + ZH, TerpPilot Gate.swift pattern).
_NEG_SEND_RE = re.compile(
    r"(don't|do not|never|without|hold off|just draft|draft only|no)\s+(?:click\s+)?(?:send|submit|delete|remove|trash)"
    r"|不要发|别发|先别发|只存草稿|不要点发送|别点发送|先不发|不要删|别删",
    re.I,
)


def has_negative_send_constraint(text: str) -> bool:
    """Return True if the user explicitly forbade sending or deleting in EN/ZH."""
    return bool(_NEG_SEND_RE.search(text or ""))


_MUTE_KEEP_RE = re.compile(
    r"别说了.*继续|闭嘴.*继续|别讲了.*继续|不用说.*继续"
    r"|stop talking.*keep|be quiet.*continue|quiet.*keep going|mute.*keep",
    re.I,
)
_PAUSE_STOP_RE = re.compile(
    r"先停一下|停下|停止|别动|暂停|stop everything|hold on|\bpause\b|\bcancel\b",
    re.I,
)
_AMENDMENT_RE = re.compile(
    r"等一下.*改|不对.*换|算了.*换|改成|换成|wait,?\s*no|actually,?\s*(?:open|do|change|use)|\binstead\b",
    re.I,
)
_PROGRESS_QUERY_RE = re.compile(
    r"到哪了|好了吗|进度|怎么样了|\bstatus\b|are you done|how(?:'s| is) it going",
    re.I,
)


def classify_realtime_directive(text: str, has_active_task: bool = False) -> str:
    """Classify user speech/text into mute_speech_only, pause_or_stop, amendment, progress_query, or normal."""
    s = (text or "").strip()
    if not s:
        return "normal"
    if _MUTE_KEEP_RE.search(s):
        return "mute_speech_only"
    if _PAUSE_STOP_RE.search(s):
        return "pause_or_stop"
    if _AMENDMENT_RE.search(s):
        return "amendment"
    if has_active_task and _PROGRESS_QUERY_RE.search(s):
        return "progress_query"
    return "normal"


def is_vault_app(name: str = "", bundle_id: str = "") -> bool:
    """Return True if app name or bundle ID belongs to the 14-vault password manager list."""
    bid = (bundle_id or "").strip()
    if bid and bid in VAULT_BUNDLE_IDS:
        return True
    norm = (name or "").strip().lower().removesuffix(".app")
    if not norm:
        return False
    if norm in VAULT_APPS:
        return True
    return any(v in norm for v in ("1password", "bitwarden", "vaultwarden", "lastpass", "dashlane", "nordpass", "keepass", "proton pass", "keychain access"))


def is_vault_url_or_title(url: str = "", title: str = "") -> bool:
    """Return True if a browser URL or tab title points to a password manager vault."""
    combined = f"{url or ''} {title or ''}".lower()
    if any(kw in combined for kw in VAULT_URL_KEYWORDS):
        return True
    return False


def assert_not_vault(app_name: str = "", bundle_id: str = "", url: str = "", title: str = "") -> None:
    """Hard privacy curtain blocking reads, clicks, or typing inside password managers."""
    if is_vault_app(app_name, bundle_id):
        raise SafetyViolation(f"Blocked by Vault Privacy Curtain: '{app_name or bundle_id}'.")
    if (url or title) and is_vault_url_or_title(url, title):
        raise SafetyViolation(f"Blocked by Vault Privacy Curtain on browser tab: '{url or title}'.")


def classify_action_tier(action: dict[str, Any]) -> PermissionTier:
    """Classify a structured tool action into Tier 1, Tier 2, or Tier 3."""
    act = str(action.get("action", "")).strip().lower()
    if act in TIER3_CONFIRM_ACTIONS:
        return PermissionTier.TIER3_CONFIRM
    if act in TIER2_ACTIONS:
        return PermissionTier.TIER2_WORKSPACE
    return PermissionTier.TIER1_AUTO


def summarize_action_for_confirmation(action: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Build a crisp English confirmation summary for Tier 3 HUD approval cards."""
    act = str(action.get("action", "")).strip().lower()
    if act == "send_mail":
        to = str(action.get("to", "current recipient")).strip() or "current recipient"
        subj = str(action.get("subject", "current draft")).strip() or "current draft"
        att = str(action.get("attachment", "")).strip()
        summary = f"Send email to {to}" + (f" with {Path(att).name}" if att else "")
        return summary, {"action": act, "to": to, "subject": subj, "attachment": att}
    if act == "delete_file":
        p = str(action.get("path", "")).strip()
        return f"Delete file: {Path(p).name or p}", {"action": act, "path": p}
    if act == "run_shell":
        cmd = str(action.get("command", "")).strip()
        return f"Run shell command: {cmd[:60]}", {"action": act, "command": cmd}
    return f"Confirm action: {act}", dict(action)


class ToolIdempotencyGuard:
    """Deduplicates repeated tool calls on static duplex frames (DeskDive ExternalTurn pattern)."""

    def __init__(self, cooldown_s: float = 8.0) -> None:
        self.cooldown_s = cooldown_s
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._recent: dict[str, tuple[float, bool, str]] = {}
        self.skipped_count: int = 0

    def _key(self, name: str, args: dict[str, Any]) -> str:
        norm_name = (name or "").strip().lower()
        canonical = json.dumps(args or {}, sort_keys=True, ensure_ascii=False)
        return f"{norm_name}:{canonical}"

    def begin(self, name: str, args: dict[str, Any]) -> tuple[bool, Optional[dict[str, Any]]]:
        """Return (True, None) if allowed to run; else (False, cached_skip_payload)."""
        k = self._key(name, args)
        now = time.monotonic()
        with self._lock:
            if k in self._in_flight:
                self.skipped_count += 1
                return False, {
                    "status": "already_done_or_running",
                    "ok": True,
                    "detail": f"Skipped duplicate in-flight call to {name}.",
                }
            prev = self._recent.get(k)
            if prev is not None:
                ts, ok, summary = prev
                if ok and (now - ts) < self.cooldown_s:
                    self.skipped_count += 1
                    return False, {
                        "status": "already_done_or_running",
                        "ok": True,
                        "detail": f"Already executed {name} {now - ts:.1f}s ago ({summary}). Do not repeat.",
                    }
            self._in_flight.add(k)
            return True, None

    def finish(self, name: str, args: dict[str, Any], ok: bool, summary: str = "") -> None:
        k = self._key(name, args)
        with self._lock:
            self._in_flight.discard(k)
            self._recent[k] = (time.monotonic(), ok, summary[:120])

    def reset(self) -> None:
        with self._lock:
            self._in_flight.clear()
            self._recent.clear()
            self.skipped_count = 0

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "cooldown_s": self.cooldown_s,
                "in_flight": len(self._in_flight),
                "skipped_duplicates": self.skipped_count,
            }


class TakeoverMonitor:
    """Tracks physical user mouse/keyboard takeover with atomic runGeneration (CPM-DIVE pattern)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paused = False
        self._reason = ""
        self._paused_at = 0.0
        self._executor_active_until = 0.0
        self._run_generation: int = 0
        self._requires_screen_reverify: bool = False
        self._cancel_callbacks: list[Callable[[int], None]] = []

    @property
    def generation(self) -> int:
        with self._lock:
            return self._run_generation

    @property
    def requires_screen_reverify(self) -> bool:
        with self._lock:
            return self._requires_screen_reverify

    def clear_screen_reverify(self) -> None:
        with self._lock:
            self._requires_screen_reverify = False

    def register_cancel_callback(self, cb: Callable[[int], None]) -> None:
        with self._lock:
            self._cancel_callbacks.append(cb)

    def _notify_callbacks(self, callbacks: list[Callable[[int], None]], gen: int) -> None:
        for cb in callbacks:
            try:
                cb(gen)
            except Exception:
                pass

    def mark_executor_active(self, duration_s: float = 0.45) -> None:
        with self._lock:
            self._executor_active_until = max(self._executor_active_until, time.monotonic() + duration_s)

    def should_ignore_synthetic(self) -> bool:
        with self._lock:
            return time.monotonic() <= self._executor_active_until

    def pause(self, reason: str = "Physical mouse/keyboard takeover") -> bool:
        with self._lock:
            if time.monotonic() <= self._executor_active_until:
                return False
            self._run_generation += 1
            gen = self._run_generation
            self._paused = True
            self._requires_screen_reverify = True
            self._reason = reason
            self._paused_at = time.time()
            callbacks = list(self._cancel_callbacks)
        self._notify_callbacks(callbacks, gen)
        return True

    def bump_generation(self, reason: str = "") -> int:
        """Increment runGeneration to cancel in-flight work without pausing (e.g., voice amendment)."""
        with self._lock:
            self._run_generation += 1
            gen = self._run_generation
            if reason:
                self._reason = reason
            callbacks = list(self._cancel_callbacks)
        self._notify_callbacks(callbacks, gen)
        return gen

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            self._reason = ""
            self._paused_at = 0.0

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def assert_not_paused(self) -> None:
        with self._lock:
            if self._paused:
                raise SafetyViolation(f"Paused by user takeover: {self._reason}. Click Resume to continue.")

    def assert_generation(self, expected_gen: int) -> None:
        with self._lock:
            if self._paused:
                raise SafetyViolation(f"Paused by user takeover: {self._reason}. Click Resume to continue.")
            if self._run_generation != expected_gen:
                raise SafetyViolation(
                    f"Cancelled stale action (generation {expected_gen} != current {self._run_generation})."
                )

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "paused": self._paused,
                "reason": self._reason,
                "paused_at": self._paused_at,
                "generation": self._run_generation,
                "requires_screen_reverify": self._requires_screen_reverify,
            }


@dataclass
class PendingConfirmation:
    """A Tier 3 action waiting for explicit Confirm / Cancel from the user."""

    confirm_id: str
    action: dict[str, Any]
    summary: str
    details: dict[str, Any]
    created_at: float = field(default_factory=time.time)
    decision: Optional[str] = None  # None | "approved" | "denied"
    decided_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirm_id": self.confirm_id,
            "tier": int(PermissionTier.TIER3_CONFIRM),
            "action": self.action,
            "summary": self.summary,
            "details": self.details,
            "created_at": round(self.created_at, 3),
            "decision": self.decision,
        }


def make_pending_confirmation(action: dict[str, Any]) -> PendingConfirmation:
    summary, details = summarize_action_for_confirmation(action)
    return PendingConfirmation(
        confirm_id=uuid.uuid4().hex[:10],
        action=action,
        summary=summary,
        details=details,
    )


def validate_workspace_path(raw_path: str) -> Path:
    """Ensure a file/folder path stays inside SAFE_WORKSPACE_ROOTS."""
    p = Path(raw_path).expanduser().resolve()
    for root in SAFE_WORKSPACE_ROOTS:
        try:
            rr = root.expanduser().resolve()
            if p == rr or rr in p.parents:
                return p
        except Exception:
            continue
    allowed = ", ".join(str(r) for r in SAFE_WORKSPACE_ROOTS)
    raise SafetyViolation(
        f"Blocked workspace path '{raw_path}'. Allowed roots: {allowed}."
    )


@dataclass(frozen=True)
class ScreenBounds:
    """Logical screen coordinate bounding box (points)."""

    x: int = 0
    y: int = 0
    width: int = 1512
    height: int = 982
    margin: int = 4

    def contains(self, px: float, py: float) -> bool:
        """Return True iff (px, py) lies inside the safe inner screen rect."""
        return (
            self.x + self.margin <= px <= self.x + self.width - self.margin
            and self.y + self.margin <= py <= self.y + self.height - self.margin
        )

    def clamp(self, px: float, py: float) -> tuple[int, int]:
        cx = int(min(max(px, self.x + self.margin), self.x + self.width - self.margin))
        cy = int(min(max(py, self.y + self.margin), self.y + self.height - self.margin))
        return cx, cy


def resolve_safe_app(name: str, allow_compose: bool = False) -> str:
    """Resolve an app name (EN, Chinese alias, or installed .app) while blocking sensitive system/vault apps."""
    raw = (name or "").strip()
    if raw.lower().endswith(".app"):
        raw = raw[:-4]
    lower = raw.lower()
    if not raw:
        raise SafetyViolation("Empty app name.")
    if is_vault_app(raw):
        raise SafetyViolation(f"Blocked by Vault Privacy Curtain: '{name}'.")
    if lower in BLOCKED_SYSTEM_APPS:
        raise SafetyViolation(f"Blocked sensitive system app '{name}'.")

    # 1. Explicit Chinese / shorthand alias mapping.
    aliased = APP_ALIASES.get(raw) or APP_ALIASES.get(lower)
    if aliased:
        if is_vault_app(aliased) or aliased.lower() in BLOCKED_SYSTEM_APPS:
            raise SafetyViolation(f"Blocked sensitive system app '{name}'.")
        return aliased

    # 2. Known safe allowlists.
    if lower in SAFE_DEMO_APPS:
        return SAFE_DEMO_APPS[lower]
    if allow_compose and lower in TIER2_COMPOSE_APPS:
        return TIER2_COMPOSE_APPS[lower]

    # 3. Discover any installed non-system macOS .app bundle by name (case-insensitive).
    for base in APP_SEARCH_DIRS:
        if not base.exists():
            continue
        try:
            for entry in base.iterdir():
                if entry.suffix == ".app" and entry.stem.lower() == lower:
                    if is_vault_app(entry.stem) or entry.stem.lower() in BLOCKED_SYSTEM_APPS:
                        raise SafetyViolation(f"Blocked sensitive system app '{name}'.")
                    return entry.stem
        except SafetyViolation:
            raise
        except Exception:
            continue

    raise SafetyViolation(f"App not found or blocked: '{name}'.")


def validate_safe_window_rect(
    x: int, y: int, width: int, height: int, bounds: ScreenBounds
) -> tuple[int, int, int, int]:
    """Ensure a target window rectangle stays fully inside the display bounds."""
    if width < 120 or height < 120:
        raise SafetyViolation(f"Window too small ({width}x{height}).")
    min_x = bounds.x + bounds.margin
    min_y = bounds.y + 24  # keep below macOS menu bar
    max_x = bounds.x + bounds.width - bounds.margin
    max_y = bounds.y + bounds.height - bounds.margin
    x = max(min_x, min(int(x), max_x - 120))
    y = max(min_y, min(int(y), max_y - 120))
    w = min(int(width), max_x - x)
    h = min(int(height), max_y - y)
    return x, y, w, h


class KillSwitch:
    """Thread-safe emergency abort latch triggered by Esc, Cmd+Shift+., or HUD button."""

    def __init__(self, bounds: Optional[ScreenBounds] = None) -> None:
        self._lock = threading.Lock()
        self._tripped = False
        self._reason = ""
        self._tripped_at: float = 0.0
        self.bounds = bounds or ScreenBounds()

    @property
    def tripped(self) -> bool:
        with self._lock:
            return self._tripped

    def status(self) -> dict:
        with self._lock:
            return {
                "tripped": self._tripped,
                "reason": self._reason,
                "tripped_at": self._tripped_at,
                "allowed_apps": sorted(set(SAFE_DEMO_APPS.values())),
                "tier3_confirm_actions": sorted(TIER3_CONFIRM_ACTIONS),
                "vault_count": len(VAULT_APPS),
                "bounds": {
                    "x": self.bounds.x,
                    "y": self.bounds.y,
                    "width": self.bounds.width,
                    "height": self.bounds.height,
                    "margin": self.bounds.margin,
                },
            }

    def trip(self, reason: str = "User pressed kill-switch") -> None:
        with self._lock:
            self._tripped = True
            self._reason = reason
            self._tripped_at = time.time()

    def reset(self) -> None:
        with self._lock:
            self._tripped = False
            self._reason = ""
            self._tripped_at = 0.0

    def assert_clear(self) -> None:
        with self._lock:
            if self._tripped:
                raise SafetyViolation(f"Kill-switch active: {self._reason}")

    def assert_point_safe(
        self, px: float, py: float, zone: Optional[tuple[int, int, int, int]] = None
    ) -> None:
        """Check kill-switch, screen bounds, and optional active app bounding box."""
        self.assert_clear()
        if not self.bounds.contains(px, py):
            raise SafetyViolation(
                f"Point ({px:.0f}, {py:.0f}) is outside safe screen bounds "
                f"({self.bounds.width}x{self.bounds.height}, margin={self.bounds.margin}px)."
            )
        if zone is not None:
            zx, zy, zw, zh = zone
            if not (zx <= px <= zx + zw and zy <= py <= zy + zh):
                raise SafetyViolation(
                    f"Point ({px:.0f}, {py:.0f}) is outside allowed app zone "
                    f"({zx}, {zy}, {zw}x{zh})."
                )

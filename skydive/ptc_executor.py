"""Native macOS PTC (Programmatic Tool Calling) batch desktop executor.

Executes multi-step plans in a single shot via AppleScript / System Events / Quartz
instead of serial click-screenshot-wait loops. Enforces KillSwitch, safe-app allowlist,
and screen bounding-box validation on every action.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from .clipboard_ax import get_frontmost_identity, safe_insert_text
from .config import SAFE_BUNDLE_IDS
from .safety import (
    KillSwitch,
    SafetyViolation,
    TakeoverMonitor,
    assert_not_vault,
    is_vault_url_or_title,
    resolve_safe_app,
    validate_safe_window_rect,
    validate_workspace_path,
)

# Synthetic CGEvent marker so global physical takeover monitors never self-pause on our clicks.
SYNTHETIC_EVENT_TAG = 0x534B59  # "SKY"
kCGEventSourceUserData = 42
MAX_KEY_HOLD_MS = 250  # DeskDive Bounded Hold cap (prevents stuck keys).


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _QuartzMouse:
    """Zero-dependency CoreGraphics CGEvent mouse & smooth stroke driver."""

    kCGHIDEventTap = 0
    kCGEventLeftMouseDown = 1
    kCGEventLeftMouseUp = 2
    kCGEventMouseMoved = 5
    kCGEventLeftMouseDragged = 6
    kCGMouseButtonLeft = 0

    def __init__(self) -> None:
        cg_path = ctypes.util.find_library("CoreGraphics")
        cf_path = ctypes.util.find_library("CoreFoundation")
        if not cg_path or not cf_path:
            raise RuntimeError("CoreGraphics/CoreFoundation unavailable")
        self._cg = ctypes.CDLL(cg_path)
        self._cf = ctypes.CDLL(cf_path)

        self._cg.CGEventCreateMouseEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            _CGPoint,
            ctypes.c_uint32,
        ]
        self._cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        self._cg.CGEventCreate.argtypes = [ctypes.c_void_p]
        self._cg.CGEventCreate.restype = ctypes.c_void_p
        self._cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        self._cg.CGEventGetLocation.restype = _CGPoint
        self._cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        self._cg.CGEventSetIntegerValueField.restype = None
        self._cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        self._cg.CGEventPost.restype = None
        self._cg.CGWarpMouseCursorPosition.argtypes = [_CGPoint]
        self._cg.CGWarpMouseCursorPosition.restype = ctypes.c_int32
        self._cf.CFRelease.argtypes = [ctypes.c_void_p]
        self._cf.CFRelease.restype = None

    def get_position(self) -> Optional[tuple[float, float]]:
        ev = self._cg.CGEventCreate(None)
        if not ev:
            return None
        try:
            pt = self._cg.CGEventGetLocation(ev)
            return float(pt.x), float(pt.y)
        finally:
            self._cf.CFRelease(ev)

    def post(self, event_type: int, x: float, y: float) -> None:
        ev = self._cg.CGEventCreateMouseEvent(
            None, event_type, _CGPoint(float(x), float(y)), self.kCGMouseButtonLeft
        )
        if not ev:
            raise RuntimeError("CGEventCreateMouseEvent returned NULL")
        try:
            self._cg.CGEventSetIntegerValueField(ev, kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
            self._cg.CGEventPost(self.kCGHIDEventTap, ev)
        finally:
            self._cf.CFRelease(ev)

    def move(self, x: float, y: float) -> None:
        self.post(self.kCGEventMouseMoved, x, y)

    def click(self, x: float, y: float, restore_cursor: bool = True) -> None:
        """Click (x, y) with Bounded Hold (<=250ms) and Opensky-style cursor restore."""
        orig = self.get_position() if restore_cursor else None
        self.post(self.kCGEventMouseMoved, x, y)
        time.sleep(0.008)
        self.post(self.kCGEventLeftMouseDown, x, y)
        time.sleep(min(0.018, MAX_KEY_HOLD_MS / 1000.0))
        self.post(self.kCGEventLeftMouseUp, x, y)
        if orig is not None:
            time.sleep(0.045)
            self._cg.CGWarpMouseCursorPosition(_CGPoint(orig[0], orig[1]))

    def drag(self, x1: float, y1: float, x2: float, y2: float, steps: int = 16, step_delay: float = 0.006) -> None:
        self.post(self.kCGEventMouseMoved, x1, y1)
        time.sleep(0.008)
        self.post(self.kCGEventLeftMouseDown, x1, y1)
        time.sleep(0.008)
        for i in range(1, max(1, steps) + 1):
            t = i / max(1, steps)
            self.post(self.kCGEventLeftMouseDragged, x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
            time.sleep(step_delay)
        self.post(self.kCGEventLeftMouseUp, x2, y2)

    def draw_polyline(
        self,
        points: list[tuple[float, float]],
        step_delay: float = 0.007,
        on_point: Optional[Callable[[float, float], None]] = None,
    ) -> int:
        if len(points) < 2:
            return 0
        x0, y0 = points[0]
        self._cg.CGWarpMouseCursorPosition(_CGPoint(float(x0), float(y0)))
        self.post(self.kCGEventMouseMoved, x0, y0)
        if on_point:
            on_point(x0, y0)
        time.sleep(0.016)
        self.post(self.kCGEventLeftMouseDown, x0, y0)
        time.sleep(0.012)
        posted = 1
        for i in range(1, len(points)):
            px, py = points[i - 1]
            nx, ny = points[i]
            dist = ((nx - px) ** 2 + (ny - py) ** 2) ** 0.5
            sub = max(1, min(14, int(dist // 12)))
            for s in range(1, sub + 1):
                t = s / sub
                cx, cy = px + (nx - px) * t, py + (ny - py) * t
                self.post(self.kCGEventLeftMouseDragged, cx, cy)
                if on_point and (s == sub or posted % 3 == 0):
                    on_point(cx, cy)
                posted += 1
                time.sleep(step_delay)
        self.post(self.kCGEventLeftMouseUp, points[-1][0], points[-1][1])
        time.sleep(0.032)
        return posted


KEY_CODES: dict[str, int] = {
    "return": 36,
    "enter": 76,
    "tab": 48,
    "space": 49,
    "delete": 51,
    "escape": 53,
    "esc": 53,
    "left": 123,
    "right": 124,
    "down": 125,
    "up": 126,
    "c": 8,
    "v": 9,
    "a": 0,
    "n": 45,
    "w": 13,
    "q": 12,
    "equals": 24,
}


@dataclass
class ActionResult:
    """Result record for one PTC desktop action."""

    action: str
    params: dict[str, Any]
    ok: bool
    elapsed_ms: float
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "params": self.params,
            "ok": self.ok,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "detail": self.detail,
        }


@dataclass
class BatchReport:
    """Aggregated telemetry for a PTC batch execution."""

    mode: str  # "ptc_batch" | "single_step"
    total_ms: float
    steps: list[ActionResult] = field(default_factory=list)
    aborted: bool = False
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "total_ms": round(self.total_ms, 2),
            "step_count": len(self.steps),
            "aborted": self.aborted,
            "error": self.error,
            "steps": [
                {
                    "action": s.action,
                    "params": s.params,
                    "ok": s.ok,
                    "elapsed_ms": round(s.elapsed_ms, 2),
                    "detail": s.detail,
                }
                for s in self.steps
            ],
        }


def _escape_as_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _run_osascript(script: str, timeout: float = 8.0) -> str:
    proc = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"osascript exited {proc.returncode}")
    return proc.stdout.strip()


_ZH_ORDINAL_MAP = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_EN_ORDINAL_MAP = {
    "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
    "fourth": 4, "4th": 4, "fifth": 5, "5th": 5,
}
_ZH_ORDINAL_RE = re.compile(r"第\s*([1-9一二两三四五六七八九十]|10)\s*个?\s*(?:视频|链接|结果|条|项|帖子)")
_EN_ORDINAL_RE = re.compile(r"\b(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th)\s+(?:video|link|result|item|post)\b", re.I)


def _parse_ordinal_index(label: str) -> Optional[int]:
    s = (label or "").strip()
    m_zh = _ZH_ORDINAL_RE.search(s)
    if m_zh:
        tok = m_zh.group(1)
        val = int(tok) if tok.isdigit() else _ZH_ORDINAL_MAP.get(tok, 0)
        return val - 1 if 1 <= val <= 10 else None
    m_en = _EN_ORDINAL_RE.search(s)
    if m_en:
        val = _EN_ORDINAL_MAP.get(m_en.group(1).lower(), 0)
        return val - 1 if 1 <= val <= 10 else None
    return None


class PTCExecutor:
    """Safe macOS Programmatic Tool Calling desktop executor."""

    def __init__(
        self,
        kill_switch: KillSwitch,
        on_trace: Optional[Callable[[ActionResult], None]] = None,
        dry_run: bool = False,
        takeover: Optional[TakeoverMonitor] = None,
        on_comet: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self.kill_switch = kill_switch
        self.on_trace = on_trace
        self.dry_run = dry_run
        self.takeover = takeover
        self._on_comet = on_comet
        self._active_zones: dict[str, tuple[int, int, int, int]] = {}
        self._last_calc_result: str = ""
        self._mouse: Optional[_QuartzMouse] = None if dry_run else _QuartzMouse()

    def _emit_comet(
        self,
        kind: str,
        x: float,
        y: float,
        label: str = "",
        accent: str = "cyan",
    ) -> None:
        if self._on_comet is None:
            return
        try:
            self._on_comet(
                {
                    "kind": kind,
                    "x": round(float(x), 1),
                    "y": round(float(y), 1),
                    "label": label[:48],
                    "accent": accent,
                }
            )
        except Exception:
            pass

    def _emit(self, res: ActionResult) -> ActionResult:
        if self.on_trace:
            self.on_trace(res)
        return res

    def _resolve_target_app(self, app_name: Optional[str]) -> str:
        """Resolve target app, never returning our own HUD (MLXLocalSkydive)."""
        if app_name:
            return resolve_safe_app(app_name)
        try:
            ident = get_frontmost_identity()
            nm = str(ident.get("app", "") or "").strip()
            if nm and nm.lower() != "mlxlocalskydive":
                return nm
        except Exception:
            pass
        try:
            nm = _run_osascript(
                'tell application "System Events" to get name of first process whose frontmost is true',
                timeout=1.5,
            ).strip()
            if nm and nm.lower() != "mlxlocalskydive":
                return nm
        except Exception:
            pass
        for candidate in ("Google Chrome", "Safari"):
            try:
                cnt = _run_osascript(
                    f'tell application "{candidate}" to if running then return count of windows else return 0',
                    timeout=1.2,
                ).strip()
                if cnt.isdigit() and int(cnt) > 0:
                    return candidate
            except Exception:
                continue
        return ""

    def _check_front_app_safe(self) -> str:
        if self.dry_run:
            return "Calculator"
        name = self._resolve_target_app(None)
        return resolve_safe_app(name)

    def open_app(self, app_name: str, activate: bool = True) -> ActionResult:
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        canonical = resolve_safe_app(app_name)
        bundle = SAFE_BUNDLE_IDS.get(canonical, "")
        if not self.dry_run:
            if bundle:
                cmd = ["open", "-b", bundle] if activate else ["open", "-g", "-b", bundle]
            else:
                cmd = ["open", "-a", canonical] if activate else ["open", "-g", "-a", canonical]
            subprocess.run(cmd, check=True, timeout=8)
            time.sleep(0.22)
        res = ActionResult(
            "open_app",
            {"app": canonical, "bundle_id": bundle},
            True,
            (time.perf_counter() - t0) * 1000,
            f"Opened {canonical}",
        )
        return self._emit(res)

    def tile_windows(
        self,
        left_app: str,
        right_app: str,
        top_offset: int = 34,
        gap: int = 12,
        reserve_bottom: int = 0,
    ) -> ActionResult:
        """Tile two safe demo apps side-by-side cleanly on the main display."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        left_name = resolve_safe_app(left_app)
        right_name = resolve_safe_app(right_app)
        b = self.kill_switch.bounds

        usable_w = b.width - 2 * b.margin - gap
        left_w = max(360, int(usable_w * 0.56))
        right_w = max(280, usable_w - left_w)
        win_h = max(360, b.height - top_offset - reserve_bottom - 18)

        lx, ly, lw, lh = validate_safe_window_rect(b.x + b.margin + 8, top_offset, left_w - 8, win_h, b)
        rx, ry, rw, rh = validate_safe_window_rect(lx + lw + gap, top_offset, right_w - 8, win_h, b)
        self._active_zones[left_name] = (lx, ly, lw, lh)
        self._active_zones[right_name] = (rx, ry, rw, rh)

        detail = f"{left_name} @ ({lx},{ly},{lw}x{lh}) | {right_name} @ ({rx},{ry},{rw}x{rh})"
        if not self.dry_run:
            # Calculator on macOS 26/27 has a fixed aspect/compact minimum window size; handle cleanly.
            script = f'''
tell application "System Events"
    if exists process "{left_name}" then
        tell process "{left_name}"
            if (count of windows) > 0 then
                set position of window 1 to {{{lx}, {ly}}}
                try
                    set size of window 1 to {{{lw}, {lh}}}
                end try
            end if
        end tell
    end if
    if exists process "{right_name}" then
        tell process "{right_name}"
            if (count of windows) > 0 then
                set position of window 1 to {{{rx}, {ry}}}
                try
                    set size of window 1 to {{{rw}, {rh}}}
                end try
            end if
        end tell
    end if
end tell
'''
            _run_osascript(script, timeout=6.0)
        res = ActionResult(
            "tile_windows",
            {"left": left_name, "right": right_name, "left_rect": [lx, ly, lw, lh], "right_rect": [rx, ry, rw, rh]},
            True,
            (time.perf_counter() - t0) * 1000,
            detail,
        )
        return self._emit(res)

    def focus_app(self, app_name: str) -> ActionResult:
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        canonical = resolve_safe_app(app_name)
        if not self.dry_run:
            bundle = SAFE_BUNDLE_IDS[canonical]
            subprocess.run(["open", "-b", bundle], check=True, timeout=5)
            _run_osascript(
                f'tell application "System Events" to set frontmost of process "{canonical}" to true',
                timeout=4.0,
            )
            time.sleep(0.06)
        return self._emit(
            ActionResult("focus_app", {"app": canonical}, True, (time.perf_counter() - t0) * 1000, f"Focused {canonical}")
        )

    def click(self, x: float, y: float, app_hint: Optional[str] = None) -> ActionResult:
        t0 = time.perf_counter()
        zone = self._active_zones.get(resolve_safe_app(app_hint)) if app_hint else None
        self.kill_switch.assert_point_safe(x, y, zone=zone)
        ix, iy = int(round(x)), int(round(y))
        self._emit_comet("click", ix, iy, label=app_hint or "click", accent="cyan")
        if not self.dry_run and self._mouse is not None:
            self._mouse.click(ix, iy)
        return self._emit(
            ActionResult("click", {"x": ix, "y": iy}, True, (time.perf_counter() - t0) * 1000, f"CGEvent click ({ix}, {iy})")
        )

    def drag(
        self, x1: float, y1: float, x2: float, y2: float, steps: int = 16, app_hint: Optional[str] = None
    ) -> ActionResult:
        t0 = time.perf_counter()
        zone = self._active_zones.get(resolve_safe_app(app_hint)) if app_hint else None
        self.kill_switch.assert_point_safe(x1, y1, zone=zone)
        self.kill_switch.assert_point_safe(x2, y2, zone=zone)
        self._emit_comet("move", x1, y1, label="drag", accent="cyan")
        if not self.dry_run and self._mouse is not None:
            self._mouse.drag(x1, y1, x2, y2, steps=steps)
        self._emit_comet("click", x2, y2, label="drop", accent="emerald")
        return self._emit(
            ActionResult(
                "drag",
                {"x1": round(x1), "y1": round(y1), "x2": round(x2), "y2": round(y2)},
                True,
                (time.perf_counter() - t0) * 1000,
                f"Dragged ({x1:.0f},{y1:.0f})->({x2:.0f},{y2:.0f})",
            )
        )

    def draw_path(
        self,
        strokes: list[list[list[float] | tuple[float, float]]],
        app_hint: Optional[str] = None,
        zone_override: Optional[tuple[int, int, int, int]] = None,
        step_delay: float = 0.006,
        on_point: Optional[Callable[[float, float], None]] = None,
    ) -> ActionResult:
        """Execute a multi-stroke vector drawing via CoreGraphics CGEvent drags in one batch."""
        t0 = time.perf_counter()
        zone = zone_override or (self._active_zones.get(resolve_safe_app(app_hint)) if app_hint else None)
        cleaned: list[list[tuple[float, float]]] = []
        for st in strokes:
            pts: list[tuple[float, float]] = []
            for pt in st:
                px, py = float(pt[0]), float(pt[1])
                self.kill_switch.assert_point_safe(px, py, zone=zone)
                pts.append((px, py))
            if len(pts) >= 2:
                cleaned.append(pts)
        posted_events = 0
        if not self.dry_run and self._mouse is not None:
            for pts in cleaned:
                self.kill_switch.assert_clear()
                posted_events += self._mouse.draw_polyline(pts, step_delay=step_delay, on_point=on_point)
                time.sleep(0.012)
        return self._emit(
            ActionResult(
                "draw_path",
                {"stroke_count": len(cleaned), "events_posted": posted_events},
                True,
                (time.perf_counter() - t0) * 1000,
                f"Drew {len(cleaned)} strokes ({posted_events} CGEvent moves)",
            )
        )

    def type_text(self, text: str, app_name: Optional[str] = None, fast: bool = True) -> ActionResult:
        t0 = time.perf_counter()
        self._guard_run()
        if app_name:
            canonical = resolve_safe_app(app_name)
        else:
            canonical = self._check_front_app_safe()
        if not self.dry_run and app_name:
            _run_osascript(
                f'tell application "System Events" to set frontmost of process "{_escape_as_string(canonical)}" to true',
                timeout=3.0,
            )
            time.sleep(0.06)
        ins = safe_insert_text(text, expected_app=canonical, select_all=False, dry_run=self.dry_run)
        return self._emit(
            ActionResult(
                "type_text",
                {
                    "app": canonical,
                    "text": text,
                    "fast": fast,
                    "method": ins.get("method", "ax"),
                    "clipboard_restored": ins.get("clipboard_restored", True),
                    "verified": ins.get("verified", True),
                },
                True,
                (time.perf_counter() - t0) * 1000,
                f"Typed {text!r} into {canonical} ({ins.get('method', 'ax')})",
            )
        )

    def press_keys(self, keys: list[str], app_name: Optional[str] = None, modifiers: Optional[list[str]] = None) -> ActionResult:
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        canonical = resolve_safe_app(app_name) if app_name else self._check_front_app_safe()
        mods = [m.lower() for m in (modifiers or [])]
        mod_clause = ""
        if mods:
            mapping = {
                "cmd": "command down",
                "command": "command down",
                "shift": "shift down",
                "alt": "option down",
                "option": "option down",
                "ctrl": "control down",
                "control": "control down",
            }
            as_mods = [mapping[m] for m in mods if m in mapping]
            if as_mods:
                mod_clause = f" using {{{', '.join(as_mods)}}}"

        if not self.dry_run:
            lines = ['tell application "System Events"', f'    set frontmost of process "{canonical}" to true', '    delay 0.03']
            for k in keys:
                kl = k.lower()
                if kl in KEY_CODES:
                    lines.append(f"    key code {KEY_CODES[kl]}{mod_clause}")
                else:
                    lines.append(f'    keystroke "{_escape_as_string(k)}"{mod_clause}')
                if len(keys) > 1:
                    lines.append("    delay 0.02")
            lines.append("end tell")
            _run_osascript("\n".join(lines), timeout=8.0)

        return self._emit(
            ActionResult(
                "press_keys",
                {"app": canonical, "keys": keys, "modifiers": mods},
                True,
                (time.perf_counter() - t0) * 1000,
                f"Keys {keys} -> {canonical}",
            )
        )

    def calculate_and_read(self, expression: str) -> ActionResult:
        """Send an expression like '47*16' to macOS Calculator (Basic mode) and copy result cleanly."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        clean_expr = "".join(ch for ch in expression if ch in "0123456789+-*/().")
        if not clean_expr:
            raise SafetyViolation(f"Empty or unsafe calculator expression: {expression!r}")
        if self.dry_run:
            result_val = str(eval(clean_expr, {"__builtins__": {}}, {}))  # nosec safe filtered chars
            self._last_calc_result = result_val
            return self._emit(
                ActionResult("calculate_and_read", {"expr": clean_expr, "result": result_val}, True, (time.perf_counter() - t0) * 1000, f"{clean_expr} = {result_val}")
            )

        subprocess.run(["open", "-b", SAFE_BUNDLE_IDS["Calculator"]], check=True, timeout=5)
        time.sleep(0.10)
        # Single System Events batch: Basic mode, uncheck Convert if active, plain 'c' AC clear, compute, Edit->Copy.
        script = f'''
tell application "System Events"
    set frontmost of process "Calculator" to true
    delay 0.08
    tell process "Calculator"
        try
            set convItem to menu item "Convert" of menu "View" of menu bar 1
            if (value of attribute "AXMenuItemMarkChar" of convItem) is not missing value then
                click convItem
                delay 0.06
            end if
        end try
        try
            click menu item "Basic" of menu "View" of menu bar 1
            delay 0.05
        end try
        try
            click menu item "Delete" of menu "Edit" of menu bar 1
        end try
        keystroke "c"
        delay 0.08
        keystroke "{clean_expr}"
        delay 0.06
        key code 36
        delay 0.12
        click menu item "Copy" of menu "Edit" of menu bar 1
    end tell
end tell
delay 0.08
return the clipboard
'''
        clip = _run_osascript(script, timeout=8.0).strip()
        self._last_calc_result = clip
        return self._emit(
            ActionResult(
                "calculate_and_read",
                {"expr": clean_expr, "result": clip},
                True,
                (time.perf_counter() - t0) * 1000,
                f"Calculator: {clean_expr} = {clip}",
            )
        )

    def write_note(self, title: str, body: str, use_textedit_fallback: bool = True) -> ActionResult:
        """Write clean output into TextEdit with Dual-AX identity check & lossless clipboard restore."""
        t0 = time.perf_counter()
        self._guard_run()
        if self.dry_run:
            return self._emit(
                ActionResult(
                    "write_note",
                    {"title": title, "body": body, "clipboard_restored": True, "verified": True},
                    True,
                    (time.perf_counter() - t0) * 1000,
                    f"Wrote note {title!r}",
                )
            )

        content = f"{title}\n" + ("=" * min(44, max(12, len(title)))) + f"\n\n{body}\n"
        subprocess.run(["open", "-b", SAFE_BUNDLE_IDS["TextEdit"]], check=True, timeout=5)
        time.sleep(0.12)
        prep_script = '''
tell application "System Events"
    set frontmost of process "TextEdit" to true
    delay 0.08
    tell process "TextEdit"
        if (count of windows) = 0 then
            keystroke "n" using {command down}
            delay 0.22
        end if
    end tell
end tell
'''
        _run_osascript(prep_script, timeout=6.0)
        ins = safe_insert_text(content, expected_app="TextEdit", select_all=True, dry_run=False)
        return self._emit(
            ActionResult(
                "write_note",
                {
                    "app": "TextEdit",
                    "title": title,
                    "body": body,
                    "method": ins.get("method", "paste_restored"),
                    "clipboard_restored": ins.get("clipboard_restored", True),
                    "verified": ins.get("verified", True),
                },
                True,
                (time.perf_counter() - t0) * 1000,
                f"Updated TextEdit: {title}",
            )
        )

    def open_url(
        self,
        url: str,
        app_name: str = "Google Chrome",
        new_window: bool = False,
    ) -> ActionResult:
        """Open an HTTP(S) URL visibly in Chrome or Safari."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        clean_url = (url or "").strip()
        parsed = urlparse(clean_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise SafetyViolation(f"Blocked invalid URL: {url!r}")
        canonical = resolve_safe_app(app_name)
        if canonical not in ("Google Chrome", "Safari"):
            raise SafetyViolation(f"open_url only supports Google Chrome or Safari, got {canonical}")
        if self.dry_run:
            return self._emit(
                ActionResult("open_url", {"app": canonical, "url": clean_url, "new_window": new_window}, True, (time.perf_counter() - t0) * 1000, f"Opened {clean_url} in {canonical}")
            )
        esc_url = _escape_as_string(clean_url)
        if canonical == "Google Chrome":
            if new_window:
                script = f'''tell application "Google Chrome"
    set w to make new window
    set bounds of w to {{48, 66, 980, 680}}
    set URL of active tab of w to "{esc_url}"
    activate
end tell'''
            else:
                script = f'''tell application "Google Chrome"
    if (count of windows) = 0 then
        set w to make new window
        set bounds of w to {{48, 66, 980, 680}}
        set URL of active tab of w to "{esc_url}"
    else
        make new tab at end of tabs of front window with properties {{URL:"{esc_url}"}}
    end if
    activate
end tell'''
        else:
            script = f'''tell application "Safari"
    activate
    if (count of windows) = 0 then
        make new document with properties {{URL:"{esc_url}"}}
    else
        tell front window to set current tab to (make new tab with properties {{URL:"{esc_url}"}})
    end if
end tell'''
        _run_osascript(script, timeout=10.0)
        time.sleep(0.35)
        return self._emit(
            ActionResult("open_url", {"app": canonical, "url": clean_url, "new_window": new_window}, True, (time.perf_counter() - t0) * 1000, f"Opened {clean_url} in {canonical}")
        )

    def switch_tab(self, index: int, app_name: str = "Google Chrome") -> ActionResult:
        """Visibly activate a 1-based browser tab."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        canonical = resolve_safe_app(app_name)
        idx = max(1, int(index))
        if self.dry_run:
            return self._emit(ActionResult("switch_tab", {"app": canonical, "index": idx}, True, (time.perf_counter() - t0) * 1000, f"Switched {canonical} to tab {idx}"))
        if canonical == "Google Chrome":
            script = f'''tell application "Google Chrome"
    activate
    if (count of windows) > 0 then set active tab index of front window to {idx}
end tell'''
        elif canonical == "Safari":
            script = f'''tell application "Safari"
    activate
    if (count of windows) > 0 then set current tab of front window to tab {idx} of front window
end tell'''
        else:
            raise SafetyViolation(f"switch_tab only supports Chrome/Safari, got {canonical}")
        _run_osascript(script, timeout=6.0)
        time.sleep(0.25)
        return self._emit(ActionResult("switch_tab", {"app": canonical, "index": idx}, True, (time.perf_counter() - t0) * 1000, f"Switched {canonical} to tab {idx}"))

    def scroll(self, dx: int = 0, dy: int = -5) -> ActionResult:
        """Send native CoreGraphics scroll wheel event."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        dy_i = max(-40, min(40, int(dy)))
        dx_i = max(-40, min(40, int(dx)))
        if self.dry_run:
            return self._emit(ActionResult("scroll", {"dx": dx_i, "dy": dy_i}, True, (time.perf_counter() - t0) * 1000, f"Scrolled ({dx_i}, {dy_i})"))
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
        cg.CGEventCreateScrollWheelEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32, ctypes.c_int32]
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CFRelease.argtypes = [ctypes.c_void_p]
        ev = cg.CGEventCreateScrollWheelEvent(None, 1, 2, dy_i, dx_i)
        if ev:
            cg.CGEventPost(0, ev)
            cg.CFRelease(ev)
        time.sleep(0.15)
        return self._emit(ActionResult("scroll", {"dx": dx_i, "dy": dy_i}, True, (time.perf_counter() - t0) * 1000, f"Scrolled ({dx_i}, {dy_i})"))

    def create_folder(self, path: str) -> ActionResult:
        """Create a folder inside SAFE_WORKSPACE_ROOTS (Tier 2)."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        safe = validate_workspace_path(path)
        if self.dry_run:
            return self._emit(ActionResult("create_folder", {"path": str(safe)}, True, (time.perf_counter() - t0) * 1000, f"Created folder {safe.name}"))
        safe.mkdir(parents=True, exist_ok=True)
        time.sleep(0.12)
        return self._emit(ActionResult("create_folder", {"path": str(safe)}, True, (time.perf_counter() - t0) * 1000, f"Created folder {safe}"))

    def move_file(self, src: str, dst_dir: str) -> ActionResult:
        """Move a file within SAFE_WORKSPACE_ROOTS visibly (Tier 2)."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        s = validate_workspace_path(src)
        d = validate_workspace_path(dst_dir)
        if self.dry_run:
            return self._emit(ActionResult("move_file", {"src": str(s), "dst_dir": str(d)}, True, (time.perf_counter() - t0) * 1000, f"Moved {s.name} -> {d.name}"))
        if not s.exists():
            raise FileNotFoundError(f"Source file not found: {s}")
        d.mkdir(parents=True, exist_ok=True)
        target = d / s.name
        shutil.move(str(s), str(target))
        time.sleep(0.18)
        return self._emit(ActionResult("move_file", {"src": str(s), "dst": str(target)}, True, (time.perf_counter() - t0) * 1000, f"Moved {s.name} -> {d.name}"))

    def write_file(self, path: str, content: str) -> ActionResult:
        """Write text file inside SAFE_WORKSPACE_ROOTS (Tier 2)."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        safe = validate_workspace_path(path)
        if self.dry_run:
            return self._emit(ActionResult("write_file", {"path": str(safe), "chars": len(content)}, True, (time.perf_counter() - t0) * 1000, f"Wrote {safe.name}"))
        safe.parent.mkdir(parents=True, exist_ok=True)
        safe.write_text(content, encoding="utf-8")
        return self._emit(ActionResult("write_file", {"path": str(safe), "chars": len(content)}, True, (time.perf_counter() - t0) * 1000, f"Wrote {safe.name}"))

    def compose_mail_draft(
        self,
        to: str,
        subject: str,
        body: str,
        attachment: Optional[str] = None,
    ) -> ActionResult:
        """Open a clean Mail compose window with ZERO inbox exposure. NEVER sends."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        att_path: Optional[Path] = None
        if attachment:
            att_path = validate_workspace_path(attachment)
            if not self.dry_run and not att_path.exists():
                raise FileNotFoundError(f"Attachment not found: {att_path}")
        if self.dry_run:
            return self._emit(
                ActionResult(
                    "compose_mail_draft",
                    {"to": to, "subject": subject, "attachment": str(att_path) if att_path else ""},
                    True,
                    (time.perf_counter() - t0) * 1000,
                    f"Drafted email to {to}",
                )
            )
        esc_to = _escape_as_string(to)
        esc_subj = _escape_as_string(subject)
        esc_body = _escape_as_string(body).replace("\n", "\\n")
        att_clause = ""
        if att_path:
            att_clause = f'\n        make new attachment with properties {{file name:POSIX file "{_escape_as_string(str(att_path))}"}} at after the last paragraph'
        script = f'''tell application "Mail"
    try
        close every message viewer
    end try
    set newMsg to make new outgoing message with properties {{subject:"{esc_subj}", content:"{esc_body}", visible:true}}
    tell newMsg
        make new to recipient at end of to recipients with properties {{address:"{esc_to}"}}{att_clause}
    end tell
    activate
end tell
delay 0.45
tell application "Mail"
    try
        close every message viewer
    end try
end tell
tell application "System Events" to tell process "Mail"
    if (count of windows) > 0 then
        set position of window 1 to {{240, 74}}
        set size of window 1 to {{960, 560}}
    end if
end tell'''
        _run_osascript(script, timeout=12.0)
        return self._emit(
            ActionResult(
                "compose_mail_draft",
                {"to": to, "subject": subject, "attachment": str(att_path) if att_path else ""},
                True,
                (time.perf_counter() - t0) * 1000,
                f"Drafted email to {to} (inbox closed)",
            )
        )

    def send_mail_confirmed(self) -> ActionResult:
        """Send the frontmost Mail outgoing draft. ONLY callable after Tier 3 user approval."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        if self.dry_run:
            return self._emit(ActionResult("send_mail", {"sent": True}, True, (time.perf_counter() - t0) * 1000, "Sent confirmed email (dry-run)"))
        _run_osascript('tell application "Mail" to send outgoing message 1', timeout=10.0)
        time.sleep(0.6)
        return self._emit(ActionResult("send_mail", {"sent": True}, True, (time.perf_counter() - t0) * 1000, "Sent confirmed email"))

    def delete_file_confirmed(self, path: str) -> ActionResult:
        """Move file to Trash/delete inside SAFE_WORKSPACE_ROOTS. ONLY callable after Tier 3 approval."""
        t0 = time.perf_counter()
        self.kill_switch.assert_clear()
        safe = validate_workspace_path(path)
        if self.dry_run:
            return self._emit(ActionResult("delete_file", {"path": str(safe)}, True, (time.perf_counter() - t0) * 1000, f"Deleted {safe.name} (dry-run)"))
        if safe.is_dir():
            shutil.rmtree(safe)
        elif safe.exists():
            safe.unlink()
        return self._emit(ActionResult("delete_file", {"path": str(safe)}, True, (time.perf_counter() - t0) * 1000, f"Deleted {safe.name}"))

    def _guard_run(self) -> None:
        self.kill_switch.assert_clear()
        if self.takeover:
            self.takeover.assert_not_paused()
            self.takeover.mark_executor_active(0.6)

    def get_ax_elements(self, max_items: int = 50) -> ActionResult:
        """Read frontmost non-vault app AX UI controls as quoted JSON strings (blocks prompt injection)."""
        import json

        t0 = time.perf_counter()
        self._guard_run()
        if self.dry_run:
            return self._emit(
                ActionResult("get_ax_elements", {"app": "Calculator", "elements": [{"role": "AXButton", "label": "="}]}, True, (time.perf_counter() - t0) * 1000, "Dry-run AX snapshot")
            )
        front_app = self._resolve_target_app(None)
        assert_not_vault(app_name=front_app)
        cap = max(10, min(120, int(max_items)))
        # Fast path for Chrome/Safari: read visible interactive controls via lightweight JS (<150ms)
        # instead of walking AppleScript `entire contents` (which times out at 4.5s on heavy web apps!).
        if front_app in ("Google Chrome", "Safari"):
            try:
                if front_app == "Google Chrome":
                    meta = _run_osascript(
                        'tell application "Google Chrome" to if (count of windows) > 0 then return (URL of active tab of front window) & "|||" & (title of active tab of front window)',
                        timeout=2.0,
                    )
                else:
                    meta = _run_osascript(
                        'tell application "Safari" to if (count of windows) > 0 then return (URL of current tab of front window) & "|||" & (name of current tab of front window)',
                        timeout=2.0,
                    )
                parts = meta.split("|||", 1)
                if is_vault_url_or_title(parts[0] if parts else "", parts[1] if len(parts) > 1 else ""):
                    raise SafetyViolation("Blocked by Vault Privacy Curtain on browser tab.")
                js = (
                    f"JSON.stringify(Array.from(document.querySelectorAll('button,a,input,textarea,[role=button]'))"
                    f".slice(0,{cap}).map(e=>({{role:e.tagName.toLowerCase(),label:(e.innerText||e.getAttribute('aria-label')||e.placeholder||'').trim().slice(0,80)}}))"
                    f".filter(x=>x.label))"
                )
                if front_app == "Google Chrome":
                    out_json = _run_osascript(
                        f'tell application "Google Chrome" to execute active tab of front window javascript "{_escape_as_string(js)}"',
                        timeout=2.5,
                    )
                else:
                    out_json = _run_osascript(
                        f'tell application "Safari" to do JavaScript "{_escape_as_string(js)}" in current tab of front window',
                        timeout=2.5,
                    )
                parsed = json.loads(out_json) if out_json.strip() else []
                return self._emit(
                    ActionResult(
                        "get_ax_elements",
                        {"app": front_app, "elements_json": json.dumps(parsed, ensure_ascii=False)},
                        True,
                        (time.perf_counter() - t0) * 1000,
                        f"Read {len(parsed)} web controls from {front_app} (JS fast-path)",
                    )
                )
            except SafetyViolation:
                raise
            except Exception:
                # Safe shallow fallback: top-level buttons only (never entire contents).
                return self._emit(
                    ActionResult(
                        "get_ax_elements",
                        {"app": front_app, "elements_json": "[]"},
                        True,
                        (time.perf_counter() - t0) * 1000,
                        f"Browser fast-path unavailable for {front_app}",
                    )
                )
        script = f'''tell application "System Events" to tell process "{_escape_as_string(front_app)}"
  set itemsOut to ""
  set cnt to 0
  if (count of windows) > 0 then
    try
      repeat with el in (entire contents of window 1)
        if cnt >= {cap} then exit repeat
        try
          set r to role of el
          if r is in {{"AXButton", "AXTextField", "AXTextArea", "AXLink", "AXMenuItem", "AXCheckBox", "AXPopUpButton"}} then
            set nm to ""
            try
              set nm to (title of el) as text
            end try
            if nm is "" or nm is "missing value" then
              try
                set nm to (description of el) as text
              end try
            end if
            if nm is not "" and nm is not "missing value" then
              set itemsOut to itemsOut & r & "|||" & nm & "\n"
              set cnt to cnt + 1
            end if
          end if
        end try
      end repeat
    end try
  end if
  return itemsOut
end tell'''
        raw = _run_osascript(script, timeout=4.5)
        elements = []
        for line in raw.splitlines():
            if "|||" in line:
                role, label = line.split("|||", 1)
                elements.append({"role": role.strip(), "label": label.strip()[:80]})
        # Return strictly quoted JSON data so webpage/UI text cannot spoof instructions.
        return self._emit(
            ActionResult(
                "get_ax_elements",
                {"app": front_app, "elements_json": json.dumps(elements, ensure_ascii=False)},
                True,
                (time.perf_counter() - t0) * 1000,
                f"Read {len(elements)} AX controls from {front_app}",
            )
        )

    def ax_click(self, label: str, app_name: Optional[str] = None) -> ActionResult:
        """Click an AX control by label (uses <150ms JS fast-path on Chrome/Safari; never walks entire DOM)."""
        import json
        import re

        t0 = time.perf_counter()
        self._guard_run()
        target_app = self._resolve_target_app(app_name)
        assert_not_vault(app_name=target_app)
        if self.dry_run:
            return self._emit(
                ActionResult("ax_click", {"app": target_app, "label": label}, True, (time.perf_counter() - t0) * 1000, f"AX clicked {label!r} in {target_app}")
            )

        # Fast-path for Chrome/Safari: direct JS media control / DOM click (avoids 6s `entire contents` hang!).
        if target_app in ("Google Chrome", "Safari"):
            url = ""
            title = ""
            try:
                if target_app == "Google Chrome":
                    meta = _run_osascript(
                        'tell application "Google Chrome" to if (count of windows) > 0 then return (URL of active tab of front window) & "|||" & (title of active tab of front window)',
                        timeout=2.0,
                    )
                else:
                    meta = _run_osascript(
                        'tell application "Safari" to if (count of windows) > 0 then return (URL of current tab of front window) & "|||" & (name of current tab of front window)',
                        timeout=2.0,
                    )
                parts = meta.split("|||", 1)
                url = parts[0].strip() if parts else ""
                title = parts[1].strip() if len(parts) > 1 else ""
                if is_vault_url_or_title(url, title):
                    raise SafetyViolation(f"Blocked by Vault Privacy Curtain on browser tab: {url}")
            except SafetyViolation:
                raise
            except Exception:
                pass

            try:
                _run_osascript(
                    f'tell application "System Events" to set frontmost of process "{_escape_as_string(target_app)}" to true',
                    timeout=1.5,
                )
            except Exception:
                pass

            lbl_clean = (label or "").strip()
            is_space = bool(re.search(r"空格|\bspace\b", lbl_clean, re.I))
            if is_space:
                try:
                    _run_osascript(
                        f'tell application "System Events" to tell process "{_escape_as_string(target_app)}" to key code 49',
                        timeout=1.8,
                    )
                    return self._emit(
                        ActionResult(
                            "ax_click",
                            {"app": target_app, "label": label, "method": "space_key"},
                            True,
                            (time.perf_counter() - t0) * 1000,
                            f"Sent Space key to {target_app}",
                        )
                    )
                except Exception as exc:
                    return self._emit(
                        ActionResult(
                            "ax_click",
                            {"app": target_app, "label": label, "error": str(exc), "method": "space_key"},
                            False,
                            (time.perf_counter() - t0) * 1000,
                            f"Space key failed in {target_app}",
                        )
                    )

            ordinal_idx = _parse_ordinal_index(lbl_clean)
            is_pause = bool(re.search(r"暂停|\bpause\b", lbl_clean, re.I))
            is_play = (ordinal_idx is None) and (not is_pause) and bool(re.search(r"视频画面|视频|播放|继续播放|\bplay\b|\bresume\b", lbl_clean, re.I))

            if ordinal_idx is not None:
                js = (
                    "(()=>{const idx=" + str(ordinal_idx) + ";"
                    "const pick=(sel)=>{const out=[];const seen=new Set();"
                    "for(const e of document.querySelectorAll(sel)){"
                    "const r=e.getBoundingClientRect();if(r.width<=0||r.height<=0)continue;"
                    "const h=e.href||'';if(!h||seen.has(h))continue;seen.add(h);out.push(e);}return out;};"
                    "let list=pick('ytd-rich-item-renderer a#video-title-link,ytd-video-renderer a#video-title,ytd-compact-video-renderer a[href*=\"/watch\"],ytd-grid-video-renderer a#video-title');"
                    "if(list.length<=idx)list=pick('.bili-video-card a[href*=\"/video/\"],.video-card a[href*=\"/video/\"]');"
                    "if(list.length<=idx)list=pick('a[href]').filter(e=>{const r=e.getBoundingClientRect();return r.width>=80&&r.height>=20&&(e.innerText||'').trim().length>=4;});"
                    "const el=list[idx];if(!el)return JSON.stringify({clicked:'',error:'ordinal_out_of_range',count:list.length});"
                    "el.scrollIntoView({block:'center'});const r=el.getBoundingClientRect();el.click();"
                    "return JSON.stringify({clicked:(el.innerText||el.getAttribute('title')||'video').trim().slice(0,60),href:(el.href||'').slice(0,120),index:idx+1,x:r.left+r.width/2,y:r.top+r.height/2});})()"
                )
            elif is_pause or is_play:
                action_mode = "pause" if is_pause else "play"
                js = (
                    "(()=>{const v=document.querySelector('video');"
                    "if(v){const r=v.getBoundingClientRect();"
                    + (
                        "v.pause();return JSON.stringify({clicked:'video.pause',x:r.left+r.width/2,y:r.top+r.height/2});"
                        if is_pause
                        else "const p=v.play();if(p&&p.catch)p.catch(()=>{});"
                        "const btn=document.querySelector('.ytp-play-button,[aria-label*=\"Play\" i],[aria-label*=\"播放\"]');"
                        "if(v.paused&&btn){btn.click();}"
                        "return JSON.stringify({clicked:'video.play',x:r.left+r.width/2,y:r.top+r.height/2});"
                    )
                    + "}"
                    "const sel=document.querySelector('.ytp-play-button,[aria-label*=\""
                    + ("Pause" if is_pause else "Play")
                    + "\" i],[aria-label*=\""
                    + ("暂停" if is_pause else "播放")
                    + "\"]');"
                    "if(sel){sel.click();const r=sel.getBoundingClientRect();return JSON.stringify({clicked:'btn."
                    + action_mode
                    + "',x:r.left+r.width/2,y:r.top+r.height/2});}"
                    "return JSON.stringify({clicked:'',error:'no_media_control'});})()"
                )
            else:
                q_json = json.dumps(lbl_clean.lower(), ensure_ascii=False)
                js = (
                    "(()=>{const q=" + q_json + ";"
                    "const els=Array.from(document.querySelectorAll('button,a,[role=button],input[type=submit],input[type=button],.ytp-button,ytd-thumbnail,[aria-label]'));"
                    "for(const e of els){const r=e.getBoundingClientRect();if(r.width<=0||r.height<=0)continue;"
                    "const t=((e.innerText||'')+' '+(e.getAttribute('aria-label')||'')+' '+(e.getAttribute('title')||'')+' '+(e.value||'')).trim();"
                    "if(t&&t.toLowerCase().includes(q)){e.scrollIntoView({block:'center'});e.click();"
                    "return JSON.stringify({clicked:t.slice(0,60),x:r.left+r.width/2,y:r.top+r.height/2});}}"
                    "return JSON.stringify({clicked:'',error:'not_found'});})()"
                )

            try:
                if target_app == "Google Chrome":
                    out_raw = _run_osascript(
                        f'tell application "Google Chrome" to execute active tab of front window javascript "{_escape_as_string(js)}"',
                        timeout=2.5,
                    )
                else:
                    out_raw = _run_osascript(
                        f'tell application "Safari" to do JavaScript "{_escape_as_string(js)}" in current tab of front window',
                        timeout=2.5,
                    )
                data = json.loads(out_raw) if out_raw.strip() else {}
                clicked = str(data.get("clicked") or "")
                if clicked:
                    try:
                        win_meta = _run_osascript(
                            f'tell application "System Events" to tell process "{_escape_as_string(target_app)}" to get position of window 1',
                            timeout=1.2,
                        )
                        wx, wy = [float(v.strip()) for v in win_meta.split(",")[:2]]
                        cx = wx + float(data.get("x", 0.0))
                        cy = wy + 80.0 + float(data.get("y", 0.0))
                        self._emit_comet("click", cx, cy, label=clicked[:28], accent="emerald")
                    except Exception:
                        pass
                    return self._emit(
                        ActionResult(
                            "ax_click",
                            {
                                "app": target_app,
                                "label": label,
                                "result": clicked,
                                "method": "js_ordinal_video" if ordinal_idx is not None else "js_fast_path",
                                **({"index": data.get("index"), "href": data.get("href", "")} if ordinal_idx is not None else {}),
                            },
                            True,
                            (time.perf_counter() - t0) * 1000,
                            f"JS clicked {clicked} in {target_app}",
                        )
                    )
                return self._emit(
                    ActionResult(
                        "ax_click",
                        {"app": target_app, "label": label, "error": data.get("error", "not_found"), "method": "js_fast_path"},
                        False,
                        (time.perf_counter() - t0) * 1000,
                        f"Control not found in {target_app}: {label}",
                    )
                )
            except Exception as exc:
                if is_play or is_pause:
                    key_cmd = 'keystroke "k"' if "youtube.com" in url.lower() else "key code 49"
                    try:
                        _run_osascript(
                            f'tell application "System Events" to tell process "{_escape_as_string(target_app)}" to {key_cmd}',
                            timeout=2.0,
                        )
                        return self._emit(
                            ActionResult(
                                "ax_click",
                                {"app": target_app, "label": label, "method": "media_key_fallback"},
                                True,
                                (time.perf_counter() - t0) * 1000,
                                f"Sent media shortcut to {target_app}",
                            )
                        )
                    except Exception:
                        pass
                return self._emit(
                    ActionResult(
                        "ax_click",
                        {"app": target_app, "label": label, "error": f"{type(exc).__name__}: {exc}", "method": "js_fast_path"},
                        False,
                        (time.perf_counter() - t0) * 1000,
                        f"Browser JS click failed in {target_app}",
                    )
                )

        esc_app = _escape_as_string(target_app)
        esc_lbl = _escape_as_string(label)
        script = f'''tell application "System Events" to tell process "{esc_app}"
  set frontmost to true
  delay 0.05
  if (count of windows) = 0 then error "No window open"
  repeat with el in (entire contents of window 1)
    try
      set r to role of el
      if r is in {{"AXButton", "AXLink", "AXMenuItem", "AXCheckBox", "AXPopUpButton"}} then
        set nm to ""
        try
          set nm to (title of el) as text
        end try
        if nm is "" or nm is "missing value" then
          try
            set nm to (description of el) as text
          end try
        end if
        if nm contains "{esc_lbl}" then
          set coords to ""
          try
            set p to position of el
            set sz to size of el
            set coords to "|||" & (item 1 of p) & "," & (item 2 of p) & "," & (item 1 of sz) & "," & (item 2 of sz)
          end try
          click el
          return "CLICKED:" & nm & coords
        end if
      end if
    end try
  end repeat
  error "AX element not found: {esc_lbl}"
end tell'''
        out = _run_osascript(script, timeout=6.0)
        label_out = out
        if "|||" in out:
            label_out, rect_str = out.split("|||", 1)
            try:
                vals = [float(v.strip()) for v in rect_str.split(",")]
                if len(vals) == 4 and vals[2] > 0 and vals[3] > 0:
                    cx = vals[0] + vals[2] / 2.0
                    cy = vals[1] + vals[3] / 2.0
                    self._emit_comet("click", cx, cy, label=label[:28], accent="emerald")
            except Exception:
                pass
        return self._emit(
            ActionResult("ax_click", {"app": target_app, "label": label, "result": label_out}, True, (time.perf_counter() - t0) * 1000, f"AX clicked {label_out} in {target_app}")
        )

    def get_browser_page_text(self, app_name: str = "Google Chrome", max_chars: int = 2400) -> ActionResult:
        """Read active Chrome/Safari URL, title, and innerText directly (zero OCR error, Vault-guarded)."""
        t0 = time.perf_counter()
        self._guard_run()
        canonical = resolve_safe_app(app_name)
        if canonical not in ("Google Chrome", "Safari"):
            raise SafetyViolation(f"get_browser_page_text only supports Chrome/Safari, got {canonical}")
        if self.dry_run:
            return self._emit(
                ActionResult("get_browser_page_text", {"app": canonical, "url": "https://example.com", "title": "Example", "text": "Sample page text"}, True, (time.perf_counter() - t0) * 1000, "Dry-run page text")
            )
        if canonical == "Google Chrome":
            meta = _run_osascript(
                'tell application "Google Chrome" to if (count of windows) > 0 then return (URL of active tab of front window) & "|||" & (title of active tab of front window)',
                timeout=4.0,
            )
        else:
            meta = _run_osascript(
                'tell application "Safari" to if (count of windows) > 0 then return (URL of current tab of front window) & "|||" & (name of current tab of front window)',
                timeout=4.0,
            )
        parts = meta.split("|||", 1)
        url = parts[0].strip() if parts else ""
        title = parts[1].strip() if len(parts) > 1 else ""
        if is_vault_url_or_title(url, title):
            raise SafetyViolation(f"Blocked by Vault Privacy Curtain on browser tab: {url}")

        body_text = ""
        try:
            js = f"document.body ? document.body.innerText.slice(0, {int(max_chars)}) : ''"
            if canonical == "Google Chrome":
                body_text = _run_osascript(
                    f'tell application "Google Chrome" to execute active tab of front window javascript "{_escape_as_string(js)}"',
                    timeout=5.0,
                )
            else:
                body_text = _run_osascript(
                    f'tell application "Safari" to do JavaScript "{_escape_as_string(js)}" in current tab of front window',
                    timeout=5.0,
                )
        except Exception:
            body_text = "(Enable View > Developer > Allow JavaScript from Apple Events for full body text)"
        return self._emit(
            ActionResult(
                "get_browser_page_text",
                {"app": canonical, "url": url, "title": title, "text": body_text[:max_chars]},
                True,
                (time.perf_counter() - t0) * 1000,
                f"Read {len(body_text)} chars from {title[:40] or url[:40]}",
            )
        )

    def list_folder(self, path: str, max_entries: int = 80) -> ActionResult:
        """List exact filenames inside a permitted workspace root (no OCR needed)."""
        t0 = time.perf_counter()
        self._guard_run()
        safe = validate_workspace_path(path)
        if self.dry_run:
            return self._emit(
                ActionResult("list_folder", {"path": str(safe), "entries": []}, True, (time.perf_counter() - t0) * 1000, f"Dry-run listed {safe}")
            )
        if not safe.exists() or not safe.is_dir():
            raise FileNotFoundError(f"Directory not found: {safe}")
        entries = []
        for entry in sorted(safe.iterdir(), key=lambda p: p.name.lower())[:max_entries]:
            try:
                sz = entry.stat().st_size if entry.is_file() else 0
            except Exception:
                sz = 0
            entries.append({"name": entry.name, "kind": "dir" if entry.is_dir() else "file", "bytes": sz})
        return self._emit(
            ActionResult("list_folder", {"path": str(safe), "entries": entries}, True, (time.perf_counter() - t0) * 1000, f"Listed {len(entries)} items in {safe.name}")
        )

    def read_clipboard(self, max_chars: int = 1500) -> ActionResult:
        """Read clipboard text safely (blocked if frontmost app is a Vault password manager)."""
        t0 = time.perf_counter()
        self._guard_run()
        if self.dry_run:
            return self._emit(ActionResult("read_clipboard", {"text": "clipboard_dry_run"}, True, (time.perf_counter() - t0) * 1000, "Dry-run clipboard"))
        front_app = self._resolve_target_app(None)
        assert_not_vault(app_name=front_app)
        raw = subprocess.check_output(["pbpaste"], timeout=3).decode("utf-8", errors="replace")[:max_chars]
        return self._emit(ActionResult("read_clipboard", {"text": raw}, True, (time.perf_counter() - t0) * 1000, f"Read {len(raw)} chars from clipboard"))

    def execute_single(
        self,
        item: dict[str, Any],
        tier3_approved: bool = False,
        expected_generation: Optional[int] = None,
    ) -> ActionResult:
        """Execute one structured action dict through safety and generation checks."""
        if expected_generation is not None and self.takeover is not None:
            self.takeover.assert_generation(expected_generation)
        self._guard_run()
        act = str(item.get("action", "")).strip().lower()
        if act == "get_ax_elements":
            return self.get_ax_elements(max_items=int(item.get("max_items", 50)))
        if act == "ax_click":
            return self.ax_click(str(item["label"]), app_name=item.get("app"))
        if act == "get_browser_page_text":
            return self.get_browser_page_text(
                app_name=str(item.get("app", "Google Chrome")),
                max_chars=int(item.get("max_chars", 2400)),
            )
        if act == "list_folder":
            return self.list_folder(str(item["path"]))
        if act == "read_clipboard":
            return self.read_clipboard(max_chars=int(item.get("max_chars", 1500)))
        if act == "open_app":
            return self.open_app(str(item["app"]), activate=bool(item.get("activate", True)))
        if act == "focus_app":
            return self.focus_app(str(item["app"]))
        if act == "tile_windows":
            return self.tile_windows(
                str(item["left"]),
                str(item["right"]),
                top_offset=int(item.get("top_offset", 34)),
                gap=int(item.get("gap", 12)),
                reserve_bottom=int(item.get("reserve_bottom", 0)),
            )
        if act == "open_url":
            return self.open_url(
                str(item["url"]),
                app_name=str(item.get("app", "Google Chrome")),
                new_window=bool(item.get("new_window", False)),
            )
        if act == "switch_tab":
            return self.switch_tab(int(item.get("index", 1)), app_name=str(item.get("app", "Google Chrome")))
        if act == "scroll":
            return self.scroll(int(item.get("dx", 0)), int(item.get("dy", -5)))
        if act == "click":
            return self.click(float(item["x"]), float(item["y"]), app_hint=item.get("app"))
        if act == "drag":
            return self.drag(
                float(item["x1"]),
                float(item["y1"]),
                float(item["x2"]),
                float(item["y2"]),
                steps=int(item.get("steps", 16)),
                app_hint=item.get("app"),
            )
        if act == "draw_path":
            return self.draw_path(
                list(item.get("strokes", [])),
                app_hint=item.get("app"),
                step_delay=float(item.get("step_delay", 0.006)),
            )
        if act == "type_text":
            return self.type_text(str(item["text"]), app_name=item.get("app"), fast=bool(item.get("fast", True)))
        if act == "press_keys":
            return self.press_keys(list(item.get("keys", [])), app_name=item.get("app"), modifiers=item.get("modifiers"))
        if act == "calculate_and_read":
            return self.calculate_and_read(str(item["expr"]))
        if act == "write_note":
            body = str(item.get("body", "")).replace("{{CALC_RESULT}}", self._last_calc_result)
            return self.write_note(
                str(item.get("title", "MLXLocalSkydive")),
                body,
                use_textedit_fallback=bool(item.get("textedit", True)),
            )
        if act == "create_folder":
            return self.create_folder(str(item["path"]))
        if act == "move_file":
            return self.move_file(str(item["src"]), str(item["dst_dir"]))
        if act == "write_file":
            return self.write_file(str(item["path"]), str(item.get("content", "")))
        if act == "compose_mail_draft":
            return self.compose_mail_draft(
                str(item.get("to", "")),
                str(item.get("subject", "")),
                str(item.get("body", "")),
                attachment=item.get("attachment") or None,
            )
        if act == "send_mail":
            if not tier3_approved:
                raise SafetyViolation("Tier 3 action 'send_mail' requires explicit user confirmation.")
            return self.send_mail_confirmed()
        if act == "delete_file":
            if not tier3_approved:
                raise SafetyViolation("Tier 3 action 'delete_file' requires explicit user confirmation.")
            return self.delete_file_confirmed(str(item["path"]))
        if act == "run_shell":
            raise SafetyViolation("Tier 3 action 'run_shell' is disabled by default for desktop safety.")
        if act == "wait":
            wt = min(max(float(item.get("seconds", 0.05)), 0.0), 2.0)
            time.sleep(wt)
            return self._emit(ActionResult("wait", {"seconds": wt}, True, wt * 1000, f"Waited {wt:.2f}s"))
        raise SafetyViolation(f"Unsupported PTC action: {act!r}")

    def batch_actions(self, actions: list[dict[str, Any]], mode: str = "ptc_batch") -> BatchReport:
        """Execute a structured list of PTC actions with safety checks between every step."""
        t0 = time.perf_counter()
        report = BatchReport(mode=mode, total_ms=0.0)
        for item in actions:
            try:
                res = self.execute_single(item, tier3_approved=False)
                report.steps.append(res)
            except SafetyViolation as exc:
                report.aborted = True
                report.error = str(exc)
                report.steps.append(ActionResult(str(item.get("action", "unknown")), item, False, 0.0, str(exc)))
                break
            except Exception as exc:
                report.aborted = True
                report.error = f"{type(exc).__name__}: {exc}"
                report.steps.append(ActionResult(str(item.get("action", "unknown")), item, False, 0.0, report.error))
                break

        report.total_ms = (time.perf_counter() - t0) * 1000
        return report

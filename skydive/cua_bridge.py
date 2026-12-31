"""Background macOS /computer-use bridge backed by the local cua-driver daemon.

Uses `cua-driver call <tool> <json>` so MLXLocalSkydive can inspect and operate
native apps and browser windows without moving the cursor, stealing keyboard focus,
or switching Spaces. Enforces Vault Privacy Curtain, self-HUD filtering, and
hard-blocked destructive shortcuts / shell patterns.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .config import BLOCKED_SYSTEM_APPS
from .safety import SafetyViolation, is_vault_app, is_vault_url_or_title

from skydive.config import CUA_DRIVER_BIN
DEFAULT_CUA_BIN = CUA_DRIVER_BIN
DEFAULT_CUA_SOCKET = Path(
    os.environ.get("CUA_DRIVER_SOCKET", str(Path.home() / "Library/Caches/cua-driver/cua-driver.sock"))
)

_SELF_APP_NAMES = {"mlxlocalskydive", "window_sharing_indicator", "window server", "dock"}

# Canonical sorted modifier tuples + final key name.
_BLOCKED_HOTKEYS: set[frozenset[str]] = {
    frozenset({"cmd", "q"}),
    frozenset({"cmd", "shift", "q"}),
    frozenset({"cmd", "opt", "esc"}),
    frozenset({"cmd", "ctrl", "q"}),
    frozenset({"cmd", "shift", "delete"}),
    frozenset({"cmd", "shift", "backspace"}),
}

_MOD_ALIASES = {
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "option": "opt",
    "alt": "opt",
    "control": "ctrl",
    "escape": "esc",
}

_BLOCKED_TYPE_RE = re.compile(
    r"rm\s+-rf|curl\s+.*\|\s*(?:ba)?sh|wget\s+.*\|\s*(?:ba)?sh|sudo\s+|:\(\)\s*\{",
    re.I | re.S,
)

RunnerFn = Callable[[list[str], float], str]


def _default_runner(cmd: list[str], timeout_s: float) -> str:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 and not out:
        err = (proc.stderr or "").strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"cua-driver failed: {err}")
    return out


def _normalize_key_token(token: str) -> str:
    t = (token or "").strip().lower()
    return _MOD_ALIASES.get(t, t)


def _check_hotkey_allowed(keys: list[str]) -> None:
    norm = frozenset(_normalize_key_token(k) for k in keys if k and k.strip())
    if norm in _BLOCKED_HOTKEYS:
        raise SafetyViolation(f"Blocked destructive hotkey: {'+'.join(sorted(norm))}")


def _check_type_allowed(text: str) -> None:
    if _BLOCKED_TYPE_RE.search(text or ""):
        raise SafetyViolation("Blocked dangerous shell pattern in computer_use type text.")


def _check_action_effect(res: dict[str, Any], action: str) -> tuple[bool, str]:
    status = str(res.get("status") or "").strip().lower()
    effect = str(res.get("effect") or "").strip().lower()
    if status in ("error", "refused"):
        msg = str((res.get("refusal") or {}).get("message") or res.get("error") or status)
        return False, f"{action} {status}: {msg}"
    if effect in ("refused", "failed", "no_effect"):
        return False, f"{action} {effect}"
    return True, effect or "ok"


def _apps_match(app_a: str, app_b: str) -> bool:
    aliases = {"chrome": "google chrome", "浏览器": "google chrome", "微信": "wechat", "访达": "finder", "备忘录": "notes", "文本编辑": "textedit"}
    na = aliases.get((app_a or "").strip().lower(), (app_a or "").strip().lower())
    nb = aliases.get((app_b or "").strip().lower(), (app_b or "").strip().lower())
    if not na or not nb:
        return True
    return na == nb or na in nb or nb in na


def _is_filtered_window(win: dict[str, Any]) -> bool:
    app = str(win.get("app_name") or "").strip()
    title = str(win.get("title") or "").strip()
    lower = app.lower()
    if not app or lower in _SELF_APP_NAMES:
        return True
    if is_vault_app(app):
        return True
    if lower in BLOCKED_SYSTEM_APPS:
        return True
    if title and is_vault_url_or_title("", title):
        return True
    return False


class CuaDriverBridge:
    """Thread-safe wrapper around local cua-driver CLI/socket daemon."""

    def __init__(
        self,
        bin_path: Path = DEFAULT_CUA_BIN,
        socket_path: Path = DEFAULT_CUA_SOCKET,
        session: str = "mlx-local-skydive",
        timeout_s: float = 12.0,
        runner: Optional[RunnerFn] = None,
    ) -> None:
        self.bin_path = Path(bin_path)
        self.socket_path = Path(socket_path)
        self.session = session
        self.timeout_s = timeout_s
        self._runner = runner or _default_runner
        self._lock = threading.Lock()
        self._session_started = False
        self._snapshots: dict[tuple[int, int], dict[str, Any]] = {}
        self._last_target: Optional[tuple[int, int]] = None
        self._last_error: str = ""

    def available(self) -> bool:
        return self.bin_path.exists() and self.socket_path.exists()

    def status(self) -> dict[str, Any]:
        with self._lock:
            last_snap = None
            if self._last_target and self._last_target in self._snapshots:
                s = self._snapshots[self._last_target]
                last_snap = {
                    "app": s.get("app_name", ""),
                    "window_id": s.get("window_id"),
                    "snapshot_id": s.get("snapshot_id", ""),
                    "ui_tree_revision": s.get("ui_tree_revision"),
                }
            return {
                "available": self.available(),
                "bin_path": str(self.bin_path),
                "socket_exists": self.socket_path.exists(),
                "session": self.session,
                "session_started": self._session_started,
                "last_snapshot": last_snap,
                "last_error": self._last_error,
            }

    def _call(self, tool: str, args: dict[str, Any], timeout_s: Optional[float] = None) -> dict[str, Any]:
        payload = dict(args)
        payload.setdefault("session", self.session)
        cmd = [str(self.bin_path), "call", tool, json.dumps(payload, ensure_ascii=False)]
        raw = self._runner(cmd, timeout_s or self.timeout_s)
        if not raw:
            return {"status": "ok"}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"cua-driver {tool} returned non-JSON: {raw[:200]}") from exc
        if isinstance(data, dict) and data.get("status") == "refused":
            refusal = data.get("refusal") or {}
            msg = str(refusal.get("message") or data.get("hint") or "refused")
            raise RuntimeError(f"cua-driver {tool} refused: {msg}")
        return data if isinstance(data, dict) else {"data": data}

    def _ensure_session(self) -> None:
        with self._lock:
            if self._session_started:
                return
        try:
            self._call("start_session", {"session": self.session}, timeout_s=6.0)
            with self._lock:
                self._session_started = True
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)[:180]
            raise

    def _list_safe_windows(self) -> list[dict[str, Any]]:
        data = self._call("list_windows", {"session": self.session}, timeout_s=8.0)
        wins = data.get("windows") or []
        return [w for w in wins if isinstance(w, dict) and not _is_filtered_window(w)]

    def invalidate_target(self, reason: str = "") -> None:
        """Clear the sticky cached target after switching apps/URLs so clicks never hit a stale window."""
        with self._lock:
            self._last_target = None
            if reason:
                self._last_error = ""

    def _resolve_target(
        self,
        app: str = "",
        pid: Optional[int] = None,
        window_id: Optional[int] = None,
        use_cached: bool = True,
        expected_frontmost_app: str = "",
    ) -> dict[str, Any]:
        if app and (is_vault_app(app) or app.strip().lower() in BLOCKED_SYSTEM_APPS):
            raise SafetyViolation(f"Blocked sensitive/vault app in computer_use: '{app}'.")
        if pid and window_id:
            if use_cached:
                with self._lock:
                    cached = self._snapshots.get((int(pid), int(window_id)))
                    if cached:
                        return dict(cached)
            return {"pid": int(pid), "window_id": int(window_id), "app_name": app}

        if not app and use_cached:
            with self._lock:
                if self._last_target and self._last_target in self._snapshots:
                    cached = dict(self._snapshots[self._last_target])
                    if expected_frontmost_app and not _apps_match(expected_frontmost_app, str(cached.get("app_name", ""))):
                        raise RuntimeError(
                            f"Active app is '{expected_frontmost_app}', but cached computer_use snapshot belongs to "
                            f"'{cached.get('app_name', '')}'. Call computer_use(action='capture', app='{expected_frontmost_app}') "
                            f"or ax_click/locate_and_click instead."
                        )
                    return cached

        wins = self._list_safe_windows()
        if app:
            target_low = app.strip().lower()
            aliases = {"chrome": "google chrome", "浏览器": "google chrome", "微信": "wechat", "访达": "finder", "备忘录": "notes", "文本编辑": "textedit"}
            target_low = aliases.get(target_low, target_low)
            matches = [w for w in wins if target_low in str(w.get("app_name", "")).lower()]
        else:
            matches = [w for w in wins if w.get("is_on_screen") and (w.get("bounds") or {}).get("height", 0) > 100]

        if not matches:
            raise RuntimeError(f"No safe visible window found for app='{app or 'any'}'.")

        def _score(w: dict[str, Any]) -> tuple[int, int, float]:
            b = w.get("bounds") or {}
            area = float(b.get("width", 0) or 0) * float(b.get("height", 0) or 0)
            z = int(w.get("z_index") if w.get("z_index") is not None else -1)
            return (1 if w.get("is_on_screen") else 0, z, area)

        best = sorted(matches, key=_score, reverse=True)[0]
        return {
            "pid": int(best["pid"]),
            "window_id": int(best["window_id"]),
            "app_name": str(best.get("app_name", "")),
            "window_title": str(best.get("title", "")),
        }

    def _build_element_token(self, args: dict[str, Any], target: dict[str, Any]) -> Optional[str]:
        if args.get("element_token"):
            return str(args["element_token"])
        elem = args.get("element")
        if elem is None:
            return None
        key = (int(target["pid"]), int(target["window_id"]))
        with self._lock:
            snap = self._snapshots.get(key)
        if not snap or not snap.get("snapshot_id"):
            raise RuntimeError("No cached snapshot for this window. Call computer_use(action='capture') first.")
        return f"{snap['snapshot_id']}:{int(elem)}"

    def _delivery(self, args: dict[str, Any]) -> str:
        mode = str(args.get("delivery_mode") or "background").strip().lower()
        return "foreground" if mode == "foreground" else "background"

    def _attach_revision(self, payload: dict[str, Any], target: dict[str, Any]) -> None:
        key = (int(target["pid"]), int(target["window_id"]))
        with self._lock:
            snap = self._snapshots.get(key)
        if snap and snap.get("ui_tree_revision") is not None:
            payload["ui_tree_revision"] = snap["ui_tree_revision"]

    def _attach_coord_space(self, payload: dict[str, Any], target: dict[str, Any]) -> None:
        key = (int(target["pid"]), int(target["window_id"]))
        with self._lock:
            snap = self._snapshots.get(key)
        cs = snap.get("coordinate_space") if snap else None
        if isinstance(cs, dict) and cs.get("width") and cs.get("height"):
            payload["coordinate_space"] = {"width": int(cs["width"]), "height": int(cs["height"])}

    def execute(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a high-level computer_use action against the local cua-driver daemon."""
        t0 = time.perf_counter()
        act = (action or "").strip().lower()
        if not self.available() and self._runner is _default_runner:
            raise RuntimeError("cua-driver daemon or binary is unavailable.")
        self._ensure_session()

        if act == "list_apps":
            wins = self._list_safe_windows()
            grouped: dict[str, dict[str, Any]] = {}
            for w in wins:
                name = str(w.get("app_name", ""))
                entry = grouped.setdefault(
                    name,
                    {"app": name, "pid": w.get("pid"), "window_count": 0, "titles": []},
                )
                entry["window_count"] += 1
                title = str(w.get("title") or "").strip()
                if title and len(entry["titles"]) < 3:
                    entry["titles"].append(title[:80])
            apps = sorted(grouped.values(), key=lambda item: item["app"].lower())
            return {
                "ok": True,
                "action": act,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": f"Listed {len(apps)} safe running apps",
                "params": {"apps": apps},
            }

        if act == "capture":
            target = self._resolve_target(
                app=str(args.get("app") or ""),
                pid=args.get("pid"),
                window_id=args.get("window_id"),
                use_cached=False,
            )
            include_shot = bool(args.get("include_screenshot", False))
            include_ax = bool(args.get("include_accessibility_tree", True))
            region = args.get("region") if isinstance(args.get("region"), dict) else None
            payload: dict[str, Any] = {
                "pid": target["pid"],
                "window_id": target["window_id"],
                "include_screenshot": include_shot,
                "include_accessibility_tree": include_ax,
                "tree_format": "markdown",
                "max_elements": int(args.get("max_elements") or 60),
            }
            if include_shot:
                payload["screenshot_format"] = "jpeg"
                payload["screenshot_quality"] = int(args.get("screenshot_quality") or 75)
                payload["max_image_dimension"] = int(args.get("max_image_dimension") or 1024)
            if region:
                payload["region"] = {
                    "x": int(region["x"]),
                    "y": int(region["y"]),
                    "width": int(region["width"]),
                    "height": int(region["height"]),
                }
            if args.get("query"):
                payload["query"] = str(args["query"])
            if args.get("since"):
                payload["since"] = str(args["since"])
            res = self._call("get_window_state", payload)
            key = (int(res.get("pid", target["pid"])), int(res.get("window_id", target["window_id"])))
            coord_space = res.get("coordinate_space") if isinstance(res.get("coordinate_space"), dict) else None
            shot_w = res.get("screenshot_width")
            shot_h = res.get("screenshot_height")
            win_bounds = res.get("window_bounds") if isinstance(res.get("window_bounds"), dict) else None
            with self._lock:
                prev_snap = self._snapshots.get(key) or {}
                # Preserve full-window coordinate_space/snapshot_id during AX-less region zoom crops.
                snap = {
                    "pid": key[0],
                    "window_id": key[1],
                    "app_name": str(res.get("app_name") or target.get("app_name", "")),
                    "window_title": str(res.get("window_title") or target.get("window_title", "")),
                    "snapshot_id": str(res.get("snapshot_id") or prev_snap.get("snapshot_id") or ""),
                    "ui_tree_revision": res.get("ui_tree_revision", prev_snap.get("ui_tree_revision")),
                    "coordinate_space": prev_snap.get("coordinate_space") if region else (coord_space or prev_snap.get("coordinate_space")),
                    "window_bounds": win_bounds or prev_snap.get("window_bounds"),
                    "captured_at": time.time(),
                }
                if is_vault_url_or_title("", snap["window_title"]):
                    raise SafetyViolation(f"Blocked by Vault Privacy Curtain on window title: '{snap['window_title']}'.")
                self._snapshots[key] = snap
                self._last_target = key
            tree_md = str(res.get("tree_markdown") or "")
            out_params: dict[str, Any] = {
                **snap,
                "element_count": res.get("element_count", 0),
                "truncated": bool(res.get("truncated", False)),
                "tree_markdown": tree_md,
                "text": tree_md,  # alias for injection screening
            }
            if include_shot:
                out_params["screenshot_b64"] = str(res.get("screenshot_png_b64") or "")
                out_params["screenshot_mime_type"] = str(res.get("screenshot_mime_type") or "image/jpeg")
                out_params["screenshot_width"] = int(shot_w or 0)
                out_params["screenshot_height"] = int(shot_h or 0)
                if region:
                    out_params["region"] = payload["region"]
            elem_cnt = int(res.get("returned_element_count", res.get("element_count", 0)) or 0)
            if include_ax and elem_cnt < 20:
                out_params["hint"] = (
                    f"Sparse AX tree ({elem_cnt} elements) for {snap['app_name']}. "
                    f"For in-app contacts/chat rows/unlabeled buttons call locate_and_click(target='...', app='{snap['app_name']}'); "
                    f"for Chrome/Safari webpage videos/links call ax_click(label='...', app='{snap['app_name']}')."
                )
            return {
                "ok": True,
                "action": act,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": f"Captured {snap['app_name']} ({'zoom' if region else ('shot+' if include_shot else '')}{elem_cnt} elements)",
                "params": out_params,
            }

        expected_frontmost = str(args.get("_frontmost_app") or "").strip()
        target = self._resolve_target(
            app=str(args.get("app") or ""),
            pid=args.get("pid"),
            window_id=args.get("window_id"),
            use_cached=True,
            expected_frontmost_app=expected_frontmost,
        )
        delivery = self._delivery(args)

        if act in ("click", "double_click", "right_click"):
            payload = {
                "pid": target["pid"],
                "window_id": target["window_id"],
                "delivery_mode": delivery,
            }
            token = self._build_element_token(args, target)
            if token:
                payload["element_token"] = token
                self._attach_revision(payload, target)
            elif isinstance(args.get("coordinate"), (list, tuple)) and len(args["coordinate"]) == 2:
                payload["x"] = int(args["coordinate"][0])
                payload["y"] = int(args["coordinate"][1])
                self._attach_coord_space(payload, target)
            else:
                raise RuntimeError(f"{act} requires element index or coordinate=[x, y].")
            # cua-driver 0.88.2 consolidated double_click/right_click into `click`
            if act == "double_click":
                payload["count"] = 2
            elif act == "right_click":
                payload["button"] = "right"
            elif args.get("button"):
                payload["button"] = str(args["button"])
            if act == "click" and args.get("count"):
                payload["count"] = int(args["count"])
            res = self._call("click", payload)
            eff_ok, eff_detail = _check_action_effect(res, act)
            params: dict[str, Any] = {"target": target, "delivery_mode": delivery, "effect": eff_detail, "result": res}
            if eff_detail == "unverifiable":
                params["effect_unverified"] = True
                params["hint"] = f"{act} returned unverifiable in background on {target.get('app_name', '')}. Retry once with delivery_mode='foreground' if needed; if still ineffective, stop and tell the user clearly."
            return {
                "ok": eff_ok,
                "action": act,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": f"{act} on {target.get('app_name', '')} ({delivery}, {eff_detail})",
                "params": params,
            }

        if act == "type":
            text = str(args.get("text") or "")
            _check_type_allowed(text)
            payload = {
                "pid": target["pid"],
                "window_id": target["window_id"],
                "text": text,
                "delivery_mode": delivery,
            }
            token = self._build_element_token(args, target)
            if token:
                payload["element_token"] = token
                self._attach_revision(payload, target)
            elif isinstance(args.get("coordinate"), (list, tuple)) and len(args["coordinate"]) == 2:
                payload["x"] = int(args["coordinate"][0])
                payload["y"] = int(args["coordinate"][1])
                self._attach_coord_space(payload, target)
            res = self._call("type_text", payload)
            eff_ok, eff_detail = _check_action_effect(res, act)
            params = {"target": target, "delivery_mode": delivery, "effect": eff_detail, "result": res}
            if eff_detail == "unverifiable":
                params["effect_unverified"] = True
                params["hint"] = f"{act} returned unverifiable in background on {target.get('app_name', '')}. Retry once with delivery_mode='foreground' if needed; if still ineffective, stop and tell the user clearly."
            return {
                "ok": eff_ok,
                "action": act,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": f"Typed {len(text)} chars into {target.get('app_name', '')} ({delivery}, {eff_detail})",
                "params": params,
            }

        if act == "key":
            raw_keys = args.get("keys") or args.get("key") or ""
            if isinstance(raw_keys, list):
                parts = [_normalize_key_token(str(k)) for k in raw_keys if str(k).strip()]
            else:
                parts = [_normalize_key_token(k) for k in str(raw_keys).replace("-", "+").split("+") if k.strip()]
            if not parts:
                raise RuntimeError("key action requires 'keys' (e.g. 'return' or 'cmd+l').")
            _check_hotkey_allowed(parts)
            payload = {
                "pid": target["pid"],
                "window_id": target["window_id"],
                "delivery_mode": delivery,
            }
            token = self._build_element_token(args, target)
            if token:
                payload["element_token"] = token
                self._attach_revision(payload, target)
            # cua-driver 0.88.2 consolidated hotkey into `press_key` (with `modifiers`)
            payload["key"] = parts[-1]
            if len(parts) > 1:
                payload["modifiers"] = ["option" if m == "opt" else m for m in parts[:-1]]
            res = self._call("press_key", payload)
            eff_ok, eff_detail = _check_action_effect(res, act)
            params = {"target": target, "keys": parts, "delivery_mode": delivery, "effect": eff_detail, "result": res}
            if eff_detail == "unverifiable":
                params["effect_unverified"] = True
                params["hint"] = f"{act} returned unverifiable in background on {target.get('app_name', '')}. Retry once with delivery_mode='foreground' if needed; if still ineffective, stop and tell the user clearly."
            return {
                "ok": eff_ok,
                "action": act,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": f"Key {'+'.join(parts)} -> {target.get('app_name', '')} ({delivery}, {eff_detail})",
                "params": params,
            }

        if act == "scroll":
            raw_dir = str(args.get("direction") or "").strip().lower()
            if not raw_dir:
                fc = args.get("coordinate")
                tc = args.get("to_coordinate")
                if isinstance(fc, (list, tuple)) and len(fc) == 2 and isinstance(tc, (list, tuple)) and len(tc) == 2:
                    dx = float(tc[0]) - float(fc[0])
                    dy = float(tc[1]) - float(fc[1])
                    if abs(dy) >= abs(dx):
                        raw_dir = "up" if dy < 0 else "down"
                    else:
                        raw_dir = "left" if dx < 0 else "right"
                else:
                    raw_dir = "down"
            payload = {
                "pid": target["pid"],
                "window_id": target["window_id"],
                "direction": raw_dir,
                "amount": int(args.get("amount") or 3),
                "delivery_mode": delivery,
            }
            if args.get("by"):
                payload["by"] = str(args["by"])
            token = self._build_element_token(args, target)
            if token:
                payload["element_token"] = token
                self._attach_revision(payload, target)
            elif isinstance(args.get("coordinate"), (list, tuple)) and len(args["coordinate"]) == 2:
                payload["x"] = int(args["coordinate"][0])
                payload["y"] = int(args["coordinate"][1])
                self._attach_coord_space(payload, target)
            res = self._call("scroll", payload)
            eff_ok, eff_detail = _check_action_effect(res, act)
            params = {"target": target, "direction": raw_dir, "delivery_mode": delivery, "effect": eff_detail, "result": res}
            if eff_detail == "unverifiable":
                params["effect_unverified"] = True
                params["hint"] = f"{act} returned unverifiable in background on {target.get('app_name', '')}. Retry once with delivery_mode='foreground' if needed; if still ineffective, stop and tell the user clearly."
            return {
                "ok": eff_ok,
                "action": act,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": f"Scrolled {payload['direction']} x{payload['amount']} ({delivery}, {eff_detail})",
                "params": params,
            }

        if act == "drag":
            fc = args.get("from_coordinate")
            tc = args.get("to_coordinate")
            if not (isinstance(fc, (list, tuple)) and len(fc) == 2 and isinstance(tc, (list, tuple)) and len(tc) == 2):
                raise RuntimeError("drag requires from_coordinate=[x,y] and to_coordinate=[x,y].")
            payload = {
                "pid": target["pid"],
                "window_id": target["window_id"],
                "from_x": int(fc[0]),
                "from_y": int(fc[1]),
                "to_x": int(tc[0]),
                "to_y": int(tc[1]),
                "duration_ms": int(args.get("duration_ms") or 400),
                "steps": int(args.get("steps") or 16),
                "delivery_mode": delivery,
            }
            if args.get("modifier"):
                payload["modifier"] = args["modifier"]
            res = self._call("drag", payload)
            eff_ok, eff_detail = _check_action_effect(res, act)
            params = {"target": target, "delivery_mode": delivery, "effect": eff_detail, "result": res}
            if eff_detail == "unverifiable":
                params["effect_unverified"] = True
                params["hint"] = f"{act} returned unverifiable in background on {target.get('app_name', '')}. Retry once with delivery_mode='foreground' if needed; if still ineffective, stop and tell the user clearly."
            return {
                "ok": eff_ok,
                "action": act,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": f"Dragged ({fc[0]},{fc[1]})->({tc[0]},{tc[1]}) ({delivery}, {eff_detail})",
                "params": params,
            }

        if act == "focus_app":
            raise_win = bool(args.get("raise_window", False))
            with self._lock:
                self._last_target = (int(target["pid"]), int(target["window_id"]))
            res: dict[str, Any] = {"routed": True, "raised": False}
            if raise_win:
                res = self._call(
                    "bring_to_front",
                    {"pid": target["pid"], "window_id": target["window_id"]},
                )
            return {
                "ok": True,
                "action": act,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": f"Routed target to {target.get('app_name', '')} (raise={raise_win})",
                "params": {"target": target, "raised": raise_win, "result": res},
            }

        raise RuntimeError(f"Unsupported computer_use action: '{action}'.")

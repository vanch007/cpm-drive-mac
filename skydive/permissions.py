"""Read-only macOS privacy permission checks and whitelisted Settings deep links.

Never calls AVCaptureDevice.requestAccess (which blocks headless Python processes on a modal GUI prompt).
"""
from __future__ import annotations

import ctypes
import ctypes.util
import subprocess
import sys
from typing import Any

SETTINGS_URLS: dict[str, str] = {
    "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
    "screen_recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
}


def _check_screen_recording() -> tuple[bool | None, str]:
    if sys.platform != "darwin":
        return None, "unsupported"
    try:
        cg_path = ctypes.util.find_library("CoreGraphics")
        if not cg_path:
            return None, "unavailable"
        cg = ctypes.cdll.LoadLibrary(cg_path)
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        granted = bool(cg.CGPreflightScreenCaptureAccess())
        return granted, ("granted" if granted else "denied")
    except Exception:
        return None, "unknown"


def _check_accessibility() -> tuple[bool | None, str]:
    if sys.platform != "darwin":
        return None, "unsupported"
    try:
        app_path = ctypes.util.find_library("ApplicationServices")
        if not app_path:
            return None, "unavailable"
        app = ctypes.cdll.LoadLibrary(app_path)
        app.AXIsProcessTrusted.restype = ctypes.c_bool
        granted = bool(app.AXIsProcessTrusted())
        return granted, ("granted" if granted else "denied")
    except Exception:
        return None, "unknown"


def _check_microphone(mic_active: bool = False) -> tuple[bool | None, str]:
    """Read-only AVAuthorizationStatus check (0=notDetermined, 1=restricted, 2=denied, 3=authorized)."""
    if mic_active:
        return True, "granted"
    if sys.platform != "darwin":
        return None, "unsupported"
    try:
        objc_path = ctypes.util.find_library("objc")
        avf_path = ctypes.util.find_library("AVFoundation")
        if not objc_path or not avf_path:
            return None, "unavailable"
        ctypes.cdll.LoadLibrary(avf_path)
        objc = ctypes.cdll.LoadLibrary(objc_path)
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        ns_str_cls = objc.objc_getClass(b"NSString")
        av_cls = objc.objc_getClass(b"AVCaptureDevice")
        if not ns_str_cls or not av_cls:
            return None, "unknown"

        msg_str = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)(
            ("objc_msgSend", objc)
        )
        sel_utf8 = objc.sel_registerName(b"stringWithUTF8String:")
        av_media_audio = msg_str(ns_str_cls, sel_utf8, b"soun")
        if not av_media_audio:
            return None, "unknown"

        msg_status = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(
            ("objc_msgSend", objc)
        )
        sel_status = objc.sel_registerName(b"authorizationStatusForMediaType:")
        code = int(msg_status(av_cls, sel_status, av_media_audio))
        if code == 3:
            return True, "granted"
        if code == 2:
            return False, "denied"
        if code == 1:
            return False, "restricted"
        if code == 0:
            return False, "not_determined"
        return None, f"code_{code}"
    except Exception:
        return None, "unknown"


def check_macos_permissions(mic_active: bool = False, screen_active: bool = False) -> dict[str, Any]:
    """Return structured status for Microphone, Screen Recording, and Accessibility."""
    mic_ok, mic_status = _check_microphone(mic_active=mic_active)
    scr_ok, scr_status = _check_screen_recording()
    if scr_ok is False and screen_active:
        scr_ok, scr_status = True, "granted"
    ax_ok, ax_status = _check_accessibility()
    all_granted = (mic_ok is True) and (scr_ok is True) and (ax_ok is True)
    return {
        "microphone": {"granted": mic_ok, "status": mic_status},
        "screen_recording": {"granted": scr_ok, "status": scr_status},
        "accessibility": {"granted": ax_ok, "status": ax_status},
        "all_granted": all_granted,
    }


def open_permission_settings(kind: str) -> dict[str, Any]:
    """Open the corresponding macOS System Settings privacy pane (strict whitelist)."""
    key = (kind or "").strip().lower()
    url = SETTINGS_URLS.get(key)
    if not url:
        raise ValueError(f"Unsupported permission kind '{kind}'. Expected one of: {sorted(SETTINGS_URLS)}")
    subprocess.Popen(
        ["open", url],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {"ok": True, "kind": key, "opened": url}

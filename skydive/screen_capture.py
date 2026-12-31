"""Incremental macOS screen capture with perceptual difference hashing (dHash)."""
from __future__ import annotations

import base64
import io
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw

from .safety import is_vault_app


def compute_dhash(img: Image.Image, hash_size: int = 8) -> int:
    """Compute a 64-bit horizontal gradient perceptual hash (dHash)."""
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    px = list(gray.tobytes())
    bits = 0
    row_w = hash_size + 1
    for r in range(hash_size):
        offset = r * row_w
        for c in range(hash_size):
            bits = (bits << 1) | (1 if px[offset + c] < px[offset + c + 1] else 0)
    return bits


def hamming_distance(a: int, b: int) -> int:
    """Bit difference count between two integer hashes."""
    return (a ^ b).bit_count()


@dataclass
class CaptureFrame:
    """Captured screen or region frame with cache-skip metadata."""

    region_id: str
    dhash: int
    changed: bool
    hamming: int
    capture_ms: float
    encode_ms: float
    width: int
    height: int
    timestamp: float
    png_bytes: Optional[bytes] = None
    data_url: Optional[str] = None
    skipped_reencode: bool = False


@dataclass
class DisplayInfo:
    """Logical screen dimensions detected on macOS."""

    width: int = 1512
    height: int = 982


def has_screen_recording_permission() -> bool:
    """Non-prompting check via CoreGraphics CGPreflightScreenCaptureAccess()."""
    try:
        import ctypes
        import ctypes.util

        cg_path = ctypes.util.find_library("CoreGraphics")
        if not cg_path:
            return False
        cg = ctypes.CDLL(cg_path)
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        return bool(cg.CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def get_logical_display_size() -> DisplayInfo:
    """Read logical main display size via CoreGraphics (zero Finder TCC prompt)."""
    try:
        import ctypes
        import ctypes.util

        cg_path = ctypes.util.find_library("CoreGraphics")
        if cg_path:
            cg = ctypes.CDLL(cg_path)
            cg.CGMainDisplayID.restype = ctypes.c_uint32
            cg.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
            cg.CGDisplayPixelsWide.restype = ctypes.c_size_t
            cg.CGDisplayPixelsHigh.argtypes = [ctypes.c_uint32]
            cg.CGDisplayPixelsHigh.restype = ctypes.c_size_t
            did = cg.CGMainDisplayID()
            w = int(cg.CGDisplayPixelsWide(did))
            h = int(cg.CGDisplayPixelsHigh(did))
            if w > 0 and h > 0:
                return DisplayInfo(width=w, height=h)
    except Exception:
        pass
    return DisplayInfo()


@dataclass
class IncrementalScreenCapture:
    """Captures macOS displays/regions independently and skips unchanged regions via dHash."""

    max_width: int = 1280
    dhash_threshold: int = 3
    _last_hash: dict[str, int] = field(default_factory=dict)
    _last_data_url: dict[str, str] = field(default_factory=dict)
    _last_png: dict[str, bytes] = field(default_factory=dict)
    _last_size: dict[str, tuple[int, int]] = field(default_factory=dict)
    hits: int = 0
    misses: int = 0

    def reset(self) -> None:
        self._last_hash.clear()
        self._last_data_url.clear()
        self._last_png.clear()
        self._last_size.clear()
        self.hits = 0
        self.misses = 0

    def ingest_image(
        self,
        img: Image.Image,
        region_id: str = "main",
        capture_ms: float = 0.0,
        force: bool = False,
        max_width_override: Optional[int] = None,
    ) -> CaptureFrame:
        """Process a PIL Image through incremental dHash diffing and optional PNG base64 encoding."""
        t_enc = time.perf_counter()
        cap_w = max_width_override or self.max_width
        if img.width > cap_w:
            new_h = max(1, int(img.height * (cap_w / img.width)))
            work = img.resize((cap_w, new_h), Image.Resampling.BILINEAR)
        else:
            work = img

        h = compute_dhash(work)
        prev = self._last_hash.get(region_id)
        dist = 64 if prev is None else hamming_distance(prev, h)
        changed = force or prev is None or dist > self.dhash_threshold

        if not changed and region_id in self._last_data_url:
            self.hits += 1
            return CaptureFrame(
                region_id=region_id,
                dhash=h,
                changed=False,
                hamming=dist,
                capture_ms=round(capture_ms, 2),
                encode_ms=round((time.perf_counter() - t_enc) * 1000, 2),
                width=self._last_size[region_id][0],
                height=self._last_size[region_id][1],
                timestamp=time.time(),
                png_bytes=self._last_png[region_id],
                data_url=self._last_data_url[region_id],
                skipped_reencode=True,
            )

        self.misses += 1
        buf = io.BytesIO()
        work.save(buf, format="PNG", optimize=False, compress_level=1)
        png = buf.getvalue()
        b64 = base64.b64encode(png).decode("ascii")
        data_url = f"data:image/png;base64,{b64}"

        self._last_hash[region_id] = h
        self._last_png[region_id] = png
        self._last_data_url[region_id] = data_url
        self._last_size[region_id] = (work.width, work.height)

        return CaptureFrame(
            region_id=region_id,
            dhash=h,
            changed=True,
            hamming=dist,
            capture_ms=round(capture_ms, 2),
            encode_ms=round((time.perf_counter() - t_enc) * 1000, 2),
            width=work.width,
            height=work.height,
            timestamp=time.time(),
            png_bytes=png,
            data_url=data_url,
            skipped_reencode=False,
        )

    def capture_region(
        self,
        region: Optional[tuple[int, int, int, int]] = None,
        region_id: str = "main",
        force: bool = False,
        max_width_override: Optional[int] = None,
    ) -> CaptureFrame:
        """Capture full screen or (x, y, w, h) rect via native macOS `screencapture -x`."""
        t0 = time.perf_counter()
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            cmd = ["screencapture", "-x", "-t", "png"]
            if region is not None:
                x, y, w, h = region
                cmd.append(f"-R{int(x)},{int(y)},{int(w)},{int(h)}")
            cmd.append(str(tmp_path))
            subprocess.run(cmd, check=True, timeout=5, capture_output=True)
            cap_ms = (time.perf_counter() - t0) * 1000
            with Image.open(tmp_path) as im:
                rgb = im.convert("RGB")
            return self.ingest_image(
                rgb,
                region_id=region_id,
                capture_ms=cap_ms,
                force=force,
                max_width_override=max_width_override,
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    def capture_split_regions(self, width: int, height: int, force: bool = False) -> list[CaptureFrame]:
        """Independently capture left and right screen halves (capped at half max_width each)."""
        half = width // 2
        half_cap = max(480, self.max_width // 2)
        left = self.capture_region((0, 24, half, height - 24), region_id="left", force=force, max_width_override=half_cap)
        right = self.capture_region((half, 24, width - half, height - 24), region_id="right", force=force, max_width_override=half_cap)
        return [left, right]

    def stats(self) -> dict:
        total = self.hits + self.misses
        return {
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate_pct": round(100.0 * self.hits / total, 1) if total else 0.0,
            "tracked_regions": list(self._last_hash.keys()),
        }

    def _visible_vault_rects(self) -> list[tuple[int, int, int, int]]:
        """Fast check for bounds of any visible password-manager windows to black-box redact them."""
        try:
            # Query ONLY processes that are actually vault apps (fast ~15ms vs scanning every app window).
            script = '''tell application "System Events"
  set out to ""
  set hits to (every process whose visible is true and (name contains "1Password" or name contains "Bitwarden" or name contains "LastPass" or name contains "Dashlane" or name contains "NordPass" or name contains "KeePass" or name contains "Keeper" or name contains "Enpass" or name contains "RoboForm" or name contains "Strongbox" or name contains "Proton Pass" or name is "Keychain Access" or name is "Passwords"))
  repeat with p in hits
    set pn to name of p
    try
      repeat with w in (windows of p)
        set pos to position of w
        set sz to size of w
        set out to out & pn & "|||" & (item 1 of pos) & "," & (item 2 of pos) & "," & (item 1 of sz) & "," & (item 2 of sz) & "\n"
      end repeat
    end try
  end repeat
  return out
end tell'''
            r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=0.8)
            rects: list[tuple[int, int, int, int]] = []
            for line in r.stdout.splitlines():
                if "|||" not in line:
                    continue
                pname, coords = line.split("|||", 1)
                if not is_vault_app(pname.strip()):
                    continue
                vals = [int(float(v.strip())) for v in coords.split(",") if v.strip()]
                if len(vals) == 4 and vals[2] > 0 and vals[3] > 0:
                    rects.append((vals[0], vals[1], vals[2], vals[3]))
            return rects
        except Exception:
            return []

    def capture_duplex_frame(
        self,
        max_width: int = 768,
        quality: int = 72,
    ) -> tuple[str, dict]:
        """Capture a redacted JPEG frame (<=768px) for MiniCPM-o 5.5 1fps full-duplex input."""
        if not has_screen_recording_permission():
            return make_fallback_jpeg_b64(), {
                "width": 320,
                "height": 180,
                "redacted_vaults": 0,
                "permission_denied": True,
                "ms": 0.0,
            }
        t0 = time.perf_counter()
        disp = get_logical_display_size()
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            subprocess.run(
                ["screencapture", "-x", "-t", "jpg", str(tmp_path)],
                check=True,
                timeout=4,
                capture_output=True,
            )
            with Image.open(tmp_path) as im:
                rgb = im.convert("RGB")

            # Freefall-style pixel black-box redaction over any visible password-manager windows.
            vault_rects = self._visible_vault_rects()
            if vault_rects:
                sx = rgb.width / float(max(1, disp.width))
                sy = rgb.height / float(max(1, disp.height))
                draw = ImageDraw.Draw(rgb)
                for vx, vy, vw, vh in vault_rects:
                    draw.rectangle(
                        [int(vx * sx), int(vy * sy), int((vx + vw) * sx), int((vy + vh) * sy)],
                        fill=(0, 0, 0),
                    )

            if rgb.width > max_width:
                nh = max(1, int(rgb.height * (max_width / rgb.width)))
                rgb = rgb.resize((max_width, nh), Image.Resampling.BILINEAR)

            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality)
            jpeg_bytes = buf.getvalue()
            b64 = base64.b64encode(jpeg_bytes).decode("ascii")
            return b64, {
                "width": rgb.width,
                "height": rgb.height,
                "redacted_vaults": len(vault_rects),
                "bytes": len(jpeg_bytes),
                "ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        finally:
            tmp_path.unlink(missing_ok=True)


def make_fallback_jpeg_b64(width: int = 320, height: int = 180) -> str:
    """Tiny valid dark JPEG used only if screencapture is transiently unavailable."""
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (12, 14, 20)).save(buf, format="JPEG", quality=60)
    return base64.b64encode(buf.getvalue()).decode("ascii")


@dataclass
class CachedDuplexFrame:
    """Single-slot cached duplex frame stamped with monotonic seq & frontmost app identity."""

    jpeg_b64: str
    captured_at: float
    frontmost_app: str
    bundle_id: str
    seq: int
    redacted_vaults: int
    capture_ms: float
    permission_denied: bool = False


class AsyncFrameSlot:
    """Decoupled single-slot async screen capture with fail-closed freshness checks (CPM-DIVE pattern)."""

    def __init__(self, capture: IncrementalScreenCapture) -> None:
        self.capture = capture
        self._lock = threading.Lock()
        self._latest: Optional[CachedDuplexFrame] = None
        self._inflight = False
        self._seq = 0
        self._fallback_b64 = make_fallback_jpeg_b64()

    def _capture_worker(self, max_width: int, quality: int) -> None:
        from .clipboard_ax import get_frontmost_identity

        try:
            ident = get_frontmost_identity()
            b64, meta = self.capture.capture_duplex_frame(max_width=max_width, quality=quality)
            if meta.get("permission_denied") or not b64:
                return
            now = time.monotonic()
            with self._lock:
                self._seq += 1
                self._latest = CachedDuplexFrame(
                    jpeg_b64=b64,
                    captured_at=now,
                    frontmost_app=str(ident.get("app", "") or ""),
                    bundle_id=str(ident.get("bundle_id", "") or ""),
                    seq=self._seq,
                    redacted_vaults=int(meta.get("redacted_vaults", 0)),
                    capture_ms=float(meta.get("ms", 0.0)),
                    permission_denied=False,
                )
        except Exception:
            pass
        finally:
            with self._lock:
                self._inflight = False

    def trigger_refresh(self, max_width: int = 768, quality: int = 72) -> bool:
        """Spawn a single background refresh if none is already in flight (backlog=1)."""
        with self._lock:
            if self._inflight:
                return False
            self._inflight = True
        threading.Thread(
            target=self._capture_worker,
            args=(max_width, quality),
            daemon=True,
        ).start()
        return True

    def force_refresh_sync(self, max_width: int = 768, quality: int = 72) -> Optional[CachedDuplexFrame]:
        """Synchronously capture a fresh frame (used on explicit user Resume)."""
        if not has_screen_recording_permission():
            return None
        from .clipboard_ax import get_frontmost_identity

        try:
            ident = get_frontmost_identity()
            b64, meta = self.capture.capture_duplex_frame(max_width=max_width, quality=quality)
            if meta.get("permission_denied") or not b64:
                return None
            now = time.monotonic()
            with self._lock:
                self._seq += 1
                frame = CachedDuplexFrame(
                    jpeg_b64=b64,
                    captured_at=now,
                    frontmost_app=str(ident.get("app", "") or ""),
                    bundle_id=str(ident.get("bundle_id", "") or ""),
                    seq=self._seq,
                    redacted_vaults=int(meta.get("redacted_vaults", 0)),
                    capture_ms=float(meta.get("ms", 0.0)),
                    permission_denied=False,
                )
                self._latest = frame
                return frame
        except Exception:
            return None

    def seed_frame_for_testing(self, frame: CachedDuplexFrame) -> None:
        with self._lock:
            self._latest = frame
            self._seq = max(self._seq, frame.seq)

    def get_frame(
        self,
        current_app: str = "",
        ttl_s: float = 2.5,
        max_width: int = 768,
        quality: int = 72,
    ) -> tuple[str, dict[str, Any]]:
        """Non-blocking fail-closed frame read. Never stalls the 1s audio cadence."""
        if not has_screen_recording_permission():
            return self._fallback_b64, {
                "fresh": False,
                "stale": True,
                "permission_denied": True,
                "seq": 0,
                "redacted_vaults": 0,
            }

        now = time.monotonic()
        with self._lock:
            latest = self._latest

        app_switched = bool(
            latest is not None
            and current_app
            and latest.frontmost_app
            and latest.frontmost_app != current_app
        )
        needs_refresh = (
            latest is None
            or (now - latest.captured_at) >= 0.85
            or app_switched
        )
        if needs_refresh:
            self.trigger_refresh(max_width=max_width, quality=quality)

        if latest is not None and (now - latest.captured_at) <= ttl_s and not app_switched:
            return latest.jpeg_b64, {
                "fresh": True,
                "stale": False,
                "seq": latest.seq,
                "app": latest.frontmost_app,
                "redacted_vaults": latest.redacted_vaults,
                "age_ms": round((now - latest.captured_at) * 1000.0, 1),
                "capture_ms": latest.capture_ms,
                "permission_denied": False,
            }

        reason = "app_switched" if app_switched else "ttl_expired_or_warming"
        return self._fallback_b64, {
            "fresh": False,
            "stale": True,
            "reason": reason,
            "seq": latest.seq if latest else 0,
            "redacted_vaults": 0,
            "permission_denied": False,
        }

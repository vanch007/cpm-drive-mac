"""Lightweight JSON IPC client for the native Swift transparent screen overlay."""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

OVERLAY_FILE = Path(tempfile.gettempdir()) / "skydive_overlay.json"


class OverlayClient:
    """Pushes sci-fi highlight boxes, cursor reticles, trails, and floating captions to OverlayWindow.swift."""

    def __init__(self, path: Path = OVERLAY_FILE) -> None:
        self.path = path
        self.boxes: list[dict[str, Any]] = []
        self.trail: list[list[float]] = []
        self.caption: str = ""
        self.caption_pos: list[float] = [60, 80]
        self.status_pill: str = ""
        self.accent: str = "cyan"  # cyan | emerald | amber | red
        self.active: bool = True

    def _flush(self) -> None:
        payload = {
            "active": self.active,
            "ts": time.time(),
            "accent": self.accent,
            "caption": self.caption,
            "caption_pos": self.caption_pos,
            "status_pill": self.status_pill,
            "boxes": self.boxes,
            "trail": self.trail[-28:],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(self.path)

    def clear(self) -> None:
        self.boxes = []
        self.trail = []
        self.caption = ""
        self.status_pill = ""
        self._flush()

    def set_caption(self, text: str, x: float, y: float, accent: str = "cyan", status_pill: str = "") -> None:
        self.caption = text
        self.caption_pos = [round(x, 1), round(y, 1)]
        self.accent = accent
        if status_pill:
            self.status_pill = status_pill
        self._flush()

    def set_boxes(self, boxes: list[dict[str, Any]], caption: Optional[str] = None, caption_pos: Optional[tuple[float, float]] = None) -> None:
        """Each box: {x, y, w, h, label, color: cyan|emerald|amber|red} in Quartz top-left coordinates."""
        self.boxes = boxes
        if caption is not None:
            self.caption = caption
        if caption_pos is not None:
            self.caption_pos = [round(caption_pos[0], 1), round(caption_pos[1], 1)]
        self._flush()

    def add_box(self, x: float, y: float, w: float, h: float, label: str = "", color: str = "cyan") -> None:
        self.boxes.append({"x": round(x, 1), "y": round(y, 1), "w": round(w, 1), "h": round(h, 1), "label": label, "color": color})
        self._flush()

    def push_trail(self, x: float, y: float, accent: str = "cyan") -> None:
        self.accent = accent
        self.trail.append([round(x, 1), round(y, 1)])
        if len(self.trail) > 36:
            self.trail = self.trail[-28:]
        self._flush()

    def clear_trail(self) -> None:
        self.trail = []
        self._flush()

    def set_human_takeover(self, active: bool) -> None:
        self.status_pill = "YIELDED TO HUMAN · RESUME WHEN IDLE" if active else ""
        self.accent = "amber" if active else "cyan"
        self._flush()

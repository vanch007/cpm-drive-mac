"""Persistent SQLite-backed task & reminder scheduler (v4.0).

Loads enabled jobs from `MemoryStore.schedules`, checks every 1.0s, and fires:
  - `reminder`: ProactiveFeedbackEvent + WS `schedule_fired` broadcast
  - `task`: Delegates to `AgentBus.delegate("new", ...)`
Supports one-shot (`fire_at` / `delay_s`) and recurring (`interval_s >= 30.0`) schedules.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from .agent_bus import AgentBus
from .memory_store import MemoryStore
from .proactive import ProactiveFeedbackEvent, ProactiveFeedbackKind

ProactiveEmitter = Callable[[ProactiveFeedbackEvent], None]
BroadcastFn = Callable[[dict[str, Any]], None]


class TaskScheduler:
    """Lightweight daemon scheduler backed by `MemoryStore`."""

    def __init__(
        self,
        memory: MemoryStore,
        agent_bus: Optional[AgentBus] = None,
        emit_proactive: Optional[ProactiveEmitter] = None,
        on_broadcast: Optional[BroadcastFn] = None,
        poll_interval_s: float = 1.0,
    ) -> None:
        self.memory = memory
        self.agent_bus = agent_bus
        self._emit_proactive = emit_proactive or (lambda _ev: None)
        self._on_broadcast = on_broadcast or (lambda _msg: None)
        self.poll_interval_s = max(0.05, float(poll_interval_s))

        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._fired_count = 0
        self._seq = 0

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def add_schedule(
        self,
        kind: str,
        text: str,
        delay_s: float = 0.0,
        fire_at: float = 0.0,
        interval_s: float = 0.0,
        mode: str = "planner",
    ) -> dict[str, Any]:
        clean_kind = str(kind or "reminder").strip().lower()
        if clean_kind not in ("reminder", "task"):
            return {"ok": False, "error": f"Unsupported schedule kind '{clean_kind}' (use reminder/task)."}
        clean_text = str(text or "").strip()
        if not clean_text:
            return {"ok": False, "error": "Schedule text/goal is empty."}
        now = time.time()
        target_ts = float(fire_at) if fire_at > 0 else (now + max(0.0, float(delay_s or 0.0)))
        if float(interval_s or 0.0) > 0 and float(interval_s) < 30.0:
            interval_s = 30.0
        payload = {"text": clean_text, "mode": mode} if clean_kind == "task" else {"text": clean_text}
        return self.memory.add_schedule(
            kind=clean_kind,
            payload=payload,
            fire_at=target_ts,
            interval_s=float(interval_s or 0.0),
        )

    def remove_schedule(self, schedule_id: str) -> dict[str, Any]:
        removed = self.memory.remove_schedule(schedule_id)
        return {"ok": removed, "id": schedule_id}

    def list_schedules(self) -> list[dict[str, Any]]:
        return self.memory.list_schedules(enabled_only=False)

    def tick_once(self, now: Optional[float] = None) -> int:
        """Fire all currently due enabled schedules once (useful for deterministic tests)."""
        ts = time.time() if now is None else float(now)
        due = [s for s in self.memory.list_schedules(enabled_only=True) if float(s["fire_at"]) <= ts]
        fired = 0
        for item in due:
            sid = str(item["id"])
            kind = str(item["kind"])
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            text = str(payload.get("text") or "").strip()
            interval = float(item.get("interval_s") or 0.0)
            next_ts = (ts + interval) if interval >= 30.0 else 0.0
            self.memory.mark_schedule_fired(sid, fired_at=ts, next_fire_at=next_ts)
            fired += 1
            with self._lock:
                self._fired_count += 1
            if kind == "task" and self.agent_bus is not None and text:
                self.agent_bus.delegate("new", goal=text, mode=str(payload.get("mode") or "planner"))
            else:
                self._emit_proactive(
                    ProactiveFeedbackEvent(
                        task_id=f"sch_{sid}",
                        revision=0,
                        seq=self._next_seq(),
                        kind=ProactiveFeedbackKind.stage_completed,
                        fact_summary=f"Scheduled reminder: {text[:180]}",
                    )
                )
            self._on_broadcast({"type": "schedule_fired", "id": sid, "kind": kind, "text": text[:160]})
        return fired

    def _loop(self) -> None:
        while not self._stop_ev.is_set():
            try:
                self.tick_once()
            except Exception:
                pass
            self._stop_ev.wait(timeout=self.poll_interval_s)

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_ev.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t and t.is_alive():
            t.join(timeout=2.0)

    def status(self) -> dict[str, Any]:
        active = self.memory.list_schedules(enabled_only=True)
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "enabled_count": len(active),
            "fired_count": self._fired_count,
            "schedules": active[:10],
        }

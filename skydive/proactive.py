"""Proactive `input.standalone_event` feedback coordinator (CPM-DIVE pattern)."""
from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional


class ProactiveFeedbackKind(str, Enum):
    """Event priority tiers controlling silence, coalescing, and dedup."""

    routine_ui = "routine_ui"
    stage_completed = "stage_completed"
    file_conflict = "file_conflict"
    verified_terminal = "verified_terminal"
    visual_degraded = "visual_degraded"


@dataclass
class ProactiveFeedbackEvent:
    """Sanitized event payload pushed into MiniCPM-o 5.5 via `input.standalone_event`."""

    task_id: str
    revision: int
    seq: int
    kind: ProactiveFeedbackKind
    fact_summary: str
    missing_evidence: str = ""
    bound_target: str = ""
    bound_action: str = ""

    @property
    def event_id(self) -> str:
        return f"{self.task_id}:r{self.revision}:s{self.seq}"

    def to_wire_content(self) -> str:
        """Compact sanitized summary suitable for MiniCPM-o 5.5 <standalone_event>."""
        parts = [f"[{self.kind.value}]", self.fact_summary.strip()[:260]]
        if self.missing_evidence:
            parts.append(f"(missing: {self.missing_evidence.strip()[:80]})")
        if self.bound_target:
            parts.append(f"target={self.bound_target.strip()[:60]}")
        if self.bound_action:
            parts.append(f"action={self.bound_action.strip()[:40]}")
        return " ".join(p for p in parts if p)


@dataclass
class ProactiveDeliveryState:
    """Tracks distinct delivery states without conflating server ack with user confirmation."""

    event_id: str
    task_id: str
    revision: int
    seq: int
    kind: ProactiveFeedbackKind
    sent: bool = False
    consumption_status: str = "unknown"  # "unknown" | "consumed" | "rejected"
    spoken: bool = False
    spoken_interrupted: bool = False
    user_confirmed: bool = False


class ProactiveFeedbackCoordinator:
    """Thread-safe deduplication, coalescing, deferral, and receipt tracking for proactive voice."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen_ids: set[str] = set()
        self._terminal_revisions: set[tuple[str, int]] = set()
        self._conflict_keys: set[tuple[str, int, str, str]] = set()
        self._states: dict[str, ProactiveDeliveryState] = {}
        self._deferred: list[ProactiveFeedbackEvent] = []
        self._unmatched_acks: int = 0
        self._latest_spoken_id: Optional[str] = None

    def _register_state(self, event: ProactiveFeedbackEvent) -> None:
        self._states[event.event_id] = ProactiveDeliveryState(
            event_id=event.event_id,
            task_id=event.task_id,
            revision=event.revision,
            seq=event.seq,
            kind=event.kind,
        )

    def _coalesce_into_deferred(self, event: ProactiveFeedbackEvent) -> None:
        if event.kind == ProactiveFeedbackKind.stage_completed:
            key = (event.task_id, event.revision)
            self._deferred = [
                ev
                for ev in self._deferred
                if not (
                    ev.kind == ProactiveFeedbackKind.stage_completed
                    and (ev.task_id, ev.revision) == key
                )
            ]
        self._deferred.append(event)

    def enqueue(
        self,
        event: ProactiveFeedbackEvent,
        user_speaking: bool = False,
    ) -> tuple[str, Optional[ProactiveFeedbackEvent]]:
        """Decide whether to drop, defer (coalescing stage updates), or send immediately."""
        if event.kind == ProactiveFeedbackKind.routine_ui:
            return ("drop", None)

        eid = event.event_id
        with self._lock:
            if eid in self._seen_ids:
                return ("drop", None)

            if event.kind == ProactiveFeedbackKind.verified_terminal:
                term_key = (event.task_id, event.revision)
                if term_key in self._terminal_revisions:
                    return ("drop", None)
                self._terminal_revisions.add(term_key)

            if event.kind == ProactiveFeedbackKind.file_conflict:
                ck = (event.task_id, event.revision, event.bound_target, event.bound_action)
                if ck in self._conflict_keys:
                    return ("drop", None)
                self._conflict_keys.add(ck)

            self._seen_ids.add(eid)
            if user_speaking:
                self._coalesce_into_deferred(event)
                return ("defer", None)

            self._register_state(event)
            return ("send_now", event)

    def flush_deferred(self, user_speaking: bool = False) -> list[ProactiveFeedbackEvent]:
        """Drain deferred events once user stops speaking, keeping latest stage_completed per revision."""
        if user_speaking:
            return []
        with self._lock:
            if not self._deferred:
                return []
            # Keep only the latest stage_completed per (task_id, revision).
            latest_stage_idx: dict[tuple[str, int], int] = {}
            for idx, ev in enumerate(self._deferred):
                if ev.kind == ProactiveFeedbackKind.stage_completed:
                    latest_stage_idx[(ev.task_id, ev.revision)] = idx
            out: list[ProactiveFeedbackEvent] = []
            for idx, ev in enumerate(self._deferred):
                if ev.kind == ProactiveFeedbackKind.stage_completed:
                    if latest_stage_idx[(ev.task_id, ev.revision)] != idx:
                        continue
                self._register_state(ev)
                out.append(ev)
            self._deferred.clear()
            return out

    def mark_sent(self, event_id: str) -> None:
        with self._lock:
            st = self._states.get(event_id)
            if st is not None:
                st.sent = True

    def mark_consumed(self, event_id: str) -> bool:
        with self._lock:
            st = self._states.get(event_id)
            if st is None:
                self._unmatched_acks += 1
                return False
            st.consumption_status = "consumed"
            return True

    def mark_rejected(self, event_id: str) -> None:
        with self._lock:
            st = self._states.get(event_id)
            if st is not None:
                st.consumption_status = "rejected"

    def mark_spoken(self, event_id: str) -> None:
        with self._lock:
            st = self._states.get(event_id)
            if st is not None:
                st.spoken = True
                self._latest_spoken_id = event_id

    def mark_latest_spoken_interrupted(self) -> None:
        with self._lock:
            if self._latest_spoken_id and self._latest_spoken_id in self._states:
                self._states[self._latest_spoken_id].spoken_interrupted = True

    def mark_user_confirmed(self, event_id: str) -> None:
        with self._lock:
            st = self._states.get(event_id)
            if st is not None:
                st.user_confirmed = True

    def reset(self) -> None:
        with self._lock:
            self._seen_ids.clear()
            self._terminal_revisions.clear()
            self._conflict_keys.clear()
            self._states.clear()
            self._deferred.clear()
            self._unmatched_acks = 0
            self._latest_spoken_id = None

    def summary(self) -> dict[str, Any]:
        with self._lock:
            sent = sum(1 for s in self._states.values() if s.sent)
            consumed = sum(1 for s in self._states.values() if s.consumption_status == "consumed")
            rejected = sum(1 for s in self._states.values() if s.consumption_status == "rejected")
            pending = sum(
                1 for s in self._states.values() if s.sent and s.consumption_status == "unknown"
            )
            return {
                "sent": sent,
                "consumed": consumed,
                "rejected": rejected,
                "pending": pending,
                "deferred": len(self._deferred),
                "unmatched_acks": self._unmatched_acks,
            }

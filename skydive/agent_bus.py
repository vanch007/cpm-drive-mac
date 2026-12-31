"""Multi-task AgentBus + CycleDetector + spoken clarification questions (v4.0).

Inspired by OpenBMB/CPM-o-Desktop's decoupled Foreground <-> Message Bus <-> Background
architecture, allowing up to `max_parallel` concurrent tasks with queuing, follow-ups,
pause/resume/cancel/skip/drop/front, and replay-loop detection.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .proactive import ProactiveFeedbackEvent, ProactiveFeedbackKind

TaskExecutor = Callable[["BusTask", "AgentBus"], dict[str, Any]]
ProactiveEmitter = Callable[[ProactiveFeedbackEvent], None]
BroadcastFn = Callable[[dict[str, Any]], None]
HistoryRecorder = Callable[["BusTask"], None]


class CycleDetector:
    """Detect repeated tool+args loops or alternating A->B->A->B replay patterns."""

    def __init__(self, window: int = 12, max_repeats: int = 3) -> None:
        self.window = max(4, int(window))
        self.max_repeats = max(2, int(max_repeats))
        self._recent: deque[str] = deque(maxlen=self.window)

    @staticmethod
    def fingerprint(tool_name: str, args: dict[str, Any]) -> str:
        raw = json.dumps({"tool": tool_name, "args": args}, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:12]

    def record_and_check(self, tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        fp = self.fingerprint(tool_name, args)
        self._recent.append(fp)
        cnt = Counter(self._recent)[fp]
        if cnt >= self.max_repeats:
            return True, f"Cycle detected: '{tool_name}' repeated {cnt} times within last {len(self._recent)} steps."
        # Alternating 2-step cycle: A, B, A, B
        if len(self._recent) >= 4:
            a1, b1, a2, b2 = list(self._recent)[-4:]
            if a1 == a2 and b1 == b2 and a1 != b1:
                return True, f"Alternating 2-step replay cycle detected ending with '{tool_name}'."
        return False, ""

    def reset(self) -> None:
        self._recent.clear()


@dataclass
class BusQuestion:
    question_id: str
    task_id: str
    text: str
    options: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    answer: str = ""
    answered: bool = False
    event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "task_id": self.task_id,
            "text": self.text,
            "options": list(self.options),
            "created_at": round(self.created_at, 2),
            "answered": self.answered,
        }


@dataclass
class BusTask:
    task_id: str
    goal: str
    mode: str = "planner"  # "planner" | "coding"
    app_hint: str = ""
    max_steps: int = 6
    priority: int = 0
    generation: int = 0
    workdir: str = ""
    use_worktree: bool = True
    status: str = "queued"  # queued | running | paused | waiting_answer | completed | cancelled | failed
    step: int = 0
    summary: str = ""
    error: str = ""
    follow_ups: deque[str] = field(default_factory=deque)
    cancel_ev: threading.Event = field(default_factory=threading.Event, repr=False)
    pause_ev: threading.Event = field(default_factory=threading.Event, repr=False)
    created_at: float = field(default_factory=time.time)
    started_at: float = 0.0
    finished_at: float = 0.0
    result: dict[str, Any] = field(default_factory=dict)
    last_viewport_b64: str = ""
    last_viewport_app: str = ""
    last_viewport_action: str = ""
    last_viewport_ts: float = 0.0
    step_log: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        # pause_ev is SET when allowed to run, CLEAR when paused.
        self.pause_ev.set()

    def pop_follow_ups(self) -> list[str]:
        items: list[str] = []
        while self.follow_ups:
            items.append(self.follow_ups.popleft())
        return items

    def to_dict(self, include_viewport: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "task_id": self.task_id,
            "goal": self.goal[:160],
            "mode": self.mode,
            "app_hint": self.app_hint,
            "max_steps": self.max_steps,
            "status": self.status,
            "step": self.step,
            "summary": self.summary[:220],
            "error": self.error[:180],
            "follow_ups": len(self.follow_ups),
            "created_at": round(self.created_at, 2),
            "started_at": round(self.started_at, 2),
            "finished_at": round(self.finished_at, 2),
            "total_ms": round((self.finished_at - self.started_at) * 1000.0, 1)
            if self.started_at and self.finished_at
            else 0.0,
            "has_viewport": bool(self.last_viewport_b64),
            "last_viewport_app": self.last_viewport_app,
            "last_viewport_action": self.last_viewport_action,
            "last_viewport_ts": round(self.last_viewport_ts, 2),
            "step_log": list(self.step_log[-10:]),
        }
        if include_viewport:
            out["last_viewport_b64"] = self.last_viewport_b64
        return out


class AgentBus:
    """Async multi-task bus with bounded parallelism, queuing, control verbs & Q&A."""

    def __init__(
        self,
        executor: TaskExecutor,
        emit_proactive: Optional[ProactiveEmitter] = None,
        on_broadcast: Optional[BroadcastFn] = None,
        on_history: Optional[HistoryRecorder] = None,
        max_parallel: int = 2,
    ) -> None:
        self._executor = executor
        self._emit_proactive = emit_proactive or (lambda _ev: None)
        self._on_broadcast = on_broadcast or (lambda _msg: None)
        self._on_history = on_history or (lambda _task: None)
        self.max_parallel = max(1, min(4, int(max_parallel or 2)))

        self._lock = threading.RLock()
        self._active: dict[str, BusTask] = {}
        self._queue: deque[BusTask] = deque()
        self._recent: deque[dict[str, Any]] = deque(maxlen=16)
        self._pending_question: Optional[BusQuestion] = None
        self._seq = 0

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def has_pending_question(self) -> bool:
        with self._lock:
            return self._pending_question is not None and not self._pending_question.answered

    def get_pending_question(self) -> Optional[dict[str, Any]]:
        with self._lock:
            q = self._pending_question
            return q.to_dict() if (q and not q.answered) else None

    def _resolve_task_locked(self, task_id: str = "") -> Optional[BusTask]:
        if task_id:
            if task_id in self._active:
                return self._active[task_id]
            for t in self._queue:
                if t.task_id == task_id:
                    return t
            return None
        if self._active:
            # Prefer most recently started active task.
            return list(self._active.values())[-1]
        if self._queue:
            return self._queue[0]
        return None

    def delegate(
        self,
        action: str,
        goal: str = "",
        task_id: str = "",
        mode: str = "planner",
        app_hint: str = "",
        max_steps: int = 6,
        answer: str = "",
        generation: int = 0,
        workdir: str = "",
        use_worktree: bool = True,
    ) -> dict[str, Any]:
        act = str(action or "new").strip().lower()
        clean_goal = str(goal or "").strip()
        clean_mode = "coding" if str(mode or "").strip().lower() == "coding" else "planner"

        if act == "status":
            return {"ok": True, **self.status()}

        if act == "progress":
            with self._lock:
                t = self._resolve_task_locked(task_id)
                if not t:
                    return {"ok": True, "status": "idle", "detail": "No active or queued tasks."}
                return {"ok": True, "task": t.to_dict()}

        if act == "answer":
            return self.answer_question(answer or clean_goal, question_id=task_id)

        if act == "follow_up":
            if not clean_goal:
                return {"ok": False, "error": "Empty follow_up text."}
            with self._lock:
                t = self._resolve_task_locked(task_id)
                if not t:
                    return self.delegate("new", goal=clean_goal, mode=clean_mode, app_hint=app_hint, max_steps=max_steps, generation=generation)
                t.follow_ups.append(clean_goal)
                tid = t.task_id
            self._on_broadcast({"type": "bus_event", "action": "follow_up", "task_id": tid, "text": clean_goal[:120]})
            return {"ok": True, "action": "follow_up", "task_id": tid, "detail": f"Injected follow-up into {tid}."}

        if act == "pause":
            with self._lock:
                t = self._resolve_task_locked(task_id)
                if not t:
                    return {"ok": False, "error": "No active task to pause."}
                t.pause_ev.clear()
                t.status = "paused"
                tid = t.task_id
            self._on_broadcast({"type": "bus_event", "action": "pause", "task_id": tid})
            return {"ok": True, "action": "pause", "task_id": tid, "detail": f"Paused {tid}."}

        if act == "resume":
            with self._lock:
                t = self._resolve_task_locked(task_id)
                if not t:
                    return {"ok": False, "error": "No paused task to resume."}
                t.pause_ev.set()
                t.status = "running"
                tid = t.task_id
            self._on_broadcast({"type": "bus_event", "action": "resume", "task_id": tid})
            return {"ok": True, "action": "resume", "task_id": tid, "detail": f"Resumed {tid}."}

        if act in ("cancel", "skip"):
            if not task_id and act == "cancel":
                cnt = self.cancel_all("Cancelled via bus")
                return {"ok": True, "action": "cancel", "cancelled": cnt, "detail": f"Cancelled {cnt} task(s)."}
            with self._lock:
                t = self._resolve_task_locked(task_id)
                if not t:
                    return {"ok": False, "error": "No matching task to cancel."}
                tid = t.task_id
                if tid in self._active:
                    t.cancel_ev.set()
                    t.pause_ev.set()
                    t.status = "cancelled"
                    self._release_question_for_task_locked(tid)
                else:
                    self._queue = deque(x for x in self._queue if x.task_id != tid)
                    t.status = "cancelled"
                    t.finished_at = time.time()
                    self._recent.appendleft(t.to_dict())
            self._on_broadcast({"type": "bus_event", "action": act, "task_id": tid})
            return {"ok": True, "action": act, "task_id": tid, "detail": f"Cancelled {tid}."}

        if act == "drop":
            with self._lock:
                if not self._queue:
                    return {"ok": False, "error": "Queue is empty."}
                target = None
                if task_id:
                    new_q: deque[BusTask] = deque()
                    for item in self._queue:
                        if item.task_id == task_id and target is None:
                            target = item
                        else:
                            new_q.append(item)
                    self._queue = new_q
                else:
                    target = self._queue.pop()
                if not target:
                    return {"ok": False, "error": f"Queued task '{task_id}' not found."}
                target.status = "cancelled"
                target.finished_at = time.time()
                self._recent.appendleft(target.to_dict())
                tid = target.task_id
            return {"ok": True, "action": "drop", "task_id": tid, "detail": f"Dropped queued task {tid}."}

        if act == "front":
            with self._lock:
                if not self._queue:
                    return {"ok": False, "error": "Queue is empty."}
                if task_id:
                    found = None
                    rest: deque[BusTask] = deque()
                    for item in self._queue:
                        if item.task_id == task_id and found is None:
                            found = item
                        else:
                            rest.append(item)
                    if not found:
                        return {"ok": False, "error": f"Queued task '{task_id}' not found."}
                    found.priority += 1
                    rest.appendleft(found)
                    self._queue = rest
                    tid = found.task_id
                else:
                    item = self._queue.pop()
                    item.priority += 1
                    self._queue.appendleft(item)
                    tid = item.task_id
            return {"ok": True, "action": "front", "task_id": tid, "detail": f"Promoted {tid} to front."}

        if act == "replace":
            if not clean_goal:
                return {"ok": False, "error": "Empty replacement goal."}
            self.cancel_all("Replaced by new task")
            act = "new"

        if act in ("new", "also"):
            if not clean_goal:
                return {"ok": False, "error": "Empty task goal."}
            new_task = BusTask(
                task_id=f"bus_{uuid.uuid4().hex[:8]}",
                goal=clean_goal,
                mode=clean_mode,
                app_hint=app_hint,
                max_steps=max(1, min(12, int(max_steps or 6))),
                generation=generation,
                workdir=workdir,
                use_worktree=use_worktree,
            )
            with self._lock:
                self._queue.append(new_task)
                self._dispatch_locked()
                st = new_task.status
                active_n = len(self._active)
                queued_n = len(self._queue)
            self._on_broadcast({"type": "bus_event", "action": act, "task": new_task.to_dict()})
            return {
                "ok": True,
                "action": act,
                "task_id": new_task.task_id,
                "status": st,
                "active": active_n,
                "queued": queued_n,
                "detail": f"Task {new_task.task_id} {st} (mode={clean_mode}, active={active_n}, queued={queued_n}).",
            }

        return {"ok": False, "error": f"Unknown AgentBus action '{act}'."}

    def _release_question_for_task_locked(self, task_id: str) -> None:
        q = self._pending_question
        if q and q.task_id == task_id and not q.answered:
            q.answered = True
            q.answer = ""
            q.event.set()
            self._pending_question = None

    def _dispatch_locked(self) -> None:
        while len(self._active) < self.max_parallel and self._queue:
            task = self._queue.popleft()
            task.status = "running"
            task.started_at = time.time()
            self._active[task.task_id] = task
            t = threading.Thread(target=self._run_worker, args=(task,), daemon=True)
            t.start()

    def _run_worker(self, task: BusTask) -> None:
        try:
            res = self._executor(task, self)
            task.result = dict(res or {})
            if task.cancel_ev.is_set() or res.get("status") == "cancelled":
                task.status = "cancelled"
            elif res.get("ok"):
                task.status = "completed"
            else:
                task.status = str(res.get("status") or "failed")
            task.summary = str(res.get("final_reply") or res.get("summary") or res.get("detail") or task.status)[:260]
            task.error = str(res.get("error") or "")[:180]
        except Exception as exc:
            task.status = "failed"
            task.error = f"{type(exc).__name__}: {exc}"
            task.summary = task.error[:220]
        finally:
            task.finished_at = time.time()
            with self._lock:
                self._release_question_for_task_locked(task.task_id)
                self._active.pop(task.task_id, None)
                self._recent.appendleft(task.to_dict())
                self._dispatch_locked()
            try:
                self._on_history(task)
            except Exception:
                pass
            self._on_broadcast({"type": "bus_done", **task.to_dict()})

    def ask_question(
        self,
        task_id: str,
        text: str,
        options: Optional[list[str]] = None,
        timeout_s: float = 90.0,
    ) -> str:
        """Pause a background task to ask the user a spoken/HUD clarification question."""
        clean_q = str(text or "").strip()[:240]
        if not clean_q:
            return ""
        q = BusQuestion(
            question_id=f"q_{uuid.uuid4().hex[:8]}",
            task_id=task_id,
            text=clean_q,
            options=[str(o)[:60] for o in (options or [])[:4]],
        )
        with self._lock:
            task = self._active.get(task_id)
            if not task or task.cancel_ev.is_set():
                return ""
            # Replace any stale unanswered question on the same task.
            if self._pending_question and not self._pending_question.answered:
                self._pending_question.event.set()
            self._pending_question = q
            task.status = "waiting_answer"
        self._on_broadcast({"type": "bus_question", **q.to_dict()})
        self._emit_proactive(
            ProactiveFeedbackEvent(
                task_id=task_id,
                revision=task.generation if task else 0,
                seq=self._next_seq(),
                kind=ProactiveFeedbackKind.file_conflict,
                fact_summary=f"Clarification needed for task {task_id}: {clean_q}",
            )
        )
        q.event.wait(timeout=max(1.0, float(timeout_s)))
        with self._lock:
            if self._pending_question is q:
                self._pending_question = None
            t = self._active.get(task_id)
            if t and t.status == "waiting_answer" and not t.cancel_ev.is_set():
                t.status = "running"
        return q.answer

    def answer_question(self, answer: str, question_id: str = "") -> dict[str, Any]:
        clean = str(answer or "").strip()
        with self._lock:
            q = self._pending_question
            if not q or q.answered:
                return {"ok": False, "error": "No pending question."}
            if question_id and q.question_id != question_id and q.task_id != question_id:
                return {"ok": False, "error": f"Question ID mismatch (expected {q.question_id})."}
            q.answer = clean
            q.answered = True
            q.event.set()
            self._pending_question = None
            t = self._active.get(q.task_id)
            if t and t.status == "waiting_answer":
                t.status = "running"
        self._on_broadcast({"type": "bus_question_cleared", "question_id": q.question_id})
        return {"ok": True, "question_id": q.question_id, "task_id": q.task_id, "answer": clean}

    def update_viewport(
        self,
        task_id: str,
        image_b64: str,
        app_name: str = "",
        action_desc: str = "",
        step: int = 0,
        ok: bool = True,
    ) -> bool:
        """Attach a Vault-redacted <=360px preview thumbnail and step log entry to a background task."""
        from .safety import is_vault_app, is_vault_url_or_title

        if app_name and (is_vault_app(app_name) or is_vault_url_or_title("", app_name)):
            return False
        now = time.time()
        payload = {
            "task_id": task_id,
            "app": app_name[:80],
            "action": action_desc[:120],
            "step": int(step),
            "ok": bool(ok),
            "ts": round(now, 2),
            "image_b64": image_b64,
        }
        with self._lock:
            t = self._active.get(task_id)
            if not t:
                return False
            if image_b64:
                t.last_viewport_b64 = image_b64
                t.last_viewport_app = app_name[:80]
                t.last_viewport_action = action_desc[:120]
                t.last_viewport_ts = now
            if action_desc:
                t.step_log.append(
                    {"step": int(step), "action": action_desc[:120], "app": app_name[:60], "ok": bool(ok), "ts": round(now, 2)}
                )
                if len(t.step_log) > 20:
                    del t.step_log[:-20]
            self._last_viewport = payload
        self._on_broadcast({"type": "bus_viewport", **payload})
        return True

    def latest_viewport(self) -> dict[str, Any]:
        with self._lock:
            for t in self._active.values():
                if t.last_viewport_b64:
                    return {
                        "ok": True,
                        "task_id": t.task_id,
                        "status": t.status,
                        "step": t.step,
                        "app": t.last_viewport_app,
                        "action": t.last_viewport_action,
                        "ts": round(t.last_viewport_ts, 2),
                        "image_b64": t.last_viewport_b64,
                        "step_log": list(t.step_log[-10:]),
                    }
            cached = getattr(self, "_last_viewport", None)
            if isinstance(cached, dict) and cached.get("image_b64"):
                return {"ok": True, "status": "recent", **cached}
            return {"ok": True, "task_id": "", "status": "idle", "image_b64": "", "step_log": []}

    def cancel_all(self, reason: str = "Cancelled") -> int:
        with self._lock:
            count = len(self._active) + len(self._queue)
            for t in list(self._active.values()):
                t.cancel_ev.set()
                t.pause_ev.set()
                t.status = "cancelled"
                t.summary = reason[:160]
            while self._queue:
                qt = self._queue.popleft()
                qt.status = "cancelled"
                qt.summary = reason[:160]
                qt.finished_at = time.time()
                self._recent.appendleft(qt.to_dict())
            if self._pending_question:
                self._pending_question.answered = True
                self._pending_question.event.set()
                self._pending_question = None
        self._on_broadcast({"type": "bus_event", "action": "cancel_all", "cancelled": count})
        return count

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "max_parallel": self.max_parallel,
                "active": len(self._active),
                "queued": len(self._queue),
                "active_tasks": [t.to_dict() for t in self._active.values()],
                "queued_tasks": [t.to_dict() for t in self._queue],
                "recent_tasks": list(self._recent)[:8],
                "pending_question": self._pending_question.to_dict()
                if (self._pending_question and not self._pending_question.answered)
                else None,
            }

    def shutdown(self) -> None:
        self.cancel_all("AgentBus shutdown")

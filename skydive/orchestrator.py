"""MLXLocalSkydive v4.1 — Single-Core MiniCPM-o 5.5 Full-Duplex Orchestrator.

Upgrades integrated from CPM-DIVE architecture:
  - Decoupled single-slot AsyncFrameSlot (seq + TTL + frontmostApp fail-closed)
  - Proactive `input.standalone_event` feedback coordinator with consumed acks
  - Atomic `runGeneration` takeover + reconnect-persistent pause + directive routing
  - `suspectedBargeIn` write deferral + Dual-AX pre-write & lossless clipboard restore
  - Independent post-action completion verifier + external blocker (CAPTCHA/2FA) detection
  - Microsecond ScreenInstructionDetector + TaintTracker prompt-injection defense
  - 60s idle watchdog (protected while speaking/executing/confirming)
  - 120Hz CADisplayLink Session Comet cursor event broadcasts
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional


from fastapi import FastAPI, HTTPException, WebSocket

from .clipboard_ax import get_frontmost_identity
from .agent_bus import AgentBus, BusTask
from .config import BRIDGE_HOST, BRIDGE_PORT, SKYDIVE_DATA_DIR, EngineConfig
from .cua_bridge import CuaDriverBridge
from .injection_guard import TaintTracker, assess_screen_text, sanitize_untrusted_text
from .mcp_bridge import CodingAgentRunner, MCPClientBridge
from .media_context import MediaContextBuffer, transcribe_pcm_f32_omlx
from .memory_store import MemoryStore
from .minicpm_core import (
    SKYDIVE_FC_TOOLS,
    SKYDIVE_LEAN_TOOL_NAMES,
    FullDuplexSession,
    LlamaOmniManager,
    build_interpreter_prompt,
    normalize_interpreter_lang,
)
from .overlay import OverlayClient
from .planner_worker import BackgroundPlannerWorker, locate_visual_target, select_planner_model
from .proactive import (
    ProactiveFeedbackCoordinator,
    ProactiveFeedbackEvent,
    ProactiveFeedbackKind,
)
from .ptc_executor import ActionResult, PTCExecutor
from .reflex import match_reflex
from .scheduler import TaskScheduler
from .safety import (
    KillSwitch,
    PendingConfirmation,
    PermissionTier,
    SafetyViolation,
    ScreenBounds,
    TakeoverMonitor,
    ToolIdempotencyGuard,
    classify_action_tier,
    classify_realtime_directive,
    has_negative_send_constraint,
    is_vault_app,
    make_pending_confirmation,
)
from .screen_capture import (
    AsyncFrameSlot,
    IncrementalScreenCapture,
    get_logical_display_size,
    has_screen_recording_permission,
)
from .verifier import verify_action_outcome
from .web_search import fetch_web_page, web_search

_CUA_MUTATING_ACTIONS = {"click", "double_click", "right_click", "type", "key", "scroll", "drag"}
_VISUAL_DEPENDENT_TOOLS = {"click", "drag", "draw_path", "ax_click"}
_MUTATING_WRITE_TOOLS = {
    "type_text",
    "write_note",
    "write_file",
    "move_file",
    "delete_file",
    "send_mail",
    "compose_mail_draft",
    "ax_click",
    "click",
    "locate_and_click",
}
_READ_SURFACE_TOOLS = {
    "get_browser_page_text",
    "get_ax_elements",
    "read_clipboard",
    "get_media_transcript",
    "web_search",
    "fetch_web_page",
    "computer_use",
}
from .api_models import (  # noqa: F401
    BusAnswerRequest,
    BusDelegateRequest,
    ConfirmRequest,
    EcoModeRequest,
    InterpreterRequest,
    KillRequest,
    LeanModeRequest,
    MCPCallRequest,
    MCPServerCreateRequest,
    MemoryCreateRequest,
    OpenPermissionRequest,
    PauseRequest,
    PlannerRunRequest,
    ScheduleCreateRequest,
    TaskRequest,
)
from .api_routes import APP_VERSION, create_app as _create_app_impl
from .interpreter import (  # noqa: F401
    _INTERP_EXIT_RE,
    _INTERP_OVERLAP_BYTES,
    _SILENT_1S_B64,
    InterpreterMixin,
    _ClauseAccumulator,
    _apply_atempo_f32le,
    _choose_interp_tempo,
    _clean_interp_clause,
    _merge_overlap_text,
    _normalize_pcm_agc,
    _select_fresh_interp_clause,
)


class SkydiveV3Orchestrator(InterpreterMixin):
    """Single-core MiniCPM-o 5.5 v3.1 full-duplex orchestrator + WS/REST bridge."""

    def __init__(self, cfg: Optional[EngineConfig] = None, auto_start: bool = True) -> None:
        self.cfg = cfg or EngineConfig()
        disp = get_logical_display_size()
        self.kill_switch = KillSwitch(
            ScreenBounds(0, 0, disp.width, disp.height, self.cfg.screen_margin_px)
        )
        self.takeover = TakeoverMonitor()
        self.idempotency = ToolIdempotencyGuard(cooldown_s=self.cfg.tool_cooldown_s)
        self.capture = IncrementalScreenCapture(
            max_width=self.cfg.capture_max_width,
            dhash_threshold=self.cfg.dhash_threshold,
        )
        self.frame_slot = AsyncFrameSlot(self.capture)
        self.proactive = ProactiveFeedbackCoordinator()
        self.taint_tracker = TaintTracker()
        self.media_context = MediaContextBuffer()
        data_dir = Path(os.environ.get("SKYDIVE_DATA_DIR", str(SKYDIVE_DATA_DIR)))
        self.memory = MemoryStore(data_dir / "memory.db")
        self.mcp = MCPClientBridge(data_dir / "mcp_servers.json", taint_tracker=self.taint_tracker)
        self.coding_agent = CodingAgentRunner()
        self.cua = CuaDriverBridge()
        self.overlay = OverlayClient()
        self.planner = BackgroundPlannerWorker(
            cfg=self.cfg,
            cua=self.cua,
            tool_runner=self._execute_tool_sync,
            emit_proactive=self._emit_proactive_event_threadsafe,
            kill_switch=self.kill_switch,
            takeover=self.takeover,
            taint_tracker=self.taint_tracker,
            on_log=self._push_log,
            on_broadcast=self._broadcast_threadsafe,
            memory_store=self.memory,
            mcp_bridge=self.mcp,
        )
        self.agent_bus = AgentBus(
            executor=self._execute_bus_task,
            emit_proactive=self._emit_proactive_event_threadsafe,
            on_broadcast=self._broadcast_threadsafe,
            on_history=self._record_bus_task_history,
            max_parallel=self.cfg.bus_max_parallel,
        )
        # Hydrate recent task history from SQLite so Tasks History survives restarts.
        for row in reversed(self.memory.recent_tasks(limit=12)):
            self.agent_bus._recent.appendleft(
                {
                    "task_id": str(row.get("task_id") or ""),
                    "goal": str(row.get("goal") or "")[:160],
                    "mode": str(row.get("mode") or "planner"),
                    "app_hint": "",
                    "max_steps": 6,
                    "status": str(row.get("status") or "completed"),
                    "step": int(row.get("steps") or 0),
                    "summary": str(row.get("summary") or "")[:220],
                    "error": "",
                    "follow_ups": 0,
                    "created_at": round(float(row.get("created_at") or 0.0), 2),
                    "started_at": round(float(row.get("created_at") or 0.0), 2),
                    "finished_at": round(float(row.get("created_at") or 0.0), 2),
                    "total_ms": round(float(row.get("total_ms") or 0.0), 1),
                }
            )
        self.scheduler = TaskScheduler(
            memory=self.memory,
            agent_bus=self.agent_bus,
            emit_proactive=self._emit_proactive_event_threadsafe,
            on_broadcast=self._broadcast_threadsafe,
        )
        self.executor = PTCExecutor(
            self.kill_switch,
            on_trace=self._on_action_trace,
            takeover=self.takeover,
            on_comet=self._on_comet_event,
        )
        self.omni = LlamaOmniManager()

        self._lock = threading.Lock()
        self._trace: deque[dict[str, Any]] = deque(maxlen=60)
        self._state: str = "idle"
        self._duplex_mode: str = "LISTEN"
        self._decision_ms: float = 0.0
        self._commit_ms: float = 0.0
        self._live_caption: str = "Starting MiniCPM-o 5.5 full-duplex core…"
        self._last_user_text: str = ""
        self._last_ai_text: str = ""
        self._last_redacted_vaults: int = 0
        self._frame_seq: int = 0
        self._visual_stale: bool = False
        self._visual_degraded_notified: bool = False

        self._user_speaking: bool = False
        self._suspected_barge_in: bool = False
        self._suppress_routine_progress: bool = False
        self._active_tools: int = 0
        self._task_seq: int = 0
        self._last_activity_monotonic: float = time.monotonic()
        self._idle_sleeping: bool = False
        self._last_mic_rms: float = 0.0
        self._quiet_tail_frames: int = 0
        self._wake_frames_remaining: int = 0
        self._last_quiet_push_ts: float = 0.0
        self._quiet_frames_skipped_total: int = 0
        self._unit_timeline: deque[dict[str, Any]] = deque(maxlen=60)
        self._unit_beat_seq: int = 0
        self._user_voice_turn_seq: int = 0
        self._last_write_note_turn: int = -1
        self._last_write_note_ts: float = 0.0
        self._history: deque[dict[str, Any]] = deque(maxlen=200)
        self._history_path = Path("/tmp/skydive_history.jsonl")
        self._user_pcm_chunks: list[bytes] = []
        self._user_pcm_bytes: int = 0
        self._user_asr_inflight: bool = False
        self._user_asr_lock = threading.Lock()
        self._turn_ai_buf: str = ""
        self._unverified_streaks: dict[str, int] = {}
        self._interpreter_mode: bool = False
        self._interpreter_lang: str = "en"
        self._interpreter_switching: bool = False
        self._interp_lock = threading.Lock()
        self._interp_pcm_chunks: list[bytes] = []
        self._interp_asr_inflight: bool = False
        self._interp_pending_clauses: deque[tuple[float, str]] = deque(maxlen=2)
        self._interp_clauses_translated: int = 0
        self._interp_clauses_dropped_stale: int = 0
        self._interp_asr_errors: int = 0
        self._interp_transcript: deque[dict[str, Any]] = deque(maxlen=500)
        self._interp_epoch: int = 0
        self._eco_throttled: bool = False
        self._eco_last_vision_ts: float = 0.0
        self._eco_frames_skipped: int = 0
        self._interp_latest_jpg_b64: str = ""
        self._interp_utt_pcm: list[bytes] = []
        self._interp_utt_text: list[str] = []
        self._interp_last_audio_ts: float = 0.0
        self._interp_clause_ev: Optional[asyncio.Event] = None
        self._interp_pump_task: Optional[asyncio.Task] = None
        self._interp_last_rate: float = 1.0
        self._interp_clause_acc = _ClauseAccumulator()
        self._interp_overlap_tail: bytes = b""
        self._interp_last_source_text: str = ""
        self._interp_last_dispatch_ts: float = 0.0
        self._interp_first_clause_done: bool = False
        self._active_interp_ws: Optional[WebSocket] = None
        self._asr_inflight: bool = False
        self._asr_lock = threading.Lock()
        self._sys_audio_running: bool = False
        self._sys_audio_error: str = ""
        self._sys_audio_callbacks: int = 0
        self._frames_streamed: int = 0
        self._live_sys_rms: float = 0.0

        self._pending_confirm: Optional[PendingConfirmation] = None
        self._confirm_event = threading.Event()
        self._clients: set[WebSocket] = set()
        self._clients_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None
        self._session: Optional[FullDuplexSession] = None
        self._active_audio_ws: Optional[WebSocket] = None
        self._screen_permission_ok: bool = has_screen_recording_permission()
        self._idle_watchdog_task: Optional[asyncio.Task] = None

        self.takeover.register_cancel_callback(self._on_generation_bump)

        if auto_start and self.cfg.omni_auto_start and os.environ.get("SKYDIVE_AUTO_WARM", "1") != "0":
            with self._lock:
                self._state = "booting"
            threading.Thread(target=self._boot_omni_worker, daemon=True).start()

    def _on_generation_bump(self, new_gen: int) -> None:
        self.planner.cancel(f"Generation bumped to {new_gen}")
        self.agent_bus.cancel_all(f"Generation bumped to {new_gen}")
        with self._lock:
            if self._pending_confirm and self._pending_confirm.decision is None:
                self._pending_confirm.decision = "denied"
                self._confirm_event.set()
            if self._state == "executing":
                self._state = "idle"
        self._broadcast_threadsafe(
            {"type": "duplex_state", "mode": "LISTEN", "generation": new_gen, "paused": self.takeover.paused}
        )

    def _on_comet_event(self, ev: dict[str, Any]) -> None:
        self._broadcast_threadsafe({"type": "comet_action", **ev})

    def _boot_omni_worker(self) -> None:
        st = self.omni.start()
        ok = bool(st.get("ready"))
        with self._lock:
            self._state = "idle"
            self._live_caption = (
                "MiniCPM-o 5.5 live — speak naturally (EN/中文)"
                if ok
                else f"MiniCPM-o 5.5 failed: {st.get('error', '')[:80]}"
            )
        self._push_log(
            "minicpm_core",
            f"resident Q4_K_M ready ({st.get('init_ms', 0):.0f}ms)" if ok else st.get("error", "failed"),
            ok=ok,
            ms=float(st.get("init_ms", 0.0)),
        )
        self._broadcast_threadsafe({"type": "state", "omni_ready": ok, "caption": self._live_caption})

    def _on_action_trace(self, res: ActionResult) -> None:
        with self._lock:
            self._trace.appendleft(
                {
                    "ts": round(time.time(), 2),
                    "action": res.action,
                    "ok": res.ok,
                    "ms": round(res.elapsed_ms, 1),
                    "detail": res.detail,
                }
            )

    def _push_log(self, action: str, detail: str, ok: bool = True, ms: float = 0.0) -> None:
        with self._lock:
            self._trace.appendleft(
                {"ts": round(time.time(), 2), "action": action, "ok": ok, "ms": round(ms, 1), "detail": detail}
            )

    def _record_unit_beat(
        self,
        lane: str,
        decision_ms: float = 0.0,
        commit_ms: float = 0.0,
        interrupted: bool = False,
        quiet_skipped: bool = False,
        tool_name: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            self._unit_beat_seq += 1
            beat = {
                "unit_index": self._unit_beat_seq,
                "ts": round(time.time(), 3),
                "lane": lane,
                "decision_ms": round(float(decision_ms or 0.0), 1),
                "commit_ms": round(float(commit_ms or 0.0), 1),
                "interrupted": bool(interrupted),
                "quiet_skipped": bool(quiet_skipped),
                "tool_name": str(tool_name or "")[:40],
            }
            self._unit_timeline.append(beat)
        self._broadcast_threadsafe({"type": "unit_beat", **beat})
        return beat

    def _record_history(self, kind: str, data: dict[str, Any]) -> None:
        entry = {"ts": round(time.time(), 2), "kind": kind, **data}
        with self._lock:
            self._history.append(entry)
        try:
            with open(self._history_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def get_history(self, limit: int = 50) -> list[dict[str, Any]]:
        n = max(1, min(200, int(limit or 50)))
        with self._lock:
            return list(self._history)[-n:]

    @staticmethod
    def _sanitize_args_for_log(args: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in (args or {}).items():
            if str(k).startswith("_"):
                continue
            if isinstance(v, str) and len(v) > 200:
                out[k] = v[:120] + f"...({len(v)} chars)"
            else:
                out[k] = v
        return out

    def _schedule_user_voice_asr(self) -> None:
        with self._user_asr_lock:
            if not self._user_pcm_chunks or self._user_asr_inflight:
                return
            raw = b"".join(self._user_pcm_chunks)
            self._user_pcm_chunks.clear()
            self._user_pcm_bytes = 0
            if len(raw) < 12800:  # <0.2s @ 16kHz float32
                return
            self._user_asr_inflight = True
        pcm_b64 = base64.b64encode(raw).decode("ascii")

        def _worker() -> None:
            try:
                text = transcribe_pcm_f32_omlx(
                    pcm_b64,
                    base_url=self.cfg.omlx_base_url,
                    model=self.cfg.omlx_asr_model,
                ).strip()
                if text:
                    with self._lock:
                        self._last_user_text = text
                    self._record_history("user_voice", {"text": text})
                    if self._interpreter_mode and _INTERP_EXIT_RE.search(text):
                        loop = self._main_loop
                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(self.set_interpreter_mode(False), loop)
            finally:
                with self._user_asr_lock:
                    self._user_asr_inflight = False

        threading.Thread(target=_worker, daemon=True).start()

    async def _broadcast(self, payload: dict[str, Any]) -> None:
        async with self._clients_lock:
            dead: list[WebSocket] = []
            for ws in list(self._clients):
                try:
                    await ws.send_json(payload)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self._clients.discard(ws)

    def _broadcast_threadsafe(self, payload: dict[str, Any]) -> None:
        loop = self._main_loop
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(self._broadcast(payload), loop)

    def _emit_proactive_event_threadsafe(self, event: ProactiveFeedbackEvent) -> None:
        if (
            self._suppress_routine_progress
            and event.kind == ProactiveFeedbackKind.stage_completed
        ):
            return
        decision, payload = self.proactive.enqueue(event, user_speaking=self._user_speaking)
        if decision != "send_now" or payload is None:
            return
        loop = self._main_loop
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(self._dispatch_proactive_async(payload), loop)

    async def _dispatch_proactive_async(self, event: ProactiveFeedbackEvent) -> None:
        self._idle_sleeping = False
        self._last_activity_monotonic = time.monotonic()
        self._wake_frames_remaining = max(self._wake_frames_remaining, 3)
        sess = self._session
        if sess is None or not sess.connected:
            return
        ok = await sess.send_standalone_event(event.event_id, event.to_wire_content())
        if ok:
            self.proactive.mark_sent(event.event_id)

    async def _dispatch_text_to_duplex(self, goal: str) -> None:
        """Send a typed command into MiniCPM-o 5.5 via standalone_event and wake frames."""
        try:
            self._idle_sleeping = False
            self._last_activity_monotonic = time.monotonic()
            self._wake_frames_remaining = max(self._wake_frames_remaining, 4)
            sess = await self.ensure_session()
            seq = self._next_task_seq()
            await sess.send_standalone_event(f"text:{seq}", f"[USER_TEXT_COMMAND] {goal}")
            # If no live mic client is attached (e.g. browser-only view), pump up to 4 silent 1s units.
            if self._active_audio_ws is None and not self._interpreter_mode:
                saw_speak = False
                for _ in range(4):
                    if self.kill_switch.tripped or self.takeover.paused or not sess.connected:
                        break
                    jpg_b64 = self._get_decoupled_frame()
                    await sess.push_frame(_SILENT_1S_B64, jpg_b64)
                    try:
                        await asyncio.wait_for(sess._unit_committed_ev.wait(), timeout=8.0)
                    except asyncio.TimeoutError:
                        break
                    if sess._last_mode == "SPEAK":
                        saw_speak = True
                    elif saw_speak and sess._last_mode == "LISTEN":
                        break
        except Exception as exc:
            self._push_log("user_text", f"duplex dispatch failed: {exc}", ok=False, ms=0.0)

    async def _flush_deferred_proactive(self) -> None:
        events = self.proactive.flush_deferred(user_speaking=self._user_speaking)
        for ev in events:
            await self._dispatch_proactive_async(ev)

    def _record_bus_task_history(self, task: BusTask) -> None:
        total_ms = (
            (task.finished_at - task.started_at) * 1000.0
            if task.started_at and task.finished_at
            else 0.0
        )
        self.memory.record_task(
            task_id=task.task_id,
            goal=task.goal,
            mode=task.mode,
            status=task.status,
            summary=task.summary,
            steps=task.step,
            total_ms=total_ms,
        )
        self._record_history(
            "bus_task",
            {
                "task_id": task.task_id,
                "goal": task.goal[:120],
                "mode": task.mode,
                "status": task.status,
                "summary": task.summary[:220],
                "ms": round(total_ms, 1),
            },
        )
        self._broadcast_threadsafe(
            {
                "type": "bus_task",
                "task_id": task.task_id,
                "status": task.status,
                "summary": task.summary[:220],
            }
        )

    def _execute_bus_task(self, task: BusTask, bus: AgentBus) -> dict[str, Any]:
        if task.mode == "coding":
            workdir = task.workdir or str(Path.cwd())
            res = self.coding_agent.run(
                goal=task.goal,
                workspace=workdir,
                cancel_event=task.cancel_ev,
                use_worktree=task.use_worktree,
            )
            self._emit_proactive_event_threadsafe(
                ProactiveFeedbackEvent(
                    task_id=task.task_id,
                    revision=task.generation,
                    seq=self._next_task_seq(),
                    kind=ProactiveFeedbackKind.verified_terminal,
                    fact_summary=str(res.get("final_reply") or res.get("error") or res.get("status")),
                )
            )
            return res
        return self.planner.run_bus_task(task, bus)

    def _build_foreground_extra_context(self) -> str:
        parts: list[str] = []
        rollover = self.media_context.build_rollover_memory()
        if rollover:
            parts.append(rollover)
        mem_ctx = self.memory.build_foreground_profile(max_chars=900)
        if mem_ctx:
            parts.append(mem_ctx)
        return "\n\n".join(parts)

    def _next_task_seq(self) -> int:
        with self._lock:
            self._task_seq += 1
            return self._task_seq

    def _emit_capability_feedback(self, tool_name: str, reason: str, gen: int) -> None:
        self._emit_proactive_event_threadsafe(
            ProactiveFeedbackEvent(
                task_id=f"cap_{tool_name}_{self._next_task_seq()}",
                revision=gen,
                seq=self._next_task_seq(),
                kind=ProactiveFeedbackKind.verified_terminal,
                fact_summary=(
                    f"Action '{tool_name}' cannot proceed: {reason[:140]}. "
                    "Immediately inform the user concisely in speech and stop retrying."
                ),
            )
        )

    def eco_status(self) -> dict[str, Any]:
        throttled = bool(self.cfg.eco_mode and self._eco_throttled)
        return {
            "enabled": bool(self.cfg.eco_mode),
            "throttled": throttled,
            "idle_after_s": round(float(self.cfg.eco_idle_after_s), 1),
            "vision_interval_s": round(float(self.cfg.eco_vision_interval_s), 1),
            "effective_vision_fps": round(1.0 / max(1.0, self.cfg.eco_vision_interval_s), 2) if throttled else 1.0,
            "frames_skipped": int(self._eco_frames_skipped),
        }

    def _should_throttle_eco_vision(self, frame_rms: float = 0.0, now_mono: float | None = None) -> bool:
        """Drop live JPEG encoding from 1.0 FPS to 0.2 FPS while idle in Eco mode; instant wake on speech/tasks."""
        if not self.cfg.eco_mode:
            self._eco_throttled = False
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        busy = (
            self._user_speaking
            or frame_rms >= 0.008
            or self._active_tools > 0
            or self._duplex_mode == "SPEAK"
            or self._wake_frames_remaining > 0
            or self._interpreter_mode
            or self.agent_bus.status().get("active", 0) > 0
        )
        if busy:
            self._eco_throttled = False
            self._eco_last_vision_ts = now
            return False
        if (now - self._last_activity_monotonic) < self.cfg.eco_idle_after_s:
            self._eco_throttled = False
            self._eco_last_vision_ts = now
            return False
        self._eco_throttled = True
        if (now - self._eco_last_vision_ts) >= self.cfg.eco_vision_interval_s:
            self._eco_last_vision_ts = now
            return False
        self._eco_frames_skipped += 1
        return True

    def state_snapshot(self) -> dict[str, Any]:
        omni_st = self.omni.status()
        sess_st = (
            self._session.stats()
            if self._session
            else {
                "connected": False,
                "mode": "LISTEN",
                "decision_ms": 0.0,
                "commit_ms": 0.0,
                "units_sent": 0,
                "playback_generation": 0,
                "lean_tools": self.cfg.foreground_lean,
                "quiet_frames_skipped": self._quiet_frames_skipped_total,
                "standalone_events_sent": 0,
                "standalone_events_acked": 0,
            }
        )
        sess_st["quiet_frames_skipped"] = max(
            int(sess_st.get("quiet_frames_skipped", 0) or 0),
            self._quiet_frames_skipped_total,
        )
        with self._lock:
            eff_state = (
                "halted"
                if self.kill_switch.tripped
                else (
                    "paused"
                    if self.takeover.paused
                    else ("waiting_confirm" if self._pending_confirm else self._state)
                )
            )
            return {
                "version": APP_VERSION,
                "core_mode": "minicpm_duplex",
                "state": eff_state,
                "live_caption": self._live_caption,
                "duplex_mode": self._duplex_mode,
                "decision_ms": round(self._decision_ms, 1),
                "commit_ms": round(self._commit_ms, 1),
                "omni": omni_st,
                "session": sess_st,
                "last_user_text": self._last_user_text,
                "last_ai_text": self._last_ai_text,
                "redacted_vaults": self._last_redacted_vaults,
                "screen_permission_granted": self._screen_permission_ok,
                "visual_stale": self._visual_stale,
                "frame_seq": self._frame_seq,
                "idle_sleeping": self._idle_sleeping,
                "mic_rms": round(self._last_mic_rms, 5),
                "suspected_barge_in": self._suspected_barge_in,
                "active_audio_client": self._active_audio_ws is not None,
                "cua_driver": self.cua.status(),
                "web_search_ready": True,
                "planner": self.planner.status(),
                "agent_bus": self.agent_bus.status(),
                "memory": self.memory.status(),
                "mcp": self.mcp.status(),
                "scheduler": self.scheduler.status(),
                "coding_agents": self.coding_agent.status(),
                "interpreter": {
                    "enabled": self._interpreter_mode,
                    "target_language": self._interpreter_lang,
                    "clauses_translated": self._interp_clauses_translated,
                    "clauses_dropped_stale": self._interp_clauses_dropped_stale,
                    "asr_errors": self._interp_asr_errors,
                    "transcript_count": len(self._interp_transcript),
                    "pending_clauses": len(self._interp_pending_clauses),
                    "last_source_text": self._interp_last_source_text[:120],
                    "last_tempo": round(self._interp_last_rate, 2),
                },
                "eco": self.eco_status(),
                "takeover": self.takeover.status(),
                "idempotency": self.idempotency.status(),
                "proactive": self.proactive.summary(),
                "injection_guard": self.taint_tracker.status(),
                "media_context": {
                    **self.media_context.status(),
                    "capture_running": self._sys_audio_running,
                    "capture_error": self._sys_audio_error,
                    "audio_callbacks": self._sys_audio_callbacks,
                    "frames_streamed": self._frames_streamed,
                    "live_sys_rms": round(self._live_sys_rms, 5),
                },
                "pending_confirmation": self._pending_confirm.to_dict() if self._pending_confirm else None,
                "kill_switch": self.kill_switch.status(),
                "foreground_lean": self.cfg.foreground_lean,
                "unit_timeline": list(self._unit_timeline),
                "trace": list(self._trace),
            }

    def _wait_for_tier3(self, action: dict[str, Any], timeout_s: float = 60.0) -> bool:
        pc = make_pending_confirmation(action)
        with self._lock:
            self._pending_confirm = pc
            self._confirm_event.clear()
            self._state = "waiting_confirm"
            self._live_caption = f"Approval required: {pc.summary}"
        self._emit_proactive_event_threadsafe(
            ProactiveFeedbackEvent(
                task_id=f"confirm_{pc.confirm_id}",
                revision=self.takeover.generation,
                seq=self._next_task_seq(),
                kind=ProactiveFeedbackKind.file_conflict,
                fact_summary=f"Waiting for user approval: {pc.summary}",
                bound_target=str(action.get("path") or action.get("to") or ""),
                bound_action=str(action.get("action") or ""),
            )
        )
        self._broadcast_threadsafe(
            {"type": "confirm_required", "pending_confirmation": pc.to_dict(), "caption": self._live_caption}
        )
        self._confirm_event.wait(timeout=timeout_s)
        with self._lock:
            decision = pc.decision
            self._pending_confirm = None
            self._state = "idle"
        self._broadcast_threadsafe({"type": "confirm_cleared", "pending_confirmation": None})
        return decision == "approved"

    def resolve_confirmation(self, confirm_id: str, approve: bool) -> dict[str, Any]:
        with self._lock:
            pc = self._pending_confirm
            if pc is None:
                return {"ok": False, "error": "No pending confirmation."}
            if confirm_id and pc.confirm_id != confirm_id:
                return {"ok": False, "error": f"ID mismatch (expected {pc.confirm_id})."}
            pc.decision = "approved" if approve else "denied"
            pc.decided_at = time.time()
            self._confirm_event.set()
            return {"ok": True, "confirm_id": pc.confirm_id, "decision": pc.decision}

    def _execute_tool_sync(
        self,
        name: str,
        args: dict[str, Any],
        expected_gen: Optional[int] = None,
    ) -> dict[str, Any]:
        """Run one MiniCPM-o 5.5 tool call through the 6-gate v3.1 safety & verification pipeline."""
        gen = self.takeover.generation if expected_gen is None else expected_gen
        norm_name = (name or "").strip().lower()

        # Gate 1: KillSwitch + atomic runGeneration + fail-closed visual freshness
        try:
            self.kill_switch.assert_clear()
            self.takeover.assert_generation(gen)
        except SafetyViolation as exc:
            self._push_log(name, str(exc), ok=False, ms=0.0)
            return {"status": "blocked", "ok": False, "error": str(exc)}

        if self._visual_stale and norm_name in _VISUAL_DEPENDENT_TOOLS:
            self.frame_slot.trigger_refresh(
                max_width=self.cfg.duplex_frame_max_width,
                quality=self.cfg.duplex_frame_quality,
            )
            msg = f"Deferred '{name}': screen frame stale or foreground app switched."
            self._push_log("visual_stale", msg, ok=False, ms=0.0)
            return {"status": "visual_stale", "ok": False, "error": msg}

        # Gate 2: Anti-unsolicited write_note guard (blocks media-triggered TextEdit spam!)
        if norm_name == "write_note":
            if (
                self._user_voice_turn_seq <= self._last_write_note_turn
                or (time.monotonic() - self._last_write_note_ts) < 15.0
            ):
                msg = (
                    "Blocked unsolicited write_note: only write a note when the user "
                    "explicitly requests it. Answer verbally instead."
                )
                self._push_log("write_guard", msg, ok=False, ms=0.0)
                return {"status": "blocked_unsolicited_write", "ok": False, "detail": msg}

        # Gate 2b: suspectedBargeIn write deferral
        cua_sub_action = str(args.get("action") or "").strip().lower() if norm_name == "computer_use" else ""
        is_mutating = norm_name in _MUTATING_WRITE_TOOLS or (
            norm_name == "computer_use" and cua_sub_action in _CUA_MUTATING_ACTIONS
        )
        if self._suspected_barge_in and is_mutating:
            deadline = time.monotonic() + self.cfg.barge_in_write_defer_s
            while self._suspected_barge_in and time.monotonic() < deadline:
                if self.takeover.generation != gen or self.takeover.paused:
                    msg = f"Cancelled '{name}' during suspected barge-in (generation changed)."
                    self._push_log("barge_defer", msg, ok=False, ms=0.0)
                    return {"status": "cancelled_barge_in", "ok": False, "error": msg}
                time.sleep(0.05)
            if self._suspected_barge_in:
                msg = f"Deferred write '{name}' because user is still speaking."
                self._push_log("barge_defer", msg, ok=False, ms=0.0)
                return {"status": "deferred_barge_in", "ok": False, "detail": msg}

        # Gate 3: TaintTracker prompt-injection exfiltration guard
        taint_err = self.taint_tracker.check_tool_args(norm_name, args)
        if not taint_err and norm_name == "computer_use" and cua_sub_action == "type":
            taint_err = self.taint_tracker.check_tool_args("type_text", {"text": str(args.get("text") or "")})
        if taint_err:
            self._push_log("injection_guard", taint_err, ok=False, ms=0.0)
            return {"status": "blocked_tainted", "ok": False, "error": taint_err}

        # Gate 4: Idempotency & 8s cooldown (fixes Q4_K_M static-frame duplicate calls)
        allowed, skip_payload = self.idempotency.begin(name, args)
        if not allowed and skip_payload is not None:
            self._push_log("idempotency", skip_payload["detail"], ok=True, ms=0.0)
            return skip_payload

        action = {"action": name, **args}
        ok = False
        summary = ""
        with self._lock:
            self._active_tools += 1
            self._last_activity_monotonic = time.monotonic()
        try:
            # Built-in native direct simultaneous interpreter switch (Plan A)
            if norm_name == "set_interpreter_mode":
                enabled = bool(args.get("enabled", True))
                lang = normalize_interpreter_lang(str(args.get("target_language") or "en"))
                summary = (
                    f"Switching to live {lang.upper()} interpreter mode"
                    if enabled
                    else "Exiting live interpreter mode"
                )
                self._push_log("interpreter", summary, ok=True, ms=0.0)
                self._record_history("tool_call", {"name": norm_name, "args": {"enabled": enabled, "target_language": lang}, "ok": True, "ms": 0.0, "detail": summary})
                loop = self._main_loop
                if loop and loop.is_running():
                    asyncio.run_coroutine_threadsafe(self.set_interpreter_mode(enabled, lang), loop)
                return {"status": "ok", "ok": True, "verified": True, "detail": summary}

            # Built-in fast tool: get_media_transcript (whole-video computer audio memory)
            if norm_name == "get_media_transcript":
                t_start = time.perf_counter()
                data = self.media_context.get_transcript(
                    last_minutes=float(args.get("last_minutes", 15.0))
                )
                raw_txt = "\n".join(p for p in (data.get("digest", ""), data.get("transcript", "")) if p)
                assessment = assess_screen_text([raw_txt])
                if assessment.blocked:
                    self.taint_tracker.record_untrusted("media_audio", raw_txt, assessment)
                    data["transcript"] = sanitize_untrusted_text(data.get("transcript", ""), assessment)
                    data["digest"] = sanitize_untrusted_text(data.get("digest", ""), assessment)
                self._push_log(
                    "media_transcript",
                    f"Returned {data['segment_count']} segs ({data['source'][:32]})",
                    ok=True,
                    ms=(time.perf_counter() - t_start) * 1000.0,
                )
                return {
                    "status": "ok",
                    "ok": True,
                    "verified": True,
                    "detail": f"Loaded {data['segment_count']} transcript segments",
                    "params": data,
                }

            # Built-in background read-only web_search
            if norm_name == "web_search":
                t_start = time.perf_counter()
                data = web_search(
                    query=str(args.get("query") or ""),
                    max_results=int(args.get("max_results") or 5),
                )
                ok = bool(data.get("ok"))
                summary = f"{data.get('provider', 'web')}: {data.get('count', 0)} results for '{str(args.get('query', ''))[:32]}'"
                if data.get("injection_blocked"):
                    self.taint_tracker.record_untrusted(
                        "web_search",
                        str(data.get("text") or ""),
                        assess_screen_text([str(data.get("text") or "")]),
                    )
                self._push_log("web_search", summary if ok else str(data.get("error", "failed")), ok=ok, ms=(time.perf_counter() - t_start) * 1000.0)
                self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": ok, "ms": round((time.perf_counter() - t_start) * 1000.0, 1), "detail": summary})
                self._broadcast_threadsafe({"type": "tool_event", "action": "web_search", "ok": ok, "verified": ok, "detail": summary, "ms": round((time.perf_counter() - t_start) * 1000.0, 1)})
                return {"status": "ok" if ok else "error", "ok": ok, "verified": ok, "detail": summary, "params": data}

            # Built-in SSRF/Vault-guarded fetch_web_page
            if norm_name == "fetch_web_page":
                t_start = time.perf_counter()
                data = fetch_web_page(
                    url=str(args.get("url") or ""),
                    max_chars=int(args.get("max_chars") or 3500),
                )
                ok = bool(data.get("ok"))
                summary = f"Fetched '{str(data.get('title') or data.get('final_url', ''))[:40]}' ({len(str(data.get('text', '')))} chars)"
                if data.get("injection_blocked"):
                    self.taint_tracker.record_untrusted(
                        "fetch_web_page",
                        str(data.get("text") or ""),
                        assess_screen_text([str(data.get("text") or "")]),
                    )
                if data.get("blocker"):
                    self._push_log("blocker", f"fetch_web_page: {data['blocker']}", ok=False, ms=0.0)
                self._push_log("fetch_web_page", summary, ok=ok, ms=(time.perf_counter() - t_start) * 1000.0)
                self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": ok, "ms": round((time.perf_counter() - t_start) * 1000.0, 1), "detail": summary})
                self._broadcast_threadsafe({"type": "tool_event", "action": "fetch_web_page", "ok": ok, "verified": ok, "detail": summary, "ms": round((time.perf_counter() - t_start) * 1000.0, 1)})
                return {"status": "ok" if ok else "error", "ok": ok, "verified": ok, "detail": summary, "params": data}

            # Built-in async background multi-task AgentBus (v4.0)
            if norm_name == "delegate_task":
                t_start = time.perf_counter()
                d_act = str(args.get("action") or "new").strip().lower()
                d_mode = str(args.get("mode") or "planner").strip().lower()
                if d_mode == "coding" and d_act in ("new", "also", "replace"):
                    approved = self._wait_for_tier3(
                        {
                            "action": "run_shell",
                            "summary": f"Coding agent ({args.get('workdir') or 'cwd'}): {str(args.get('goal') or '')[:90]}",
                            "goal": str(args.get("goal") or ""),
                        }
                    )
                    if not approved:
                        msg = "User denied or timed out Tier 3 coding agent task."
                        self._push_log("delegate_task", msg, ok=False, ms=0.0)
                        return {"status": "denied_by_user", "ok": False, "error": msg}
                res_b = self.agent_bus.delegate(
                    action=d_act,
                    goal=str(args.get("goal") or ""),
                    task_id=str(args.get("task_id") or ""),
                    mode=d_mode,
                    app_hint=str(args.get("app") or ""),
                    max_steps=int(args.get("max_steps") or self.cfg.planner_max_steps),
                    answer=str(args.get("answer") or ""),
                    generation=gen,
                    workdir=str(args.get("workdir") or ""),
                )
                ok = bool(res_b.get("ok"))
                summary = str(res_b.get("detail") or res_b.get("error") or f"bus.{d_act}")
                self._push_log("agent_bus", summary, ok=ok, ms=(time.perf_counter() - t_start) * 1000.0)
                self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": ok, "ms": round((time.perf_counter() - t_start) * 1000.0, 1), "detail": summary})
                return {"status": "ok" if ok else "error", "ok": ok, "verified": ok, "detail": summary, "params": res_b}

            # Built-in persistent SQLite memory & hybrid search (v4.0)
            if norm_name == "memory_query":
                t_start = time.perf_counter()
                m_act = str(args.get("action") or "search").strip().lower()
                if m_act == "remember":
                    res_m = self.memory.remember(
                        content=str(args.get("content") or args.get("query") or ""),
                        category=str(args.get("category") or "fact"),
                        tags=str(args.get("tags") or ""),
                    )
                    summary = f"Saved memory #{res_m.get('id', '')}" if res_m.get("ok") else str(res_m.get("error", ""))
                elif m_act == "forget":
                    ok_f = self.memory.forget(int(args.get("memory_id") or 0))
                    res_m = {"ok": ok_f}
                    summary = "Memory deleted" if ok_f else "Memory not found"
                elif m_act == "profile":
                    if args.get("key"):
                        res_m = self.memory.set_profile(str(args["key"]), str(args.get("value") or ""))
                        summary = f"Profile updated: {args['key']}"
                    else:
                        res_m = {"ok": True, "profile": self.memory.get_profile()}
                        summary = f"Loaded {len(res_m['profile'])} profile key(s)"
                elif m_act == "list":
                    items = self.memory.list_memories(limit=12, category=str(args.get("category") or ""))
                    res_m = {"ok": True, "items": items}
                    summary = f"Listed {len(items)} memor(ies)"
                else:
                    hits = self.memory.search(str(args.get("query") or ""), limit=8)
                    res_m = {"ok": True, "hits": hits}
                    summary = f"Found {len(hits)} memory hit(s)"
                ok = bool(res_m.get("ok", True))
                self._push_log("memory", summary, ok=ok, ms=(time.perf_counter() - t_start) * 1000.0)
                return {"status": "ok" if ok else "error", "ok": ok, "verified": ok, "detail": summary, "params": res_m}

            # Built-in lazy stdio MCP client bridge (v4.0)
            if norm_name == "mcp_call":
                t_start = time.perf_counter()
                c_act = str(args.get("action") or "list_servers").strip().lower()
                if c_act == "list_servers":
                    res_c = {"ok": True, "servers": self.mcp.list_servers()}
                    summary = f"{len(res_c['servers'])} MCP server(s) configured"
                elif c_act == "list_tools":
                    res_c = self.mcp.list_tools(str(args.get("server") or ""))
                    summary = f"Listed tools for '{args.get('server') or 'all'}'"
                else:
                    res_c = self.mcp.call_tool(
                        str(args.get("server") or ""),
                        str(args.get("tool") or ""),
                        args.get("args") if isinstance(args.get("args"), dict) else {},
                    )
                    summary = f"mcp:{args.get('server')}.{args.get('tool')} -> {'ok' if res_c.get('ok') else res_c.get('error', 'err')}"
                ok = bool(res_c.get("ok"))
                self._push_log("mcp", summary, ok=ok, ms=(time.perf_counter() - t_start) * 1000.0)
                return {"status": "ok" if ok else "error", "ok": ok, "verified": ok, "detail": summary, "params": res_c}

            # Built-in persistent SQLite scheduler tool (v4.0.1)
            if norm_name == "schedule_task":
                t_start = time.perf_counter()
                s_act = str(args.get("action") or "list").strip().lower()
                if s_act == "add":
                    res_s = self.scheduler.add_schedule(
                        kind=str(args.get("kind") or "reminder"),
                        text=str(args.get("text") or ""),
                        delay_s=float(args.get("delay_s") or 60.0),
                        interval_s=float(args.get("interval_s") or 0.0),
                    )
                    summary = f"Scheduled {res_s.get('kind', 'reminder')}: {str(args.get('text', ''))[:40]}" if res_s.get("ok") else str(res_s.get("error", ""))
                elif s_act == "remove":
                    res_s = self.scheduler.remove_schedule(str(args.get("schedule_id") or ""))
                    summary = f"Removed schedule {args.get('schedule_id', '')}" if res_s.get("ok") else "Schedule not found"
                else:
                    items = self.scheduler.list_schedules()
                    res_s = {"ok": True, "schedules": items}
                    summary = f"{len(items)} schedule(s)"
                ok = bool(res_s.get("ok", True))
                self._push_log("scheduler", summary, ok=ok, ms=(time.perf_counter() - t_start) * 1000.0)
                self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": ok, "ms": round((time.perf_counter() - t_start) * 1000.0, 1), "detail": summary})
                self._broadcast_threadsafe({"type": "schedule_updated"})
                return {"status": "ok" if ok else "error", "ok": ok, "verified": ok, "detail": summary, "params": res_s}

            # Built-in async background strong-VLM planner unified onto AgentBus
            if norm_name == "run_complex_task":
                t_start = time.perf_counter()
                res_p = self.agent_bus.delegate(
                    action="new",
                    goal=str(args.get("goal") or ""),
                    mode="planner",
                    app_hint=str(args.get("app") or ""),
                    max_steps=int(args.get("max_steps") or self.cfg.planner_max_steps),
                    generation=gen,
                )
                ok = bool(res_p.get("ok"))
                summary = str(res_p.get("detail") or res_p.get("error") or "agent_bus")
                self._push_log("agent_bus", summary, ok=ok, ms=(time.perf_counter() - t_start) * 1000.0)
                self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": ok, "ms": round((time.perf_counter() - t_start) * 1000.0, 1), "detail": summary})
                return {"status": "ok" if ok else "error", "ok": ok, "verified": ok, "detail": summary, "params": res_p}

            # Hybrid visual grounding fallback (AX-missing Canvas / Electron UI -> VLM + optional zoom)
            if norm_name == "locate_and_click":
                t_start = time.perf_counter()
                with self._lock:
                    self._state = "executing"
                if not self.cua.available():
                    return {"status": "unavailable", "ok": False, "error": "cua-driver daemon unavailable for locate_and_click."}
                self.planner.record_visual_fallback()
                base_url = (self.cfg.planner_api_url or self.cfg.omlx_base_url).rstrip("/")
                loc = locate_visual_target(
                    self.cua,
                    target_desc=str(args.get("target") or ""),
                    app=str(args.get("app") or ""),
                    base_url=base_url,
                    model=select_planner_model(base_url, self.cfg.planner_model),
                    api_key=self.cfg.planner_api_key,
                    allow_zoom=True,
                )
                if not loc.get("ok") or not loc.get("found") or float(loc.get("confidence") or 0.0) < 0.45:
                    msg = f"Visual target not found with confidence ({loc.get('confidence', 0)}): {loc.get('reason', loc.get('error', ''))}"
                    self._push_log("visual_ground", msg, ok=False, ms=(time.perf_counter() - t_start) * 1000.0)
                    self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": False, "ms": round((time.perf_counter() - t_start) * 1000.0, 1), "detail": msg})
                    self._emit_capability_feedback(norm_name, msg, gen)
                    return {"status": "not_found", "ok": False, "verified": False, "detail": msg, "params": loc}
                btn = str(args.get("button") or "left").lower()
                cnt = int(args.get("count") or 1)
                sub_act = "right_click" if btn == "right" else ("double_click" if cnt >= 2 else "click")
                clk = self.cua.execute(
                    sub_act,
                    {
                        "app": loc.get("app", ""),
                        "pid": loc.get("pid"),
                        "window_id": loc.get("window_id"),
                        "coordinate": [loc["x"], loc["y"]],
                        "delivery_mode": "background",
                    },
                )
                ok = bool(clk.get("ok"))
                ms = (time.perf_counter() - t_start) * 1000.0
                summary = f"Grounded '{str(args.get('target', ''))[:28]}' @ ({loc['x']},{loc['y']}) conf={loc['confidence']} zoom={loc['zoomed']}"
                self._push_log("visual_ground", summary, ok=ok, ms=ms)
                self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": ok, "ms": round(ms, 1), "detail": summary})
                self._broadcast_threadsafe({"type": "tool_event", "action": "locate_and_click", "ok": ok, "verified": ok, "detail": summary, "ms": round(ms, 1)})
                return {"status": "ok" if ok else "error", "ok": ok, "verified": ok, "detail": summary, "params": {**loc, "click": clk.get("params", {})}}

            # Background /computer-use via cua-driver (fallback to PTCExecutor only if unavailable)
            if norm_name == "computer_use":
                t_start = time.perf_counter()
                with self._lock:
                    self._state = "executing"
                if self.cua.available():
                    cua_args = dict(args)
                    try:
                        ident = get_frontmost_identity()
                        fm = str(ident.get("app") or "").strip()
                        if fm and fm.lower() != "mlxlocalskydive":
                            cua_args["_frontmost_app"] = fm
                    except Exception:
                        pass
                    cua_res = self.cua.execute(cua_sub_action, cua_args)
                    params = dict(cua_res.get("params") or {})
                    if cua_sub_action == "capture" and params.get("text"):
                        assessment = assess_screen_text([str(params["text"])])
                        if assessment.blocked:
                            self.taint_tracker.record_untrusted("computer_use_capture", str(params["text"]), assessment)
                            params["tree_markdown"] = sanitize_untrusted_text(str(params.get("tree_markdown") or ""), assessment)
                            params["text"] = params["tree_markdown"]
                            params["injection_blocked"] = True
                            params["injection_score"] = round(assessment.score, 3)
                    ok = bool(cua_res.get("ok"))
                    summary = str(cua_res.get("detail") or f"computer_use.{cua_sub_action}")
                    ms = float(cua_res.get("elapsed_ms") or (time.perf_counter() - t_start) * 1000.0)
                    target_app_lbl = str((params.get("target") or {}).get("app_name") or args.get("app") or "")
                    streak_key = f"{cua_sub_action}:{target_app_lbl.lower()}"
                    status_lbl = "ok" if ok else "error"
                    if params.get("effect_unverified"):
                        cnt = self._unverified_streaks.get(streak_key, 0) + 1
                        self._unverified_streaks[streak_key] = cnt
                        if cnt >= 2:
                            ok = False
                            status_lbl = "capability_limit"
                            summary = (
                                f"{cua_sub_action} on {target_app_lbl or 'app'} had no verifiable effect after {cnt} "
                                "attempts — tell the user directly instead of retrying."
                            )
                            self._emit_capability_feedback(f"computer_use.{cua_sub_action}", summary, gen)
                    elif ok:
                        self._unverified_streaks.pop(streak_key, None)
                    self._push_log(f"cua:{cua_sub_action}", summary, ok=ok, ms=ms)
                    self._record_history(
                        "tool_call",
                        {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": ok, "ms": round(ms, 1), "detail": summary},
                    )
                    self._broadcast_threadsafe({"type": "tool_event", "action": f"cua:{cua_sub_action}", "ok": ok, "verified": ok, "detail": summary, "ms": round(ms, 1)})
                    return {"status": status_lbl, "ok": ok, "verified": ok and not params.get("effect_unverified"), "detail": summary, "params": params}
                # Fallback when cua-driver daemon is not running
                if cua_sub_action == "capture":
                    fb = self.executor.execute_single({"action": "get_ax_elements", "max_items": int(args.get("max_elements") or 30)}, expected_generation=gen)
                elif cua_sub_action == "focus_app" and args.get("app"):
                    fb = self.executor.execute_single({"action": "open_app", "app": str(args["app"])}, expected_generation=gen)
                else:
                    return {"status": "unavailable", "ok": False, "error": "cua-driver daemon unavailable; fallback supports capture/focus_app only."}
                ok = fb.ok
                summary = fb.detail
                return {"status": "ok" if fb.ok else "error", "ok": fb.ok, "verified": fb.ok, "detail": fb.detail, "params": dict(fb.params or {})}

            # Gate 5: Multilingual Negative-Constraint Gate + Tier 3 HUD confirmation
            tier = classify_action_tier(action)
            if tier == PermissionTier.TIER3_CONFIRM:
                if has_negative_send_constraint(self._last_user_text):
                    msg = f"Blocked '{name}' by negative-constraint gate ('{self._last_user_text[:40]}')."
                    self._push_log("neg_gate", msg, ok=False, ms=0.0)
                    return {"status": "blocked_by_user_constraint", "ok": False, "error": msg}

                approved = self._wait_for_tier3(action)
                if not approved:
                    msg = f"User denied or timed out Tier 3 action: {name}"
                    self._push_log(name, msg, ok=False, ms=0.0)
                    return {"status": "denied_by_user", "ok": False, "error": msg}
                with self._lock:
                    self._state = "executing"
                res = self.executor.execute_single(action, tier3_approved=True, expected_generation=gen)
            else:
                with self._lock:
                    self._state = "executing"
                res = self.executor.execute_single(action, tier3_approved=False, expected_generation=gen)

            params = dict(res.params) if isinstance(res.params, dict) else {}

            # Gate 6a: Prompt-injection screening on read-surface tools
            if norm_name in _READ_SURFACE_TOOLS:
                texts = [str(params[k]) for k in ("text", "title", "elements_json") if params.get(k)]
                assessment = assess_screen_text(texts)
                if assessment.blocked:
                    self.taint_tracker.record_untrusted(norm_name, "\n".join(texts), assessment)
                    self._push_log(
                        "injection_guard",
                        f"Sanitized {norm_name} (score={assessment.score:.2f}, hits={assessment.directive_hits})",
                        ok=False,
                        ms=0.0,
                    )
                    for k in ("text", "elements_json"):
                        if params.get(k):
                            params[k] = sanitize_untrusted_text(str(params[k]), assessment)
                    params["injection_blocked"] = True
                    params["injection_score"] = round(assessment.score, 3)

            result_dict: dict[str, Any] = {
                "status": "ok" if res.ok else "error",
                "ok": res.ok,
                "detail": res.detail,
                "params": params,
            }

            # Gate 6b: Independent completion verifier & external blocker detector
            verdict = verify_action_outcome(norm_name, args, result_dict, dry_run=self.executor.dry_run)
            result_dict["verified"] = verdict.verified
            result_dict["verification_detail"] = verdict.detail
            if verdict.blocker:
                result_dict["external_blocker"] = verdict.blocker
                self._push_log("blocker", f"{norm_name}: {verdict.detail}", ok=False, ms=0.0)

            # Proactive spoken summary via input.standalone_event for Tier 2/3, failures, or blockers
            if tier in (PermissionTier.TIER2_WORKSPACE, PermissionTier.TIER3_CONFIRM) or not verdict.verified or verdict.blocker:
                fact = (
                    verdict.detail
                    if (verdict.blocker or not verdict.verified)
                    else f"{norm_name} completed: {res.detail}"
                )
                self._emit_proactive_event_threadsafe(
                    ProactiveFeedbackEvent(
                        task_id=f"tool_{norm_name}_{self._next_task_seq()}",
                        revision=gen,
                        seq=self._next_task_seq(),
                        kind=ProactiveFeedbackKind.verified_terminal,
                        fact_summary=fact,
                        missing_evidence=verdict.missing_evidence,
                    )
                )

            ok = res.ok
            summary = res.detail
            if norm_name in ("open_app", "open_url", "switch_tab") and res.ok:
                self.cua.invalidate_target(f"{norm_name} switched window")
                self._unverified_streaks.clear()
            if norm_name == "write_note" and res.ok:
                self._last_write_note_turn = self._user_voice_turn_seq
                self._last_write_note_ts = time.monotonic()
            self._record_history(
                "tool_call",
                {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": ok, "ms": round(res.elapsed_ms, 1), "detail": summary},
            )
            self._broadcast_threadsafe(
                {
                    "type": "tool_event",
                    "action": res.action,
                    "ok": res.ok,
                    "verified": verdict.verified,
                    "detail": res.detail,
                    "ms": round(res.elapsed_ms, 1),
                }
            )
            return result_dict
        except SafetyViolation as exc:
            summary = str(exc)
            self._push_log(name, summary, ok=False, ms=0.0)
            self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": False, "ms": 0.0, "detail": summary})
            self._emit_capability_feedback(norm_name, summary, gen)
            return {"status": "blocked", "ok": False, "error": summary}
        except Exception as exc:
            summary = f"{type(exc).__name__}: {exc}"
            self._push_log(name, summary, ok=False, ms=0.0)
            self._record_history("tool_call", {"name": norm_name, "args": self._sanitize_args_for_log(args), "ok": False, "ms": 0.0, "detail": summary})
            self._emit_capability_feedback(norm_name, summary, gen)
            return {"status": "error", "ok": False, "error": summary}
        finally:
            self.idempotency.finish(name, args, ok=ok, summary=summary)
            with self._lock:
                self._active_tools = max(0, self._active_tools - 1)
                self._last_activity_monotonic = time.monotonic()
                if self._state == "executing":
                    self._state = "idle"

    async def _on_duplex_event(self, ev: dict[str, Any]) -> None:
        et = ev.get("type", "")
        if et == "standalone_event_ack":
            for eid in ev.get("event_ids") or []:
                self.proactive.mark_consumed(str(eid))
        elif et == "duplex_state":
            mode = str(ev.get("mode", "LISTEN"))
            flush_ai = ""
            with self._lock:
                prev_mode = self._duplex_mode
                self._duplex_mode = mode
                if ev.get("decision_ms"):
                    self._decision_ms = float(ev["decision_ms"])
                if not self._interpreter_mode and prev_mode == "SPEAK" and mode == "LISTEN" and self._turn_ai_buf.strip():
                    flush_ai = self._turn_ai_buf.strip()
                    self._turn_ai_buf = ""
                    self._last_ai_text = ""
                if ev.get("barge_in"):
                    self._live_caption = "Interrupted — listening…"
                    self.proactive.mark_latest_spoken_interrupted()
                    if self._unit_timeline:
                        self._unit_timeline[-1]["interrupted"] = True
                    else:
                        self._unit_beat_seq += 1
                        self._unit_timeline.append(
                            {
                                "unit_index": self._unit_beat_seq,
                                "ts": round(time.time(), 3),
                                "lane": "listen",
                                "decision_ms": round(self._decision_ms, 1),
                                "commit_ms": 0.0,
                                "interrupted": True,
                                "quiet_skipped": False,
                                "tool_name": "",
                            }
                        )
                    self._push_log(
                        "barge_in",
                        f"Cut back to LISTEN ({self._decision_ms:.0f}ms)",
                        ok=True,
                        ms=self._decision_ms,
                    )
            if flush_ai:
                self._record_history("ai_reply", {"text": flush_ai})
        elif et == "audio_delta":
            tx = str(ev.get("text", "") or "")
            if self._interpreter_mode:
                ab = str(ev.get("audio_f32_b64", "") or "")
                if ab:
                    try:
                        raw_a = base64.b64decode(ab)
                        if raw_a:
                            self._interp_utt_pcm.append(raw_a)
                            self._interp_last_audio_ts = time.monotonic()
                    except Exception:
                        pass
                with self._lock:
                    self._last_activity_monotonic = time.monotonic()
                    if ev.get("decision_ms"):
                        self._decision_ms = float(ev["decision_ms"])
                    if tx:
                        self._interp_utt_text.append(tx)
                        self._last_ai_text = "".join(self._interp_utt_text)[-180:].strip()
                        self._live_caption = self._last_ai_text
                # Defer audio broadcast until _interp_pump_loop applies whole-utterance WSOLA atempo.
                return
            with self._lock:
                # Reset caption buffer on transition into a new spoken turn so replies stay readable.
                if self._duplex_mode != "SPEAK":
                    self._last_ai_text = ""
                    self._turn_ai_buf = ""
                self._duplex_mode = "SPEAK"
                self._state = "speaking"
                self._last_activity_monotonic = time.monotonic()
                if ev.get("decision_ms"):
                    self._decision_ms = float(ev["decision_ms"])
                if tx:
                    self._turn_ai_buf = (self._turn_ai_buf + tx)[-600:]
                    self._last_ai_text = (self._last_ai_text + tx)[-180:]
                    self._live_caption = self._last_ai_text.strip()
        elif et == "unit_committed":
            flush_ai = ""
            with self._lock:
                if ev.get("commit_ms"):
                    self._commit_ms = float(ev["commit_ms"])
                if ev.get("decision_ms"):
                    self._decision_ms = float(ev["decision_ms"])
                if self._interpreter_mode and self._duplex_mode == "SPEAK":
                    beat_lane = "interpret"
                elif self._duplex_mode == "SPEAK":
                    beat_lane = "speak"
                elif self._active_tools > 0:
                    beat_lane = "tool"
                else:
                    beat_lane = "listen"
                beat_dec = float(ev.get("decision_ms") or self._decision_ms or 0.0)
                beat_com = float(ev.get("commit_ms") or self._commit_ms or 0.0)
                if not self._interpreter_mode and self._state == "speaking" and ev.get("mode") == "LISTEN":
                    self._state = "idle"
                    if self._turn_ai_buf.strip():
                        flush_ai = self._turn_ai_buf.strip()
                        self._turn_ai_buf = ""
                    self._last_ai_text = ""
            self._record_unit_beat(beat_lane, decision_ms=beat_dec, commit_ms=beat_com)
            if flush_ai:
                self._record_history("ai_reply", {"text": flush_ai})
        elif et == "duplex_closed":
            reason = str(ev.get("reason", "") or "")
            if reason == "context_full":
                self._push_log(
                    "context_rollover",
                    "Context full — whole-video memory will carry over on reconnect",
                    ok=True,
                    ms=0.0,
                )
            else:
                self._push_log("minicpm_core", f"session closed: {reason}", ok=False, ms=0.0)
        await self._broadcast(ev)

    async def _on_duplex_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        gen = self.takeover.generation
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._execute_tool_sync, name, args, gen)

    async def _idle_watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                now = time.monotonic()
                if (
                    self._duplex_mode == "SPEAK"
                    or self._active_tools > 0
                    or self._pending_confirm is not None
                ):
                    self._last_activity_monotonic = now
                    continue
                sess = self._session
                if sess is not None and sess.connected and not self._idle_sleeping:
                    idle_s = now - self._last_activity_monotonic
                    if idle_s >= self.cfg.idle_timeout_s:
                        await sess.close()
                        self._idle_sleeping = True
                        with self._lock:
                            self._live_caption = f"Standby ({int(self.cfg.idle_timeout_s)}s idle) — speak to wake"
                        self._push_log(
                            "idle_watchdog",
                            f"Slept idle session after {int(idle_s)}s",
                            ok=True,
                            ms=0.0,
                        )
                        await self._broadcast({"type": "idle_sleep", "seconds": int(self.cfg.idle_timeout_s)})
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def ensure_session(self) -> FullDuplexSession:
        async with self._session_lock:
            if not self.omni.status()["ready"]:
                loop = asyncio.get_running_loop()
                st = await loop.run_in_executor(None, self.omni.start)
                if not st.get("ready"):
                    raise RuntimeError(st.get("error", "llama-omni-server not ready"))
            if self._session is None:
                self._session = FullDuplexSession(
                    ws_url=self.omni.ws_url,
                    on_event=self._on_duplex_event,
                    on_tool_call=self._on_duplex_tool,
                )
            if not self._session.connected:
                if self._interpreter_mode:
                    await self._session.connect(
                        system_prompt_override=build_interpreter_prompt(self._interpreter_lang),
                        include_tools=False,
                    )
                else:
                    extra_ctx = self._build_foreground_extra_context()
                    await self._session.connect(
                        extra_system_context=extra_ctx,
                        lean_tools=self.cfg.foreground_lean,
                    )
                self._idle_sleeping = False
                self._last_activity_monotonic = time.monotonic()
            return self._session

    async def reset_session(self) -> dict[str, Any]:
        if self._session is not None:
            await self._session.close()
        self.idempotency.reset()
        self.proactive.reset()
        self.media_context.reset()
        self._unverified_streaks.clear()
        self._last_ai_text = ""
        self._duplex_mode = "LISTEN"
        self._idle_sleeping = False
        return {"ok": True, "session": self._session.stats() if self._session else {}}

    def _get_decoupled_frame(self) -> str:
        """Non-blocking single-slot frame lookup; never stalls the 1s audio loop."""
        ident = get_frontmost_identity()
        current_app = str(ident.get("app", "") or "")
        b64, meta = self.frame_slot.get_frame(
            current_app=current_app,
            ttl_s=self.cfg.frame_cache_ttl_s,
            max_width=self.cfg.duplex_frame_max_width,
            quality=self.cfg.duplex_frame_quality,
        )
        perm_ok = not bool(meta.get("permission_denied", False))
        self._screen_permission_ok = perm_ok
        stale = bool(meta.get("stale", False))
        self._frame_seq = int(meta.get("seq", 0))
        self._last_redacted_vaults = int(meta.get("redacted_vaults", 0))
        was_stale = self._visual_stale
        self._visual_stale = stale

        if stale and perm_ok and not was_stale and not self._visual_degraded_notified:
            self._visual_degraded_notified = True
            self._emit_proactive_event_threadsafe(
                ProactiveFeedbackEvent(
                    task_id="vision",
                    revision=self.takeover.generation,
                    seq=self._next_task_seq(),
                    kind=ProactiveFeedbackKind.visual_degraded,
                    fact_summary=f"Screen frame stale ({meta.get('reason', 'refreshing')}); visual clicks paused.",
                )
            )
        elif not stale:
            self._visual_degraded_notified = False
        return b64

    def _ingest_system_audio_worker(self, pcm_b64: str, sys_rms: float) -> None:
        try:
            ident = get_frontmost_identity()
            seg = self.media_context.ingest_pcm_chunk(
                pcm_b64,
                app=str(ident.get("app", "") or ""),
                window_title=str(ident.get("window_title", "") or ""),
                sys_rms=sys_rms,
                base_url=self.cfg.omlx_base_url,
                model=self.cfg.omlx_asr_model,
            )
            if seg is not None:
                assessment = assess_screen_text([seg.text])
                if assessment.blocked:
                    self.taint_tracker.record_untrusted("media_audio", seg.text, assessment)
                    self._push_log(
                        "injection_guard",
                        f"Flagged spoken prompt injection in media_audio ({assessment.score:.2f})",
                        ok=False,
                        ms=0.0,
                    )
        finally:
            with self._asr_lock:
                self._asr_inflight = False

    def _schedule_system_audio_chunk(self, pcm_b64: str, sys_rms: float) -> bool:
        with self._asr_lock:
            if self._asr_inflight:
                return False
            self._asr_inflight = True
        threading.Thread(
            target=self._ingest_system_audio_worker,
            args=(pcm_b64, sys_rms),
            daemon=True,
        ).start()
        return True

    def run_text_task(self, req: TaskRequest) -> dict[str, Any]:
        """Run Tier 0 Reflex & directive classification cleanly."""
        self.kill_switch.assert_clear()
        goal = (req.goal or "").strip()
        if not goal:
            raise HTTPException(status_code=400, detail="Empty goal.")
        self._last_activity_monotonic = time.monotonic()
        self._user_voice_turn_seq += 1

        if self.agent_bus.has_pending_question():
            self._record_history("user_text", {"text": goal})
            ans_res = self.agent_bus.delegate("answer", answer=goal)
            self._push_log("bus_answer", f"Answered pending question: {goal[:60]}", ok=bool(ans_res.get("ok")), ms=0.0)
            return {"ok": bool(ans_res.get("ok")), "tier": 0, "status": "answered_question", **ans_res}

        directive = classify_realtime_directive(goal, has_active_task=self._active_tools > 0)
        if directive == "mute_speech_only":
            self._suppress_routine_progress = True
            self._push_log("directive", "mute_speech_only (active task kept)", ok=True, ms=0.0)
            self._broadcast_threadsafe({"type": "duplex_state", "mode": "LISTEN", "barge_in": True})
            return {"ok": True, "tier": 0, "directive": directive, "status": "muted_speech_only"}
        if directive == "pause_or_stop":
            self.takeover.pause("Voice stop directive")
            self.cancel_active("Voice stop directive")
            self._push_log("directive", "pause_or_stop (takeover engaged)", ok=True, ms=0.0)
            return {"ok": True, "tier": 0, "directive": directive, "status": "paused"}
        if directive == "amendment":
            new_gen = self.takeover.bump_generation("Voice amendment")
            self._suppress_routine_progress = False
            self._push_log("directive", f"amendment bumped gen={new_gen}", ok=True, ms=0.0)

        self.takeover.assert_not_paused()
        with self._lock:
            self._last_user_text = goal
            self._live_caption = f"You: {goal}"

        self._record_history("user_text", {"text": goal})
        reflex = match_reflex(goal)
        if reflex is not None:
            t0 = time.perf_counter()
            act = reflex["action"]
            if act == "cancel":
                self.cancel_active("Reflex stop")
                return {"ok": True, "tier": 0, "action": "cancel", "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}
            if act in ("mute", "unmute"):
                self._broadcast_threadsafe({"type": "mic_control", "muted": act == "mute"})
                return {"ok": True, "tier": 0, "action": act, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}
            if act == "open_app":
                res = self.executor.open_app(reflex["app"])
                with self._lock:
                    self._live_caption = f"Opened {reflex['app']} ({res.elapsed_ms:.0f}ms · Tier 0)"
                reply_txt = f"Opened {reflex['app']}." if res.ok else f"Failed to open {reflex['app']}: {res.detail}"
                self._record_history("ai_reply", {"text": reply_txt})
                self._broadcast_threadsafe({"type": "tool_event", "action": "open_app", "ok": res.ok, "detail": res.detail, "ms": round(res.elapsed_ms, 1)})
                return {
                    "ok": res.ok,
                    "tier": 0,
                    "status": "completed",
                    "final_reply": f"Opened {reflex['app']}",
                    "result": res.to_dict(),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                }

        self._wake_frames_remaining = max(self._wake_frames_remaining, 4)
        self._idle_sleeping = False
        self._push_log("user_text", f"Dispatched to duplex: {goal[:70]}", ok=True, ms=0.0)
        loop = self._main_loop
        if loop and loop.is_running() and (self.omni.status()["ready"] or self.cfg.omni_auto_start):
            asyncio.run_coroutine_threadsafe(self._dispatch_text_to_duplex(goal), loop)
        return {
            "ok": True,
            "tier": 1,
            "directive": directive,
            "status": "dispatched",
            "detail": "Dispatched to MiniCPM-o 5.5.",
        }

    def cancel_active(self, reason: str = "User interrupted") -> None:
        self.planner.cancel(reason)
        self.agent_bus.cancel_all(reason)
        self.takeover.bump_generation(reason)
        gen = self._session.mark_client_barge_in() if self._session is not None else self.takeover.generation
        with self._lock:
            if self._pending_confirm and self._pending_confirm.decision is None:
                self._pending_confirm.decision = "denied"
                self._confirm_event.set()
            self._state = "idle"
            self._duplex_mode = "LISTEN"
            self._last_ai_text = ""
            self._live_caption = f"Stopped: {reason}"
        self._broadcast_threadsafe({"type": "duplex_state", "mode": "LISTEN", "barge_in": True, "generation": gen})

    def shutdown(self) -> None:
        self.scheduler.stop()
        self.agent_bus.shutdown()
        self.mcp.shutdown()
        self.memory.close()
        self.omni.stop()


def create_app() -> FastAPI:
    return _create_app_impl(SkydiveV3Orchestrator)


def main() -> None:
    import uvicorn

    app = create_app()
    uvicorn.run(app, host=BRIDGE_HOST, port=BRIDGE_PORT, log_level="warning")


if __name__ == "__main__":
    main()

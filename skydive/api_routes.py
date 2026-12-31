"""FastAPI HTTP and WebSocket route factory extracted from orchestrator.py (v4.1)."""
from __future__ import annotations

import asyncio
import base64
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .api_models import (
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
from .clipboard_ax import get_frontmost_identity
from .minicpm_core import SKYDIVE_FC_TOOLS, SKYDIVE_LEAN_TOOL_NAMES
from .permissions import check_macos_permissions, open_permission_settings
from .safety import SafetyViolation, is_vault_app

APP_VERSION = "4.1.0"


def create_app(orch_cls: type[Any] | None = None) -> FastAPI:
    if orch_cls is None:
        from .orchestrator import SkydiveV3Orchestrator

        orch_cls = SkydiveV3Orchestrator
    orch = orch_cls()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        orch._main_loop = asyncio.get_running_loop()
        orch._idle_watchdog_task = asyncio.create_task(orch._idle_watchdog_loop())
        orch.scheduler.start()
        yield
        orch.scheduler.stop()
        if orch._interp_pump_task:
            orch._interp_pump_task.cancel()
        if orch._idle_watchdog_task:
            orch._idle_watchdog_task.cancel()
        if orch._session:
            await orch._session.close()
        orch.shutdown()

    app = FastAPI(
        title="MLXLocalSkydive v4.1 (Duplex + Bus + Memory + MCP + CUA + Eco)",
        version=APP_VERSION,
        lifespan=lifespan,
    )

    @app.get("/api/health")
    def health():
        return {"status": "ok", "service": "mlx-local-skydive", "version": APP_VERSION, "core": "minicpm_o_5_5"}

    @app.get("/api/permissions")
    def permissions_status():
        return {
            "ok": True,
            **check_macos_permissions(
                mic_active=orch._active_audio_ws is not None,
                screen_active=orch._screen_permission_ok,
            ),
        }

    @app.post("/api/permissions/open")
    def permissions_open(req: OpenPermissionRequest):
        try:
            return open_permission_settings(req.kind)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/eco")
    def eco_toggle(req: EcoModeRequest):
        orch.cfg.eco_mode = bool(req.enabled)
        if req.idle_after_s is not None:
            orch.cfg.eco_idle_after_s = max(5.0, min(600.0, float(req.idle_after_s)))
        if not orch.cfg.eco_mode:
            orch._eco_throttled = False
        orch._push_log(
            "eco",
            f"Eco mode {'enabled' if orch.cfg.eco_mode else 'disabled'} "
            f"(idle_after={int(orch.cfg.eco_idle_after_s)}s, interval={orch.cfg.eco_vision_interval_s:.1f}s)",
            ok=True,
            ms=0.0,
        )
        return {"ok": True, **orch.eco_status()}

    @app.get("/api/interpreter/transcript")
    def interpreter_transcript(format: str = "json"):
        res = orch.get_interpreter_transcript(fmt=format)
        if isinstance(res, str):
            return PlainTextResponse(
                content=res,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="skydive_transcript.md"'},
            )
        return res

    @app.get("/api/bus")
    def bus_status():
        return orch.agent_bus.status()

    @app.get("/api/bus/viewport")
    def bus_viewport():
        return orch.agent_bus.latest_viewport()

    @app.post("/api/bus/delegate")
    def bus_delegate(req: BusDelegateRequest):
        if req.mode == "coding" and req.action in ("new", "also", "replace"):
            approved = orch._wait_for_tier3(
                {
                    "action": "run_shell",
                    "summary": f"Coding agent ({req.workdir or 'cwd'}): {req.goal[:90]}",
                    "goal": req.goal,
                }
            )
            if not approved:
                raise HTTPException(status_code=403, detail="Tier 3 coding agent task denied or timed out.")
        return orch.agent_bus.delegate(
            action=req.action,
            goal=req.goal,
            task_id=req.task_id,
            mode=req.mode,
            app_hint=req.app,
            max_steps=req.max_steps,
            answer=req.answer,
            generation=orch.takeover.generation,
            workdir=req.workdir,
        )

    @app.post("/api/bus/answer")
    def bus_answer(req: BusAnswerRequest):
        return orch.agent_bus.answer_question(req.answer, question_id=req.question_id)

    @app.get("/api/memory")
    def memory_get(q: str = "", limit: int = 20, category: str = ""):
        items = orch.memory.search(q, limit=limit) if q.strip() else orch.memory.list_memories(limit=limit, category=category)
        return {
            "ok": True,
            "query": q,
            "count": len(items),
            "items": items,
            "profile": orch.memory.get_profile(),
            "status": orch.memory.status(),
        }

    @app.post("/api/memory")
    def memory_create(req: MemoryCreateRequest):
        if req.key.strip():
            return orch.memory.set_profile(req.key, req.value)
        return orch.memory.remember(
            content=req.content,
            category=req.category,
            tags=req.tags,
            importance=req.importance,
        )

    @app.delete("/api/memory/{mem_id}")
    def memory_delete(mem_id: int):
        ok = orch.memory.forget(mem_id)
        return {"ok": ok, "id": mem_id}

    @app.get("/api/mcp")
    def mcp_status():
        return orch.mcp.status()

    @app.post("/api/mcp/servers")
    def mcp_add_server(req: MCPServerCreateRequest):
        res = orch.mcp.add_server(req.name, req.command, args=req.args, env=req.env)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Failed to save MCP server"))
        return res

    @app.delete("/api/mcp/servers/{server_name}")
    def mcp_remove_server(server_name: str):
        res = orch.mcp.remove_server(server_name)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "MCP server not found"))
        return res

    @app.post("/api/mcp/reload")
    def mcp_reload():
        return orch.mcp.reload()

    @app.get("/api/mcp/tools")
    def mcp_tools(server: str = ""):
        return orch.mcp.list_tools(server)

    @app.post("/api/mcp/call")
    def mcp_call(req: MCPCallRequest):
        return orch.mcp.call_tool(req.server, req.tool, req.args)

    @app.get("/api/schedules")
    def schedules_list():
        return {"ok": True, "schedules": orch.scheduler.list_schedules(), "status": orch.scheduler.status()}

    @app.post("/api/schedules")
    def schedules_create(req: ScheduleCreateRequest):
        return orch.scheduler.add_schedule(
            kind=req.kind,
            text=req.text,
            delay_s=req.delay_s,
            fire_at=req.fire_at,
            interval_s=req.interval_s,
            mode=req.mode,
        )

    @app.delete("/api/schedules/{schedule_id}")
    def schedules_delete(schedule_id: str):
        return orch.scheduler.remove_schedule(schedule_id)

    @app.get("/api/capabilities")
    def capabilities():
        return {
            "ok": True,
            "foreground_lean": orch.cfg.foreground_lean,
            "all_tools": [
                {
                    "name": str((t.get("function") or {}).get("name") or ""),
                    "description": str((t.get("function") or {}).get("description") or ""),
                }
                for t in SKYDIVE_FC_TOOLS
            ],
            "lean_tool_names": list(SKYDIVE_LEAN_TOOL_NAMES),
            "mcp": orch.mcp.status(),
            "coding_agents": orch.coding_agent.status(),
            "cua_driver": orch.cua.status(),
            "vault_count": orch.kill_switch.status()["vault_count"],
            "injection_guard": orch.taint_tracker.status(),
        }

    @app.post("/api/capabilities/lean")
    async def capabilities_lean(req: LeanModeRequest):
        orch.cfg.foreground_lean = bool(req.enabled)
        if orch._session is not None and orch._session.connected:
            await orch._session.close()
        orch._push_log(
            "capabilities",
            f"Foreground lean mode {'enabled (6 tools)' if orch.cfg.foreground_lean else f'disabled ({len(SKYDIVE_FC_TOOLS)} tools)'}",
            ok=True,
            ms=0.0,
        )
        return {"ok": True, "foreground_lean": orch.cfg.foreground_lean}

    @app.get("/api/media/transcript")
    def media_transcript(last_minutes: float = 15.0):
        return orch.media_context.get_transcript(last_minutes=last_minutes)

    ui_dir = Path(__file__).resolve().parent / "ui"
    if ui_dir.exists():
        app.mount("/ui", StaticFiles(directory=str(ui_dir)), name="ui")

        @app.get("/", include_in_schema=False)
        def ui_index():
            return FileResponse(str(ui_dir / "index.html"))

    @app.get("/api/planner")
    def planner_status():
        return orch.planner.status()

    @app.post("/api/planner/run")
    def planner_run(req: PlannerRunRequest):
        try:
            if not req.sync:
                return orch.agent_bus.delegate(
                    action="new",
                    goal=req.goal,
                    mode="planner",
                    app_hint=req.app,
                    max_steps=int(req.max_steps or orch.cfg.planner_max_steps),
                    generation=orch.takeover.generation,
                )
            return orch.planner.start_task(
                goal=req.goal,
                app_hint=req.app,
                max_steps=req.max_steps,
                sync=True,
            )
        except SafetyViolation as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.get("/api/state")
    def state():
        return orch.state_snapshot()

    @app.get("/api/history")
    def history(limit: int = 50):
        items = orch.get_history(limit=limit)
        return {"count": len(items), "history_path": str(orch._history_path), "items": items}

    @app.post("/api/task")
    def task(req: TaskRequest):
        try:
            return orch.run_text_task(req)
        except SafetyViolation as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @app.post("/api/confirm")
    def confirm(req: ConfirmRequest):
        return orch.resolve_confirmation(req.confirm_id, req.approve)

    @app.post("/api/cancel")
    def cancel(req: dict[str, Any] | None = None):
        reason = str((req or {}).get("reason", "User interrupted"))
        orch.cancel_active(reason)
        return {"ok": True, "state": orch.state_snapshot()["state"]}

    @app.post("/api/pause")
    def pause(req: PauseRequest):
        did_pause = orch.takeover.pause(req.reason)
        if did_pause:
            orch._push_log("takeover", f"Paused gen={orch.takeover.generation}: {req.reason}", ok=True, ms=0.0)
            orch._broadcast_threadsafe(
                {"type": "duplex_state", "mode": "LISTEN", "paused": True, "generation": orch.takeover.generation}
            )
        return {"ok": True, "paused": orch.takeover.paused, "generation": orch.takeover.generation}

    @app.post("/api/resume")
    def resume():
        orch.frame_slot.force_refresh_sync(
            max_width=orch.cfg.duplex_frame_max_width,
            quality=orch.cfg.duplex_frame_quality,
        )
        orch.takeover.resume()
        orch.takeover.clear_screen_reverify()
        orch.planner._cancel_ev.clear()
        orch._suppress_routine_progress = False
        orch._last_activity_monotonic = time.monotonic()
        orch._push_log("takeover", "Resumed by user (screen re-verified)", ok=True, ms=0.0)
        return {"ok": True, "paused": orch.takeover.paused, "generation": orch.takeover.generation}

    @app.post("/api/duplex/reset")
    async def duplex_reset():
        return await orch.reset_session()

    @app.post("/api/media/reset")
    def media_reset():
        orch.media_context.reset()
        return {"ok": True, "media_context": orch.media_context.status()}

    @app.post("/api/interpreter")
    async def interpreter_toggle(req: InterpreterRequest):
        return await orch.set_interpreter_mode(req.enabled, req.target_language)

    @app.post("/api/kill")
    def kill(req: KillRequest):
        orch.kill_switch.trip(req.reason)
        orch.cancel_active(req.reason)
        orch._push_log("kill_switch", f"HALTED: {req.reason}", ok=False, ms=0.0)
        return orch.kill_switch.status()

    @app.post("/api/reset")
    def reset():
        orch.kill_switch.reset()
        orch.takeover.resume()
        orch.takeover.clear_screen_reverify()
        orch.idempotency.reset()
        orch.proactive.reset()
        orch._suppress_routine_progress = False
        orch._last_activity_monotonic = time.monotonic()
        with orch._lock:
            orch._state = "idle"
            orch._live_caption = "Kill-switch reset — live duplex ready"
        orch._push_log("safety", "Kill-switch reset — ready", ok=True, ms=0.0)
        return orch.kill_switch.status()

    @app.websocket("/ws/duplex")
    async def ws_duplex(ws: WebSocket):
        await ws.accept()
        orch._idle_sleeping = False
        orch._last_activity_monotonic = time.monotonic()
        async with orch._clients_lock:
            orch._clients.add(ws)
        try:
            await ws.send_json(
                {
                    "type": "hello",
                    "version": APP_VERSION,
                    "omni_ready": orch.omni.status()["ready"],
                    "paused": orch.takeover.paused,
                    "generation": orch.takeover.generation,
                    "interpreter_mode": orch._interpreter_mode,
                    "interpreter_lang": orch._interpreter_lang,
                    "eco_mode": orch.cfg.eco_mode,
                }
            )
            while True:
                msg = await ws.receive_json()
                mt = msg.get("type", "")
                if mt == "sys_audio_status":
                    orch._sys_audio_running = bool(msg.get("running"))
                    orch._sys_audio_error = str(msg.get("error", "") or "")[:180]
                elif mt == "sys_audio_heartbeat":
                    orch._sys_audio_callbacks = int(msg.get("audio_callbacks", 0) or 0)
                    orch._frames_streamed = max(
                        orch._frames_streamed, int(msg.get("frames_captured", 0) or 0)
                    )
                    orch._live_sys_rms = float(msg.get("sys_rms", 0.0) or 0.0)
                elif mt == "system_audio_chunk":
                    if orch._interpreter_mode:
                        continue
                    pcm_b64 = str(msg.get("pcm_f32_b64", ""))
                    sys_rms = float(msg.get("rms", 0.0) or 0.0)
                    if pcm_b64:
                        orch._last_activity_monotonic = time.monotonic()
                        orch._schedule_system_audio_chunk(pcm_b64, sys_rms)
                elif mt == "sys_audio_live_frame":
                    if (
                        not orch._interpreter_mode
                        or orch._interpreter_switching
                        or orch.kill_switch.tripped
                        or orch.takeover.paused
                    ):
                        continue
                    if bool(msg.get("claim_interp")):
                        orch._active_interp_ws = ws
                    elif orch._active_interp_ws is None:
                        orch._active_interp_ws = ws
                    elif orch._active_interp_ws is not ws:
                        continue
                    pcm_b64 = str(msg.get("pcm_f32_b64", ""))
                    if not pcm_b64:
                        continue
                    raw_pcm = b""
                    rms = float(msg.get("rms", 0.0) or 0.0)
                    try:
                        raw_pcm = base64.b64decode(pcm_b64)
                        if len(raw_pcm) >= 4:
                            arr = np.frombuffer(raw_pcm, dtype=np.float32)
                            if arr.size > 0:
                                rms = float(np.sqrt(np.mean(arr * arr)))
                    except Exception:
                        pass
                    orch._live_sys_rms = rms
                    orch._last_activity_monotonic = time.monotonic()
                    orch._idle_sleeping = False

                    should_flush = False
                    ended_with_pause = False
                    idle_clause = ""
                    if raw_pcm:
                        with orch._interp_lock:
                            if not orch._interp_pcm_chunks and rms < 0.0012:
                                idle_clause = orch._interp_clause_acc.flush_if_idle(
                                    time.monotonic(), min_age_s=1.2
                                )
                                if idle_clause and idle_clause != orch._interp_last_source_text:
                                    orch._interp_pending_clauses.append((time.monotonic(), idle_clause))
                                    orch._interp_last_source_text = idle_clause
                                else:
                                    idle_clause = ""
                            else:
                                orch._interp_pcm_chunks.append(raw_pcm)
                                if len(orch._interp_pcm_chunks) > 4:
                                    del orch._interp_pcm_chunks[:-4]
                                n_chunks = len(orch._interp_pcm_chunks)
                                if n_chunks >= 1 and rms < 0.0015:
                                    should_flush = True
                                    ended_with_pause = True
                                elif n_chunks >= 2:
                                    should_flush = True
                    if should_flush:
                        orch._schedule_interp_asr(ended_with_pause=ended_with_pause)
                    elif idle_clause:
                        ev = orch._interp_clause_ev
                        if ev is not None:
                            ev.set()
                        orch._record_history("interp_source", {"text": idle_clause})

                    try:
                        client_jpg = str(msg.get("jpeg_b64", "") or "")
                        if client_jpg:
                            ident = get_frontmost_identity()
                            if is_vault_app(ident.get("app", ""), ident.get("bundle_id", "")):
                                jpg_b64 = orch._get_decoupled_frame()
                            else:
                                jpg_b64 = client_jpg
                                orch._frame_seq += 1
                                orch._frames_streamed += 1
                                orch._visual_stale = False
                        else:
                            jpg_b64 = orch._get_decoupled_frame()
                        orch._interp_latest_jpg_b64 = jpg_b64
                    except Exception as exc:
                        await ws.send_json({"type": "error", "detail": str(exc)})
                elif mt == "speech_activity":
                    speaking = bool(msg.get("speaking"))
                    barge_in = bool(msg.get("barge_in"))
                    prev = orch._user_speaking
                    orch._user_speaking = speaking
                    orch._suspected_barge_in = speaking
                    if speaking:
                        orch._eco_throttled = False
                        if not prev:
                            orch._user_voice_turn_seq += 1
                            if not orch._interpreter_mode and not orch._interpreter_switching:
                                delta = orch.media_context.pop_delta_for_speech_onset()
                                if delta and orch._session is not None and orch._session.connected:
                                    asyncio.create_task(
                                        orch._session.send_standalone_event(
                                            f"media:{orch._next_task_seq()}", delta
                                        )
                                    )
                        was_sleeping = orch._idle_sleeping
                        orch._last_activity_monotonic = time.monotonic()
                        orch._idle_sleeping = False
                        if was_sleeping:
                            with orch._lock:
                                orch._live_caption = "Listening…"
                            asyncio.create_task(orch.ensure_session())
                        if barge_in:
                            gen = orch._session.mark_client_barge_in() if orch._session is not None else orch.takeover.generation
                            orch._duplex_mode = "LISTEN"
                            orch._push_log("barge_in", "Mic barge-in cut playback", ok=True, ms=0.0)
                            await orch._broadcast({"type": "duplex_state", "mode": "LISTEN", "barge_in": True, "generation": gen})
                    elif prev and not speaking:
                        orch._schedule_user_voice_asr()
                        await orch._flush_deferred_proactive()
                elif mt == "audio_frame":
                    if orch.kill_switch.tripped or orch.takeover.paused:
                        continue
                    if bool(msg.get("claim_audio")):
                        orch._active_audio_ws = ws
                    elif orch._active_audio_ws is None:
                        orch._active_audio_ws = ws
                    elif orch._active_audio_ws is not ws:
                        continue
                    pcm_b64 = str(msg.get("pcm_f32_b64", ""))
                    if not pcm_b64:
                        continue
                    frame_rms = 0.0
                    raw_pcm = b""
                    try:
                        raw_pcm = base64.b64decode(pcm_b64)
                        if len(raw_pcm) >= 4:
                            arr = np.frombuffer(raw_pcm, dtype=np.float32)
                            if arr.size > 0:
                                frame_rms = float(np.sqrt(np.mean(arr * arr)))
                                orch._last_mic_rms = frame_rms
                                if frame_rms >= 0.008:
                                    orch._idle_sleeping = False
                                    orch._eco_throttled = False
                                    orch._last_activity_monotonic = time.monotonic()
                                if orch._user_speaking or frame_rms >= 0.012:
                                    if orch._user_pcm_bytes < 960000:
                                        orch._user_pcm_chunks.append(raw_pcm)
                                        orch._user_pcm_bytes += len(raw_pcm)
                                elif orch._user_pcm_bytes >= 512000 and frame_rms < 0.008:
                                    orch._schedule_user_voice_asr()
                    except Exception:
                        pass
                    try:
                        if orch._interpreter_mode or orch._interpreter_switching:
                            continue
                        if orch._idle_sleeping and not orch._user_speaking:
                            continue
                        if orch._wake_frames_remaining > 0:
                            orch._wake_frames_remaining -= 1
                            orch._last_quiet_push_ts = time.monotonic()
                            orch._eco_throttled = False
                        elif orch.cfg.quiet_skip_enabled and not orch._user_speaking and orch._duplex_mode == "LISTEN":
                            now_q = time.monotonic()
                            if frame_rms >= orch.cfg.quiet_skip_rms:
                                orch._quiet_tail_frames = 2
                                orch._last_quiet_push_ts = now_q
                                orch._eco_throttled = False
                            elif orch._quiet_tail_frames > 0:
                                orch._quiet_tail_frames -= 1
                                orch._last_quiet_push_ts = now_q
                            elif (now_q - orch._last_quiet_push_ts) < orch.cfg.quiet_heartbeat_s:
                                orch._quiet_frames_skipped_total += 1
                                if orch._session is not None:
                                    orch._session.record_quiet_frame_skip()
                                orch._record_unit_beat("quiet", quiet_skipped=True)
                                continue
                            else:
                                orch._last_quiet_push_ts = now_q
                        else:
                            orch._quiet_tail_frames = 2
                            orch._last_quiet_push_ts = time.monotonic()
                        sess = await orch.ensure_session()
                        if frame_rms >= 0.010:
                            delta = orch.media_context.pop_delta_for_speech_onset()
                            if delta:
                                await sess.send_standalone_event(
                                    f"media:{orch._next_task_seq()}", delta
                                )
                        client_jpg = str(msg.get("jpeg_b64", "") or "")
                        if orch._should_throttle_eco_vision(
                            frame_rms=frame_rms, now_mono=time.monotonic()
                        ):
                            jpg_b64 = ""
                        elif client_jpg:
                            ident = get_frontmost_identity()
                            if is_vault_app(ident.get("app", ""), ident.get("bundle_id", "")):
                                jpg_b64 = orch._get_decoupled_frame()
                            else:
                                jpg_b64 = client_jpg
                                orch._frame_seq += 1
                                orch._frames_streamed += 1
                                orch._visual_stale = False
                                orch._screen_permission_ok = True
                        else:
                            jpg_b64 = orch._get_decoupled_frame()
                        await sess.push_frame(pcm_b64, jpg_b64)
                    except Exception as exc:
                        await ws.send_json({"type": "error", "detail": str(exc)})
                elif mt == "user_takeover":
                    if orch.takeover.pause("Physical mouse/keyboard takeover"):
                        orch._push_log(
                            "takeover",
                            f"Paused gen={orch.takeover.generation} by physical input",
                            ok=True,
                            ms=0.0,
                        )
                        await orch._broadcast(
                            {
                                "type": "duplex_state",
                                "mode": "LISTEN",
                                "paused": True,
                                "generation": orch.takeover.generation,
                            }
                        )
                elif mt == "text_goal":
                    txt = str(msg.get("text", "")).strip()
                    if txt:
                        res = orch.run_text_task(TaskRequest(goal=txt))
                        await ws.send_json({"type": "task_result", **res})
        except (WebSocketDisconnect, RuntimeError):
            pass
        except Exception as exc:
            if getattr(getattr(ws, "client_state", None), "name", "") != "DISCONNECTED":
                orch._push_log("ws_duplex", f"{type(exc).__name__}: {exc}", ok=False, ms=0.0)
        finally:
            if orch._active_audio_ws is ws:
                orch._active_audio_ws = None
            if orch._active_interp_ws is ws:
                orch._active_interp_ws = None
            async with orch._clients_lock:
                orch._clients.discard(ws)

    return app

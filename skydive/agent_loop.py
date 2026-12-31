"""Multi-step Observe -> Plan -> Speak -> Act -> Verify AgentLoop for MLXLocalSkydive v2.0.

Key guarantees:
  - Every action comes from the real Visual Action Brain (`Swift-Qwen4-35B:codex` via oMLX/OXIL).
  - Speaks live progress updates (`say`) via persistent Supertonic 3 MLX TTS *before/while* acting.
  - Enforces 3-tier safety: Tier 3 actions (`send_mail`, `delete_file`, `run_shell`) ALWAYS pause
    in `waiting_confirm` until the user explicitly approves or denies in the HUD / voice.
  - Instant barge-in cancellation stops active TTS and aborts pending steps cleanly.
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .overlay import OverlayClient
from .ptc_executor import ActionResult, PTCExecutor
from .safety import (
    KillSwitch,
    PendingConfirmation,
    PermissionTier,
    SafetyViolation,
    classify_action_tier,
    make_pending_confirmation,
)
from .screen_capture import IncrementalScreenCapture
from .visual_brain import VisualBrain

AGENT_SYSTEM_PROMPT = (
    "You are MLXLocalSkydive, a real macOS voice+vision desktop agent running locally on Apple Silicon.\n"
    "You work in a multi-step loop: inspect the current screen screenshot + active app + prior steps, "
    "then output STRICT single-line JSON (no markdown fences, no prose) for the NEXT step:\n"
    '{"thought":"brief observation of screen","say":"short <=10 word live voice update",'
    '"done":false,"actions":[...],"final_reply":""}\n'
    "Available actions:\n"
    '- {"action":"open_app","app":"<any installed macOS app, e.g. WeChat, Google Chrome, Safari, Finder, Calculator, Notes, TextEdit, Calendar, Music, Lark, Preview, Dictionary, Clock, or Chinese name like 微信>"}\n'
    '- {"action":"focus_app","app":"..."}\n'
    '- {"action":"tile_windows","left":"TextEdit","right":"Calculator","top_offset":56,"gap":20,"reserve_bottom":250}\n'
    '- {"action":"open_url","url":"https://...","app":"Google Chrome","new_window":false}\n'
    '- {"action":"switch_tab","index":2,"app":"Google Chrome"}\n'
    '- {"action":"scroll","dx":0,"dy":-6}\n'
    '- {"action":"click","x":500,"y":300,"app":"..."}\n'
    '- {"action":"type_text","text":"...","app":"..."}\n'
    '- {"action":"press_keys","keys":["return"],"modifiers":["command"],"app":"..."}\n'
    '- {"action":"calculate_and_read","expr":"47*16"}\n'
    '- {"action":"write_note","title":"...","body":"Result: {{CALC_RESULT}}"}\n'
    '- {"action":"create_folder","path":"/tmp/..."}\n'
    '- {"action":"move_file","src":"/tmp/...","dst_dir":"/tmp/..."}\n'
    '- {"action":"write_file","path":"/tmp/...","content":"..."}\n'
    '- {"action":"compose_mail_draft","to":"a@b.com","subject":"...","body":"...","attachment":"/Users/.../file"}\n'
    '- {"action":"send_mail","to":"a@b.com","subject":"..."}  (Tier 3: ALWAYS pauses for user confirmation!)\n'
    '- {"action":"delete_file","path":"/tmp/..."}  (Tier 3: ALWAYS pauses for user confirmation!)\n'
    '- {"action":"wait","seconds":0.6}\n'
    "Rules:\n"
    "1. Batch 1-4 logically safe actions per step. Always provide a concise natural `say` update.\n"
    "2. Match the user's language in `say` and `final_reply` (reply in Chinese if the user speaks/types Chinese; reply in English if English).\n"
    "3. For simple app launch requests (like 打开微信 / Open WeChat), emit open_app in step 1 and verify on step 2 before setting done=true.\n"
    "4. Never hallucinate results. After executing actions, verify the screen on the next step before setting done=true.\n"
    "5. When the user's goal is achieved and visible, set done=true, actions=[], and write a crisp final_reply."
)


def _get_frontmost_context() -> dict[str, str]:
    """Read frontmost app name & window title without triggering Mail/Finder popups."""
    try:
        out = subprocess.check_output(
            [
                "osascript",
                "-e",
                '''tell application "System Events"
  set frontApp to name of first application process whose frontmost is true
  set winTitle to ""
  try
    if (count of windows of process frontApp) > 0 then
      set winTitle to name of window 1 of process frontApp
    end if
  end try
  return frontApp & "|||" & winTitle
end tell''',
            ],
            text=True,
            timeout=2.5,
        ).strip()
        parts = out.split("|||", 1)
        return {"app": parts[0].strip(), "window": parts[1].strip() if len(parts) > 1 else ""}
    except Exception:
        return {"app": "", "window": ""}


def parse_agent_step_json(raw: str) -> dict[str, Any]:
    """Parse strict agentic JSON output with resilient fallback."""
    text = (raw or "").strip()
    if "</think>" in text:
        text = text.split("</think>")[-1].strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    obj: Optional[dict[str, Any]] = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            obj = parsed
    except Exception:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if m:
            try:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict):
                    obj = parsed
            except Exception:
                obj = None
    if obj is None:
        return {
            "thought": text[:180],
            "say": "",
            "done": True,
            "actions": [],
            "final_reply": text[:200],
        }
    actions = obj.get("actions")
    if not isinstance(actions, list):
        actions = []
    return {
        "thought": str(obj.get("thought", "")).strip(),
        "say": str(obj.get("say", "")).strip(),
        "done": bool(obj.get("done", False)),
        "actions": [a for a in actions if isinstance(a, dict)],
        "final_reply": str(obj.get("final_reply", "")).strip(),
    }


@dataclass
class AgentStepRecord:
    step: int
    thought: str
    say: str
    done: bool
    vlm_ms: float
    ttft_ms: float
    actions: list[dict[str, Any]] = field(default_factory=list)
    results: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "thought": self.thought,
            "say": self.say,
            "done": self.done,
            "vlm_ms": round(self.vlm_ms, 1),
            "ttft_ms": round(self.ttft_ms, 1),
            "actions": self.actions,
            "results": self.results,
        }


@dataclass
class TaskRunReport:
    task_id: str
    goal: str
    status: str  # "completed" | "cancelled" | "halted" | "max_steps" | "error"
    final_reply: str
    total_ms: float
    steps: list[AgentStepRecord] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "status": self.status,
            "final_reply": self.final_reply,
            "total_ms": round(self.total_ms, 1),
            "step_count": len(self.steps),
            "steps": [s.to_dict() for s in self.steps],
            "error": self.error,
        }


class AgentLoop:
    """Real multi-step desktop agent orchestrating Observe -> Plan -> Speak -> Act -> Verify."""

    def __init__(
        self,
        capture: IncrementalScreenCapture,
        visual_brain: VisualBrain,
        executor: PTCExecutor,
        tts: Any,
        kill_switch: KillSwitch,
        overlay: Optional[OverlayClient] = None,
        on_event: Optional[Callable[[dict[str, Any]], None]] = None,
        context_provider: Optional[Callable[[], dict[str, str]]] = None,
        confirm_timeout_s: float = 60.0,
    ) -> None:
        self.capture = capture
        self.visual_brain = visual_brain
        self.executor = executor
        self.tts = tts
        self.kill_switch = kill_switch
        self.overlay = overlay
        self.on_event = on_event
        self.context_provider = context_provider or _get_frontmost_context
        self.confirm_timeout_s = confirm_timeout_s

        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._confirm_event = threading.Event()
        self._pending_confirm: Optional[PendingConfirmation] = None
        self._active_task_id = ""
        self._active_goal = ""
        self._step_index = 0
        self._last_report: Optional[TaskRunReport] = None

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event:
            try:
                self.on_event(event)
            except Exception:
                pass

    def pending_confirmation(self) -> Optional[dict[str, Any]]:
        with self._lock:
            return self._pending_confirm.to_dict() if self._pending_confirm else None

    def resolve_confirmation(self, confirm_id: str, approve: bool) -> dict[str, Any]:
        """Resolve a waiting Tier 3 confirmation card (from HUD button or voice)."""
        with self._lock:
            pc = self._pending_confirm
            if pc is None:
                return {"ok": False, "error": "No pending confirmation."}
            if confirm_id and pc.confirm_id != confirm_id:
                return {"ok": False, "error": f"Confirmation ID mismatch (expected {pc.confirm_id})."}
            pc.decision = "approved" if approve else "denied"
            pc.decided_at = time.time()
            self._confirm_event.set()
            return {"ok": True, "confirm_id": pc.confirm_id, "decision": pc.decision}

    def cancel_active(self, reason: str = "User interrupted") -> None:
        """Immediately stop TTS and cancel any running loop or waiting confirmation."""
        self._cancel_event.set()
        self.tts.stop_playback()
        with self._lock:
            if self._pending_confirm and self._pending_confirm.decision is None:
                self._pending_confirm.decision = "denied"
                self._confirm_event.set()
        self._emit({"type": "state", "state": "idle", "caption": f"Interrupted: {reason}"})

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_task_id": self._active_task_id,
                "active_goal": self._active_goal,
                "step_index": self._step_index,
                "pending_confirmation": self._pending_confirm.to_dict() if self._pending_confirm else None,
                "last_report": self._last_report.to_dict() if self._last_report else None,
            }

    def _wait_for_tier3(self, action: dict[str, Any], speak_ack: bool) -> bool:
        pc = make_pending_confirmation(action)
        with self._lock:
            self._pending_confirm = pc
            self._confirm_event.clear()
        self._emit(
            {
                "type": "confirm_required",
                "state": "waiting_confirm",
                "caption": f"Confirm required: {pc.summary}",
                "pending_confirmation": pc.to_dict(),
            }
        )
        if speak_ack:
            self.tts.speak(f"Please confirm: {pc.summary}", blocking=False)

        self._confirm_event.wait(timeout=self.confirm_timeout_s)
        with self._lock:
            decision = pc.decision
            self._pending_confirm = None
        self._emit({"type": "confirm_cleared", "pending_confirmation": None})
        return decision == "approved"

    def run_task(
        self,
        goal: str,
        max_steps: int = 6,
        speak_ack: bool = True,
        task_id: Optional[str] = None,
    ) -> TaskRunReport:
        """Execute a real multi-step desktop task until done, cancelled, or max_steps."""
        t_start = time.perf_counter()
        tid = task_id or uuid.uuid4().hex[:8]
        self._cancel_event.clear()
        with self._lock:
            self._active_task_id = tid
            self._active_goal = goal
            self._step_index = 0

        report = TaskRunReport(
            task_id=tid,
            goal=goal,
            status="completed",
            final_reply="",
            total_ms=0.0,
        )
        history_lines: list[str] = []

        try:
            b = self.kill_switch.bounds
            for step_num in range(1, max(1, max_steps) + 1):
                self.kill_switch.assert_clear()
                if self._cancel_event.is_set():
                    report.status = "cancelled"
                    report.final_reply = "Stopped."
                    break

                with self._lock:
                    self._step_index = step_num

                self._emit(
                    {
                        "type": "state",
                        "state": "thinking",
                        "step_index": step_num,
                        "caption": f"Step {step_num}/{max_steps}: Observing screen…",
                    }
                )
                frames = self.capture.capture_split_regions(b.width, b.height)
                ctx = self.context_provider()
                hist_block = "\n".join(history_lines[-8:]) if history_lines else "(none yet)"
                prompt = (
                    f"User goal: {goal}\n"
                    f"Step: {step_num} of {max_steps}\n"
                    f"Frontmost app: {ctx.get('app', '')} | Window: {ctx.get('window', '')}\n"
                    f"Last calc result: {self.executor._last_calc_result or '(none)'}\n"
                    f"Prior steps:\n{hist_block}\n"
                    "Output the next strict JSON step."
                )

                decision = self.visual_brain.plan(
                    frames,
                    prompt,
                    system_prompt=AGENT_SYSTEM_PROMPT,
                    max_tokens=360,
                )
                if decision.error:
                    report.status = "error"
                    report.error = decision.error
                    self._emit({"type": "log", "action": "visual_brain", "detail": decision.error, "ok": False, "ms": decision.total_ms})
                    break

                parsed = parse_agent_step_json(decision.raw_text)
                self._emit(
                    {
                        "type": "visual",
                        "visual": decision.to_dict(),
                        "caption": parsed["say"] or parsed["thought"][:90],
                        "log": {
                            "action": "visual_brain",
                            "detail": f"step {step_num} TTFT {decision.ttft_ms:.0f}ms | {len(parsed['actions'])} act(s)",
                            "ok": True,
                            "ms": decision.total_ms,
                        },
                    }
                )

                step_rec = AgentStepRecord(
                    step=step_num,
                    thought=parsed["thought"],
                    say=parsed["say"],
                    done=parsed["done"],
                    vlm_ms=decision.total_ms,
                    ttft_ms=decision.ttft_ms,
                    actions=parsed["actions"],
                )

                # Live mid-task voice feedback spoken right as execution begins!
                if speak_ack and parsed["say"] and not parsed["done"]:
                    self.tts.speak(parsed["say"], blocking=False)

                if parsed["actions"]:
                    self._emit(
                        {
                            "type": "state",
                            "state": "executing",
                            "step_index": step_num,
                            "caption": parsed["say"] or f"Executing {len(parsed['actions'])} action(s)…",
                        }
                    )
                    if self.overlay:
                        self.overlay.set_boxes([], caption=parsed["say"] or f"Step {step_num}: Executing…", caption_pos=(36, 36))

                    for act in parsed["actions"]:
                        self.kill_switch.assert_clear()
                        if self._cancel_event.is_set():
                            report.status = "cancelled"
                            break

                        tier = classify_action_tier(act)
                        approved = False
                        if tier == PermissionTier.TIER3_CONFIRM:
                            approved = self._wait_for_tier3(act, speak_ack=speak_ack)
                            if not approved:
                                res = ActionResult(
                                    str(act.get("action", "")),
                                    act,
                                    False,
                                    0.0,
                                    "Denied or timed out waiting for user confirmation.",
                                )
                                step_rec.results.append(res.to_dict())
                                history_lines.append(f"Step {step_num} {res.action}: DENIED by user")
                                self._emit({"type": "log", "action": res.action, "detail": res.detail, "ok": False, "ms": 0.0})
                                if speak_ack:
                                    self.tts.speak("Action cancelled.", blocking=False)
                                report.status = "cancelled"
                                report.final_reply = "Action cancelled by user."
                                break

                        try:
                            res = self.executor.execute_single(act, tier3_approved=approved)
                        except SafetyViolation as exc:
                            res = ActionResult(str(act.get("action", "")), act, False, 0.0, str(exc))
                        except Exception as exc:
                            res = ActionResult(str(act.get("action", "")), act, False, 0.0, f"{type(exc).__name__}: {exc}")

                        step_rec.results.append(res.to_dict())
                        history_lines.append(
                            f"Step {step_num} {res.action}: {'OK' if res.ok else 'ERR'} ({res.detail[:80]})"
                        )
                        self._emit({"type": "log", "action": res.action, "detail": res.detail, "ok": res.ok, "ms": res.elapsed_ms})

                report.steps.append(step_rec)

                if report.status == "cancelled":
                    break
                if parsed["done"] or not parsed["actions"]:
                    report.status = "completed"
                    report.final_reply = parsed["final_reply"] or parsed["say"] or "Done."
                    if speak_ack and report.final_reply:
                        self.tts.speak(report.final_reply, blocking=False)
                    break
                time.sleep(0.28)
            else:
                report.status = "max_steps"
                report.final_reply = f"Stopped after {max_steps} steps."
        except SafetyViolation as exc:
            report.status = "halted"
            report.error = str(exc)
            report.final_reply = str(exc)
        except Exception as exc:
            report.status = "error"
            report.error = f"{type(exc).__name__}: {exc}"
            report.final_reply = report.error
        finally:
            report.total_ms = (time.perf_counter() - t_start) * 1000.0
            with self._lock:
                self._active_task_id = ""
                self._active_goal = ""
                self._pending_confirm = None
                self._last_report = report
            final_state = "halted" if self.kill_switch.tripped else "idle"
            self._emit(
                {
                    "type": "done",
                    "state": final_state,
                    "caption": report.final_reply or report.status,
                    "report": report.to_dict(),
                }
            )
        return report

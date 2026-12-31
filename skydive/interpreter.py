"""Native simultaneous interpreter pipeline extracted from orchestrator.py (v4.1).

Includes:
  - Overlapping AGC clause stitching & WSOLA whole-utterance pacing
  - 1x fast ASR retry + explicit `asr_errors` telemetry + non-blocking UI warning toast
  - Bounded bilingual transcript buffer with Markdown / JSON export
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import re
import subprocess
import threading
import time
from collections import deque
from typing import Any

import numpy as np

from .media_context import transcribe_pcm_f32_omlx
from .minicpm_core import (
    FullDuplexSession,
    build_interpreter_prompt,
    normalize_interpreter_lang,
)
from .clipboard_ax import get_frontmost_identity

_INTERP_EXIT_RE = re.compile(
    r"停止翻译|退出翻译|退出同传|关闭翻译|不用翻译|别翻译了|stop\s+translat|exit\s+interpret|stop\s+interpret",
    re.I,
)
_SILENT_1S_B64 = base64.b64encode(np.zeros(16000, dtype=np.float32).tobytes()).decode("ascii")
_INTERP_OVERLAP_BYTES = 6400 * 4  # 0.40s @ 16 kHz float32
_DANGLING_TAIL_RE = re.compile(
    r"(而且|但是|因为|所以|如果|或者|然后|那么|就是|虽然|不过|另外|其次|首先|比如说|"
    r"连个|个人|这里说的|这一代|下一代|的|地|得|把|被|给|在|和|与|或|是|有|个|这|那|"
    r"台|款|国|看|说|用|拍|做|来|去|了)$"
)


def _normalize_pcm_agc(raw_pcm: bytes, target_rms: float = 0.12, max_gain: float = 15.0) -> str:
    """Apply smooth AGC to quiet ScreenCaptureKit audio before oMLX Qwen3-ASR."""
    if not raw_pcm:
        return ""
    arr = np.frombuffer(raw_pcm, dtype=np.float32)
    if arr.size == 0:
        return ""
    rms = float(np.sqrt(np.mean(arr * arr)))
    if rms >= 1e-4 and rms < target_rms:
        gain = min(max_gain, target_rms / rms)
        arr = arr * gain
    clipped = np.clip(arr, -0.98, 0.98).astype(np.float32, copy=False)
    return base64.b64encode(clipped.tobytes()).decode("ascii")


def _clean_interp_clause(text: str) -> str:
    """Normalize and reject punctuation-only or single-char ASR noise."""
    s = " ".join((text or "").replace("\r", " ").replace("\n", " ").split()).strip()
    if not s:
        return ""
    stripped = s.strip(".,!?;:。，！？；：、-—…~`'\"()[] ")
    if len(stripped) < 2:
        return ""
    return s


def _merge_overlap_text(carry: str, new_text: str) -> str:
    """Merge carry-over fragment with new ASR chunk, deduplicating overlapping boundary chars."""
    c = (carry or "").rstrip("。！？?!.… ").strip()
    n = (new_text or "").strip()
    if not c:
        return n
    if not n:
        return c
    max_k = min(10, len(c), len(n))
    for k in range(max_k, 0, -1):
        if c[-k:].lower() == n[:k].lower():
            rem = n[k:]
            return c + rem
    if c[-1].isascii() and c[-1].isalnum() and n[0].isascii() and n[0].isalnum():
        return f"{c} {n}"
    return c + n


class _ClauseAccumulator:
    """Stitch 2.0s overlapping ASR slices into complete clauses before translation."""

    def __init__(self) -> None:
        self.carry: str = ""
        self.carry_since: float = 0.0

    def reset(self) -> None:
        self.carry = ""
        self.carry_since = 0.0

    def feed(self, new_text: str, now_mono: float, ended_with_pause: bool = False) -> str:
        cleaned = _clean_interp_clause(new_text)
        if not cleaned and not self.carry:
            return ""
        combined = _merge_overlap_text(self.carry, cleaned)
        if ended_with_pause:
            self.reset()
            return combined if len(combined.strip(".,!?;:。，！？；：、-—…~`'\"()[] ")) >= 2 else ""

        body = combined.rstrip("。！？?!.… ").strip()
        last_pos = -1
        for ch in "。！？；，!?;,":
            idx = body.rfind(ch)
            if idx > last_pos:
                last_pos = idx
        if last_pos >= 0:
            head = body[: last_pos + 1].strip()
            if len(head.strip("，。！？；,.!?; ")) >= 6:
                rem = body[last_pos + 1 :].strip()
                self.carry = rem
                self.carry_since = now_mono if rem else 0.0
                return head

        age = (now_mono - self.carry_since) if self.carry_since > 0 else 0.0
        dangling = bool(_DANGLING_TAIL_RE.search(body)) or len(body) < 10
        if (not dangling and len(body) >= 18) or len(body) >= 32 or (self.carry_since > 0 and age >= 3.4):
            self.reset()
            return combined
        self.carry = body
        if not self.carry_since:
            self.carry_since = now_mono
        return ""

    def flush_if_idle(self, now_mono: float, min_age_s: float = 1.2) -> str:
        if self.carry and self.carry_since > 0 and (now_mono - self.carry_since) >= min_age_s:
            out = self.carry
            self.reset()
            return out
        return ""


def _choose_interp_tempo(raw_dur_s: float, has_backlog: bool) -> float:
    """Select gentle WSOLA tempo so spoken English keeps pace with continuous Mandarin."""
    if raw_dur_s <= 0.1:
        return 1.0
    if raw_dur_s <= 1.85 and not has_backlog:
        return 1.08
    if raw_dur_s <= 2.45 and not has_backlog:
        return 1.18
    return round(min(1.32, max(1.22, raw_dur_s / 2.00)), 2)


def _apply_atempo_f32le(raw_pcm: bytes, rate: float) -> bytes:
    """Run whole-utterance time-domain WSOLA (ffmpeg atempo) on 24 kHz mono float32 PCM."""
    if not raw_pcm or abs(rate - 1.0) < 0.03:
        return raw_pcm
    clamped = max(0.85, min(1.38, float(rate)))
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-loglevel", "error",
                "-f", "f32le", "-ar", "24000", "-ac", "1", "-i", "pipe:0",
                "-filter:a", f"atempo={clamped:.3f}",
                "-f", "f32le", "-ar", "24000", "-ac", "1", "pipe:1",
            ],
            input=raw_pcm,
            capture_output=True,
            timeout=5.0,
        )
        if proc.returncode == 0 and len(proc.stdout) >= 4:
            return proc.stdout
    except Exception:
        pass
    return raw_pcm


def _select_fresh_interp_clause(
    pending: deque[tuple[float, str]],
    now_mono: float,
    max_age_s: float = 5.5,
    max_combined_chars: int = 45,
    max_out_chars: int = 160,
) -> tuple[str, int]:
    """Drop stale clauses (>max_age_s) and return latest-only text (or 2 short clauses <=45 chars)."""
    fresh: list[str] = []
    dropped = 0
    while pending:
        ts, text = pending.popleft()
        if (now_mono - ts) > max_age_s:
            dropped += 1
        else:
            fresh.append(text)
    if not fresh:
        return "", dropped
    if len(fresh) >= 2 and (len(fresh[-2]) + 1 + len(fresh[-1])) <= max_combined_chars:
        chosen = f"{fresh[-2]} {fresh[-1]}"
    else:
        chosen = fresh[-1]
    return chosen.strip()[:max_out_chars], dropped


def format_transcript_markdown(entries: list[dict[str, Any]], target_lang: str = "en") -> str:
    """Format bilingual interpreter entries as clean timestamped Markdown."""
    lines = [
        f"# MLXLocalSkydive Bilingual Transcript (→ {target_lang.upper()})",
        "",
    ]
    if not entries:
        lines.append("_No interpreted utterances recorded yet._")
        return "\n".join(lines) + "\n"
    for item in entries:
        ts_val = float(item.get("ts") or 0.0)
        stamp = datetime.datetime.fromtimestamp(ts_val).strftime("%H:%M:%S") if ts_val > 0 else "--:--:--"
        src = str(item.get("source") or "").strip()
        dst = str(item.get("translated") or "").strip()
        lines.append(f"- `[{stamp}]` **SRC:** {src} → **{str(item.get('lang') or target_lang).upper()}:** {dst}")
    return "\n".join(lines) + "\n"


class InterpreterMixin:
    """Mixin providing resilient simultaneous interpretation + transcript export."""

    def _emit_interp_warning(self, message: str) -> None:
        self._interp_asr_errors += 1
        self._push_log("interpreter", message, ok=False, ms=0.0)
        self._broadcast_threadsafe(
            {
                "type": "warning",
                "scope": "interpreter",
                "message": message,
                "asr_errors": self._interp_asr_errors,
                "ts": round(time.time(), 2),
            }
        )

    def _transcribe_with_retry(self, pcm_b64: str, raw_rms: float) -> str:
        """Call oMLX ASR with 1 fast retry on empty speech-energy response or exception."""
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                txt = transcribe_pcm_f32_omlx(
                    pcm_b64,
                    base_url=self.cfg.omlx_base_url,
                    model=self.cfg.omlx_asr_model,
                )
                cleaned = _clean_interp_clause(txt)
                if cleaned:
                    return cleaned
                if raw_rms < 0.004 or attempt == 1:
                    if raw_rms >= 0.004 and attempt == 1:
                        self._emit_interp_warning(
                            "ASR returned empty transcript on audible speech after 1 retry."
                        )
                    return ""
            except Exception as exc:
                last_exc = exc
                if attempt == 1:
                    self._emit_interp_warning(f"ASR failed after retry: {type(exc).__name__}: {exc}")
                    return ""
            time.sleep(0.15)
        if last_exc is not None:
            self._emit_interp_warning(f"ASR failed: {last_exc}")
        return ""

    def _schedule_interp_asr(self, ended_with_pause: bool = False) -> bool:
        with self._interp_lock:
            if self._interp_asr_inflight or not self._interp_pcm_chunks:
                return False
            raw = b"".join(self._interp_pcm_chunks)
            self._interp_pcm_chunks.clear()
            full_raw = self._interp_overlap_tail + raw
            self._interp_overlap_tail = b"" if ended_with_pause else raw[-_INTERP_OVERLAP_BYTES:]
            self._interp_asr_inflight = True
            self._interp_first_clause_done = True
            epoch = self._interp_epoch

        def _worker() -> None:
            try:
                arr = np.frombuffer(full_raw, dtype=np.float32) if full_raw else np.zeros(0, dtype=np.float32)
                raw_rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
                pcm_b64 = _normalize_pcm_agc(full_raw)
                if not pcm_b64:
                    return
                cleaned = self._transcribe_with_retry(pcm_b64, raw_rms=raw_rms)
                if not cleaned or not self._interpreter_mode or epoch != self._interp_epoch:
                    return
                app_name = ""
                win_title = ""
                try:
                    ident = get_frontmost_identity()
                    app_name = str(ident.get("app", "") or "")
                    win_title = str(ident.get("window_title", "") or "")
                except Exception:
                    pass
                self.media_context.ingest_transcript(
                    cleaned,
                    app=app_name,
                    window_title=win_title,
                    sys_rms=self._live_sys_rms,
                )
                with self._interp_lock:
                    if epoch != self._interp_epoch or not self._interpreter_mode:
                        return
                    ready_clause = self._interp_clause_acc.feed(
                        cleaned, time.monotonic(), ended_with_pause=ended_with_pause
                    )
                    if not ready_clause or ready_clause == self._interp_last_source_text:
                        return
                    self._interp_pending_clauses.append((time.monotonic(), ready_clause))
                    self._interp_last_source_text = ready_clause
                loop = self._main_loop
                ev = self._interp_clause_ev
                if loop and loop.is_running() and ev is not None:
                    loop.call_soon_threadsafe(ev.set)
                self._record_history("interp_source", {"text": ready_clause})
            finally:
                with self._interp_lock:
                    self._interp_asr_inflight = False

        threading.Thread(target=_worker, daemon=True).start()
        return True

    def _record_interp_transcript(self, source: str, translated: str, tempo: float) -> None:
        if not translated:
            return
        with self._interp_lock:
            self._interp_transcript.append(
                {
                    "ts": round(time.time(), 2),
                    "source": source,
                    "translated": translated,
                    "lang": self._interpreter_lang,
                    "tempo": round(float(tempo), 2),
                }
            )

    def get_interpreter_transcript(self, fmt: str = "json") -> dict[str, Any] | str:
        with self._interp_lock:
            items = list(self._interp_transcript)
            lang = self._interpreter_lang
        if fmt.strip().lower() in ("md", "markdown"):
            return format_transcript_markdown(items, target_lang=lang)
        return {"ok": True, "count": len(items), "target_language": lang, "items": items}

    async def _interp_pump_loop(self) -> None:
        """Fast-pump interpreter clauses at full Metal speed + whole-utterance WSOLA atempo."""
        if self._interp_clause_ev is None:
            self._interp_clause_ev = asyncio.Event()
        while self._interpreter_mode:
            try:
                if not self._interp_pending_clauses:
                    try:
                        await asyncio.wait_for(self._interp_clause_ev.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    self._interp_clause_ev.clear()
                if (
                    not self._interpreter_mode
                    or self._interpreter_switching
                    or self.kill_switch.tripped
                    or self.takeover.paused
                ):
                    await asyncio.sleep(0.05)
                    continue

                now_mono = time.monotonic()
                with self._interp_lock:
                    chosen_clause, dropped_n = _select_fresh_interp_clause(
                        self._interp_pending_clauses,
                        now_mono,
                        max_age_s=5.0,
                        max_combined_chars=52,
                        max_out_chars=180,
                    )
                    self._interp_clauses_dropped_stale += dropped_n
                    if chosen_clause:
                        self._interp_last_dispatch_ts = now_mono
                        self._interp_clauses_translated += 1
                if not chosen_clause:
                    continue

                sess = await self.ensure_session()
                epoch = self._interp_epoch
                jpg_b64 = self._interp_latest_jpg_b64 or self._get_decoupled_frame()
                self._interp_utt_pcm.clear()
                self._interp_utt_text.clear()
                self._interp_last_audio_ts = 0.0
                sess._interp_turn_ready = False
                self._last_activity_monotonic = time.monotonic()

                tag = f"[TRANSLATE_TO_{self._interpreter_lang.upper()}]"
                await sess.send_standalone_event(
                    f"interp:{self._next_task_seq()}",
                    f"{tag} {chosen_clause}",
                )

                for step in range(6):
                    if (
                        not self._interpreter_mode
                        or self._interpreter_switching
                        or epoch != self._interp_epoch
                        or self.kill_switch.tripped
                        or not sess.connected
                    ):
                        break
                    await sess.push_frame(_SILENT_1S_B64, jpg_b64)
                    try:
                        await asyncio.wait_for(sess._unit_committed_ev.wait(), timeout=6.0)
                    except asyncio.TimeoutError:
                        break
                    if sess._interp_turn_ready:
                        break
                    if step >= 1 and sess._last_mode == "LISTEN" and not self._interp_utt_text:
                        break

                wait_start = time.monotonic()
                while (time.monotonic() - wait_start) < 0.32:
                    if not self._interpreter_mode or epoch != self._interp_epoch:
                        break
                    last_a = self._interp_last_audio_ts
                    if last_a > 0 and (time.monotonic() - last_a) >= 0.14:
                        break
                    await asyncio.sleep(0.02)

                raw_pcm = b"".join(self._interp_utt_pcm)
                utt_text = "".join(self._interp_utt_text).strip()
                self._interp_utt_pcm.clear()
                self._interp_utt_text.clear()

                if raw_pcm and self._interpreter_mode and epoch == self._interp_epoch:
                    raw_dur_s = (len(raw_pcm) // 4) / 24000.0
                    has_backlog = len(self._interp_pending_clauses) > 0
                    rate = _choose_interp_tempo(raw_dur_s, has_backlog)
                    self._interp_last_rate = rate
                    loop = asyncio.get_running_loop()
                    out_pcm = await loop.run_in_executor(None, _apply_atempo_f32le, raw_pcm, rate)
                    out_b64 = base64.b64encode(out_pcm).decode("ascii")
                    gen = sess._playback_generation
                    if utt_text:
                        with self._lock:
                            self._last_ai_text = utt_text[-180:]
                            self._live_caption = self._last_ai_text
                        self._record_interp_transcript(chosen_clause, utt_text, rate)
                        self._record_history("ai_reply", {"text": utt_text})
                    await self._broadcast(
                        {
                            "type": "audio_delta",
                            "audio_f32_b64": out_b64,
                            "text": utt_text,
                            "source_text": chosen_clause,
                            "generation": gen,
                            "decision_ms": round(self._decision_ms, 1),
                            "tempo": rate,
                        }
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._emit_interp_warning(f"Interpreter pump error: {exc}")
                await asyncio.sleep(0.15)

    async def set_interpreter_mode(self, enabled: bool, target_language: str = "en") -> dict[str, Any]:
        """Swap cleanly between normal tool/co-watch session and zero-tool native interpreter session."""
        lang = normalize_interpreter_lang(target_language)
        async with self._session_lock:
            self._interpreter_switching = True
            self._interpreter_mode = bool(enabled)
            self._interpreter_lang = lang
            old_task = self._interp_pump_task
            self._interp_pump_task = None
            if old_task is not None and not old_task.done():
                old_task.cancel()
                try:
                    await old_task
                except (asyncio.CancelledError, Exception):
                    pass
            with self._interp_lock:
                self._interp_epoch += 1
                self._interp_pcm_chunks.clear()
                self._interp_pending_clauses.clear()
                self._interp_clause_acc.reset()
                self._interp_overlap_tail = b""
                self._interp_first_clause_done = False
                self._interp_last_dispatch_ts = 0.0
                self._interp_last_source_text = ""
                if enabled:
                    self._interp_clauses_translated = 0
                    self._interp_clauses_dropped_stale = 0
                    self._interp_asr_errors = 0
                else:
                    self._active_interp_ws = None
            self._interp_utt_pcm.clear()
            self._interp_utt_text.clear()
            self._interp_last_audio_ts = 0.0
            self._interp_latest_jpg_b64 = ""
            self._interp_last_rate = 1.0
            try:
                if self._session is not None:
                    await self._session.close()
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
                if enabled:
                    await self._session.connect(
                        system_prompt_override=build_interpreter_prompt(lang),
                        include_tools=False,
                    )
                    self._interp_clause_ev = asyncio.Event()
                    self._interp_pump_task = asyncio.create_task(self._interp_pump_loop())
                    cap = f"Live Interpret ON (→ {lang.upper()}) — ⌥T or say stop translating"
                else:
                    extra_ctx = self._build_foreground_extra_context()
                    await self._session.connect(
                        extra_system_context=extra_ctx,
                        include_tools=True,
                        lean_tools=self.cfg.foreground_lean,
                    )
                    cap = "MiniCPM-o 5.5 live — speak naturally (EN/中文)"
                with self._lock:
                    self._duplex_mode = "LISTEN"
                    self._state = "idle"
                    self._last_ai_text = ""
                    self._turn_ai_buf = ""
                    self._live_caption = cap
                self._idle_sleeping = False
                self._last_activity_monotonic = time.monotonic()
                self._record_history("interpreter_mode", {"enabled": bool(enabled), "target_language": lang})
                self._push_log("interpreter", cap, ok=True, ms=0.0)
            finally:
                self._interpreter_switching = False
        await self._broadcast({"type": "interpreter_mode", "enabled": bool(enabled), "target_language": lang})
        return {"ok": True, "enabled": bool(enabled), "target_language": lang}

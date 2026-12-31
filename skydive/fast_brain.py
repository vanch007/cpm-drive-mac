"""Fast Native Audio-In Brain wrapping optional local `realtime1-mlx` (READ-ONLY).

Uses Realtime1-Mini-Thinker-Uncensored-MLX-6bit-MTP directly on 16 kHz mono PCM
(Fish causal audio encoder + Slaney log-mel -> language model with optional MTP K=2).
Zero Whisper/ASR latency stack when native mode is active; falls back cleanly to
oMLX Qwen3-ASR-0.6B-8bit HTTP endpoint or text-only parsing if weights are unloaded.
"""
from __future__ import annotations

import json
import math
import re
import sys
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from .config import OMLX_SRC_DIR, REALTIME1_MODEL_DIR, REALTIME1_SRC_DIR, SAFE_DEMO_APPS

AUDIO_PAD = 248076
EOS = 248046
TARGET_SR = 16000

INTENT_SYSTEM_PROMPT = (
    "You are a fast verbatim speech listener for a macOS voice agent. "
    "Transcribe EVERY spoken word verbatim in the speaker's original language (Chinese or English) on a single plain line, "
    "preserving pauses as '...' and any self-corrections. "
    "Do NOT answer the command, do NOT translate, do NOT output JSON, do NOT add quotes or commentary."
)


@dataclass
class AudioChunkAnalysis:
    """Single streaming chunk inference result from the Fast Brain."""

    chunk_end_s: float
    backend: str
    enc_ms: float
    ttft_ms: float
    think_ms: float
    total_ms: float
    transcript: str
    intent: str
    target_app: str
    expression: str
    barge_in: bool
    corrected_from: str
    tone: str
    pause_detected: bool
    rms_dbfs: float
    mtp_accept_pct: float = 0.0
    tps: float = 0.0
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_end_s": round(self.chunk_end_s, 2),
            "backend": self.backend,
            "enc_ms": round(self.enc_ms, 1),
            "ttft_ms": round(self.ttft_ms, 1),
            "think_ms": round(self.think_ms, 1),
            "total_ms": round(self.total_ms, 1),
            "transcript": self.transcript,
            "intent": self.intent,
            "target_app": self.target_app,
            "expression": self.expression,
            "barge_in": self.barge_in,
            "corrected_from": self.corrected_from,
            "tone": self.tone,
            "pause_detected": self.pause_detected,
            "rms_dbfs": round(self.rms_dbfs, 1),
            "mtp_accept_pct": round(self.mtp_accept_pct, 1),
            "tps": round(self.tps, 1),
            "raw": self.raw,
        }


def transcribe_omlx_asr(
    pcm_f32: np.ndarray,
    base_url: str = "http://127.0.0.1:8000",
    model: str = "mlx-community--Qwen3-ASR-0.6B-8bit",
    timeout_s: float = 20.0,
) -> AudioChunkAnalysis:
    """Transcribe 16 kHz mono float32 PCM via oMLX /v1/audio/transcriptions (fast EN+ZH)."""
    import io
    import urllib.request
    import uuid

    t0 = time.perf_counter()
    arr = np.clip(np.asarray(pcm_f32, dtype=np.float32).reshape(-1), -1.0, 1.0)
    dur_s = len(arr) / float(TARGET_SR) if arr.size else 0.0
    dbfs, paused = compute_audio_prosody(arr)

    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SR)
        wf.writeframes((arr * 32767.0).astype("<i2").tobytes())
    wav_bytes = wav_buf.getvalue()

    boundary = f"----SkydiveASR{uuid.uuid4().hex}"
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(b'Content-Disposition: form-data; name="model"\r\n\r\n')
    body.extend(model.encode("utf-8") + b"\r\n")
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(b'Content-Disposition: form-data; name="file"; filename="utterance.wav"\r\n')
    body.extend(b"Content-Type: audio/wav\r\n\r\n")
    body.extend(wav_bytes + b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("ascii"))

    url = f"{base_url.rstrip('/')}/v1/audio/transcriptions"
    req = urllib.request.Request(
        url,
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    total_ms = (time.perf_counter() - t0) * 1000.0
    transcript = str(data.get("text", "")).strip()
    parsed = detect_intent_from_text(transcript)
    return AudioChunkAnalysis(
        chunk_end_s=dur_s,
        backend="omlx_qwen3_asr",
        enc_ms=0.0,
        ttft_ms=total_ms,
        think_ms=total_ms,
        total_ms=total_ms,
        transcript=transcript,
        intent=parsed["intent"],
        target_app=parsed["target_app"],
        expression=parsed["expression"],
        barge_in=parsed["barge_in"],
        corrected_from=parsed["corrected_from"],
        tone="calm",
        pause_detected=paused,
        rms_dbfs=dbfs,
        raw=transcript,
    )


def load_wav_16k_mono(path: Path) -> np.ndarray:
    """Load a 16 kHz mono 16-bit PCM WAV file into float32 [-1, 1]."""
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        frames = wf.readframes(wf.getnframes())
    if sw == 2:
        pcm = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 4:
        pcm = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported sample width: {sw}")
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)
    if sr != TARGET_SR and len(pcm) > 0:
        new_len = int(round(len(pcm) * TARGET_SR / sr))
        x_old = np.linspace(0.0, 1.0, len(pcm), endpoint=False)
        x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
        pcm = np.interp(x_new, x_old, pcm).astype(np.float32)
    return pcm


def compute_audio_prosody(pcm: np.ndarray, tail_ms: int = 220) -> tuple[float, bool]:
    """Compute RMS energy (dBFS) and simple trailing pause detection."""
    if len(pcm) == 0:
        return -96.0, True
    rms = float(np.sqrt(np.mean(np.square(pcm)) + 1e-12))
    dbfs = 20.0 * math.log10(max(rms, 1e-6))
    tail_n = max(1, int(TARGET_SR * tail_ms / 1000))
    tail = pcm[-tail_n:]
    tail_rms = float(np.sqrt(np.mean(np.square(tail)) + 1e-12))
    tail_dbfs = 20.0 * math.log10(max(tail_rms, 1e-6))
    return dbfs, tail_dbfs < -42.0


def parse_intent_json(raw: str, fallback_text: str = "") -> dict[str, Any]:
    """Parse structured fast-brain intent JSON with safe text fallback."""
    clean = (raw or "").strip()
    if "</think>" in clean:
        clean = clean.split("</think>")[-1].strip()
    clean = re.sub(r"^```(?:json)?\s*", "", clean)
    clean = re.sub(r"\s*```$", "", clean)
    obj: Optional[dict] = None
    try:
        parsed = json.loads(clean)
        if isinstance(parsed, dict):
            obj = parsed
    except Exception:
        m = re.search(r"\{.*\}", clean, flags=re.S)
        if m:
            try:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict):
                    obj = parsed
            except Exception:
                obj = None
    if obj:
        return {
            "transcript": str(obj.get("transcript") or fallback_text or clean[:160]),
            "intent": str(obj.get("intent") or "other"),
            "target_app": str(obj.get("target_app") or "none"),
            "expression": str(obj.get("expression") or ""),
            "barge_in": bool(obj.get("barge_in", False)),
            "corrected_from": str(obj.get("corrected_from") or ""),
            "tone": str(obj.get("tone") or "calm"),
        }
    return detect_intent_from_text(fallback_text or clean)


def detect_intent_from_text(text: str) -> dict[str, Any]:
    """Deterministic fallback intent + mid-sentence correction parser for safe apps."""
    low = (text or "").lower()
    mentioned: list[tuple[int, str]] = []
    for key, canonical in SAFE_DEMO_APPS.items():
        for m in re.finditer(rf"\b{re.escape(key)}\b", low):
            mentioned.append((m.start(), canonical))
    mentioned.sort(key=lambda t: t[0])

    correction_cue = bool(
        re.search(r"\b(wait|no,|no |actually|instead|never mind|scratch that|sorry|change to|switch to)\b", low)
    )
    barge_in = False
    corrected_from = ""
    target_app = "none"
    if mentioned:
        unique_order: list[str] = []
        for _, app in mentioned:
            if not unique_order or unique_order[-1] != app:
                unique_order.append(app)
        target_app = unique_order[-1]
        if len(unique_order) >= 2 and correction_cue:
            barge_in = True
            corrected_from = unique_order[-2]
        elif correction_cue and len(unique_order) >= 1 and re.search(r"\b(cancel|stop|never mind)\b", low):
            barge_in = True
            corrected_from = unique_order[-1]
            target_app = "none"

    expr_match = re.search(r"(\d+)\s*(?:\*|x|×|times|multiplied by)\s*(\d+)", low)
    expression = f"{expr_match.group(1)}*{expr_match.group(2)}" if expr_match else ""
    if not expression:
        add_match = re.search(r"(\d+)\s*(?:\+|plus|-|minus|/)\s*(\d+)", low)
        if add_match:
            op_txt = add_match.group(0)
            op = "+" if ("+" in op_txt or "plus" in op_txt) else ("-" if ("-" in op_txt or "minus" in op_txt) else "/")
            expression = f"{add_match.group(1)}{op}{add_match.group(2)}"

    if re.search(r"\b(cancel|stop|abort|never mind)\b", low) and target_app == "none":
        intent = "cancel"
    elif expression:
        intent = "calculate"
    elif "tile" in low or "split" in low or "side by side" in low:
        intent = "tile"
    elif "note" in low and ("write" in low or "copy" in low or "save" in low or "paste" in low):
        intent = "write_note"
    elif target_app != "none":
        intent = "open_app"
    else:
        intent = "other"

    return {
        "transcript": (text or "").strip(),
        "intent": intent,
        "target_app": target_app,
        "expression": expression,
        "barge_in": barge_in,
        "corrected_from": corrected_from,
        "tone": "correcting" if barge_in else ("hesitant" if correction_cue else "calm"),
    }


class FastAudioBrain:
    """Thread-safe native audio-in engine wrapping Realtime1-Mini-Thinker (6-bit MTP)."""

    def __init__(self, model_dir: Path = REALTIME1_MODEL_DIR, use_mtp: bool = True) -> None:
        self.model_dir = Path(model_dir)
        self.use_mtp = use_mtp
        self._pool = ThreadPoolExecutor(max_workers=1)  # MLX streams are per-thread
        self._lock = threading.Lock()
        self.loaded = False
        self.loading = False
        self.load_time_s = 0.0
        self.load_error = ""
        self._tok = None
        self._thinker = None
        self._enc = None
        self._log_mel = None
        self._mx = None

    def available_on_disk(self) -> bool:
        return (
            self.model_dir.exists()
            and (self.model_dir / "audio_encoder.safetensors").exists()
            and REALTIME1_SRC_DIR.exists()
        )

    def status(self) -> dict[str, Any]:
        return {
            "backend": "realtime1_native_audio" if self.loaded else "text_fallback",
            "model": self.model_dir.name if self.loaded else "fallback-parser",
            "available_on_disk": self.available_on_disk(),
            "loaded": self.loaded,
            "loading": self.loading,
            "load_time_s": round(self.load_time_s, 2),
            "use_mtp": self.use_mtp,
            "load_error": self.load_error,
        }

    def load(self) -> dict[str, Any]:
        """Load Realtime1-Mini-Thinker + causal Fish audio encoder (read-only imports)."""
        with self._lock:
            if self.loaded:
                return self.status()
            self.loading = True
            self.load_error = ""
        try:
            self._pool.submit(self._load_sync).result()
        except Exception as exc:
            with self._lock:
                self.load_error = f"{type(exc).__name__}: {exc}"
                self.loading = False
            raise
        return self.status()

    def _load_sync(self) -> None:
        t0 = time.perf_counter()
        for p in (str(OMLX_SRC_DIR), str(REALTIME1_SRC_DIR), str(self.model_dir)):
            if p not in sys.path:
                sys.path.insert(0, p)

        import mlx.core as mx
        from mlx_lm import load as load_lm
        from omlx.patches.mlx_lm_mtp import qwen35_model, set_mtp_active
        from transformers import AutoTokenizer
        from audio_encoder import load_encoder  # READ-ONLY from REALTIME1_SRC_DIR
        from fish_mel import log_mel  # READ-ONLY from REALTIME1_SRC_DIR

        set_mtp_active(True)
        qwen35_model.apply()
        mx.set_cache_limit(2 * 1024**3)
        self._tok = AutoTokenizer.from_pretrained(str(self.model_dir))
        self._thinker, _ = load_lm(str(self.model_dir))
        self._enc = load_encoder(str(self.model_dir / "audio_encoder.safetensors"))
        self._log_mel = log_mel
        self._mx = mx
        # Warm up causal audio encoder + LM decode once so chunk 1 excludes Metal compile.
        self._infer_warmup_sync(np.zeros(16000, dtype=np.float32))
        mx.clear_cache()

        with self._lock:
            self.loaded = True
            self.loading = False
            self.load_time_s = time.perf_counter() - t0

    def _infer_warmup_sync(self, pcm16k: np.ndarray) -> None:
        mx = self._mx
        from mlx_lm.models.cache import make_prompt_cache

        emb = self._enc(mx.array(self._log_mel(pcm16k)))
        mx.eval(emb)
        lm = self._thinker.language_model
        inner = lm.model
        ids = self._tok.encode("hi")
        h = inner.embed_tokens(mx.array([ids]))
        cache = make_prompt_cache(self._thinker)
        pre_h = inner(inputs=None, cache=cache, input_embeddings=h)
        y = mx.argmax(lm.lm_head(inner.norm(pre_h))[:, -1, :], axis=-1)
        mx.eval(y)

    def unload(self) -> None:
        import gc
        def _drop():
            self._thinker = None
            self._enc = None
            self._tok = None
            gc.collect()
            if self._mx is not None:
                self._mx.clear_cache()
        self._pool.submit(_drop).result()
        with self._lock:
            self.loaded = False

    def _infer_pcm_sync(self, pcm16k: np.ndarray, max_tokens: int = 128) -> AudioChunkAnalysis:
        mx = self._mx
        from mlx_lm.models.cache import make_prompt_cache

        chunk_end_s = len(pcm16k) / TARGET_SR
        rms_dbfs, pause_det = compute_audio_prosody(pcm16k)
        if len(pcm16k) < 4000:
            pcm16k = np.pad(pcm16k, (0, 4000 - len(pcm16k)))

        t0 = time.perf_counter()
        mel = self._log_mel(pcm16k.astype(np.float32))
        emb = self._enc(mx.array(mel))
        mx.eval(emb)
        enc_ms = (time.perf_counter() - t0) * 1000

        n_audio = int(emb.shape[0])
        user_content = "<|audio_start|>" + "<|audio_pad|>" * n_audio + "<|audio_end|>"
        msgs = [
            {"role": "system", "content": INTENT_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]
        prompt = self._tok.apply_chat_template(
            msgs, add_generation_prompt=True, tokenize=False, enable_thinking=False
        )
        ids = self._tok.encode(prompt)
        lm = self._thinker.language_model
        inner = lm.model
        h = inner.embed_tokens(mx.array([ids]))
        pos = [i for i, t in enumerate(ids) if t == AUDIO_PAD]
        if pos:
            a, b = pos[0], pos[-1]
            h = mx.concatenate([h[:, :a, :], emb[None, :, :].astype(h.dtype), h[:, b + 1 :, :]], axis=1)

        t_th = time.perf_counter()
        cache = make_prompt_cache(self._thinker)
        pre_h = inner(inputs=None, cache=cache, input_embeddings=h)
        logits = lm.lm_head(inner.norm(pre_h))
        tok_id = int(mx.argmax(logits[0, -1, :]).item())
        ttft_ms = (time.perf_counter() - t_th) * 1000

        out = [tok_id]
        last_h = pre_h[:, -1:, :]
        drafted = 0
        accepted = 0
        mtp_cache = lm.make_mtp_cache() if self.use_mtp else None
        K = 2 if (self.use_mtp and mtp_cache is not None) else 0
        t_gen = time.perf_counter()

        while len(out) < max_tokens and tok_id != EOS:
            if K > 0:
                drafts, dh, dtok = [], last_h, mx.array([[tok_id]])
                for _ in range(K):
                    dl, dh = lm.mtp_forward(dh, dtok, mtp_cache, return_hidden=True)
                    d = int(mx.argmax(dl[0, -1, :]).item())
                    drafts.append(d)
                    dtok = mx.array([[d]])
                drafted += K
                vl, vh = lm(mx.array([[tok_id] + drafts]), cache=cache, return_hidden=True, n_confirmed=1)
                preds = [int(mx.argmax(vl[0, i, :]).item()) for i in range(K + 1)]
                n_acc = 0
                for i in range(K):
                    if preds[i] == drafts[i]:
                        n_acc += 1
                        out.append(drafts[i])
                        if drafts[i] == EOS or len(out) >= max_tokens:
                            break
                    else:
                        break
                accepted += n_acc
                if len(out) < max_tokens and out[-1] != EOS:
                    tok_id = preds[n_acc]
                    out.append(tok_id)
                last_h = vh[:, n_acc : n_acc + 1, :]
                rej = K - n_acc
                if rej > 0:
                    for c in cache:
                        if hasattr(c, "rollback_state") and c.rollback_state is not None and n_acc == 0:
                            c.cache = list(c.rollback_state)
                            c.rollback_state = None
                        elif hasattr(c, "trim"):
                            c.trim(rej)
                    for mc in mtp_cache:
                        if hasattr(mc, "trim"):
                            mc.trim(rej)
            else:
                logits = lm(mx.array([[tok_id]]), cache=cache)
                tok_id = int(mx.argmax(logits[0, -1, :]).item())
                out.append(tok_id)

        think_ms = (time.perf_counter() - t_th) * 1000
        gen_s = max(time.perf_counter() - t_gen, 1e-6)
        raw = self._tok.decode([t for t in out if t != EOS], skip_special_tokens=True).strip()
        if "</think>" in raw:
            raw = raw.split("</think>")[-1].strip()
        clean_transcript = raw.strip().strip('"').strip("'").splitlines()[0].strip() if raw else ""
        if clean_transcript.startswith("{"):
            parsed = parse_intent_json(clean_transcript)
        else:
            parsed = detect_intent_from_text(clean_transcript)
        # Re-check deterministic barge-in if model transcribed self-correction cleanly but missed flag.
        if not parsed["barge_in"] and parsed["transcript"]:
            det = detect_intent_from_text(parsed["transcript"])
            if det["barge_in"]:
                parsed["barge_in"] = True
                parsed["corrected_from"] = det["corrected_from"]
                parsed["target_app"] = det["target_app"]
                parsed["tone"] = "correcting"

        return AudioChunkAnalysis(
            chunk_end_s=chunk_end_s,
            backend="realtime1_native_audio",
            enc_ms=enc_ms,
            ttft_ms=ttft_ms,
            think_ms=think_ms,
            total_ms=(time.perf_counter() - t0) * 1000,
            transcript=parsed["transcript"],
            intent=parsed["intent"],
            target_app=parsed["target_app"],
            expression=parsed["expression"],
            barge_in=parsed["barge_in"],
            corrected_from=parsed["corrected_from"],
            tone=parsed["tone"],
            pause_detected=pause_det,
            rms_dbfs=rms_dbfs,
            mtp_accept_pct=100.0 * accepted / max(drafted, 1) if drafted else 0.0,
            tps=len(out) / gen_s,
            raw=raw,
        )

    def analyze_pcm(self, pcm16k: np.ndarray, max_tokens: int = 128) -> AudioChunkAnalysis:
        """Analyze a full or partial 16 kHz mono float32 utterance natively."""
        if not self.loaded:
            raise RuntimeError("Realtime1 native audio brain is not loaded yet.")
        return self._pool.submit(self._infer_pcm_sync, pcm16k, max_tokens).result()

    def analyze_wav_streaming(
        self,
        wav_path: Path,
        chunk_steps_s: Optional[list[float]] = None,
        on_chunk: Optional[Callable[[AudioChunkAnalysis], None]] = None,
    ) -> list[AudioChunkAnalysis]:
        """Feed growing audio prefixes through Realtime1 to capture early intent & mid-sentence correction."""
        pcm = load_wav_16k_mono(wav_path)
        total_s = len(pcm) / TARGET_SR
        if chunk_steps_s is None:
            steps = [round(t, 2) for t in np.arange(1.2, total_s, 1.2)]
            if not steps or steps[-1] < total_s - 0.15:
                steps.append(round(total_s, 2))
        else:
            steps = [s for s in chunk_steps_s if s <= total_s + 0.05]
            if not steps or steps[-1] < total_s - 0.15:
                steps.append(round(total_s, 2))

        results: list[AudioChunkAnalysis] = []
        for end_s in steps:
            n = min(len(pcm), int(round(end_s * TARGET_SR)))
            res = self.analyze_pcm(pcm[:n], max_tokens=120)
            results.append(res)
            if on_chunk:
                on_chunk(res)
        return results

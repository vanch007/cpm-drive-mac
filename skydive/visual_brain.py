"""Drop-in Visual Action Brain supporting OXIL v0.2.6, oMLX (:8000), and mlx-vlm.

Preserves a stable system prefix and sends independent per-region images (never
mosaic-concatenated) to maximize visual KV prefix cache hits on Apple Silicon.
All calls to oMLX (:8000) are strictly read-only HTTP inference requests.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

from .config import EngineConfig
from .screen_capture import CaptureFrame

SYSTEM_PROMPT = (
    "You are MLXLocalSkydive, a fast macOS visual desktop agent running locally on Apple Silicon. "
    "Only interact with safe demo apps: Calculator, Notes, TextEdit, Freeform. "
    "Output STRICT JSON only (no markdown fences, no commentary) matching:\n"
    '{"summary":"short status","speak":"short <=8 word ack","actions":['
    '{"action":"open_app","app":"Calculator"},'
    '{"action":"tile_windows","left":"Notes","right":"Calculator"},'
    '{"action":"calculate_and_read","expr":"47*16"},'
    '{"action":"write_note","title":"MLXLocalSkydive Demo","body":"Result: {{CALC_RESULT}}"}'
    "]}\n"
    "Allowed actions: open_app, focus_app, tile_windows, click, type_text, press_keys, "
    "calculate_and_read, write_note, wait. Prefer batching all steps into one PTC array."
)


@dataclass
class VisualDecision:
    """Structured VLM output plus exact latency and KV-cache telemetry."""

    backend: str
    model: str
    summary: str
    speak: str
    actions: list[dict[str, Any]]
    raw_text: str
    total_ms: float
    ttft_ms: float
    prompt_eval_ms: float
    generation_ms: float
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    kv_cache_hit: bool
    prompt_tps: float
    gen_tps: float
    frame_dhash_skipped: bool
    error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "model": self.model,
            "summary": self.summary,
            "speak": self.speak,
            "actions": self.actions,
            "raw_text": self.raw_text,
            "total_ms": round(self.total_ms, 2),
            "ttft_ms": round(self.ttft_ms, 2),
            "prompt_eval_ms": round(self.prompt_eval_ms, 2),
            "generation_ms": round(self.generation_ms, 2),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "kv_cache_hit": self.kv_cache_hit,
            "prompt_tps": round(self.prompt_tps, 1),
            "gen_tps": round(self.gen_tps, 1),
            "frame_dhash_skipped": self.frame_dhash_skipped,
            "error": self.error,
            "extra": self.extra,
        }


def _http_get_json(url: str, timeout: float = 2.0) -> Optional[dict]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _http_post_json(url: str, payload: dict, timeout: float = 120.0) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_ptc_json(raw: str) -> tuple[str, str, list[dict[str, Any]]]:
    """Extract (summary, speak, actions) robustly from model output."""
    text = (raw or "").strip()
    if "</think>" in text:
        text = text.split("</think>")[-1].strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    # Try direct decode, then outermost JSON object.
    obj: Optional[dict] = None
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
    if not obj:
        return text[:120], "Working on it.", []
    summary = str(obj.get("summary") or "Planned action batch")
    speak = str(obj.get("speak") or "Got it.")
    actions = obj.get("actions") if isinstance(obj.get("actions"), list) else []
    clean_actions = [a for a in actions if isinstance(a, dict) and "action" in a]
    return summary, speak, clean_actions


class VisualBrain:
    """Unified visual planner over OXIL v0.2.6, oMLX (:8000), or mlx-vlm."""

    def __init__(self, cfg: EngineConfig) -> None:
        self.cfg = cfg
        self.active_backend: str = "uninitialized"
        self.active_model: str = ""
        self.active_url: str = ""
        self._mlx_vlm_bundle: Any = None
        self.probe_and_select()

    def probe_all(self) -> dict[str, Any]:
        """Non-destructive probe of local OXIL (:8080) and oMLX (:8000) servers."""
        oxil_health = _http_get_json(f"{self.cfg.oxil_base_url}/health", timeout=1.5)
        oxil_models = _http_get_json(f"{self.cfg.oxil_base_url}/v1/models", timeout=1.5)
        omlx_health = _http_get_json(f"{self.cfg.omlx_base_url}/health", timeout=1.5)
        omlx_models = _http_get_json(f"{self.cfg.omlx_base_url}/v1/models", timeout=1.5)

        def _extract_ids(d: Optional[dict]) -> list[str]:
            if not d or "data" not in d:
                return []
            return [str(m.get("id", "")) for m in d.get("data", [])]

        return {
            "oxil": {
                "reachable": oxil_health is not None,
                "url": self.cfg.oxil_base_url,
                "health": oxil_health,
                "models": _extract_ids(oxil_models),
            },
            "omlx": {
                "reachable": omlx_health is not None,
                "url": self.cfg.omlx_base_url,
                "health": omlx_health,
                "models": _extract_ids(omlx_models),
            },
        }

    def probe_and_select(self) -> str:
        """Select the best reachable visual backend respecting cfg.visual_backend."""
        pref = (self.cfg.visual_backend or "auto").lower()
        info = self.probe_all()

        if pref in ("auto", "oxil") and info["oxil"]["reachable"]:
            oxil_models = info["oxil"]["models"]
            chosen = (
                self.cfg.oxil_model
                if self.cfg.oxil_model in oxil_models
                else (oxil_models[0] if oxil_models else self.cfg.oxil_model)
            )
            self.active_backend = "oxil"
            self.active_url = self.cfg.oxil_base_url
            self.active_model = chosen
            return self.active_backend

        if pref in ("auto", "omlx") and info["omlx"]["reachable"]:
            omlx_models = info["omlx"]["models"]
            chosen = (
                self.cfg.omlx_model
                if self.cfg.omlx_model in omlx_models
                else next((m for m in omlx_models if "Qwen4" in m or "Glimmer" in m), self.cfg.omlx_model)
            )
            self.active_backend = "omlx"
            self.active_url = self.cfg.omlx_base_url
            self.active_model = chosen
            return self.active_backend

        self.active_backend = "mlx_vlm"
        self.active_url = "local://mlx-vlm"
        self.active_model = self.cfg.mlx_vlm_model
        return self.active_backend

    def set_backend(self, backend: str, model: Optional[str] = None) -> dict[str, str]:
        self.cfg.visual_backend = backend
        if model:
            if backend == "oxil":
                self.cfg.oxil_model = model
            elif backend == "omlx":
                self.cfg.omlx_model = model
            elif backend == "mlx_vlm":
                self.cfg.mlx_vlm_model = model
        self.probe_and_select()
        return self.status()

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.active_backend,
            "url": self.active_url,
            "model": self.active_model,
        }

    def _call_openai_vision(
        self,
        frames: list[CaptureFrame],
        instruction: str,
        max_tokens: Optional[int] = None,
        system_prompt: str = SYSTEM_PROMPT,
        enable_thinking: bool = False,
        temperature: float = 0.0,
    ) -> VisualDecision:
        """Send independent per-region images + instruction to OXIL or oMLX."""
        user_content: list[dict[str, Any]] = []
        region_labels = []
        for fr in frames:
            if fr.data_url:
                user_content.append({"type": "image_url", "image_url": {"url": fr.data_url}})
                region_labels.append(f"{fr.region_id} ({fr.width}x{fr.height}, changed={fr.changed})")
        if region_labels:
            user_content.append({"type": "text", "text": f"[Attached screen regions in order: {', '.join(region_labels)}]\n{instruction}"})
        else:
            user_content.append({"type": "text", "text": instruction})

        payload: dict[str, Any] = {
            "model": self.active_model,
            "temperature": temperature,
            "max_tokens": max_tokens or self.cfg.max_visual_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if self.active_backend == "omlx":
            payload["chat_template_kwargs"] = {"enable_thinking": enable_thinking}
        elif self.active_backend == "oxil":
            payload["reasoning_effort"] = "low" if enable_thinking else "none"

        t0 = time.perf_counter()
        try:
            body = _http_post_json(
                f"{self.active_url}/v1/chat/completions",
                payload,
                timeout=self.cfg.request_timeout_s,
            )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")[:300]
            return VisualDecision(
                backend=self.active_backend,
                model=self.active_model,
                summary="Backend HTTP error",
                speak="Vision error.",
                actions=[],
                raw_text="",
                total_ms=(time.perf_counter() - t0) * 1000,
                ttft_ms=0.0,
                prompt_eval_ms=0.0,
                generation_ms=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                cached_tokens=0,
                kv_cache_hit=False,
                prompt_tps=0.0,
                gen_tps=0.0,
                frame_dhash_skipped=bool(frames and all(f.skipped_reencode for f in frames)),
                error=f"HTTP {exc.code}: {err_body}",
            )
        except Exception as exc:
            return VisualDecision(
                backend=self.active_backend,
                model=self.active_model,
                summary="Backend unreachable",
                speak="Vision offline.",
                actions=[],
                raw_text="",
                total_ms=(time.perf_counter() - t0) * 1000,
                ttft_ms=0.0,
                prompt_eval_ms=0.0,
                generation_ms=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                cached_tokens=0,
                kv_cache_hit=False,
                prompt_tps=0.0,
                gen_tps=0.0,
                frame_dhash_skipped=bool(frames and all(f.skipped_reencode for f in frames)),
                error=f"{type(exc).__name__}: {exc}",
            )

        wall_ms = (time.perf_counter() - t0) * 1000
        choice = (body.get("choices") or [{}])[0]
        raw = str((choice.get("message") or {}).get("content") or "")
        usage = body.get("usage") or {}
        prompt_toks = int(usage.get("prompt_tokens") or 0)
        comp_toks = int(usage.get("completion_tokens") or 0)
        pt_details = usage.get("prompt_tokens_details") or {}
        cached_toks = int(
            pt_details.get("cached_tokens")
            or usage.get("cached_tokens")
            or usage.get("hypic_prefix_reused_tokens")
            or 0
        )
        ttft_raw = usage.get("time_to_first_token")
        pe_raw = usage.get("prompt_eval_duration")
        gen_raw = usage.get("generation_duration")
        ttft_ms = float(ttft_raw) * 1000 if ttft_raw else wall_ms
        pe_ms = float(pe_raw) * 1000 if pe_raw else ttft_ms
        gen_ms = float(gen_raw) * 1000 if gen_raw else (max(0.0, wall_ms - ttft_ms) if ttft_raw else 0.0)
        prompt_tps = float(usage.get("prompt_tokens_per_second") or (prompt_toks / max(pe_ms / 1000, 1e-6) if pe_ms > 0 else 0.0))
        gen_tps = float(usage.get("generation_tokens_per_second") or (comp_toks / max(gen_ms / 1000, 1e-6) if gen_ms > 1.0 else 0.0))

        summary, speak, actions = parse_ptc_json(raw)
        return VisualDecision(
            backend=self.active_backend,
            model=self.active_model,
            summary=summary,
            speak=speak,
            actions=actions,
            raw_text=raw,
            total_ms=wall_ms,
            ttft_ms=ttft_ms,
            prompt_eval_ms=pe_ms,
            generation_ms=gen_ms,
            prompt_tokens=prompt_toks,
            completion_tokens=comp_toks,
            cached_tokens=cached_toks,
            kv_cache_hit=cached_toks > 0,
            prompt_tps=prompt_tps,
            gen_tps=gen_tps,
            frame_dhash_skipped=bool(frames and all(f.skipped_reencode for f in frames)),
            extra={"usage": usage},
        )

    def _call_mlx_vlm(self, frames: list[CaptureFrame], instruction: str, max_tokens: Optional[int] = None) -> VisualDecision:
        """Drop-in local mlx-vlm fallback when neither OXIL nor oMLX is reachable."""
        t0 = time.perf_counter()
        import tempfile
        from pathlib import Path
        from mlx_vlm import generate, load
        from mlx_vlm.prompt_utils import apply_chat_template

        if self._mlx_vlm_bundle is None:
            model, processor = load(self.cfg.mlx_vlm_model)
            self._mlx_vlm_bundle = (model, processor)
        model, processor = self._mlx_vlm_bundle
        tmp_paths: list[str] = []
        try:
            for fr in frames:
                if fr.png_bytes:
                    tp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
                    tp.write(fr.png_bytes)
                    tp.close()
                    tmp_paths.append(tp.name)
            prompt = apply_chat_template(
                processor,
                model.config,
                f"{SYSTEM_PROMPT}\n\n{instruction}",
                num_images=len(tmp_paths),
            )
            res = generate(
                model,
                processor,
                prompt,
                image=tmp_paths if tmp_paths else None,
                max_tokens=max_tokens or self.cfg.max_visual_tokens,
                verbose=False,
            )
            raw = res.text if hasattr(res, "text") else str(res)
            wall_ms = (time.perf_counter() - t0) * 1000
            summary, speak, actions = parse_ptc_json(raw)
            return VisualDecision(
                backend="mlx_vlm",
                model=self.cfg.mlx_vlm_model,
                summary=summary,
                speak=speak,
                actions=actions,
                raw_text=raw,
                total_ms=wall_ms,
                ttft_ms=wall_ms,
                prompt_eval_ms=0.0,
                generation_ms=wall_ms,
                prompt_tokens=0,
                completion_tokens=len(raw.split()),
                cached_tokens=0,
                kv_cache_hit=False,
                prompt_tps=0.0,
                gen_tps=0.0,
                frame_dhash_skipped=bool(frames and all(f.skipped_reencode for f in frames)),
            )
        finally:
            for p in tmp_paths:
                Path(p).unlink(missing_ok=True)

    def plan(
        self,
        frames: list[CaptureFrame],
        instruction: str,
        max_tokens: Optional[int] = None,
        system_prompt: str = SYSTEM_PROMPT,
        enable_thinking: bool = False,
        temperature: float = 0.0,
    ) -> VisualDecision:
        if self.active_backend in ("oxil", "omlx"):
            return self._call_openai_vision(
                frames,
                instruction,
                max_tokens=max_tokens,
                system_prompt=system_prompt,
                enable_thinking=enable_thinking,
                temperature=temperature,
            )
        return self._call_mlx_vlm(frames, instruction, max_tokens=max_tokens)

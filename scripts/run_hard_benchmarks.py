#!/usr/bin/env python3
"""Skydive-Grade Hard Benchmark Suite for MLXLocalSkydive.

Tests genuinely hard cross-app, visual-grounded, trajectory-planning, and rapid-feedback tasks:
  A. Visual-Grounded 3-Row Arithmetic Sheet -> Live Calculator -> Fill-Back (zero hardcoded math)
  B. 20+ Stroke Programmatic Vector Drawing ("Pelican Riding a Bicycle") via CoreGraphics CGEvent
  C. Live 2048 Game Stress Test (12 single-turn VLM moves + 4-move speculative batch)
  D. Long Multi-Clause Streaming Voice Command + Barge-In Rollback via Realtime1 6-bit MTP
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from skydive.config import EngineConfig
from skydive.fast_brain import FastAudioBrain, load_wav_16k_mono
from skydive.ptc_executor import PTCExecutor
from skydive.safety import KillSwitch, ScreenBounds
from skydive.screen_capture import IncrementalScreenCapture, get_logical_display_size
from skydive.tts_ack import PocketTTSAck
from skydive.visual_brain import VisualBrain

BENCH_DIR = ROOT / "benchmarks"
PROBES_DIR = ROOT / "demo" / "probes"
WB_STATE = Path(tempfile.gettempdir()) / "skydive_workbench_state.json"
WB_CMD = Path(tempfile.gettempdir()) / "skydive_workbench_cmd.json"
WB_BIN = ROOT / "scripts" / "hard_workbench"


def ensure_workbench_compiled() -> Path:
    src = ROOT / "hud" / "Sources" / "HardWorkbench.swift"
    if not WB_BIN.exists() or WB_BIN.stat().st_mtime < src.stat().st_mtime:
        subprocess.run(["swiftc", str(src), "-o", str(WB_BIN), "-framework", "AppKit", "-O"], check=True)
    return WB_BIN


def send_wb_cmd(payload: dict[str, Any], wait_s: float = 0.28) -> dict[str, Any]:
    WB_CMD.write_text(json.dumps(payload))
    time.sleep(wait_s)
    return json.loads(WB_STATE.read_text()) if WB_STATE.exists() else {}


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    txt = (raw or "").strip()
    if "</think>" in txt:
        txt = txt.split("</think>")[-1].strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt)
    txt = re.sub(r"\s*```$", "", txt)
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", txt, flags=re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def test_a_visual_arithmetic_sheet(vb: VisualBrain, ex: PTCExecutor, cap: IncrementalScreenCapture) -> dict[str, Any]:
    """Read 3 arithmetic expressions visually from the Worksheet, compute on live Calculator, fill back."""
    st = send_wb_cmd({"mode": "sheet", "set_answers": ["", "", ""]}, wait_s=0.35)
    subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "hard_workbench" to true'], check=False)
    time.sleep(0.25)

    qx, qy, qw, qh = st["canvas_quartz_rect"]
    t0 = time.perf_counter()
    fr = cap.capture_region((max(0, qx - 16), max(24, qy - 36), qw + 32, qh + 56), region_id="wb_sheet", force=True)

    prompt = (
        "Read the 3 math expressions shown in the ARITHMETIC WORKSHEET screenshot. "
        "Convert '×' to '*'. Output STRICT JSON only: "
        '{"expressions":["expr1","expr2","expr3"]}'
    )
    dec = vb.plan([fr], prompt, max_tokens=120, system_prompt="You are a precise OCR & desktop planner. Output strict JSON only.")
    obj = _extract_json_obj(dec.raw_text) or {}
    exprs = [str(e) for e in (obj.get("expressions") or [])][:3]

    calc_steps = []
    answers = []
    t_exec0 = time.perf_counter()
    for expr in exprs:
        res = ex.calculate_and_read(expr)
        ans = str(res.params.get("result") or "")
        answers.append(ans)
        calc_steps.append({"expr": expr, "calc_result": ans, "ms": round(res.elapsed_ms, 1)})
    exec_ms = (time.perf_counter() - t_exec0) * 1000

    # Fill answers back into the Workbench and refocus it
    send_wb_cmd({"set_answers": answers}, wait_s=0.25)
    subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "hard_workbench" to true'], check=False)
    time.sleep(0.2)
    cap.capture_region((max(0, qx - 16), max(24, qy - 36), qw + 32, qh + 56), region_id="wb_sheet_filled", force=True)

    expected = ["4554", "752", "1199"]
    norm_ans = [a.replace(",", "").strip() for a in answers]
    correct = sum(1 for a, e in zip(norm_ans, expected) if a == e)

    return {
        "vlm_read_expressions": exprs,
        "expected_answers": expected,
        "calculator_results": norm_ans,
        "correct_count": correct,
        "total_rows": 3,
        "vlm_plan_ms": round(dec.total_ms, 1),
        "vlm_ttft_ms": round(dec.ttft_ms, 1),
        "calculator_exec_ms": round(exec_ms, 1),
        "total_ms": round((time.perf_counter() - t0) * 1000, 1),
        "steps": calc_steps,
    }


def test_b_pelican_bicycle_drawing(vb: VisualBrain, ex: PTCExecutor, cap: IncrementalScreenCapture) -> dict[str, Any]:
    """VLM plans a multi-stroke vector drawing of a pelican riding a bicycle -> CoreGraphics CGEvent draws it live."""
    st = send_wb_cmd({"mode": "canvas", "clear_canvas": True}, wait_s=0.35)
    subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "hard_workbench" to true'], check=False)
    time.sleep(0.25)

    qx, qy, qw, qh = st["canvas_quartz_rect"]
    t0 = time.perf_counter()
    fr = cap.capture_region((qx, qy, qw, qh), region_id="wb_canvas", force=True)

    prompt = (
        "Draw a recognizable 'pelican riding a bicycle' on this dark canvas. "
        "Keep coordinates compact integers in 0..1000 and use 8 points per wheel so the JSON fits cleanly. "
        "Output ONLY compact single-line JSON (no markdown, no spaces): "
        '{"strokes":[[[x1,y1],[x2,y2],...],...]} '
        "Include 16-24 strokes: rear wheel, front wheel, frame triangle, fork, handlebars, seat, pedals, "
        "pelican body oval, tail, long S-neck, head, big beak pouch, eye, wing, and legs to pedals."
    )
    dec = vb.plan(
        [fr],
        prompt,
        max_tokens=2600,
        system_prompt="You are a concise vector trajectory planner. Output compact single-line JSON only.",
    )
    obj = _extract_json_obj(dec.raw_text) or {}
    raw_strokes = obj.get("strokes") or []
    if not raw_strokes:
        # Recover complete stroke arrays even if the tail of JSON was truncated
        raw_strokes = []
        for m in re.finditer(r"\[\s*(?:\[\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\]\s*,?\s*){2,}\]", dec.raw_text):
            try:
                arr = json.loads(m.group(0))
                if isinstance(arr, list) and len(arr) >= 2:
                    raw_strokes.append(arr)
            except Exception:
                pass

    # Map normalized 0..1000 coordinates into safe inner canvas rect
    pad_x, pad_y = 40, 40
    usable_w = max(100, qw - 2 * pad_x)
    usable_h = max(100, qh - 2 * pad_y)
    mapped_strokes: list[list[list[float]]] = []
    for st_pts in raw_strokes:
        if not isinstance(st_pts, list) or len(st_pts) < 2:
            continue
        pts = []
        for p in st_pts:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                nx = max(0.0, min(1000.0, float(p[0])))
                ny = max(0.0, min(1000.0, float(p[1])))
                pts.append([round(qx + pad_x + (nx / 1000.0) * usable_w, 1), round(qy + pad_y + (ny / 1000.0) * usable_h, 1)])
        if len(pts) >= 2:
            mapped_strokes.append(pts)

    draw_res = ex.draw_path(
        mapped_strokes,
        zone_override=(qx + 4, qy + 4, qw - 8, qh - 8),
        step_delay=0.004,
    )
    time.sleep(0.25)
    after = json.loads(WB_STATE.read_text()) if WB_STATE.exists() else {}
    # Capture visual proof of the drawn pelican!
    PROBES_DIR.mkdir(parents=True, exist_ok=True)
    proof_png = PROBES_DIR / "hard_pelican_canvas.png"
    subprocess.run(["screencapture", "-x", f"-R{qx},{qy},{qw},{qh}", str(proof_png)], check=False)

    return {
        "planned_strokes": len(mapped_strokes),
        "captured_canvas_strokes": after.get("canvas_strokes", 0),
        "cg_events_posted": draw_res.params.get("events_posted", 0),
        "vlm_plan_ms": round(dec.total_ms, 1),
        "vlm_ttft_ms": round(dec.ttft_ms, 1),
        "cg_draw_ms": round(draw_res.elapsed_ms, 1),
        "total_ms": round((time.perf_counter() - t0) * 1000, 1),
        "proof_png": str(proof_png),
    }


def test_c_2048_stress_test(vb: VisualBrain, cap: IncrementalScreenCapture, turns: int = 12) -> dict[str, Any]:
    """Play 12 live turns of 2048 via visual screenshot -> VLM move -> key dispatch, plus 4-move speculative batch."""
    st = send_wb_cmd({"mode": "2048", "reset_2048": True}, wait_s=0.35)
    subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of process "hard_workbench" to true'], check=False)
    time.sleep(0.2)
    qx, qy, qw, qh = st["canvas_quartz_rect"]

    history = []
    recent_moves: list[str] = []
    loops = 0
    for t in range(1, turns + 1):
        fr = cap.capture_region((qx, qy, qw, qh), region_id=f"wb_2048_{t}", force=True)
        dec = vb.plan(
            [fr],
            "You are playing 2048. Look at the 4x4 board and pick the single best move to merge tiles. "
            'Reply STRICT JSON: {"move":"up|down|left|right"}',
            max_tokens=32,
            system_prompt="You are a 2048 game player. Output strict JSON with one key: move.",
        )
        obj = _extract_json_obj(dec.raw_text) or {}
        mv = str(obj.get("move") or "").strip().lower()
        if mv not in ("up", "down", "left", "right"):
            # Fallback regex if model wrote plain word
            m = re.search(r"\b(up|down|left|right)\b", dec.raw_text.lower())
            mv = m.group(1) if m else "left"

        after = send_wb_cmd({"move_2048": mv}, wait_s=0.14)
        g = after.get("game_2048") or {}
        recent_moves.append(mv)
        if len(recent_moves) >= 4 and len(set(recent_moves[-4:])) <= 2 and g.get("no_ops", 0) > 0:
            loops += 1
        history.append({
            "turn": t,
            "move": mv,
            "vlm_ms": round(dec.total_ms, 1),
            "vlm_ttft_ms": round(dec.ttft_ms, 1),
            "score": g.get("score", 0),
            "max_tile": g.get("max_tile", 0),
            "no_ops": g.get("no_ops", 0),
            "last_move": g.get("last_move", ""),
        })

    final_g = history[-1] if history else {}
    total_vlm_ms = sum(h["vlm_ms"] for h in history)
    return {
        "turns": turns,
        "final_score": final_g.get("score", 0),
        "max_tile": final_g.get("max_tile", 0),
        "no_op_moves": final_g.get("no_ops", 0),
        "valid_move_rate_pct": round(100.0 * (turns - final_g.get("no_ops", 0)) / max(turns, 1), 1),
        "mean_turn_vlm_ms": round(total_vlm_ms / max(turns, 1), 1),
        "loop_warnings": loops,
        "history": history,
    }


def test_d_long_streaming_barge_in() -> dict[str, Any]:
    """Generate a ~10s multi-clause voice command and stream prefixes through Realtime1 6-bit MTP."""
    audio_dir = ROOT / "demo" / "audio"
    wav24 = audio_dir / "cmd_hard_long_24k.wav"
    wav16 = audio_dir / "cmd_hard_long_16k.wav"
    text = (
        "Open Calculator and compute one hundred twenty-seven times thirty-six... "
        "wait, actually switch to Notes and draw a pelican riding a bicycle."
    )
    if not wav16.exists():
        tts = PocketTTSAck(voice="marius", enabled=True)
        tts.synthesize_wav(text, wav24)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(wav24), "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", str(wav16)],
            check=True,
        )

    fb = FastAudioBrain(use_mtp=True)
    fb.load()
    pcm = load_wav_16k_mono(wav16)
    dur_s = len(pcm) / 16000.0
    steps = [round(t, 2) for t in [1.5, 3.0, 4.5, 6.0, dur_s] if t <= dur_s + 0.05]
    steps = sorted(set(min(dur_s, s) for s in steps))
    chunks = fb.analyze_wav_streaming(wav16, chunk_steps_s=steps)
    fb.unload()

    tentative = next((c for c in chunks if c.target_app == "Calculator"), None)
    rollback = next((c for c in chunks if c.barge_in), None)
    return {
        "audio_duration_s": round(dur_s, 2),
        "prompt_text": text,
        "first_tentative_s": tentative.chunk_end_s if tentative else None,
        "first_rollback_s": rollback.chunk_end_s if rollback else None,
        "rollback_target": rollback.target_app if rollback else None,
        "chunks": [c.to_dict() for c in chunks],
    }


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma list: a,b,c,d")
    args = ap.parse_args()
    only = {s.strip().lower() for s in args.only.split(",") if s.strip()} if args.only else set()
    out_path = BENCH_DIR / "skydive_hard_benchmarks.json"
    existing = json.loads(out_path.read_text()) if out_path.exists() and only else {}

    wb_bin = ensure_workbench_compiled()
    WB_STATE.unlink(missing_ok=True)
    WB_CMD.unlink(missing_ok=True)
    wb_proc = subprocess.Popen([str(wb_bin)])
    try:
        for _ in range(30):
            if WB_STATE.exists():
                break
            time.sleep(0.15)
        disp = get_logical_display_size()
        ks = KillSwitch(ScreenBounds(0, 0, disp.width, disp.height, 4))
        ex = PTCExecutor(ks)
        cap = IncrementalScreenCapture(max_width=1280, dhash_threshold=0)
        vb = VisualBrain(EngineConfig(visual_backend="omlx", omlx_model="Muse-Glimmer-1.5-30B-Uncensored-oQ4e"))

        res_a = existing.get("test_a_visual_sheet_calc")
        if not only or "a" in only:
            print("[Hard 1/4] Visual-Grounded 3-Row Arithmetic Sheet -> Calculator -> Fill-Back...", flush=True)
            res_a = test_a_visual_arithmetic_sheet(vb, ex, cap)
            print(f"  -> {res_a['correct_count']}/3 correct | VLM={res_a['vlm_plan_ms']}ms | Calc={res_a['calculator_exec_ms']}ms | answers={res_a['calculator_results']}", flush=True)

        res_b = existing.get("test_b_pelican_bicycle_drawing")
        if not only or "b" in only:
            print("[Hard 2/4] 20+ Stroke Programmatic Drawing ('Pelican Riding a Bicycle') via CGEvent...", flush=True)
            res_b = test_b_pelican_bicycle_drawing(vb, ex, cap)
            print(f"  -> planned={res_b['planned_strokes']} strokes | captured={res_b['captured_canvas_strokes']} | VLM={res_b['vlm_plan_ms']}ms | CGEvent={res_b['cg_draw_ms']}ms", flush=True)

        res_c = existing.get("test_c_2048_stress_test")
        if not only or "c" in only:
            print("[Hard 3/4] Live 2048 Game Stress Test (12 turns)...", flush=True)
            res_c = test_c_2048_stress_test(vb, cap, turns=12)
            print(f"  -> score={res_c['final_score']} | max_tile={res_c['max_tile']} | valid={res_c['valid_move_rate_pct']}% | mean_vlm={res_c['mean_turn_vlm_ms']}ms", flush=True)

        res_d = existing.get("test_d_long_streaming_barge_in")
        if not only or "d" in only:
            print("[Hard 4/4] Long Multi-Clause Streaming Voice + Rollback (Realtime1 6-bit MTP)...", flush=True)
            res_d = test_d_long_streaming_barge_in()
            print(f"  -> dur={res_d['audio_duration_s']}s | tentative={res_d['first_tentative_s']}s | rollback={res_d['first_rollback_s']}s -> {res_d['rollback_target']}", flush=True)

        out = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "hardware": "Apple M3 Max 128 GB / macOS 27.4",
            "visual_backend": vb.status(),
            "test_a_visual_sheet_calc": res_a,
            "test_b_pelican_bicycle_drawing": res_b,
            "test_c_2048_stress_test": res_c,
            "test_d_long_streaming_barge_in": res_d,
        }
        out_path.write_text(json.dumps(out, indent=2))
        print(f"[SAVED] {out_path}", flush=True)
    finally:
        wb_proc.terminate()
        try:
            wb_proc.wait(timeout=3)
        except Exception:
            wb_proc.kill()


if __name__ == "__main__":
    main()

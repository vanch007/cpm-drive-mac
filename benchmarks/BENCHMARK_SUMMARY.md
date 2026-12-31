# Benchmark Summary & Honest Engineering Notes

- **Host:** Apple M3 Max, 128 GB unified memory, macOS 27.4
- **Raw data:** `benchmarks/skydive_benchmarks.json`

## Key Measured Wins
1. **Visual KV Prefix Cache (`Muse-Glimmer-1.5-30B-Uncensored-oQ4e`, 19 GB, oMLX `:8000`):**
   - Single-image probe: `6,080 ms → 180 ms` TTFT (`1,344 / 1,368` cached = **98.2%**, `364 ms` total).
   - Full benchmark split steady-state (`left` + `right` dHash SKIP): `6,170 ms → 190 ms` TTFT (`1,536 / 1,556` cached = **98.7%**, `843.8 ms` total, **-96.9% TTFT / 32.5×**).
2. **OXIL v0.2.6 (`Mistral-5-OXIL-Lite`, 26 GB mmap + `Mistral5-Vision-FP8` lazy ViT on `:8080`):**
   - Works reliably with OpenAI `image_url` payloads (5/5 valid strict JSON PTC plans, read `47 x 16 = ?` and `752` accurately).
   - `14,720.9 ms` cold → `3,341.8 ms` warm (**-77.3%**); non-streaming API omits TTFT, so raw `gen_tps` derived from `total_ms - ttft_ms` in the first run (`58000000.0`) is a zero-denominator artifact (fixed in `skydive/visual_brain.py`).
3. **PTC Batch vs Serial Loop (real macOS Calculator + TextEdit, `47*16=752`):**
   - Serial 6-turn loop: `62,160.8 ms`.
   - Single-shot PTC batch: `7,869.5 ms` (**7.90× faster**; execution-only `1,667.0 ms`).
4. **Native Audio-In Barge-In (`Realtime1-Mini-Thinker-Uncensored-MLX-6bit-MTP`, zero Whisper):**
   - Peak memory: `31.73 GB` (active `31.42 GB`).
   - `t=1.0 s`: `enc=15.0 ms`, `ttft=287.4 ms`, `total=456.0 ms` → tentative `Calculator`.
   - `t=4.08 s`: `enc=30.6 ms`, `ttft=172.5 ms`, `total=640.7 ms` (`45.8 tok/s`) → **`BARGE-IN: Calculator → Notes`**.

## Honest Gotchas Discovered
1. **`Swift-Qwen4-35B` inside `omlx-server` (`oxil.py` wrapper):** initial probe succeeded (`1,460 ms → 730 ms` TTFT, `151.1 tok/s`), but multi-part/text-before-image later tripped `MTL4CommandQueueErrorDomain error 1`. Switching default to `Muse-Glimmer-1.5-30B-oQ4e` eliminated the error and unlocked true 98.7% KV cache hits.
2. **macOS `dHash` threshold:** `threshold=3` falsely skipped `47 x 16 = ?` → `47 x 16 = 752` (Hamming distance = `2`). Default lowered to `0` (`Hamming = 0` exact skip only).
3. **macOS 27.4 Calculator quirks:** `Escape` does not always clear prior expressions (`47×47×16 = 35,344`), and `Convert` mode persists across launches. Fixed via `View → Basic`, unchecking `Convert`, `Edit → Delete`, plain `c` clear, and `Edit → Copy`.
4. **macOS Notes TCC timeout:** AppleScript against `Notes` timed out waiting for user TCC consent and would expose personal notes in screenshots. Automated demos default to fresh blank `TextEdit` via `System Events` + `pbcopy` (zero TCC hang, zero personal info).
5. **Realtime1 partial-audio greedy decoding:** chunks at `2.2–3.4 s` repeated phrases on truncated utterances; full `4.08 s` clip decoded cleanly with `barge_in=true`.
6. **Non-full-duplex moving target:** `0/5` hits at both `400 ms` and `2,500 ms` shift intervals because cold VLM latency (~6.0 s) exceeds target movement period (plus normalized vs pixel coordinate offset ~100 px).

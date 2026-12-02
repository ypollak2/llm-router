<!-- provenance: exempt-file (figures copied verbatim from the measurement run files ~/.rsi/research/primary-plan/v16/coord/ram-profile/measure/*.json, 2026-12-02) -->
# Measurement summary (2026-12-02 13:11-13:45Z, owner's 48 GB M-series Mac, :11435 Ollama 0.40.16)
Source files: coord/ram-profile/measure/*.json (+ 20261202T-devstral-gemma-followup.json). Peak = max(runner-log memory peak, /api/ps size before/after smoke). Prompt filled to ~69% of the window (45k of 64k, 90k of 128k tokens; filler estimate chars/4 overcounted). 2 requests per candidate (cold + warm repeat, 256 generated tokens). No full-window generation. No OOM lines.

| model @ window | backend | peak GiB | tool smoke | prefill (cold) | min RAM GiB at 0.75 budget x1.15 | offered |
|---|---|---|---|---|---|---|
| qwen3.6:35b-a3b-coding @ 131072 | mlx nvfp4 | 29.32 | pass | 90,270 tok 89 s | 45.0 | YES (measured) |
| qwen3.6:35b-a3b-coding @ 65536 | mlx | 26.70 | pass | 45,147 tok 34 s | 40.9 | no: no common Mac RAM 41-44; 64k fits 24.8% of calls |
| qwen3.8:27b-mlx @ 65536 | mlx | 27.82 | pass | 160 s | 42.7 | no |
| qwen3-coder:30b @ 65536 | llamacpp Q4_K_M | 23.74 | pass | 137 s | 36.4 | no (36 GB Mac budget 27.0) |
| devstral-small-2:24b @ 65536 | llamacpp Q4_K_M | 23.43 | pass | 240 s for 47k tok | 35.9 | no: ~196 tok/s prefill = 4 min per turn |
| gemma3:12b | - | - | FAIL: model does not support tools | - | - | no |
| qwen3.5:latest (9.7B Q4_K_M, hybrid attention) @ 65536 | llamacpp | 3.80 | pass | 62 s | 5.8 | no (128k fits) |
| qwen3.5:latest @ 131072 | llamacpp | 5.94 | pass | 166 s for 90k tok | 9.1 | YES (estimated) |

Profiles shipped: 1) qwen3.6:35b-a3b-coding @ 131072 for >= 45.0 GiB (measured). 2) qwen3.5:latest @ 131072 for >= 9.1 GiB (estimated; quality on real agent turns NOT measured; prefill ~540 tok/s so a 90k-token turn takes ~3 min). Below 9.1 GiB: cloud only.
Window choice: ledger 14 d n=18,645: 128k fits 65.2% of calls vs 64k 24.8%, so 128k wherever it fits.
Host swap was already 9-11 GB used before the run (machine under pressure); swap did not grow during the run.

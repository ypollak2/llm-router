---
id: WORKMAC-1220
status: fixed on fix/workmac-free-tier
---
## WORKMAC-1220. A one-Ollama-model machine routes ~0

- **Symptom.** Clean room shaped like the work Mac (venv path with a space, Claude seat, stub Ollama with one model and no `size`, no keys): 20 Q&A prompts through the real hooks gave `routed=3/20 served=0/20`. Hints read "no cheap backend; answer it directly" and named `minimax/MiniMax-Text-01` or `codex/gpt-5.5`; 3 code turns were held although Codex was absent (`evidence/d2-workmac/room-before.txt`).
- **Cause.** `seats._detect_ollama` read only `OLLAMA_URL` and `resource_map._ollama_rows` read `OLLAMA_URL`/`OLLAMA_API_BASE`, so Ollama on `OLLAMA_BASE_URL`, `OLLAMA_HOST` or another port was "not connected" in the map. `task_availability.cheap_servable` was then False, nothing was held, and the hook named the static routing-table model. The hook DIRECT draft chain is empty by design (`qa_policy.strip_local_for_qa`, D-14): the route for a local-only machine is the hold plus `llm()`, not a draft. `CHZ-FO-MEM-GUARD-SIZE` fails open (`ollama._verdict` returns None) and is not the drop.
- **Fix.** One reader, `seats.ollama_url_from_env`, used by the seat probe and the map. The hook shows `unknown` instead of a model whose provider is not in `task_availability.available_providers()`. A `code` turn takes the same `cheap_servable` exemption a Q&A turn has.
- **Test.** `tests/test_workmac_ollama_reachable.py` (6 tests, all fail on origin/main). Room: `bash evidence/d2-workmac/room.sh <worktree>` prints `routed=a/N served=b/N`.

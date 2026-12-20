---
id: FIX1220-CLI-WHICH
status: fixed on `fix/cli-which-codex-label`
---
## FIX1220-CLI-WHICH. CLIs on PATH not found; logged-out Codex shown as `codex=none`

- **Symptom.** A `codex`, `claude` or `gemini` CLI installed through nvm or another npm prefix was not found, because the finders searched only fixed directories (audit finding A2-3, `evidence/a2/SCAN.md:84`). A Codex CLI that was installed but logged out showed `codex=none` in the banner and install, the same as "not installed" (A1L-7, `evidence/a1/LOCAL-MATRIX.md:198`, n = 12 sessions).
- **Cause.** `find_codex_binary`, `find_claude_binary`, `find_gemini_binary` and their import-time caches never called `shutil.which`. `Seat.label()` returned `none` for every seat without a kind.
- **Fix.** Each finder tries `shutil.which(<name>)` first, then the fixed directories (the `CODEX_PATH`, `CLAUDE_CODE_PATH`, `GEMINI_CLI_PATH` overrides still come first). `Seat.logged_out` is true when the CLI's own probe (`codex login status`) printed "not logged in"; `Seats.summary_line` then prints `codex (logged out)` and doctor says "installed, logged out". Such a seat is not `present`, so it is not in the free bucket and is not a subscription seat.
- **Not changed.** `is_codex_available()` still means "a binary exists"; the chain builder does not read seats.json.
- **Test.** `tests/test_fix1220_cli_which.py`: a fake executable only on PATH is found (3 CLIs), a logged-out Codex is labelled and absent from the free bucket, a logged-in one and a missing one keep their old labels. Fails on origin/main, passes on the branch.

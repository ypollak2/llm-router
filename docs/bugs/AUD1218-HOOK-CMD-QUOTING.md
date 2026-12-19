---
id: AUD1218-HOOK-CMD-QUOTING
status: fixed on `fix/hook-command-quoting` (deploy: run `llm-router install` again; an existing entry is rewritten then, not before)
---
## AUD1218-HOOK-CMD-QUOTING. Hook and statusline commands were registered unquoted: a space in the path or a Windows shell broke every hook

- **Symptom (2026-12-18).** `llm-router install` reported success and every hook failed when the host ran it.
  - Home directory with a space (`Jane Doe`), `/bin/sh -c`: exit 2, `python: can't open file '<tmp>/Jane': [Errno 2] No such file or directory`. Exit code 2 is the blocking code for `UserPromptSubmit` and `PreToolUse`, so the prompt or the tool call is refused.
  - Interpreter under `Program Files (x86)` (the pipx location on Windows), `/bin/sh -c` and Git Bash: exit 2, `syntax error near unexpected token '('`.
  - Windows, Git Bash, no space anywhere: exit 127, `/usr/bin/bash: line 1: D:allm-routerllm-router.venvScriptspython.exe: command not found` (CI run 50386584587, job `test-windows-claude-creds`, commit 1a4bfb65: the tests alone, on the unfixed code).
  - Windows, `cmd /c`, home with a space: exit 2, `can't open file '...\\Jane'`; interpreter with a space: exit 1, `'...\Program' is not recognized as an internal or external command` (same run).
  - Re-install and uninstall did not recognise the installer's own entry on such a machine: `_command_script_path()` returned `None`, so a re-install from another interpreter added a second entry and uninstall left the entries behind.
- **Cause.** `src/llm_router/install_hooks.py` built the hook command as `f"{_python_exe()} {dst}"` (five sites: install, its fast path, uninstall, claw-code install and uninstall) and the statusline as `f"bash {statusline_dst}"`. Nothing was quoted, and on Windows the paths kept their backslashes, which Git Bash treats as escape characters. `_command_script_path()` split the command with `shlex`, which returns the wrong words for exactly these strings.
- **Fix.** One builder, `_hook_command()` (and `_statusline_command()`), used at all six sites.
  - POSIX: `shlex.quote()` on the interpreter and on the script path. A path with no special character gives the same string as before.
  - Windows: forward slashes, and double quotes only around a part that holds a space or a shell-special character.
  - `_command_script_path()` reads the quoted form and the old unquoted form (a space in either path, backslashes, and the standalone binary's `<binary> run-hook <script>`), so `_normalize_command()` gives both the same key. `_hook_is_registered()` now says "not registered" for an entry that a shell would split into other words, so `install()` rewrites the broken entry and does not skip it.
- **Known limits.**
  - PowerShell does not run a command whose first word is quoted (it needs `& "..."`, which Git Bash and `cmd` reject). Claude Code uses PowerShell for hooks only when Git Bash is not installed. On such a machine an interpreter path with a space still fails. Pinned as an `xfail` in the Windows job.
  - On Windows, a path that holds `$`, a backtick or `%VAR%` is still expanded inside double quotes by Git Bash or `cmd`.
  - An existing install keeps its old entry until `llm-router install` runs again.
  - The other hosts' command builders (`copilot_cli_hooks.py`, `droid_host.py`, `hosts/qwen_code.py`, `hosts/hermes.py`) quote the script path and leave the interpreter unquoted. Not changed here.
- **Test.** `tests/test_aud1218_hook_cmd_quoting.py`. The shell tests run the real `install()` in a sandbox, replace each installed script with a one-line stub, and hand every registered command string to the shell with `{}` on stdin: `/bin/sh -c` on POSIX; Git Bash, `cmd /c` and PowerShell on Windows (job `test-windows-claude-creds`). The other tests cover the Windows string form, old and new form giving one key, re-install replacing the broken entry, and uninstall removing it. On origin/main code: 12 failed, 1 passed, 4 skipped (n=17 collected on macOS; the 1 pass is the guard that a plain path keeps its string; the 4 skips are the Windows-only tests). On the branch: 13 passed, 4 skipped.

---
id: AUD1218-SETTINGS-ENCODING
status: fixed in this change
---
## AUD1218-SETTINGS-ENCODING. The installer read and wrote `settings.json` in the default encoding, and replaced a file it could not parse

- **Symptom.** Three ways to lose or damage the user's Claude settings during an install:
  a UTF-8 byte-order mark at the start of `settings.json` (Windows Notepad, PowerShell 5
  `Out-File -Encoding utf8`) and the file was replaced by one that held only llm-router's own
  entries, with the old file copied to `settings.json.corrupt.<ts>.bak` and no message; on
  Windows with a cp1252 default, `José` in a path came back as `JosÃ©` with no error, and a
  Hebrew value ended the install with `UnicodeDecodeError`; `.claude.json` with a byte-order
  mark was replaced by a file that held only the `mcpServers.llm_router` entry, with no backup
  (direct-merge path, taken when no `claude` binary is on PATH).
- **Cause.** `_load_settings()` and `_save_settings()` called `read_text()` / `write_text()`
  with no `encoding=`. `_load_settings()` returned `{}` for any file that did not parse, and
  the callers saved that. `_install_claude_code_cli()` did the same for `.claude.json`.
- **Fix.** Reads use `utf-8-sig`, writes use `utf-8`. `_load_settings()` raises
  `SettingsUnreadable` when an existing, non-empty file does not decode, does not parse, or is
  not a JSON object. `install()` and `commands.install.run_full()` load the file before their
  first write, so nothing is changed; `cli.main()` and the `llm_router-install-hooks` entry
  point print the exception as one line (the file, the error, what to do) and exit 1. An
  unreadable `.claude.json` is left alone and the install reports a `WARNING` line.
  `check_and_update_hooks()` only reads settings and keeps going with `{}`.
- **Behaviour change.** `install`, `update` and `uninstall` now refuse to run on a settings
  file that does not parse, where they used to replace it and keep a backup.
- **Not fixed here.** The same pattern for the claw-code settings file
  (`install_claw_code` / `uninstall_claw_code`), `scripts/install.sh`, and the other text I/O
  calls in the package that pass no `encoding=`.
- **Test.** `tests/test_aud1218_settings_encoding.py`: a file with a byte-order mark keeps the
  user's keys through a real `install()`; invalid JSON and undecodable bytes stop the install
  with the file bytes and the directory listing unchanged; both entry points exit 1 with one
  line; `.claude.json` keeps Claude Code's own keys; `José` and a Hebrew value survive a
  load/save round trip while `Path.read_text` / `write_text` are forced to cp1252 whenever no
  encoding is passed (the Windows default, simulated so the test also fails on the old code on
  Linux and macOS). One test with no simulation runs on Windows only.

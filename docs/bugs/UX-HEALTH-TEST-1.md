---
id: UX-HEALTH-TEST-1
status: fixed on `fix/ux-health-test-isolation` (test-only; no deploy)
---
## UX-HEALTH-TEST-1. The `llm-router status` Health tests failed intermittently on CI with "degraded: 1 fail-open events not recorded"

- **Symptom (2026-12-10).** CI `test (3.13)` failed `tests/test_ux_cli_hygiene.py::test_status_health_is_unknown_on_a_fresh_home` and `::test_health_says_unknown_when_a_source_raises` on main 9dd6b3c8 (run 48524006258), and those two plus `::test_health_reads_every_source_before_it_says_ok` on PR #1053 (run 48550647350), whose change touched neither status nor fail-open code. The same tests passed on `test (3.11)` for the same commits and on a1ba90b0.
- **Cause.** `failopen.snapshot()` folds in `failopen._unpersisted`, a module-global counter that `record()` increments when its store write fails. `failopen.reset_cache()`, which the tests called, does not clear it. A test that ran earlier in the same xdist worker and hit the unwritable-store path left its count behind, so a fresh HOME read "degraded" instead of "unknown"; which worker got which test decided whether it showed.
- **Fix.** A module-level autouse fixture in `tests/test_ux_cli_hygiene.py` calls `failopen.reset_unpersisted()` and `failopen.reset_cache()` before and after every test in the file. Production code is unchanged.
- **Known limit.** Other test files that assert on fail-open counts still rely on their own resets (`failopen.clear()` / `reset_unpersisted()`), as `tests/telemetry/test_failopen.py` does.
- **Test.** Reproduced by seeding `failopen._unpersisted` at session start (as any leaking test does) and running `pytest tests/test_ux_cli_hygiene.py -k health`: 3 failed before the fixture, 4 passed after; the whole file passes (38).

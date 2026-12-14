---
id: SHADOW-TIMING-1
status: fixed in `fix/proxy-shadow-timing-robust` (test-only; production unaffected)
---
## SHADOW-TIMING-1. Two shadow-mode timing tests measured the creation of the per-install salt, not the shadow path

- **Symptom.** In the serial timing lane (TIMING-1), job `timing (3.13)`, with the product unchanged,
  `tests/test_proxy_local_shadow.py::test_local_runs_in_parallel_with_claude_not_after_it` failed `assert seen["t"] - t0 < 0.2`
  with 0.390 s (run 49011383159), 0.204 s (49116891734), 0.785 s (49136708625), 0.335 / 0.207 / 0.289 s (49141533865, attempts 1-3)
  and 0.301 s (49146614731). `test_a_hung_local_job_never_delays_claude_and_is_dropped` was reported to fail `elapsed < 1.0` with
  1.031 s (the log of that run was not found). On a Mac both tests passed every time: 0 of 200 fresh processes failed.
- **Cause.** Test bug; the shadow path was never slow. The first request that a router home serves creates the per-install salt of
  `proxy.prev_targets` before the request is forwarded (`handle` -> `steps.step_fields` -> `prev_targets.prev_tool_targets` -> `salt()`
  -> `_create_salt`): temp file, `os.fsync`, `os.link`, on the event-loop thread, with shadow on or off. Every test has a new
  `LLM_ROUTER_HOME`, so the first request of every test paid it, and both tests started their clock before that request.
  On the GitHub runner that one fsync is slow and uneven. A temporary stack sampler in the timing job (PR #1077, run 49230642492)
  found the main thread in `prev_targets.py:96` (`os.fsync`) and `:100` (`os.link`) for 78-537 ms of the first request of the shadow
  tests, on 3.11 and on 3.13. The parallel test failed in that run with 0.544 s, and 537 ms of it was that call. Where the fsync was
  fast, the same window was 4 ms on the runner (run 49229234040). On macOS `os.fsync` does not flush the drive: it took 0.1-0.7 ms,
  and 12 ms at most while six processes wrote 4 MB with a forced flush in a loop, so the failure cannot occur there.
  The hung test's window also contains the 0.3 s of the fake Claude, so it would fail from about 0.7 s of salt creation.
  That was not observed: the largest sampled salt stall was 537 ms, and the 0.785 s above is the parallel test's whole window.
  For the hung test the cause is inferred.
  Measured and ruled out: app construction (0.2-0.4 ms); a first-call cost in the shadow path (the 4 ms window above); a full
  garbage collection inside the window (it costs 0.76-0.98 s on the runner, but the collector's counters are far from a full
  collection at that point of the lane on both Pythons); leaked threads (5 idle, 0 child processes); CPU load (see **Test**).
- **Fix.** `_the_install_salt_exists()` in the test file asserts `prev_targets.salt() is not None`. Both tests call it after the home
  is set and before the clock starts. An install has the salt from its first request on, so the timed request is now the request
  that the tests name. No threshold, timeout or assertion changed. No product change.
- **Known limit.** The product still creates the salt with an fsync on the event loop, once per install. That first request, and
  each request waiting behind it, stalls for as long as the fsync takes (0.54 s in 1 run on the runner, 49230642492). Left as is: owner decision.
  Other tests that time the first request of a new home still pay it. With a 0.75 s fsync,
  `tests/test_proxy_okf_context.py::test_a_slow_attach_is_bounded_and_the_step_is_still_served` and
  `::test_a_trim_that_cannot_get_a_thread_is_bounded_by_the_step_budget` fail at 6f095278 (`< 0.9`, 1 run of that file on a Mac); both failed in run 49136708625
  (1.257 s and 1.494 s) next to the shadow test. Not changed here.
- **Rule.** A test that starts a clock before the first request of a new router home also times the one-off work of a new
  install. Do that work before the clock starts, or give it a test of its own. When a wall-clock test fails only on CI, sample the
  stack on CI before naming a cause: cold start and garbage collection were both plausible here, and both were wrong.
- **Test.** The same two tests of `tests/test_proxy_local_shadow.py`, one fresh serial pytest process per run (`-p no:xdist`),
  Python 3.13 unless stated; failed runs / runs, before (6f095278) and after, on a Mac (numbers recorded in PR #1077).
  As is: 0/200 and 0/200, n=200 runs each (also 0/200 on 3.14, 0/100 on 3.11). With every `os.fsync` delayed by
  0.25 s (the runner took 0.08-0.54 s): 50/50 (the parallel test, 0.252-0.260 s against 0.2) and 0/50. Delayed by 0.75 s: 50/50
  (both tests) and 0/50. Whole file with `-m timing` (6 tests): 0/50 and 0/50. With 30 busy processes on 15 cores: 0/100 and
  0/100; with the 0.25 s delay as well: 15/15 and 0/15.
  The fixed tests still go red on a broken product (one-line mutations of `src/llm_router/proxy/`, each reverted): the shadow job
  waits for Claude's reply before it starts local - both red; local starts 0.25 s late - the parallel test, `0.2516 < 0.2`;
  Claude's reply waits for the shadow job - both red (the hung test by `TimeoutError` at its 2.0 s limit); it waits 0.75 s for
  it - the hung test, `1.065 < 1.0`; `time.sleep(0.3)` in the request path before the shadow job starts - the parallel test,
  `0.413 < 0.2`. A wait of 0.6 s is not caught: the hung test allows 1.0 s and its fake Claude takes 0.3 s.

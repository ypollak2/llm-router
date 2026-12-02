"""RAM-aware local profile (16.2.0): the table, the resolver, ``effective()`` and the owner-safety rules (R1-R6).

Every machine here is a dict (the shape of ``local_profile.probe_hw``); nothing probes the host or contacts Ollama.
The autouse ``_no_host_hardware_profile`` fixture in conftest makes the host probe unreadable, so a test that wants a
machine passes ``hw=`` explicitly.
"""

from __future__ import annotations

import json

import pytest

from llm_router import local_models, local_ollama as lo, local_profile as lp
from llm_router.commands import install as install_cmd
from llm_router.local_check import recommend
from llm_router.proxy import local_mode
from llm_router.toolkit.adapters import ollama as adapter

BIG = "qwen3.6:35b-a3b-coding"
SMALL = "qwen3.5:latest"


def mac(gib: float, chip: str = "Apple M4 Max") -> dict:
    return {"total_gb": float(gib), "gpu": "apple_unified", "arch": "arm64", "os": "Darwin", "chip": chip, "errors": []}


def owner_env() -> dict:
    return {"LLM_ROUTER_LOCAL_MODEL": BIG, "LLM_ROUTER_WINDOW_STEP": "131072"}


# ── the table and the resolver ──────────────────────────────────────────────

def test_the_table_is_the_measured_one():
    big, small = lp.PROFILES
    assert (big["model"], big["window"], big["peak_gib"], big["download_gib"], big["backend"], big["status"]) == \
        (BIG, 131072, 29.32, 21.98, "mlx", "measured")
    assert (small["model"], small["window"], small["peak_gib"], small["download_gib"], small["backend"], small["status"]) == \
        (SMALL, 131072, 5.94, 6.15, "llamacpp", "estimated")
    assert all(p["source"] == "docs/measurements/local_profiles_20261202.md" for p in lp.PROFILES)


def test_minimum_ram_per_profile():
    assert round(lp.min_ram_gib(lp.PROFILES[0]), 1) == 45.0 and round(lp.min_ram_gib(lp.PROFILES[1]), 1) == 9.1


@pytest.mark.parametrize("gib,model", [(48, BIG), (64, BIG), (45, BIG), (44.9, SMALL), (32, SMALL), (24, SMALL),
                                       (16, SMALL), (9.2, SMALL), (8, None), (4, None)])
def test_resolve_picks_the_largest_profile_that_fits(gib, model):
    p = lp.resolve(mac(gib))
    assert (p["model"] if p else None) == model


def test_budget_is_three_quarters_of_ram_on_apple_silicon_and_none_elsewhere():
    assert lp.gpu_budget_gib(mac(48)) == 36.0
    assert lp.gpu_budget_gib({"total_gb": 64.0, "gpu": "nvidia", "os": "Linux"}) is None
    assert lp.gpu_budget_gib({"total_gb": 64.0, "gpu": "none", "os": "Darwin", "arch": "x86_64"}) is None
    assert lp.gpu_budget_gib({"total_gb": None, "gpu": "apple_unified"}) is None
    assert lp.gpu_budget_gib(None) is None
    assert lp.resolve({"total_gb": 64.0, "gpu": "nvidia", "os": "Linux"}) is None


def test_fingerprint_fields():
    assert lp.fingerprint(mac(47.99)) == {"ram_gib": 48, "chip": "Apple M4 Max", "os": "Darwin", "arch": "arm64"}


def test_describe_wording():
    assert lp.describe(mac(48)) == f"{BIG} @ 131072 (measured)"
    assert lp.describe(mac(16)) == f"{SMALL} @ 131072 (estimated)"
    assert lp.describe(mac(8)) == "cloud only"
    assert lp.describe({"total_gb": 64.0, "gpu": "nvidia", "os": "Linux"}) == "automatic profile: Apple silicon only"


# ── owner safety (R2) ───────────────────────────────────────────────────────

def test_owner_fixture_adopts_todays_env_with_no_notice(capsys):
    got = lp.effective(hw=mac(48), environ=owner_env())
    assert got[:2] == (BIG, 131072)
    assert got[2]["decided_by"] == "adopted" and got[2]["fingerprint"]["ram_gib"] == 48
    assert lp.read_profile()["decided_by"] == "adopted"
    assert capsys.readouterr().err == ""


def test_owner_fixture_is_unchanged_after_the_table_changes(monkeypatch, capsys):
    lp.effective(hw=mac(48), environ=owner_env())                    # first start: adopted
    monkeypatch.setattr(lp, "PROFILES", [
        {"model": "future:70b", "window": 262144, "peak_gib": 10.0, "download_gib": 9.0, "backend": "mlx",
         "status": "measured", "source": "x"}])
    got = lp.effective(hw=mac(48), environ=owner_env())
    assert got[:2] == (BIG, 131072) and got[2]["decided_by"] == "adopted"
    assert capsys.readouterr().err == ""


def test_owner_fixture_with_no_env_and_no_file_is_none():
    assert lp.effective(hw=mac(48), environ={}) is None
    assert lp.read_profile() is None


def test_copied_env_on_a_smaller_machine_is_re_resolved_with_one_notice(capsys):
    lp.effective(hw=mac(48), environ=owner_env())                    # stored for the 48 GiB machine
    got = lp.effective(hw=mac(32, chip="Apple M2 Pro"), environ=owner_env())     # the home was copied to a 32 GiB Mac
    assert got[:2] == (SMALL, 131072) and got[2]["decided_by"] == "resolver" and got[2]["status"] == "estimated"
    again = lp.effective(hw=mac(32, chip="Apple M2 Pro"), environ=owner_env())
    assert again[:2] == (SMALL, 131072)
    err = capsys.readouterr().err.strip().splitlines()
    notices = [ln for ln in err if "re-resolved" in ln]
    assert len(notices) == 1 and BIG in notices[0] and SMALL in notices[0] and "131072" in notices[0]
    assert "LLM_ROUTER_LOCAL_PROFILE=user" in notices[0]            # the escape hatch is named
    assert lp.read_profile()["model"] == SMALL and lp.read_profile()["fingerprint"]["ram_gib"] == 32


def test_a_machine_that_fits_nothing_is_cloud_only_with_one_notice(capsys):
    lp.effective(hw=mac(48), environ=owner_env())
    assert lp.effective(hw=mac(8), environ=owner_env()) is lp.CLOUD_ONLY
    assert lp.effective(hw=mac(8), environ=owner_env()) is lp.CLOUD_ONLY
    assert capsys.readouterr().err.count("cloud only") == 1


def test_hardware_probe_failure_keeps_the_stored_profile(capsys):
    lp.effective(hw=mac(48), environ=owner_env())
    failed = {"total_gb": None, "gpu": None, "arch": None, "os": None, "chip": None, "errors": ["boom"]}
    assert lp.effective(hw=failed, environ=owner_env())[:2] == (BIG, 131072)
    assert lp.effective(hw=failed, environ={})[:2] == (BIG, 131072)
    assert capsys.readouterr().err == ""
    assert lp.read_profile()["fingerprint"]["ram_gib"] == 48


def test_hardware_probe_failure_with_no_profile_is_env_only():
    failed = {"total_gb": None, "gpu": None, "arch": None, "os": None, "chip": None, "errors": ["boom"]}
    assert lp.effective(hw=failed, environ=owner_env()) is None
    assert lp.read_profile() is None


def test_linux_has_no_budget_and_keeps_todays_behaviour(monkeypatch):
    linux = {"total_gb": 64.0, "gpu": "nvidia", "arch": "x86_64", "os": "Linux", "chip": None, "errors": []}
    assert lp.gpu_budget_gib(linux) is None
    assert lp.effective(hw=linux, environ=owner_env()) is None
    assert lp.read_profile() is None
    # the callers then read the env exactly as before 16.2.0
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", BIG)
    monkeypatch.setenv("LLM_ROUTER_WINDOW_STEP", "131072")
    assert local_models.num_ctx(BIG) == 131072 and adapter.get_local_model() == BIG


# ── env versus profile (R1) ─────────────────────────────────────────────────

def test_env_that_disagrees_with_the_profile_is_ignored_with_one_notice(capsys):
    lp.effective(hw=mac(32), environ={})                              # nothing yet
    lp.write_resolved(mac(32), lp.PROFILES[1])
    stale = {"LLM_ROUTER_LOCAL_MODEL": BIG, "LLM_ROUTER_WINDOW_STEP": "131072"}
    for _ in range(3):
        assert lp.effective(hw=mac(32), environ=stale)[:2] == (SMALL, 131072)
    assert capsys.readouterr().err.count("disagree") == 1


def test_user_profile_makes_the_env_the_users_choice(capsys):
    env = {"LLM_ROUTER_LOCAL_MODEL": "my-model:7b", "LLM_ROUTER_WINDOW_STEP": "65536", "LLM_ROUTER_LOCAL_PROFILE": "user"}
    got = lp.effective(hw=mac(48), environ=env)
    assert got[:2] == ("my-model:7b", 65536) and got[2]["decided_by"] == "user"
    assert lp.read_profile()["decided_by"] == "user"
    # later, with the user env still set, a different machine does not re-resolve the user's choice
    assert lp.effective(hw=mac(16), environ=env)[:2] == ("my-model:7b", 65536)
    assert capsys.readouterr().err == ""


def test_a_window_below_the_floor_in_env_is_not_adopted():
    assert lp.effective(hw=mac(48), environ={"LLM_ROUTER_LOCAL_MODEL": BIG, "LLM_ROUTER_WINDOW_STEP": "1024"}) is None


# ── every choke point sees the same window (R1) ─────────────────────────────

@pytest.fixture()
def small_mac(monkeypatch):
    monkeypatch.setattr(lp, "probe_hw", lambda: mac(32))
    lp.write_resolved(mac(32), lp.PROFILES[1])
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", BIG)          # a stale copied env
    monkeypatch.setenv("LLM_ROUTER_WINDOW_STEP", "65536")


def test_every_caller_gets_the_profiles_model_and_window(small_mac):
    assert local_models.raised_window() == 131072
    assert local_models.num_ctx(SMALL) == 131072
    assert local_models.num_ctx(f"ollama/{SMALL}") == 131072
    assert adapter.get_local_model() == SMALL
    assert adapter.shared_runner_opts(SMALL)[0] == 131072
    assert adapter.shared_runner_opts(BIG) is None                 # the stale env model is not the shared one
    assert adapter.num_ctx(SMALL) == 131072
    from llm_router.proxy import server as ps

    assert ps.ProxyConfig(model=f"ollama/{SMALL}").num_ctx == 131072
    assert lo.active_model() == SMALL and lo.active_window() == 131072
    from llm_router.proxy.backends import OllamaBackend

    assert OllamaBackend(f"ollama/{SMALL}", None, base_url="http://x").num_ctx == 131072


def test_proxy_args_and_sentinel_follow_the_profile(small_mac, tmp_path):
    lo.write_sentinel(system="Darwin", ollama_bin="/x", env_written={}, model=SMALL, window=131072)
    assert lo.read_sentinel()["model"] == SMALL
    args = lo.proxy_args(tmp_path)
    assert args[args.index("--model") + 1] == f"ollama/{SMALL}"


def test_uninstall_removes_the_model_the_machine_ran(small_mac, tmp_path):
    from llm_router.commands import setup_local as sl

    lo.write_sentinel(system="Darwin", ollama_bin="/x", env_written={}, model=SMALL, window=131072)
    seen: list = []

    def runner(cmd, **kw):
        seen.append(cmd)
        import subprocess
        return subprocess.CompletedProcess(cmd, 0, "", "")

    acts = sl.uninstall_local_ollama(home=tmp_path / "h", system="Darwin", runner=runner, purge_models=True)
    assert any(c[:3] == ["/x", "rm", SMALL] for c in seen if isinstance(c, list))
    assert any(f"Removed model {SMALL}" in a for a in acts)
    assert lp.read_profile() is None and lo.read_sentinel() is None


# ── preflight R6, doctor, install, recommend, units ─────────────────────────

def _ps(ctx):
    return lambda url: {"models": [{"name": SMALL, "context_length": ctx}]}


def test_preflight_refuses_a_resident_window_that_is_not_the_profiles(tmp_path):
    def run(profile_window, ctx):
        return local_mode.preflight(
            model=f"ollama/{SMALL}", trim="none", ollama_url="http://127.0.0.1:11435", num_ctx=131072,
            ledger_path=tmp_path / "l.jsonl", kill_path=tmp_path / "k", tiers_off=False, compaction_off=True,
            get=_ps(ctx), runner=lambda *a, **k: "", with_tiers=True, profile_window=profile_window)

    bad = [p for p in run(131072, 65536) if "resident window" in p]
    assert bad == ["resident window 65536 != profile window 131072; run `llm-router setup-local --yes`"]
    assert not [p for p in run(131072, 131072) if "resident window" in p]
    assert not [p for p in run(None, 65536) if "resident window" in p]


def test_doctor_rows_show_the_profile_and_a_red_row_on_mismatch(tmp_path):
    kw = dict(fetch=lambda u: {"v": 1, "models": []}, port_up=lambda p: True, settings_base_url=None, environ={},
              ledger_rows=[], now=1.0)
    rows = lo.routing_rows(total_gb=48.0, hw=mac(48), **kw)
    assert rows[0] == (f"profile for this machine: {BIG} @ 131072 (measured)", True, "48 GiB")
    assert not any("match" in r[0] for r in rows)
    assert lo.routing_rows(total_gb=16.0, hw=mac(16), **kw)[0][0] == f"profile for this machine: {SMALL} @ 131072 (estimated)"
    cloud = lo.routing_rows(total_gb=8.0, hw=mac(8), **kw)[0]
    assert cloud[0] == "profile for this machine: cloud only on this machine" and cloud[1] is False
    assert lo.routing_rows(total_gb=64.0, hw={"gpu": "nvidia", "os": "Linux"}, **kw)[0][0] == \
        "automatic profile: Apple silicon only"
    # a profile made on a 48 GiB machine, now on a 32 GiB one: red row
    lp.write_resolved(mac(48), lp.PROFILES[0])
    row = [r for r in lo.routing_rows(total_gb=32.0, hw=mac(32), **kw) if "match" in r[0]]
    assert len(row) == 1 and row[0][1] is False and "setup-local --yes" in row[0][2]
    # an env that disagrees with the profile on this machine: red row
    lp.write_resolved(mac(32), lp.PROFILES[1])
    row = [r for r in lo.routing_rows(total_gb=32.0, hw=mac(32), **{**kw, "environ": owner_env()}) if "match" in r[0]]
    assert len(row) == 1 and row[0][1] is False and "ignored" in row[0][2]


def test_install_line():
    assert install_cmd.machine_profile_line(mac(48)) == \
        f"this machine: 48 GiB -> {BIG} @ 131072 (measured); to enable it: `llm-router setup-local --yes`"
    assert "-> qwen3.5:latest @ 131072 (estimated)" in install_cmd.machine_profile_line(mac(16))
    assert "-> cloud only" in install_cmd.machine_profile_line(mac(8))
    assert "Apple silicon only" in install_cmd.machine_profile_line({"total_gb": 64.0, "gpu": "nvidia", "os": "Linux"})


def test_local_check_capacity_agrees_with_the_setup_gate():
    # the 36 GB contradiction: setup-local's budget at 48 GiB is 36.0, and so is local-check's capacity
    assert recommend.capacity_gb(mac(48)) == lp.gpu_budget_gib(mac(48)) == 36.0
    assert recommend.capacity_gb({"total_gb": 64.0, "gpu": "nvidia"}) == round(64 - 0.2 * 64, 2)   # other platforms keep the probe rule


def test_units_are_gib():
    gib = 1024**3
    fetch = lambda u: {"models": [{"model": "x", "size": 10 * gib}]}  # noqa: E731
    msg = lo.peer_conflict(["http://p"], fetch, 48.0)
    assert msg is not None and "10.0 GiB" in msg           # 10 GiB, not 10.7 (the old /1e9)


def test_constants_are_derived_from_the_largest_profile():
    assert lo.MODEL == BIG and lo.WINDOW == 131072 and lo.MIN_RAM_GB == 48
    assert lo.ENV_KEYS["LLM_ROUTER_LOCAL_MODEL"] == BIG and lo.ENV_KEYS["LLM_ROUTER_WINDOW_STEP"] == "131072"


def test_the_service_files_carry_the_profiles_window():
    from pathlib import Path

    assert "<key>OLLAMA_CONTEXT_LENGTH</key><string>65536</string>" in lo.render_ollama_plist("/o", Path("/h"), 65536)
    assert "Environment=OLLAMA_CONTEXT_LENGTH=65536" in lo.render_systemd_unit("/o", 65536)
    assert lo.env_wanted(Path("/h"), SMALL, 131072)["LLM_ROUTER_LOCAL_MODEL"] == SMALL


def test_profile_file_is_private_json(tmp_path):
    lp.write_resolved(mac(48), lp.PROFILES[0])
    p = lp.profile_path()
    rec = json.loads(p.read_text())
    assert set(rec) == {"model", "window", "status", "source", "fingerprint", "decided_by", "decided_at"}
    assert oct(p.stat().st_mode & 0o777) == "0o600"


# ── review fixes (PR #1005): MUST 1-5 and SHOULDs ───────────────────────────

def test_must1_write_is_atomic_and_leaves_no_temp_or_partial_file():
    lp.effective(hw=mac(48), environ=owner_env())
    d = lp.profile_path().parent
    assert [p.name for p in d.iterdir() if p.name.startswith("local_profile.json") and p.suffix == ".tmp"] == []
    assert json.loads(lp.profile_path().read_text())["decided_by"] == "adopted"
    assert (d / "local_profile.json.lock").exists()                    # the sibling lock file


def test_must1_atomic_replace_is_used(monkeypatch):
    import os as _os

    seen = []
    real = _os.replace
    monkeypatch.setattr(_os, "replace", lambda a, b: (seen.append((str(a), str(b))), real(a, b))[1])
    lp.effective(hw=mac(48), environ=owner_env())
    assert len(seen) == 1 and seen[0][0].endswith(".tmp") and seen[0][1].endswith("local_profile.json")


def test_must1_a_write_failure_never_raises_and_the_pair_is_kept_in_memory(monkeypatch):
    from llm_router import failopen

    recorded = []
    monkeypatch.setattr(failopen, "record", lambda code, exc, **k: recorded.append(code))
    monkeypatch.setattr(lp, "_MEM", None)
    import os as _os

    def boom(a, b):
        raise OSError("read-only")

    monkeypatch.setattr(_os, "replace", boom)
    got = lp.effective(hw=mac(48), environ=owner_env())               # must not raise
    assert got[:2] == (BIG, 131072) and "LOCAL-PROFILE-WRITE" in recorded
    assert lp.read_profile() is None                                    # nothing reached the disk
    assert lp.effective(hw=mac(48), environ={})[:2] == (BIG, 131072)   # the in-memory decision survives env loss
    monkeypatch.setattr(lp, "_MEM", None)


def test_must1_lock_serializes_read_decide_write(monkeypatch):
    # another process decided between our first read and the lock: its record wins, ours is not written over it
    mine = lp.effective(hw=mac(32), environ={})
    assert mine is None
    other = lp.write_profile(SMALL, 131072, "estimated", "x", lp.fingerprint(mac(32)), "resolver")
    got = lp._publish((BIG, 131072, "measured", "x", lp.fingerprint(mac(32)), "adopted"), lambda c: False)
    assert got["model"] == SMALL and got["decided_at"] == other["decided_at"]


def test_must2_a_copied_plist_model_is_reconciled_to_the_profile(small_mac):
    from llm_router.proxy import server as ps
    from llm_router.proxy.backends import OllamaBackend

    cfg = ps.ProxyConfig(model=f"ollama/{BIG}")                        # the copied plist names qwen3.6
    assert cfg.model == f"ollama/{SMALL}" and cfg.num_ctx == 131072
    assert OllamaBackend(f"ollama/{BIG}", None, base_url="http://x").model == SMALL
    # an unrelated pinned model is left alone
    assert ps.ProxyConfig(model="ollama/other:1b").model == "ollama/other:1b"


def test_must2_decided_by_user_keeps_the_users_model(monkeypatch):
    monkeypatch.setattr(lp, "probe_hw", lambda: mac(32))
    monkeypatch.setenv("LLM_ROUTER_LOCAL_PROFILE", "user")
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", BIG)
    monkeypatch.setenv("LLM_ROUTER_WINDOW_STEP", "131072")
    from llm_router.proxy import server as ps

    assert ps.ProxyConfig(model=f"ollama/{BIG}").model == f"ollama/{BIG}"


def test_must3_model_discovery_follows_the_profile_not_the_stale_env(small_mac):
    from llm_router import model_discovery as md

    assert md.available_ollama_models(allow_probe=False) == [SMALL]
    assert md.user_local_model_setting() == SMALL


def test_must4_cloud_only_is_authoritative_for_every_consumer(monkeypatch):
    monkeypatch.setattr(lp, "probe_hw", lambda: mac(8))
    lp.write_resolved(mac(48), lp.PROFILES[0])                         # a copied profile from a 48 GiB machine
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", BIG)                  # and the copied env
    monkeypatch.setenv("LLM_ROUTER_WINDOW_STEP", "131072")
    assert lp.effective() is lp.CLOUD_ONLY and not lp.effective()
    assert adapter.get_local_model() is None
    assert adapter.shared_runner_opts(BIG) is None
    assert local_models.raised_window() is None
    assert local_models.num_ctx(BIG) == 32768                          # the table value, not the env's 131072
    assert lp.local_model_name() is None
    from llm_router import model_discovery as md

    assert md.available_ollama_models(allow_probe=False) != [BIG] and md.user_local_model_setting() == ""
    from llm_router.proxy import server as ps

    refusal = ps._local_agent_preflight(ps.ProxyConfig(model=f"ollama/{BIG}", ollama_url="http://127.0.0.1:1"))
    assert refusal and "cloud only" in refusal[0]
    assert lo.active_model() == "" and lo.active_window() == 0


def test_should_doctor_shows_the_retained_profile_not_the_policy(monkeypatch):
    lp.write_resolved(mac(48), lp.PROFILES[1])                         # retained: the small profile, on a 48 GiB machine
    kw = dict(fetch=lambda u: {"v": 1, "models": []}, port_up=lambda p: True, settings_base_url=None, environ={},
              ledger_rows=[], now=1.0)
    rows = lo.routing_rows(total_gb=48.0, hw=mac(48), **kw)
    assert rows[0][0] == f"profile for this machine: {SMALL} @ 131072 (estimated)"


# ── re-review fixes (2f6bd74f): cloud-only everywhere, pins, bounded lock, RAM conversion ─────────────────

@pytest.fixture()
def cloud_mac(monkeypatch):
    monkeypatch.setattr(lp, "probe_hw", lambda: mac(8))
    lp.write_resolved(mac(48), lp.PROFILES[0])                  # a profile copied from a 48 GiB machine
    lo.write_sentinel(system="Darwin", ollama_bin="/x", env_written={}, model=BIG, window=131072)
    monkeypatch.setenv("LLM_ROUTER_LOCAL_MODEL", BIG)
    monkeypatch.setenv("LLM_ROUTER_WINDOW_STEP", "131072")


def test_a_active_model_window_and_preload_refuse_on_cloud_only(cloud_mac):
    assert lo.active_model() == "" and lo.active_window() == 0       # no sentinel / default pair substituted
    posts = []
    assert lo.preload(lambda u, b: posts.append(b) or {"done": True}) is False and posts == []
    assert lo.is_resident(lambda u: {"models": [{"model": BIG}]}) is False
    assert lo.proxy_args(__import__("pathlib").Path("/h")) == []


def test_a_setup_local_preload_refuses_on_cloud_only(cloud_mac, tmp_path):
    from llm_router.commands import setup_local as sl

    posts = []
    rc = sl.run_preload(system="Darwin", home=tmp_path, probe_fn=lambda: {"total_gb": 8.0}, fetch=lambda u: {"v": 1},
                        post=lambda u, b: posts.append(b), runner=lambda *a, **k: None, sleep=lambda s: None,
                        peer_urls=[], retries=1)
    assert rc == 1 and posts == []


def test_a_discovery_returns_no_model_on_cloud_only(cloud_mac, monkeypatch):
    from llm_router import model_discovery as md

    monkeypatch.setenv("LLM_ROUTER_OLLAMA_MODEL", "cached:latest")
    assert md.available_ollama_models(allow_probe=False) == []
    assert md.available_ollama_models_nowait(refresh=False) == []
    assert md.user_local_model_setting() == ""
    assert md.local_model(["cached:latest"]) is None


def test_a_resolve_main_model_does_not_keep_the_callers_local_model(cloud_mac):
    with pytest.raises(adapter.CloudOnly, match="cloud only"):
        adapter.resolve_main_model(f"ollama/{BIG}", "t")
    with pytest.raises(adapter.LocalModelConflict):
        adapter.resolve_main_model(None, "t")
    assert adapter.resolve_main_model("gemini/flash", "t") == "gemini/flash"      # a cloud model is untouched


def test_a_doctor_says_cloud_only_not_the_stale_record(cloud_mac):
    kw = dict(fetch=lambda u: {"v": 1, "models": []}, port_up=lambda p: True, settings_base_url=None, environ={},
              ledger_rows=[], now=1.0)
    row = lo.routing_rows(total_gb=8.0, hw=mac(8), **kw)[0]
    assert row[0] == "profile for this machine: cloud only on this machine" and row[1] is False
    assert BIG not in row[0]


def test_b_an_explicit_pin_that_is_in_the_table_is_kept(monkeypatch):
    monkeypatch.setattr(lp, "probe_hw", lambda: mac(48))
    lp.write_resolved(mac(48), lp.PROFILES[0])                  # retained: qwen3.6
    monkeypatch.delenv("LLM_ROUTER_LOCAL_MODEL", raising=False)
    from llm_router.proxy import server as ps

    assert ps.ProxyConfig(model=f"ollama/{SMALL}").model == f"ollama/{SMALL}"
    assert lp.reconcile_model(SMALL) == SMALL


def test_b_the_managed_copy_is_still_reconciled(small_mac):
    assert lp.reconcile_model(BIG) == SMALL                      # the env value (managed) from another machine


def test_b_the_sentinels_model_counts_as_managed(monkeypatch):
    monkeypatch.setattr(lp, "probe_hw", lambda: mac(32))
    lp.write_resolved(mac(32), lp.PROFILES[1])
    monkeypatch.delenv("LLM_ROUTER_LOCAL_MODEL", raising=False)
    lo.write_sentinel(system="Darwin", ollama_bin="/x", env_written={}, model=BIG, window=131072)   # copied plist
    assert lp.reconcile_model(BIG) == SMALL and lp.reconcile_model("other:7b") == "other:7b"


@pytest.mark.timing
def test_should_a_busy_lock_is_bounded_and_nothing_is_written(monkeypatch):
    import fcntl

    from llm_router import failopen

    rec = []
    monkeypatch.setattr(failopen, "record", lambda code, exc, **k: rec.append(code))
    monkeypatch.setattr(lp._Lock, "TIMEOUT_S", 0.2)
    monkeypatch.setattr(lp, "_MEM", None)
    lp.profile_path().parent.mkdir(parents=True, exist_ok=True)
    holder = open(lp.profile_path().with_name("local_profile.json.lock"), "a")
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        import time

        t = time.monotonic()
        got = lp.effective(hw=mac(48), environ=owner_env())
        assert time.monotonic() - t < 2.0
        assert got[:2] == (BIG, 131072) and "LOCAL-PROFILE-LOCK" in rec
        assert lp.read_profile() is None                          # nothing written over the holder
    finally:
        holder.close()
        monkeypatch.setattr(lp, "_MEM", None)


def test_should_ram_conversion_is_gib():
    assert lp.gib_from_bytes(51539607552) == 48.0
    assert lp.fingerprint({"total_gb": lp.gib_from_bytes(51539607552)})["ram_gib"] == 48


def test_should_the_native_probe_matches_sysctl_on_a_mac():
    import os
    import platform
    import subprocess

    if platform.system() != "Darwin":
        pytest.skip("macOS only")
    want = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=True).stdout)
    assert os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") == want


# ── third review: bare tags, ensure_fits, hook callers ────────────────────────

def test_c_bare_local_tags_are_refused_on_cloud_only(cloud_mac):
    for name in ("qwen3.5:latest", BIG, "llmr-edit"):
        with pytest.raises(adapter.CloudOnly):
            adapter.resolve_main_model(name, "t")
    assert adapter.resolve_main_model("openai/gpt-4o", "t") == "openai/gpt-4o"


def test_c_ensure_fits_refuses_on_cloud_only_even_with_the_guard_off(cloud_mac, monkeypatch):
    monkeypatch.setenv("LLM_ROUTER_MEM_GUARD", "off")
    with pytest.raises(adapter.CloudOnly):
        adapter.ensure_fits(SMALL, "http://127.0.0.1:11435", "t")
    with pytest.raises(adapter.LocalModelConflict):
        adapter.check_resident(SMALL)


def test_c_direct_executor_falls_back_without_a_local_call(cloud_mac, monkeypatch):
    from llm_router.hooks import direct_executor as de

    failures = []
    monkeypatch.setattr(de, "_call_failure", lambda *a, **k: failures.append(a))
    import urllib.request

    def no_net(*a, **k):
        raise AssertionError("a local call was made")

    monkeypatch.setattr(urllib.request, "urlopen", no_net)
    assert de.call_ollama("hi", SMALL, timeout=1) == (None, {})
    assert failures and failures[0][2] == "local_model_conflict"


def test_c_agent_loop_returns_none_without_a_local_call(cloud_mac, tmp_path, monkeypatch):
    from llm_router.hooks import agent_loop as al

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("local call")))
    assert al.run_agent_loop("do it", SMALL, tmp_path) is None
    assert al._LAST.reason == al.LOCAL_MODEL_CONFLICT

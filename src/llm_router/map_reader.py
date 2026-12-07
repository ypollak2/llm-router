"""Read side of the resource map: what the routing paths ask of it (P1.8 task 6).

The router, the hooks, the proxy and the dynamic table only ever READ
``resource_map.json``; the map is built by ``llm-router map`` or the MCP
``llm_router_status(view="map")`` door (:mod:`llm_router.resource_map`).

Every function here is fail-open on the MAP: a missing, unreadable, other-schema
or stale (older than :data:`MAX_AGE_S`) file gives ``None`` and the caller keeps
today's chain unchanged, so an install that has never written a map routes
exactly as before. With a fresh map the rule is "never route to a resource the
map says is not connected": a filter that empties the chain returns ``[]``, and
each door's existing nothing-routable path takes over (the host model answers).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence, TypeVar

T = TypeVar("T")

# Readers never rebuild, so this is not the 300 s refresh TTL: it only bounds how
# long a map nobody refreshes may keep steering routing.
MAX_AGE_S = 6 * 3600
_FUTURE_SKEW_S = 300

# profile.yaml tier name -> map row kind
TIER_KINDS = {"free_local": "local", "free_subscriptions": "subscription", "cheap_apis": "api"}


@dataclass(frozen=True)
class MapView:
    """What a chain needs from the map, indexed once per file version."""
    known: frozenset          # providers with at least one row, any status
    connected: frozenset      # providers with at least one connected row
    kinds: frozenset          # kinds with at least one connected row
    rank_by_id: dict          # chain_id -> effective_priority (connected rows)
    rank_by_provider: dict    # provider -> best effective_priority
    orders: bool = False      # the map's policy expresses an order (not balanced/unknown)
    # P2.4 (capability filter). Only KNOWN values: an API-key row or a row with an
    # empty capability list is absent here, so an absent entry means unknown.
    caps_by_id: dict = field(default_factory=dict)        # chain_id -> (tools, vision)
    caps_by_provider: dict = field(default_factory=dict)  # provider -> (tools, vision), seat rows
    window_by_id: dict = field(default_factory=dict)      # chain_id -> window tokens

    def provider_ok(self, provider: str) -> bool:
        """False only when the map knows the provider and none of its rows is connected."""
        return provider not in self.known or provider in self.connected

    def rank(self, model_id: str) -> int | None:
        if model_id in self.rank_by_id:
            return self.rank_by_id[model_id]
        return self.rank_by_provider.get(_provider(model_id))


def _provider(model_id: str) -> str:
    return model_id.split("/", 1)[0]


def _expresses_order(policy: object) -> bool:
    """Under ``balanced`` (the identity policy) the map's ranks are only row order,
    not a preference, so they must not reorder a chain. Any other known policy does."""
    from llm_router.user_routing_policy import known_policies

    return isinstance(policy, str) and policy != "balanced" and policy in known_policies()


def _main_endpoint_env() -> str:
    """The normalised ``LLM_ROUTER_LOCAL_MODEL_URL`` ("" when unset): env only, no heavy imports on the hook path."""
    import os

    raw = os.environ.get("LLM_ROUTER_LOCAL_MODEL_URL", "").strip()
    if "://" not in raw:   # unset, or malformed (no scheme): the writer and the runtime ignore it too
        return ""
    from llm_router import resource_map

    return resource_map._norm_endpoint(raw)


def _endpoint_matches(r: dict, main_ep: str) -> bool:
    """True unless a local row's capability facts were read from another server than the one that serves its
    model now. Only a configured ``LLM_ROUTER_LOCAL_MODEL_URL`` (``main_ep``, normalised, resolved once per
    load) moves a model off the default daemon, so with none set every row matches: the writer and reader
    would otherwise disagree on what "the default" is (OLLAMA_URL vs OLLAMA_BASE_URL). With one set, a row
    matches only when its ``endpoint`` (the server the map writer probed) is that server; a row with no
    ``endpoint`` (written before the field existed) or any other server reads as unknown, and unknown never
    excludes a model. Any doubt answers False, never True."""
    if not main_ep:
        return True
    try:
        from llm_router import resource_map

        written = r.get("endpoint")
        return isinstance(written, str) and bool(written) and resource_map._norm_endpoint(written) == main_ep
    except Exception:
        return False


def _index_caps(r: dict, caps_id: dict, caps_prov: dict, window: dict, main_ep: str | None = None) -> None:
    """Capability facts of one connected row, known values only (never raises)."""
    try:
        # API rows list only ``generate``, and a local row whose Ollama reported no
        # capabilities list (``capabilities_reported`` not True) lists nothing either:
        # both say nothing of tools or vision, so they stay unknown. A local row probed at another
        # server than the one serving the model now is unknown too (``_endpoint_matches``).
        if r.get("kind") != "api" and (r.get("kind") != "local" or (
                r.get("capabilities_reported") is True and _endpoint_matches(
                r, _main_endpoint_env() if main_ep is None else main_ep))):
            caps = r.get("capabilities")
            if isinstance(caps, list) and caps:
                pair = ("tools" in caps, "vision" in caps)
                caps_id[r["chain_id"]] = pair
                if r.get("kind") == "subscription":
                    caps_prov[_provider(r["chain_id"])] = pair
        limits = r.get("limits")
        if isinstance(limits, dict):
            for k in ("max_context", "num_ctx"):
                v = limits.get(k)
                if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    window[r["chain_id"]] = v
                    break
    except Exception:
        return


def _index(data: dict) -> MapView:
    known, connected, kinds = set(), set(), set()
    by_id: dict[str, int] = {}
    by_prov: dict[str, int] = {}
    caps_id: dict[str, tuple[bool, bool]] = {}
    caps_prov: dict[str, tuple[bool, bool]] = {}
    window: dict[str, int] = {}
    main_ep = _main_endpoint_env()
    for r in data["resources"]:
        prov = _provider(r["chain_id"])
        known.add(prov)
        if r["status"] != "connected":
            continue
        connected.add(prov)
        kinds.add(r["kind"])
        _index_caps(r, caps_id, caps_prov, window, main_ep)
        p = r.get("effective_priority")
        if isinstance(p, int):
            by_id[r["chain_id"]] = p
            by_prov[prov] = min(p, by_prov.get(prov, p))
    return MapView(frozenset(known), frozenset(connected), frozenset(kinds), by_id, by_prov,
                   _expresses_order(data.get("policy")), caps_id, caps_prov, window)


_lock = threading.Lock()
_cache: dict[str, tuple[tuple[int, int], dict, MapView | None]] = {}


def _path(path: Path | None) -> Path:
    if path is not None:
        return path
    from llm_router import resource_map
    return resource_map.map_path()


def token(path: Path | None = None) -> tuple[int, ...] | None:
    """The usable map's mtime in ns, ``None`` when there is no usable map.

    Changes when the map is rewritten, and flips to ``None`` when the file is
    deleted, unreadable or older than :data:`MAX_AGE_S`, so a cache keyed on it
    returns to the no-map result without a restart.

    Extension point: this is the map component of the cache key. It is a tuple so
    another state file (e.g. a future ``policy_state.json`` mtime) can be appended
    as one more element without changing any caller: callers only compare tokens
    for equality and put them in cache keys.
    """
    try:
        p = _path(path)
        if load_view(p) is None:
            return None
        return (p.stat().st_mtime_ns,)
    except Exception:
        return None


def load_view(path: Path | None = None, now: float | None = None) -> MapView | None:
    """The fresh map as a :class:`MapView`, re-read only when the file's mtime changes."""
    try:
        from llm_router import resource_map as rm

        p = _path(path)
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size)
        with _lock:
            hit = _cache.get(str(p))
        if hit is not None and hit[0] == sig:
            data, view = hit[1], hit[2]
        else:
            data = rm.load_map(p)
            view = None
            if data is not None:
                try:
                    view = _index(data)
                except (KeyError, TypeError, AttributeError):
                    view = None
            with _lock:
                _cache[str(p)] = (sig, data, view)
        if data is None or view is None:
            return None
        age = rm.age_seconds(data, now)
        if age is None or age > MAX_AGE_S or age < -_FUTURE_SKEW_S:
            return None
        return view
    except Exception:
        return None


def load_data(path: Path | None = None, now: float | None = None) -> dict | None:
    """Return the cached map under exactly load_view's freshness rules."""
    try:
        if load_view(path, now) is None:
            return None
        with _lock:
            hit = _cache.get(str(_path(path)))
            return hit[1] if hit is not None else None
    except Exception:
        return None


def apply_to_chain(
    chain: Sequence[T],
    key: Callable[[T], str] = lambda m: m,  # type: ignore[assignment,return-value]
    *,
    reorder: bool = True,
    view: MapView | None = None,
    task: str | None = None,
) -> list[T]:
    """:func:`_apply_map`, then the user's stored rules (P2.13, UN-01/UN-02):
    ``ban`` / ``order``, hit ``cap`` s, ``no_paid_api`` and, for *task* (the
    call's task type value), ``local_only``. The rules apply even with no usable
    map (they are the user's own words, not map facts), and are fail-open: an
    unreadable ``routing.yaml`` or a raising rule leaves the map-filtered chain
    unchanged. User order beats the map's ranking and the P2.3 spread (D-125);
    ``reorder=False`` (a pin) keeps the exclusions only."""
    out = _apply_map(chain, key, reorder=reorder, view=view)
    try:
        from llm_router import user_rules

        rules = user_rules.effective_rules()
        return user_rules.apply_rules(out, key, rules, reorder=reorder, task=task) if rules else out
    except Exception as exc:
        from llm_router import failopen

        failopen.record("CHZ-FO-USER-RULES-READ", exc)
        return out


def _apply_map(
    chain: Sequence[T],
    key: Callable[[T], str] = lambda m: m,  # type: ignore[assignment,return-value]
    *,
    reorder: bool = True,
    view: MapView | None = None,
) -> list[T]:
    """*chain* without entries whose resource is not connected, in map priority order.

    ``key`` gives the ``provider/model`` id of an entry. Entries of providers the
    map has no row for are left alone. The chain is reordered only when the map's
    policy expresses an order (``MapView.orders``; never under ``balanced``): ranked
    entries then trade places among the slots ranked entries already hold, so
    unranked entries stay where they were. With no
    usable map the chain is returned as is; if the filter empties it, ``[]`` is returned.
    """
    out = list(chain)
    try:
        v = view or load_view()
        if v is None or not out:
            return out
        kept = [m for m in out if v.provider_ok(_provider(key(m)))]
        if not kept:
            return []   # every entry is map-known and disconnected: no external route
        if reorder and v.orders:
            ranks = [v.rank(key(m)) for m in kept]
            slots = [i for i, r in enumerate(ranks) if r is not None]
            ordered = sorted((kept[i] for i in slots), key=lambda m: v.rank(key(m)))
            for i, m in zip(slots, ordered):
                kept[i] = m
        return kept
    except Exception:
        return list(chain)


def filter_providers(providers: set[str]) -> set[str]:
    """*providers* minus those the map knows and has no connected row for (may be empty)."""
    v = load_view()
    if v is None:
        return providers
    return {p for p in providers if v.provider_ok(p)}

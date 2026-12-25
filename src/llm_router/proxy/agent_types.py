"""Which named sub-agent a request comes from, for the ``agent_types`` rule of the tier policy (off unless configured).

Claude Code sends no agent type: a sub-agent call carries ``x-claude-code-agent-id`` (an id, not a name) and, in its
``system`` field, the body of its definition file verbatim (Claude Code 2.1.358, ten types spawned against a scripted
API on 2026-12-25). So a type is recognised by its definition's text, and only when ALL of these hold:

* the request carries sub-agent evidence (``steps.is_subagent_request``);
* the whole body of ``<agents dir>/<type>.md`` is in the system prompt, for exactly one configured type;
* every tool it holds is read-only by name (``easy_route.READONLY_TOOLS``, or the hand-back tool).

Anything else is ``None``: the caller keeps the model it asked for. ``Bash`` counts as read-only here because every
type the owner listed holds it; the list itself is the owner's statement that those types do not build.

A definition edited while the proxy runs is picked up on the next call, and the earlier text stays recognised, so a
sub-agent that is already running does not change model halfway.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from llm_router import paths
from llm_router.proxy.easy_route import READONLY_TOOLS
from llm_router.proxy.steps import _SUBAGENT_TOOLS, _system_text, is_subagent_request

#: A shorter definition body could occur in another prompt by chance.
MIN_BODY_CHARS = 200
_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n(.*)\Z", re.S)


@dataclass
class AgentTypes:
    """The parsed ``agent_types`` rule: calls of these ``types`` on a tier in ``from_tiers`` go to tier ``to``."""

    to: str
    from_tiers: frozenset[str]
    types: tuple[str, ...]
    directory: Path | None = None
    _seen: dict[str, tuple] = field(default_factory=dict)          # type -> (mtime_ns, size) last read
    _bodies: dict[str, set[str]] = field(default_factory=dict)     # type -> every body text read so far

    def _refresh(self, name: str) -> set[str]:
        bodies = self._bodies.setdefault(name, set())
        try:
            path = (self.directory or paths.claude_config_dir() / "agents") / f"{name}.md"
            st = path.stat()
            if self._seen.get(name) != (st.st_mtime_ns, st.st_size):
                m = _FRONTMATTER.match(path.read_text(encoding="utf-8").replace("\r\n", "\n"))
                body = m[1].strip() if m else ""
                if len(body) >= MIN_BODY_CHARS:
                    bodies.add(body)
                self._seen[name] = (st.st_mtime_ns, st.st_size)
        except (OSError, UnicodeDecodeError):
            return bodies  # no readable definition: only texts read earlier are recognised
        return bodies

    def identify(self, body: dict) -> str | None:
        """The configured type this request comes from, else ``None``."""
        names = {t.get("name") if isinstance(t, dict) else None for t in body.get("tools") or []}
        if not names or not names <= (READONLY_TOOLS | _SUBAGENT_TOOLS) or not is_subagent_request(body):
            return None
        system = _system_text(body.get("system"))
        hits = [n for n in self.types if any(text in system for text in self._refresh(n))]
        return hits[0] if len(hits) == 1 else None


def parse(raw, tier_names) -> AgentTypes | None:
    """``agent_types:`` of the policy YAML. Absent, null or no types = off. Raises ``ValueError`` on a bad value."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"to", "from", "types"}:
        raise ValueError("agent_types must be a mapping with only: to, from, types")
    types, froms, to = raw.get("types") or [], raw.get("from") or [], raw.get("to")
    for key, value in (("types", types), ("from", froms)):
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ValueError(f"agent_types.{key} must be a list of names")
    if not types:
        return None
    order = list(tier_names)
    if to not in order or not froms or any(f not in order for f in froms):
        raise ValueError("agent_types.to and agent_types.from must name configured tiers")
    if any(order.index(f) <= order.index(to) for f in froms):
        raise ValueError("agent_types.to must be a cheaper tier than every agent_types.from")
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", t) for t in types):
        raise ValueError("agent_types.types must be plain agent names")
    return AgentTypes(to=to, from_tiers=frozenset(froms), types=tuple(dict.fromkeys(types)))

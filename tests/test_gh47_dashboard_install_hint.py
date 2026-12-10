"""GH#47 / UX-TUI-1: the missing-Textual hint must name a command that works for how the tool is installed.

History. `commands/dashboard.py` once printed `pip install llm_router[tui]`, which is wrong three ways:
`llm_router` is not the PyPI name (`llm-routing` is), an unquoted `[tui]` is a zsh glob, and a bare `pip
install` misses the venv `llm-router` runs from. The GH#47 fix said `pipx inject llm-routing textual`.
The audit (UX-23, 2026-12-09) found the live install is a uv tool, where `pipx inject` is wrong, and that
`llm-router tui` printed a different hint from `llm-router dashboard`.

Now: textual is a core dependency (so the hint appears only on a broken or very old install), there is
ONE hint (`commands.dashboard.textual_missing_hint`) shared by both commands, and it names the uv-tool
form first and the pip form second. These tests pin those properties.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent


def _hint() -> str:
    from llm_router.commands.dashboard import textual_missing_hint

    return textual_missing_hint()


def _pyproject() -> dict:
    with (_REPO / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]


def test_hint_exists_and_names_textual():
    assert "textual" in _hint()


def test_hint_does_not_name_a_nonexistent_package():
    assert "llm_router[" not in _hint()


def test_hint_uses_the_real_distribution_name():
    dist = _pyproject()["name"]
    assert dist == "llm-routing", "distribution renamed — update this hint and test"
    commands = [ln for ln in _hint().splitlines() if ln.strip().startswith(("uv ", "pip "))]
    assert commands, "the hint has no install command"
    for line in commands:
        assert dist in line, f"an install command does not name {dist!r}: {line!r}"


def test_hint_gives_the_uv_tool_form_and_not_pipx():
    """The live install is a uv tool; `pipx inject` fails there."""
    text = _hint()
    assert "uv tool install" in text
    assert "pip install" in text  # the alternative for a pip install
    assert "pipx" not in text


def test_hint_is_safe_to_paste_into_zsh():
    """Unquoted [extra] is a zsh glob: 'no matches found'."""
    for line in _hint().splitlines():
        for m in re.finditer(r"\S*\[[a-z]+\]\S*", line):
            frag = m.group(0)
            assert frag.startswith(("'", '"')) or frag.endswith(("'", '"')), (
                f"unquoted extras bracket breaks in zsh: {frag!r} in {line.strip()}"
            )


def test_any_extra_the_hint_suggests_exists():
    extras = _pyproject().get("optional-dependencies", {})
    for name in re.findall(r"\[([a-z-]+)\]", _hint()):
        assert name in extras, f"hint suggests a [{name}] extra that pyproject does not define"


def test_textual_is_a_core_dependency():
    deps = [re.split(r"[<>=!\[;\s]", d)[0].lower() for d in _pyproject()["dependencies"]]
    assert "textual" in deps, "textual left the core dependencies: `uv tool install llm-routing` has no dashboard"

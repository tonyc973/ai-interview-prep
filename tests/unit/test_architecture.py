"""Architecture-invariant guards enforced statically over the import graph.

CLAUDE.md and ARCHITECTURE.md state two hard rules that the whole design leans
on, but nothing executable enforced them — every other test could stay green
while a change quietly broke one:

1. **``openai`` is imported in exactly one module, ``app/agents/gateway.py``.**
   The gateway is the single chokepoint that owns retries, timeouts, cost caps,
   and usage accounting. An ``openai`` import anywhere else is an LLM call that
   skips all of that, silently defeating the cost caps and the logging contract.

2. **``crewai`` is confined to the agents layer (``app/agents/``).**
   CrewAI is wired to our gateway via ``GatewayLLM``; the UI and service layers
   reach the pipeline only through ``app.agents.crews``. A ``crewai`` import in
   ``app/ui`` or ``app/services`` would be a layering breach that bypasses that
   wiring.

The scan uses the AST, so it also catches imports hidden inside functions or
``TYPE_CHECKING`` blocks — exactly where an accidental provider import tends to
slip in. Positive-control assertions ensure the scan is actually finding code,
so a path mistake can never turn this guard into a vacuous pass.
"""

from __future__ import annotations

import ast
from pathlib import Path

import app

_APP_DIR = Path(app.__file__).resolve().parent
_REPO_ROOT = _APP_DIR.parent


def _app_python_files() -> list[Path]:
    """Every ``.py`` file in the ``app`` package (migrations are generated code)."""
    return sorted(
        path
        for path in _APP_DIR.rglob("*.py")
        if "migrations" not in path.relative_to(_APP_DIR).parts
    )


def _imported_roots(path: Path) -> set[str]:
    """Top-level names of every module ``path`` imports (absolute imports only).

    Walks the full AST, so imports inside functions or ``if TYPE_CHECKING:``
    blocks count too. Relative imports (``from . import x``) resolve within the
    package and never name a third-party provider, so they are ignored.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            roots.add(node.module.split(".")[0])
    return roots


def _modules_importing(target_root: str) -> set[str]:
    """``app``-relative paths of files that import ``target_root`` (e.g. ``openai``)."""
    return {
        path.relative_to(_REPO_ROOT).as_posix()
        for path in _app_python_files()
        if target_root in _imported_roots(path)
    }


def test_openai_imported_only_by_the_gateway() -> None:
    importers = _modules_importing("openai")
    # Positive control: the gateway MUST import openai, or the scan is broken.
    assert "app/agents/gateway.py" in importers
    assert importers == {"app/agents/gateway.py"}, (
        "`openai` must be imported only by app/agents/gateway.py "
        f"(the single LLM chokepoint); found extra importers: "
        f"{sorted(importers - {'app/agents/gateway.py'})}"
    )


def test_crewai_confined_to_the_agents_layer() -> None:
    importers = _modules_importing("crewai")
    # Positive control: the crew modules MUST import crewai, or the scan is broken.
    assert "app/agents/crews.py" in importers
    stragglers = {module for module in importers if not module.startswith("app/agents/")}
    assert not stragglers, (
        "`crewai` must stay inside the agents layer (app/agents/); "
        f"found imports outside it: {sorted(stragglers)}"
    )

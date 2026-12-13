"""Every stellarlib name the README and the shipped skill spell out
resolves. The package root exports the entry verbs and ``__version__``
only, so a code example that reaches for anything else there — or that
uses a submodule through the root without importing it — fails at
import time."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
import re

import pytest

import stellarlib

REPO_ROOT = Path(__file__).parent.parent
DOCUMENTS = [
    REPO_ROOT / "README.md",
    REPO_ROOT / "src" / "stellarlib" / "skills" / "stellarlib" / "skill" / "SKILL.md",
]
ROOT_EXPORTS = frozenset(stellarlib.__all__) | {"__version__"}


def _python_blocks(text: str) -> list[str]:
    """The python code blocks of a markdown document, in order."""
    return re.findall(r"^```python\n(.*?)^```", text, flags=re.DOTALL | re.MULTILINE)


def _is_stellarlib_rooted(module: str) -> bool:
    return module.split(".")[0] == "stellarlib"


def _prefixes(module: str) -> set[str]:
    """Every module path ``module`` makes reachable from the package root."""
    parts = module.split(".")
    return {".".join(parts[: end + 1]) for end in range(1, len(parts))}


def _root_path(node: ast.AST) -> str | None:
    """The dotted path of ``stellarlib.a.b`` below the package root, or None."""
    names: list[str] = []
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and node.id == "stellarlib":
        return ".".join(reversed(names))
    return None


def _note_import(node: ast.Import | ast.ImportFrom, imported: set[str], where: str) -> None:
    """Import what a statement names, record what it makes reachable from
    the package root, and check that every imported name exists."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if _is_stellarlib_rooted(alias.name):
                importlib.import_module(alias.name)
                imported |= _prefixes(alias.name)
        return
    if node.level != 0 or node.module is None or not _is_stellarlib_rooted(node.module):
        return
    module = importlib.import_module(node.module)
    imported |= _prefixes(node.module)
    for alias in node.names:
        assert hasattr(module, alias.name), f"{where}: {node.module}.{alias.name} does not exist"


class TestDocumentedNames:
    @pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
    def test_every_name_a_code_block_reaches_for_resolves(self, document):
        imported: set[str] = set()
        blocks = _python_blocks(document.read_text(encoding="utf-8"))
        assert blocks, f"{document} holds no python code block"
        for number, block in enumerate(blocks, 1):
            where = f"{document.name}, python block {number}"
            for node in ast.walk(ast.parse(block)):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    _note_import(node, imported, where)
                    continue
                path = _root_path(node) if isinstance(node, ast.Attribute) else None
                if path is None:
                    continue
                head = path.split(".")[0]
                assert head in ROOT_EXPORTS or f"stellarlib.{head}" in imported, (
                    f"{where}: stellarlib.{path} is neither exported by the package "
                    f"root nor imported before use — import it from its module"
                )

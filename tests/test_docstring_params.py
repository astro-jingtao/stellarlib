"""Check that numpydoc ``Parameters`` entries match function type annotations.

TODO: replace this in-house AST check with a standard linter once one validates
typed numpydoc parameter entries against type annotations without requiring
verbatim annotation syntax.
"""

from __future__ import annotations

import ast
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKED_ROOTS = (REPO_ROOT / "src", REPO_ROOT / "tools", REPO_ROOT / "tests")

_CONTAINERS = {
    "list": "list",
    "tuple": "tuple",
    "Iterable": "iterable",
    "Sequence": "sequence",
    "Mapping": "mapping",
    "dict": "dict",
}
_KEYED = {"Mapping", "dict"}
_UNDERLINE = re.compile(r"^[-=~^]+$")
_PARAMS_HEADING = re.compile(r"^\s*Parameters\s*$", re.MULTILINE)


def _is_union(node: ast.expr) -> bool:
    return isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr)


def _flatten_union(node: ast.expr) -> list[ast.expr]:
    if _is_union(node):
        return _flatten_union(node.left) + _flatten_union(node.right)
    return [node]


def _container_base(node: ast.expr) -> str | None:
    if not isinstance(node, ast.Subscript):
        return None
    base = ast.unparse(node.value).split(".")[-1]
    return None if base == "Callable" else _CONTAINERS.get(base)


def _render_subscript(node: ast.Subscript) -> str:
    base = ast.unparse(node.value).split(".")[-1]
    if base == "Callable":
        return "callable"
    word = _CONTAINERS[base]
    elts = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
    if base in _KEYED:
        if len(elts) != 2:
            raise NotImplementedError(ast.unparse(node))
        return f"{word} of {_render_element(elts[0])} to {_render_element(elts[1])}"
    parts = list(dict.fromkeys(_render_element(e) for e in elts))
    if len(parts) != 1:
        raise NotImplementedError(ast.unparse(node))
    return f"{word} of {parts[0]}"


def _render_atom(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and node.value is None:
        return "None"
    if isinstance(node, ast.Name):
        return "pathlib.Path" if node.id == "Path" else node.id
    if isinstance(node, ast.Attribute):
        return ast.unparse(node)
    if isinstance(node, ast.Subscript):
        return _render_subscript(node)
    raise NotImplementedError(ast.unparse(node))


def _render_element(node: ast.expr) -> str:
    text = _render_annotation(node)
    return f"({text})" if " or " in text else text


def _render_annotation(node: ast.expr) -> str:
    members = _flatten_union(node)
    if len(members) == 1:
        return _render_atom(node)
    parts: list[str] = []
    for position, member in enumerate(members):
        text = _render_atom(member)
        delimited = _container_base(member) is None or text.endswith(")")
        if position < len(members) - 1 and not delimited:
            text = f"({text})"
        parts.append(text)
    return " or ".join(parts)


def _documented_function(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if isinstance(node, ast.ClassDef):
        return next(
            (x for x in node.body if isinstance(x, ast.FunctionDef) and x.name == "__init__"),
            None,
        )
    return node


def _extract_params(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple[str, str | None, bool]]:
    a = fn.args
    out: list[tuple[str, str | None, bool]] = []
    positional = a.posonlyargs + a.args
    defaults = [None] * (len(positional) - len(a.defaults)) + list(a.defaults)
    for arg, default in zip(positional, defaults):
        rendered = None if arg.annotation is None else _render_annotation(arg.annotation)
        out.append((arg.arg, rendered, default is not None))
    if a.vararg is not None:
        out.append(("*" + a.vararg.arg, None, False))
    for arg, default in zip(a.kwonlyargs, a.kw_defaults):
        rendered = None if arg.annotation is None else _render_annotation(arg.annotation)
        out.append((arg.arg, rendered, default is not None))
    if a.kwarg is not None:
        out.append(("**" + a.kwarg.arg, None, False))
    return [p for p in out if p[0] not in ("self", "cls")]


def _expected_entry(name: str, type_text: str | None, has_default: bool) -> str:
    text = name if type_text is None else f"{name} : {type_text}"
    return text + ", optional" if has_default else text


def _section_entries(lines: list[str], start: int, end: int) -> tuple[str, list[int]] | None:
    for i in range(start, end):
        if lines[i].strip() != "Parameters":
            continue
        base = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
        if i + 1 >= end or not _UNDERLINE.match(lines[i + 1].strip()):
            return None
        if lines[i + 1][: len(lines[i + 1]) - len(lines[i + 1].lstrip())] != base:
            return None
        entries: list[int] = []
        j = i + 2
        while j < end:
            line = lines[j]
            if line.strip().startswith(('"""', "'''")):
                break
            if line.strip():
                indent = line[: len(line) - len(line.lstrip())]
                if indent == base:
                    if (
                        j + 1 < end
                        and _UNDERLINE.match(lines[j + 1].strip())
                        and lines[j + 1].startswith(base)
                    ):
                        break
                    entries.append(j)
            j += 1
        return base, entries
    return None


def _imports_pathlib(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "pathlib":
            if any(alias.name == "Path" for alias in node.names):
                return True
        elif isinstance(node, ast.Import) and any(alias.name == "pathlib" for alias in node.names):
            return True
    return False


def _check_node(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    lines: list[str],
    label: str,
    *,
    has_pathlib: bool,
) -> list[str]:
    fn = _documented_function(node)
    stmt = node.body[0]
    if fn is None:
        return [f"{label}:{stmt.lineno} {node.name}: Parameters section without __init__"]
    found = _section_entries(lines, stmt.lineno - 1, stmt.end_lineno or stmt.lineno)
    if found is None:
        return [f"{label}:{stmt.lineno} {node.name}: malformed Parameters section"]
    base, entries = found
    expected = _extract_params(fn)
    got_names = [lines[j].strip().split(" : ")[0] for j in entries]
    if got_names != [name for name, _, _ in expected]:
        return [
            f"{label}:{stmt.lineno} {node.name}: "
            f"entries {got_names} != parameters {[e[0] for e in expected]}"
        ]
    problems: list[str] = []
    for j, (name, type_text, has_default) in zip(entries, expected):
        if "pathlib.Path" in (type_text or "") and not has_pathlib:
            problems.append(
                f"{label}:{j + 1} {node.name}: Path rendered as pathlib.Path without pathlib import"
            )
        want = base + _expected_entry(name, type_text, has_default)
        if lines[j] != want:
            problems.append(
                f"{label}:{j + 1} {node.name}: {lines[j].strip()!r}, expected {want.strip()!r}"
            )
    return problems


def check_source(source: str, label: str = "<memory>") -> list[str]:
    lines = source.split("\n")
    tree = ast.parse(source)
    has_pathlib = _imports_pathlib(tree)
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        doc = ast.get_docstring(node)
        if doc is None or not _PARAMS_HEADING.search(doc):
            continue
        problems.extend(_check_node(node, lines, label, has_pathlib=has_pathlib))
    return problems


def _python_files() -> list[Path]:
    files: list[Path] = []
    for root in CHECKED_ROOTS:
        if root.is_dir():
            files.extend(sorted(root.rglob("*.py")))
    return files


class TestDocstringParameters:
    def test_repository_parameters_match_annotations(self):
        problems: list[str] = []
        checked_sections = 0
        for path in _python_files():
            source = path.read_text(encoding="utf-8")
            rel = str(path.relative_to(REPO_ROOT))
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    doc = ast.get_docstring(node)
                    if doc is not None and _PARAMS_HEADING.search(doc):
                        checked_sections += 1
            problems.extend(check_source(source, rel))
        assert checked_sections >= 40
        assert problems == [], "\n".join(problems)

    def test_checker_accepts_every_documented_form(self):
        sample = '''
from __future__ import annotations
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

def fn(
    a: int,
    b: str | Path,
    c: list[str] | None = None,
    d: Iterable[str | Path] | None = None,
    e: Mapping[str, Any] = {},
    f: Callable[[str], None] | None = None,
    **extra,
) -> None:
    """Example.

    Parameters
    ----------
    a : int
        First.
    b : str or pathlib.Path
        Second.
    c : (list of str) or None, optional
        Third.
    d : iterable of (str or pathlib.Path) or None, optional
        Fourth.
    e : mapping of str to Any, optional
        Fifth.
    f : callable or None, optional
        Sixth.
    **extra
        Remainder.
    """
'''
        assert check_source(sample) == []

    def test_checker_catches_seeded_defects(self):
        cases = {
            "wrong_type": '''
def f(x: int) -> None:
    """Doc.

    Parameters
    ----------
    x : float
        Value.
    """
''',
            "missing_optional": '''
def f(x: int = 1) -> None:
    """Doc.

    Parameters
    ----------
    x : int
        Value.
    """
''',
            "spurious_optional": '''
def f(x: int) -> None:
    """Doc.

    Parameters
    ----------
    x : int, optional
        Value.
    """
''',
            "untyped_entry": '''
def f(x: int) -> None:
    """Doc.

    Parameters
    ----------
    x
        Value.
    """
''',
            "missing_param": '''
def f(x: int, y: str) -> None:
    """Doc.

    Parameters
    ----------
    x : int
        Value.
    """
''',
            "wrong_union_member": '''
def f(x: int | None) -> None:
    """Doc.

    Parameters
    ----------
    x : int or str
        Value.
    """
''',
        }
        for name, snippet in cases.items():
            assert check_source(snippet, name), f"defect {name!r} went unreported"

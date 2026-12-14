"""scan_database: the two-state report of a database against its design.

Every designed product is judged complete (all parts ok) or incomplete
(any part missing or nonconforming, with per-part verdicts and reasons).
Missing parts are the builder's automatic work; nonconforming parts
(integrity failures) never are — the report
lists them for human decision. Directories that map to no design are
reported as unregistered, never silently adopted.
"""

from __future__ import annotations

from collections.abc import Callable
import dataclasses
import json
from pathlib import Path

from stellarlib.database.design import (
    FamilyAdapter,
    PartDesign,
    PartVerdict,
    ProductDesign,
    VerdictKind,
)
from stellarlib.database.manifest import read_manifest
from stellarlib.database.signature_cache import SignatureCache, active_cache
from stellarlib.integrity import sha256_file
from stellarlib.models.basel.design import BASEL_ADAPTER
from stellarlib.models.bosz.design import BOSZ_ADAPTER
from stellarlib.models.miles.design import MILES_ADAPTER
from stellarlib.models.stelib.design import STELIB_ADAPTER
from stellarlib.models.tlusty.design import TLUSTY_ADAPTER
from stellarlib.progress import Progress, reporter, say_err

__all__ = [
    "ADAPTERS",
    "DatabaseReport",
    "ProductReport",
    "enumerate_designs",
    "scan_database",
]

ADAPTERS: dict[str, FamilyAdapter] = {
    "basel": BASEL_ADAPTER,
    "bosz": BOSZ_ADAPTER,
    "tlusty": TLUSTY_ADAPTER,
    "miles": MILES_ADAPTER,
    "stelib": STELIB_ADAPTER,
}


@dataclasses.dataclass(frozen=True)
class ProductReport:
    """One designed product's scan: its design, state, and verdicts."""
    design: ProductDesign
    state: str  # "complete" | "incomplete"
    verdicts: tuple[PartVerdict, ...]
    directory: Path | None

    @property
    def label_path(self) -> str:
        """The product's directory path relative to the root."""
        return self.design.directory_name

    def incomplete_summary(self) -> str:
        """The failing verdicts' one-line states, for report lines."""
        bad = [v for v in self.verdicts if v.kind != VerdictKind.OK]
        return "; ".join(v.summary for v in bad[:6]) + (
            f" (+{len(bad) - 6} more)" if len(bad) > 6 else ""
        )


@dataclasses.dataclass(frozen=True)
class DatabaseReport:
    """A whole database's two-state scan result."""
    root: Path
    products: tuple[ProductReport, ...]
    unregistered: tuple[str, ...]

    def products_by_state(self, state: str) -> tuple[ProductReport, ...]:
        """The products in one state ('complete'/'incomplete')."""
        return tuple(p for p in self.products if p.state == state)

    def missing_part_count(self) -> int:
        """How many parts the builder could still fetch."""
        return sum(
            1
            for p in self.products
            for v in p.verdicts
            if v.kind == VerdictKind.MISSING
        )

    def nonconforming_parts(self) -> list[PartVerdict]:
        """The parts whose integrity failed (human decision)."""
        return [
            v
            for p in self.products
            for v in p.verdicts
            if v.kind == VerdictKind.NONCONFORMING
        ]

    def to_dict(self) -> dict:
        """The report as a JSON-ready mapping."""
        return {
            "root": str(self.root),
            "products": [
                {
                    "product": p.label_path,
                    "state": p.state,
                    "parts": [
                        {"part": v.part, "kind": v.kind, "reasons": list(v.reasons)}
                        for v in p.verdicts
                    ],
                }
                for p in self.products
            ],
            "unregistered": list(self.unregistered),
        }

    def render_markdown(self) -> str:
        """The report as the db_status.md document."""
        lines = [
            "# stellarlib database status",
            "",
            f"Two-state scan of `{self.root}` against its design.",
            "",
        ]
        for report in self.products:
            marker = "complete" if report.state == "complete" else "incomplete"
            lines.append(f"- `{report.label_path}`: **{marker}**")
            if report.state == "incomplete":
                lines.append(f"  - {report.incomplete_summary()}")
        if self.unregistered:
            lines += ["", "## Unregistered directories", ""]
            lines += [f"- `{u}`" for u in self.unregistered]
        counts = {
            state: len(self.products_by_state(state))
            for state in ("complete", "incomplete")
        }
        lines += [
            "",
            "## Summary",
            "",
            f"- products: {len(self.products)} "
            f"({counts['complete']} complete, {counts['incomplete']} incomplete)",
            f"- missing parts (builder's automatic work): {self.missing_part_count()}",
            f"- nonconforming parts (human decision): "
            f"{len(self.nonconforming_parts())}",
        ]
        return "\n".join(lines) + "\n"

    def render_summary(self) -> str:
        """The console digest: one line per family plus the totals."""
        lines = [f"database: {self.root}"]
        by_family: dict[str, list[ProductReport]] = {}
        for product in self.products:
            by_family.setdefault(product.design.family, []).append(product)
        for family in sorted(by_family):
            items = by_family[family]
            complete = sum(1 for p in items if p.state == "complete")
            incomplete = len(items) - complete
            review = sum(
                1
                for p in items
                if any(v.kind == VerdictKind.NONCONFORMING for v in p.verdicts)
            )
            lines.append(
                f"{family}: {len(items)} product(s) — "
                f"complete {complete}, incomplete {incomplete} ({review} review)"
            )
        complete_total = len(self.products_by_state("complete"))
        incomplete_total = len(self.products_by_state("incomplete"))
        lines.append(
            f"totals: complete {complete_total}, incomplete {incomplete_total}; "
            f"missing parts {self.missing_part_count()}; "
            f"nonconforming parts {len(self.nonconforming_parts())}; "
            f"unregistered {len(self.unregistered)}"
        )
        return "\n".join(lines)


def _design_file(root: Path) -> Path:
    return root / "design.json"


def _read_declarations(root: Path) -> list[dict]:
    path = _design_file(root)
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    schema = payload.get("schema")
    if schema == "stellarlib-design/1":
        raise ValueError(
            f"{path}: schema 'stellarlib-design/1' (window declarations) is "
            "from the pre-blueprint design and is not migrated; a blueprint "
            "(schema 'stellarlib-design/2') declares the full upstream "
            "library per family — declare it anew after removing the old "
            "design.json"
        )
    if schema != "stellarlib-design/2":
        raise ValueError(
            f"{path}: unknown design schema {schema!r} "
            "(expected 'stellarlib-design/2')"
        )
    return list(payload.get("blueprint", []))


def _adapter_for(family: str) -> FamilyAdapter:
    try:
        return ADAPTERS[family]
    except KeyError:
        raise ValueError(
            f"no database adapter for family {family!r}; known: "
            f"{sorted(ADAPTERS)}"
        ) from None


def _manifest_of(directory: Path) -> dict | None:
    path = directory / "MANIFEST.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def enumerate_designs(
    database: str | Path,
    declarations: list[dict] | None = None,
) -> dict[str, tuple[ProductDesign, FamilyAdapter]]:
    """Every designed product of a database: its blueprint's entries (plus
    any ``declarations`` passed for this call only), each expanded through
    its family adapter, keyed by directory name. Duplicate designed
    products are an error — one directory holds one product.

    Parameters
    ----------
    database : str or pathlib.Path
        Root directory of the local database.
    declarations : (list of dict) or None, optional
        Additional blueprint entries to expand for this call only.
    """
    root = Path(database)
    designs: dict[str, tuple[ProductDesign, FamilyAdapter]] = {}
    for declaration in [*_read_declarations(root), *(declarations or [])]:
        family = declaration.get("family")
        if family is None:
            raise ValueError(f"blueprint declaration without family: {declaration!r}")
        adapter = _adapter_for(family)
        allowed = {"family", "source"} if adapter.channels else {"family"}
        extra = set(declaration) - allowed
        if extra:
            raise ValueError(
                f"unexpected key(s) {sorted(extra)} in {family!r} blueprint declaration"
            )
        if "source" in declaration and declaration["source"] not in adapter.channels:
            raise ValueError(
                f"family {family!r} takes no channel {declaration['source']!r}; "
                f"known: {sorted(adapter.channels)}"
            )
        for design in adapter.designs(declaration):
            if design.directory_name in designs:
                raise ValueError(
                    f"duplicate designed product {design.directory_name}"
                )
            designs[design.directory_name] = (design, adapter)
    return designs


def _present_design(
    relative: str,
    manifest: dict,
    directory: Path,
    designs: dict[str, tuple[ProductDesign, FamilyAdapter]],
) -> tuple[ProductDesign, FamilyAdapter]:
    """The design + adapter for a present product directory: the
    blueprint's (expanded in place into ``designs``) or, for a
    registered product, the one derived from its own manifest."""
    if relative in designs:
        design, adapter = designs[relative]
        design = adapter.expand_design(design, directory)
        designs[relative] = (design, adapter)
        return design, adapter
    adapter = _adapter_for(manifest["family"])
    design = adapter.design_of_manifest(manifest, directory)
    if design is None or design.directory_name != relative:
        # registered products: the design is the product's own
        # recorded part list
        design = ProductDesign(
            family=manifest["family"],
            collection=relative.split("/")[1],
            label=manifest["label"],
            kind="local_user_files",
            parts=tuple(
                PartDesign(name=name, url=None)
                for name in (manifest.get("parts") or {})
            ),
        )
    return design, adapter


class _ReportingCache:
    """A view of the signature cache that forwards to a progress tracker
    the bytes a cache miss reads; the part classification asks a cache
    for one thing only, ``sha256``, so the view stands in for it."""

    def __init__(self, inner: SignatureCache, on_bytes: Callable[[int], None]) -> None:
        self._inner = inner
        self._on_bytes = on_bytes

    def sha256(self, path: str | Path) -> str:
        return self._inner.sha256(path, on_bytes=self._on_bytes)


class _DirectHasher:
    """The no-cache stand-in: every file is read, and the bytes read are
    forwarded to a progress tracker."""

    def __init__(self, on_bytes: Callable[[int], None]) -> None:
        self._on_bytes = on_bytes

    def sha256(self, path: str | Path) -> str:
        return sha256_file(path, on_bytes=self._on_bytes)


@dataclasses.dataclass(frozen=True)
class _Located:
    """One present product directory with its design resolved: the bytes
    its present designed parts hold bound the work of judging it."""

    directory: Path
    relative: str
    design: ProductDesign
    adapter: FamilyAdapter
    manifest: dict
    part_bytes: int


def _locate(
    directory: Path,
    relative: str,
    designs: dict[str, tuple[ProductDesign, FamilyAdapter]],
) -> _Located | None:
    """Resolve one present directory's design; None when the directory
    holds no readable MANIFEST (not a product directory)."""
    try:
        manifest = read_manifest(directory)
    except Exception:
        return None
    design, adapter = _present_design(relative, manifest, directory, designs)
    part_bytes = 0
    for part in design.parts:
        path = directory / part.name
        if path.is_file():
            part_bytes += path.stat().st_size
    return _Located(directory, relative, design, adapter, manifest, part_bytes)


def _judge(located: _Located, cache: object, progress: Progress | None) -> ProductReport:
    """Every designed part of one located product judged, its bytes
    counted as done whether they were read or served by the cache."""
    before = progress.size if progress is not None else 0
    verdicts = tuple(
        located.adapter.classify_part(
            located.design, part, located.directory, located.manifest, cache
        )
        for part in located.design.parts
    )
    if progress is not None:
        progress.finish_item(located.part_bytes, before)
    state = (
        "complete"
        if verdicts and all(v.kind == VerdictKind.OK for v in verdicts)
        else "incomplete"
    )
    return ProductReport(
        design=located.design, state=state, verdicts=verdicts, directory=located.directory
    )


def _absent_products(
    designs: dict[str, tuple[ProductDesign, FamilyAdapter]],
    registered: set[str],
) -> list[ProductReport]:
    """Reports for blueprint products never fetched (no directory,
    every designed part missing)."""
    return [
        ProductReport(
            design=design,
            state="incomplete",
            verdicts=tuple(
                PartVerdict(part=part.name, kind=VerdictKind.MISSING)
                for part in design.parts
            ),
            directory=None,
        )
        for name, (design, _adapter) in designs.items()
        if name not in registered
    ]


def _unregistered_dirs(
    root: Path,
    product_dirs: list[Path],
    registered: set[str],
    designs: dict[str, tuple[ProductDesign, FamilyAdapter]],
) -> list[str]:
    """Present directories that are neither blueprint products nor
    registered products."""
    unregistered = []
    for directory in product_dirs:
        relative = str(directory.relative_to(root)).replace("\\", "/")
        if relative not in registered and relative not in designs:
            unregistered.append(relative)
    return unregistered


def scan_database(
    database: str | Path,
    declarations: list[dict] | None = None,
    *,
    cache: bool | SignatureCache = True,
    log: Callable[[str], None] | None = say_err,
) -> DatabaseReport:
    """Scan one database root: every designed product, every part judged.

    ``declarations`` adds blueprint entries for this scan only (used by
    ``build_database(dry_run=True)`` to plan without writing design.json).
    ``cache`` controls the quick-signature cache (see
    :class:`~stellarlib.database.signature_cache.SignatureCache`):
    ``True`` (default) opens, learns from, and saves the database's own
    cache; ``False`` bypasses the cache and reads every file; passing a
    :class:`SignatureCache` instance reuses it (for example
    ``SignatureCache(root, writable=False)`` for a read-only scan). The
    scan says how much it is about to judge, reports its progress while
    it runs, and says how long it took; ``log=None`` turns the reporting
    off.

    Parameters
    ----------
    database : str or pathlib.Path
        Root directory of the local database.
    declarations : (list of dict) or None, optional
        Additional blueprint entries to include for this scan only.
    cache : bool or SignatureCache, optional
        ``True`` uses the database's quick-signature cache, ``False`` reads
        every file, or pass an existing :class:`SignatureCache` instance.
    log : callable or None, optional
        Line-oriented progress callback; ``None`` disables reporting.
    """

    log = reporter(log)
    root = Path(database)
    if not root.is_dir():
        raise NotADirectoryError(f"{root} is not a database directory")
    signature_cache, own_cache = active_cache(root, cache)

    designs = enumerate_designs(root, declarations)

    product_dirs = sorted(
        p for p in root.glob("*/*/*") if p.is_dir() and not p.name.startswith(".")
    )
    located: list[_Located] = []
    for directory in product_dirs:
        relative = str(directory.relative_to(root)).replace("\\", "/")
        found = _locate(directory, relative, designs)
        if found is not None:
            located.append(found)  # else: not a product directory

    total_bytes = sum(item.part_bytes for item in located)
    progress: Progress | None = None
    cache_view: object = signature_cache
    if located:
        how = (
            "through the quick-signature cache"
            if signature_cache is not None
            else "by reading every file"
        )
        log(f"scanning {len(located)} product(s) ({total_bytes:,} bytes, {how})")
        progress = Progress(
            log, "scanned", "products", total=len(located), total_bytes=total_bytes
        )
        cache_view = (
            _ReportingCache(signature_cache, progress.advance)
            if signature_cache is not None
            else _DirectHasher(progress.advance)
        )

    reports = [_judge(item, cache_view, progress) for item in located]
    registered = {item.relative for item in located}

    reports.extend(_absent_products(designs, registered))

    unregistered = _unregistered_dirs(root, product_dirs, registered, designs)

    if progress is not None:
        log(f"scanned {len(located)} product(s) in {progress.seconds} s")
    if own_cache:
        signature_cache.save_if_dirty()
    return DatabaseReport(
        root=root, products=tuple(reports), unregistered=tuple(unregistered)
    )


def write_status(report: DatabaseReport) -> None:
    """Write db_status.md and db_status.json (regenerated, never copied)."""
    with open(report.root / "db_status.json", "w", encoding="utf-8", newline="\n") as _f:
        _f.write(json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n")
    with open(report.root / "db_status.md", "w", encoding="utf-8", newline="\n") as _f:
        _f.write(report.render_markdown())

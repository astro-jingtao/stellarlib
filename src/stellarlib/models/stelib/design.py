"""STELIB family adapter: the whole VizieR III/232 catalog tree as one
product.

The upstream publishing unit is the catalog tree: the star table
``table.dat``, the corrected spectra ``cor_sp/`` (255 files — the
published library), their raw counterparts ``obs_sp/`` (258 files), the
catalog's ``ReadMe``, and the published atlas ``stelib.ps.gz``. A
stellarlib product mirrors that whole tree, no subsets.

The tree is published by CDS (VizieR III/232) and mirrored whole by peer
VizieR hosts (such as NAOJ ADAC). Because these are mirror sites of the
same publication source, the adapter tries them in order, demotes any
host that fails for the rest of the process, records the actual serving
URL in each part's manifest entry, and emits no fallback warning.

The design starts as the three top-level files; ``table.dat`` is the
upstream's own manifest of the tree (its spectrum-file columns name
every ``cor_sp``/``obs_sp`` member), so once it is held the design
expands to the complete 516-part list — the BOSZ bulkdl expansion
pattern applied to the catalog's own table.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import dataclasses
from pathlib import Path

import requests

from stellarlib.database.design import (
    PartDesign,
    PartVerdict,
    ProductDesign,
    classify_part_generic,
    fetch_streamed_part,
)
from stellarlib.database.signature_cache import SignatureCache
from stellarlib.exceptions import SourceUnavailableError
from stellarlib.models.stelib.reader import (
    parse_star_table,
    star_table_among,
)
from stellarlib.progress import reporter, say_err

__all__ = [
    "ATLAS_NAME",
    "CATALOG_BASES",
    "README_NAME",
    "STELIB_ADAPTER",
    "TABLE_NAME",
    "StelibAdapter",
]

# Peer VizieR mirrors of the III/232 catalog tree, tried in order.
CATALOG_BASES: tuple[str, ...] = (
    "https://cdsarc.cds.unistra.fr/ftp/III/232",
    "http://vizier.nao.ac.jp/ftp/cats/III/232",
)

TABLE_NAME = "table.dat"
README_NAME = "ReadMe"
ATLAS_NAME = "stelib.ps.gz"


def _phase_one() -> ProductDesign:
    base = CATALOG_BASES[0]
    return ProductDesign(
        family="stelib",
        collection="library",
        label="all",
        kind="official_mirror",
        parts=(
            PartDesign(
                name=README_NAME, url=f"{base}/ReadMe", role="provenance_snapshot"
            ),
            PartDesign(name=TABLE_NAME, url=f"{base}/table.dat", role="bulk_manifest"),
            PartDesign(name=ATLAS_NAME, url=f"{base}/stelib.ps.gz", role="atlas"),
        ),
        facts={
            "catalog": "III/232",
            "mirrors": list(CATALOG_BASES),
        },
    )


def _expanded(table: Path) -> ProductDesign:
    """The complete design, its spectrum parts enumerated from the held
    star table (the upstream's own manifest of the tree)."""
    design = _phase_one()
    rows = parse_star_table(table.read_text(encoding="utf-8"))
    cor_names = sorted({n for row in rows for n in row["cor_files"] if n})
    obs_names = sorted({n for row in rows for n in row["obs_files"] if n})
    base = CATALOG_BASES[0]
    parts = [
        PartDesign(name=f"cor_sp/{name}", url=f"{base}/cor_sp/{name}")
        for name in cor_names
    ]
    parts += [
        PartDesign(name=f"obs_sp/{name}", url=f"{base}/obs_sp/{name}")
        for name in obs_names
    ]
    return ProductDesign(
        family=design.family,
        collection=design.collection,
        label=design.label,
        kind=design.kind,
        parts=design.parts + tuple(parts),
        facts=dict(design.facts),
    )


class StelibAdapter:
    """The STELIB family's database adapter: the one catalog-tree product."""

    family = "stelib"
    channels: tuple[str, ...] = ()

    def __init__(self, bases: tuple[str, ...] = CATALOG_BASES) -> None:
        """Create a STELIB adapter with an ordered tuple of peer mirror URLs."""
        self._bases = tuple(bases)
        self._failed_bases: dict[str, str] = {}

    def _ordered_bases(self) -> list[str]:
        ok = [b for b in self._bases if b not in self._failed_bases]
        failed = [b for b in self._bases if b in self._failed_bases]
        return ok + failed

    def designs(self, declaration: Mapping) -> Iterable[ProductDesign]:
        """The complete upstream surface for a ``{"family": "stelib"}``
        blueprint entry: the one catalog-tree product."""
        return [_phase_one()]

    def expand_design(self, design: ProductDesign, directory: Path) -> ProductDesign:
        """Replace the phase-1 design once the product holds the upstream manifest part."""
        table = star_table_among([directory / TABLE_NAME])
        if table is None or not table.exists():
            return design  # phase one: the tree's top-level files only
        return _expanded(table)

    def design_of_manifest(
        self, manifest: Mapping, directory: Path
    ) -> ProductDesign | None:
        """The official design a manifest describes (for registered products)."""
        section = manifest.get("family_section") or {}
        mirror = section.get("mirror")
        if mirror is None or mirror.get("catalog") != "III/232":
            return None
        design = _phase_one()
        if manifest.get("label") != design.label:
            design = dataclasses.replace(design, label=manifest["label"])
        return design

    def classify_part(
        self,
        design: ProductDesign,
        part: PartDesign,
        directory: Path,
        manifest: Mapping,
        cache: SignatureCache | None = None,
    ) -> PartVerdict:
        """The generic two-state classification, shared by every family."""
        return classify_part_generic(design, part, directory, manifest, cache)

    def fetch_part(
        self,
        design: ProductDesign,
        part: PartDesign,
        directory: Path,
        *,
        session: requests.Session | None = None,
        log: Callable[[str], None] | None = say_err,
    ) -> Mapping:
        """Fetch one missing part over HTTP, trying peer VizieR mirrors in order."""
        if part.url is None:
            raise SourceUnavailableError(f"{part.name}: no fetch URL in the design")
        # spectrum parts live in the tree's cor_sp/ and obs_sp/
        # subdirectories; a part name with a parent creates it (the
        # flat families never need this)
        (directory / part.name).parent.mkdir(parents=True, exist_ok=True)
        emit = reporter(log)
        failures: list[str] = []
        for base in self._ordered_bases():
            candidate = f"{base}/{part.name}"
            try:
                return fetch_streamed_part(
                    dataclasses.replace(part, url=candidate),
                    directory,
                    session=session,
                    log=log,
                )
            except (SourceUnavailableError, requests.RequestException) as exc:
                self._failed_bases[base] = f"{type(exc).__name__}: {exc}"
                failures.append(f"{base}: {exc}")
                emit(
                    f"{design.family}/{design.collection}/{design.label}: {part.name}: "
                    f"{base} failed ({type(exc).__name__}); trying the next mirror"
                )
        raise SourceUnavailableError(
            f"{design.family}/{design.collection}/{design.label}: {part.name} "
            f"could not be fetched from any mirror: " + "; ".join(failures)
        )


STELIB_ADAPTER = StelibAdapter()

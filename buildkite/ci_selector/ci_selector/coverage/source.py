# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""Where the coverage table comes from.

The only module that knows. Callers take a table and never a path, so moving
the table somewhere else means changing `fetch_table` and nothing else.
"""

from __future__ import annotations

import os
from pathlib import Path

from .table import Table, load

# Data rather than code, so it sits outside the importable package and is
# gitignored.
# TODO: read the table from the database instead of a file on disk. Only
# `fetch_table` should need to change.
COVERAGE_DIR = Path(__file__).resolve().parents[2] / "coverage-data"
TABLE_NAME = "table.json.gz"
# The kernel record's two halves, published together by the recording build
# (`recorders/kernrec/collect.sh`) and fetched by `ci-fetch-kernel-record`.
KERNEL_TABLE_NAME = "kernel_table.json.gz"
KERNEL_MAP_NAME = "kernel_symbol_map.json.gz"
KERNEL_TABLE_ENV = "CI_SELECTOR_KERNEL_TABLE"
KERNEL_MAP_ENV = "CI_SELECTOR_KERNEL_SYMBOL_MAP"


TABLE_ENV = "CI_SELECTOR_TABLE"


def table_path() -> Path:
    """Where a local table is expected. `CI_SELECTOR_TABLE` overrides it."""
    override = os.environ.get(TABLE_ENV)
    return Path(override) if override else COVERAGE_DIR / TABLE_NAME


def fetch_table(path: Path | None = None) -> Table:
    """The coverage table, or an empty one that changes nothing.

    A missing table is not an error. The reason rides along on the table, so
    callers need no special case and the selector falls back to the code map.
    """
    target = path or table_path()
    if not target.is_file():
        return Table(
            None,
            unavailable=(
                f"no coverage table at {target}. Run ci-fetch-function-record, "
                f"or set CI_SELECTOR_TABLE. Running on the code map alone."
            ),
        )
    return load(target)


def coverage_table(path: Path | None = None) -> Table:
    """The table to select with.

    One named by `path` or CI_SELECTOR_TABLE, or one already in
    coverage-data/, is read as it is. Otherwise the latest published one is
    downloaded there and parsed once, here: CI's case, since its checkout is
    fresh, with no separate fetch step parsing the ~1 GB file to check it.
    A failed or refused download raises.
    """
    if path is not None or os.environ.get(TABLE_ENV) or table_path().is_file():
        return fetch_table(path)
    # Imported here: the fetch script imports this module for its paths.
    from ..scripts.fetch_functions import fetch_latest

    return fetch_latest()


def kernel_paths() -> tuple[Path, Path]:
    """Where the kernel table and symbol map are expected. The two environment
    variables override them one at a time."""
    t = os.environ.get(KERNEL_TABLE_ENV)
    m = os.environ.get(KERNEL_MAP_ENV)
    return (
        Path(t) if t else COVERAGE_DIR / KERNEL_TABLE_NAME,
        Path(m) if m else COVERAGE_DIR / KERNEL_MAP_NAME,
    )


def fetch_kernel_evidence(table_path: Path | None = None, map_path: Path | None = None):
    """The kernel record, or evidence that authorizes nothing.

    Missing files are not an error: the reason rides along and the selector
    routes csrc on the code map alone, as it did before this record existed.
    """
    from .kernels import (
        KernelEvidence,
        KernelTable,
        SymbolMap,
        load_symbol_map,
        load_table,
    )

    default_t, default_m = kernel_paths()
    t = table_path or default_t
    m = map_path or default_m
    table = (
        load_table(t)
        if t.is_file()
        else KernelTable(
            None,
            f"no kernel table at {t}. Run ci-fetch-kernel-record, or set "
            f"{KERNEL_TABLE_ENV}. csrc runs on the code map alone.",
        )
    )
    symbol_map = (
        load_symbol_map(m)
        if m.is_file()
        else SymbolMap(
            None,
            unavailable=f"no kernel symbol map at {m}. Run ci-fetch-kernel-record, "
            f"or set {KERNEL_MAP_ENV}. csrc runs on the code map alone.",
        )
    )
    return KernelEvidence(table, symbol_map)


def _safe_fetch_kernel_evidence(
    table_path: Path | None = None,
    map_path: Path | None = None,
    *,
    label: str = "cuda",
):
    try:
        return fetch_kernel_evidence(table_path, map_path)
    except Exception as exc:  # noqa: BLE001 - isolate each backend's record
        from .kernels import KernelEvidence, KernelTable, SymbolMap

        why = f"{label} kernel record unusable ({type(exc).__name__}: {exc})"
        return KernelEvidence(KernelTable(None, why), SymbolMap(None, unavailable=why))


def fetch_kernel_records(table_path: Path | None = None, map_path: Path | None = None):
    """Load CUDA and ROCm independently, or one explicitly configured pair."""
    if table_path is not None or map_path is not None:
        return [_safe_fetch_kernel_evidence(table_path, map_path, label="configured")]
    rocm_table = Path(
        os.environ.get(
            "CI_SELECTOR_ROCM_KERNEL_TABLE", COVERAGE_DIR / "kernel_table.rocm.json.gz"
        )
    )
    rocm_map = Path(
        os.environ.get(
            "CI_SELECTOR_ROCM_KERNEL_SYMBOL_MAP",
            COVERAGE_DIR / "kernel_symbol_map.rocm.json.gz",
        )
    )
    cuda = _safe_fetch_kernel_evidence(label="cuda")
    rocm = _safe_fetch_kernel_evidence(rocm_table, rocm_map, label="rocm")
    return [cuda, rocm]

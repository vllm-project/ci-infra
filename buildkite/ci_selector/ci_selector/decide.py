# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""Combine the two inputs into one job list.

Per changed file F and step S:

    a USABLE row shows S ran F     -> select. The map gets no vote.
    a USABLE row shows S ran none  -> drop, if every gate agrees.
    no usable row                  -> the map decides.

Usable, not merely present. A row that is stale, thin, digest-failed, from a job
that did not pass, or recorded by another Python minor is not evidence of
absence, so it takes the third line. Expect that line to be the common case.

Those three describe authority, not order. The map proposes the candidate set
first and the record adjusts it both ways. Evidence cannot originate a set,
being silent about new code and untraced trees, and silence is not "not needed".

Per FILE, not per diff. The recorder watches some trees and is blind to others,
so a diff touching both gets the record's answer for one and the map's for the
other.

Selecting takes one observation and carries no gate. Dropping needs the
recording to still describe the step it came from, so it carries the freshness
gate and every health check in `table.look_up`.

A second record answers for csrc, where no Python frame exists: the kernel
record (`coverage/kernels.py`), a table of the GPU kernels each step launched
joined to the file each kernel was compiled from. Same three lines, same
authority: it selects on one observation and drops only behind every gate,
and it runs after the Python record, never overruling a step that record kept
on an observed call.

A third answers for a dependency bump, where the changed file is a version pin
and no frame of it runs: the library record (`coverage/libraries.py`), the
functions of a few watched libraries each step called. It only drops, only
steps the map picked for such a bump alone, and runs last.

WHEN ANYTHING GOES WRONG, THE MAP'S SELECTION STANDS UNCHANGED -- and note the
shape of that. It is NOT "carry on with an empty stale set": an empty stale set
means nothing is disqualified, so every step stays droppable, and the failure
would land on the one side that can lose a test. The only safe degradation is
to skip dropping entirely.
"""

from __future__ import annotations

import logging
import os
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .coverage import freshness
from .coverage.kernels import KernelEvidence
from .coverage.phase import DEFAULT_MODE, PhaseMode, mode_from_env
from .coverage.rules import RowKeys, newest_commit, read_pr, unknown_names
from .coverage.source import fetch_kernel_records, fetch_table
from .coverage.table import Table

logger = logging.getLogger(__name__)

#: Set to re-enable the freshness gate, which is off by default. Governs both
#: records: for the kernel record it means a csrc file whose source moved
#: between the map's commit and the PR's base may select but not drop.
FRESHNESS_ENV = "CI_SELECTOR_FRESHNESS"
# On unless set to 0: new names reached only through changed code the record
# knows, tests or imports stop blocking narrowing. See coverage/new_names.py.
RESOLVE_NEW_NAMES_ENV = "CI_SELECTOR_RESOLVE_NEW_NAMES"
#: Set to let the kernel record DROP when its table and map were recorded at
#: different commits. Off, such a pair only selects: a kernel renamed between
#: the two reads as never launched. The collect step publishes matched pairs,
#: so this is for measuring against older data.
KERNEL_UNMATCHED_ENV = "CI_SELECTOR_KERNEL_UNMATCHED_DROPS"
#: How a changed csrc file votes in the kernel record. "kernel" (the default)
#: narrows the file to the kernels its diff touched (`coverage/changed_kernels`);
#: "file" is the whole-file reading, kept as a measurement baseline.
KERNEL_ATTRIBUTION_ENV = "CI_SELECTOR_KERNEL_ATTRIBUTION"
# Lets op-wrapper stand-in evidence hold steps against kernel drops, as it did.
PROXY_HOLDS_ENV = "CI_SELECTOR_PROXY_HOLDS_KERNEL"


@dataclass
class Decision:
    """What each input contributed, kept apart so the answer can be explained."""

    steps: set[str] = field(default_factory=set)
    from_map: set[str] = field(default_factory=set)
    added_by_coverage: set[str] = field(default_factory=set)
    dropped_by_coverage: set[str] = field(default_factory=set)
    # Why the record could not help, when it could not.
    coverage_note: str = ""
    # Steps whose row no longer describes them, so it cannot authorise a drop.
    stale_steps: int = 0
    # Changed functions the record's lines could answer for, rather than
    # whether a step entered the function at all.
    line_probes: int = 0
    # Rows nothing in this checkout can address, and the size of the table they
    # sit in. They already behave as `no row`.
    unreadable_rows: int = 0
    rows: int = 0
    reasons: dict = field(default_factory=dict)
    # Steps the Python record kept on positive evidence. The kernel record
    # may not drop these.
    executes_by_coverage: set[str] = field(default_factory=set)
    executes_by_proxy: set[str] = field(default_factory=set)
    # Steps the Python record cleared on its own files but kept for csrc
    # files the kernel record answers for. That record may drop these.
    cleared_by_coverage: set[str] = field(default_factory=set)
    # The kernel record's contribution, kept apart the same way.
    added_by_kernels: set[str] = field(default_factory=set)
    dropped_by_kernels: set[str] = field(default_factory=set)
    executes_by_kernels: set[str] = field(default_factory=set)
    kernel_note: str = ""
    # Partial failures when one backend's kernel record failed while another
    # succeeded (e.g. ROCm corrupt while CUDA narrowed cleanly).
    kernel_warnings: list[str] = field(default_factory=list)
    # Which table and map answered, and whether they match.
    kernel_pair: str = ""
    kernel_reasons: dict = field(default_factory=dict)
    # changed csrc file -> what the kernel record could do with it
    kernel_files: dict = field(default_factory=dict)
    # The library record's contribution, and the version-only pin changes it
    # weighed: changed file -> the libraries it bumps.
    dropped_by_libraries: set[str] = field(default_factory=set)
    library_note: str = ""
    library_reasons: dict = field(default_factory=dict)
    bumped: dict = field(default_factory=dict)

    @property
    def used_coverage(self) -> bool:
        return not self.coverage_note

    @property
    def used_kernels(self) -> bool:
        return not self.kernel_note


def decide(
    state,
    selection,
    repo: Path,
    base: str | None,
    head: str | None,
    *,
    table: Table | None = None,
    mode: PhaseMode | None = None,
    kernels: KernelEvidence | list[KernelEvidence] | None = None,
) -> Decision:
    """Apply both records to the map's selection.

    When a record cannot be used, for any reason at all, it changes nothing
    and the reason lands in `coverage_note` or `kernel_note`.

    `state` is the one `select` read, built at `base`. A new file's reach is
    its graph against HEAD's, so a state built anywhere else hides edges the
    PR added.
    """
    # Resolved above the try on purpose. A bad env value has to kill the run:
    # below, the broad handler would swallow it, every PR would come back
    # map-only, and that reads as "the mode does nothing".
    mode = mode if mode is not None else mode_from_env()
    kernel_mode = _attribution_mode()
    out = Decision(steps=set(selection.selected), from_map=set(selection.selected))

    table = table if table is not None else fetch_table()
    # Fetched before the Python record, which defers the csrc files this one
    # answers for. Applied after it, as before.
    kernels = kernels if kernels is not None else fetch_kernel_records()
    pairs = [kernels] if isinstance(kernels, KernelEvidence) else list(kernels)
    available: list[KernelEvidence] = []
    unavailable_notes: list[str] = []
    for pair in pairs:
        try:
            unavail = pair.unavailable
        except Exception as exc:  # noqa: BLE001 - isolate each backend
            unavailable_notes.append(
                f"{_pair_label(pair)} kernel record unusable "
                f"({type(exc).__name__}: {exc})"
            )
            continue
        if unavail:
            unavailable_notes.append(unavail)
        else:
            available.append(pair)
    if not table.available:
        out.coverage_note = table.unavailable
    else:
        out.rows = len(table)
        # Only askable with a built state. Every live caller has one; the tests
        # that pass None are exercising the rules rather than the tally.
        if getattr(state, "pipelines", None):
            out.unreadable_rows = _unreadable_rows(state, table)
        try:
            _apply_record(
                out,
                table,
                selection,
                repo,
                base,
                head,
                mode,
                state,
                deferred=_deferred_to_kernels(available, selection),
            )
        except Exception as exc:  # noqa: BLE001 - see the module docstring
            # Broad on purpose. A narrower handler would have to decide what
            # to do with a half-built reading, and the only safe answer is
            # nothing.
            out.steps = set(out.from_map)
            out.added_by_coverage.clear()
            out.dropped_by_coverage.clear()
            out.executes_by_coverage.clear()
            out.executes_by_proxy.clear()
            out.cleared_by_coverage.clear()
            out.coverage_note = f"coverage unusable ({type(exc).__name__}: {exc})"

    if not available:
        out.kernel_note = "; ".join(unavailable_notes) or "no kernel records configured"
    else:
        try:
            changed, kernel_selection, protected = _prepare_kernel_context(
                out, selection, state, repo, base, head
            )
        except Exception as exc:  # noqa: BLE001 - same reasoning as above
            out.steps = (
                set(out.from_map) | out.added_by_coverage
            ) - out.dropped_by_coverage
            out.added_by_kernels.clear()
            out.dropped_by_kernels.clear()
            out.executes_by_kernels.clear()
            out.kernel_note = f"kernel record unusable ({type(exc).__name__}: {exc})"
        else:
            used_descriptions: list[str] = []
            pair_errors: list[str] = []
            added: set[str] = set()
            dropped: set[str] = set()
            executes: set[str] = set()
            held_by_record: set[str] = set()
            reasons: Counter = Counter()
            files: dict[str, list[str]] = {}
            for pair in available:
                # Each kernel record (CUDA, ROCm) runs in its own try/except so
                # a corrupt or failing ROCm record only drops ROCm narrowing
                # and leaves CUDA csrc/ narrowing intact.
                try:
                    desc = pair.describe()
                    reading, pair_held = _read_kernel_pair(
                        pair,
                        kernel_selection,
                        changed,
                        protected,
                        out,
                        state,
                        repo,
                        base,
                        head,
                        kernel_mode,
                    )
                    backend = pair.symbol_map.backend
                except Exception as exc:  # noqa: BLE001 - isolate per backend
                    msg = (
                        f"{_pair_label(pair)} kernel record unusable "
                        f"({type(exc).__name__}: {exc})"
                    )
                    logger.warning("%s", msg)
                    pair_errors.append(msg)
                    continue
                used_descriptions.append(desc)
                added.update(reading.added)
                dropped.update(reading.dropped)
                executes.update(reading.executes)
                held_by_record.update(pair_held)
                reasons.update(reading.reasons)
                for path, note in reading.files.items():
                    files.setdefault(path, []).append(f"{backend}: {note}")
            if not used_descriptions:
                out.steps = (
                    set(out.from_map) | out.added_by_coverage
                ) - out.dropped_by_coverage
                out.added_by_kernels.clear()
                out.dropped_by_kernels.clear()
                out.executes_by_kernels.clear()
                out.kernel_note = "; ".join(pair_errors)
            else:
                out.kernel_pair = "; ".join(used_descriptions)
                out.kernel_warnings = pair_errors
                out.kernel_reasons = dict(reasons)
                out.kernel_files = {
                    path: "; ".join(notes) for path, notes in files.items()
                }
                out.added_by_kernels = added
                out.dropped_by_kernels = dropped - added - held_by_record
                out.executes_by_kernels = executes
                out.steps |= out.added_by_kernels
                out.steps -= out.dropped_by_kernels

    if not table.available:
        out.library_note = table.unavailable
    else:
        try:
            _apply_library_record(out, table, selection, state, repo, base, head)
        except Exception as exc:  # noqa: BLE001 - same reasoning as above
            out.dropped_by_libraries.clear()
            out.library_note = f"library record unusable ({type(exc).__name__}: {exc})"
        out.steps -= out.dropped_by_libraries
    return out


def _unreadable_rows(state, table: Table) -> int:
    """Rows filed under a key no step in this checkout reconstructs.

    A row is filed under the identity Buildkite published, and a step reaches it
    by rebuilding that identity from the yaml. Move a label and the row is never
    read again: no error, no reason code, no change in any count, because an
    unreachable row and a step that was never recorded are the same `NO_ROW`.
    Selection is unaffected either way, which is exactly why this needs saying
    out loud -- the record shrinks and the answer still looks healthy.

    `test_every_recorded_row_is_readable_by_some_step` asks this at the table's
    OWN commit, deliberately, since spelling a row recorded elsewhere is a
    different question. Nothing asked it of the tree being selected against.
    """
    readable = {
        step.buildkite_key or step.label
        for pipeline in state.pipelines
        for step in pipeline.steps
    }
    return len(set(table._rows) - readable)


def _steps_at(repo: Path, ref: str) -> tuple[frozenset[str], dict[tuple, tuple]]:
    """Every step the pipeline yaml declares at `ref`, spelled both ways: its
    ids, and each identity mapped to the steps holding it.

    Both, because neither alone answers "is this step here". `step_id` falls
    back to the label, so a reword makes one step look like two; `identity` is
    rename-tolerant but says nothing about a step that was genuinely renamed
    AND moved. `restrict_to` keeps a candidate matching either, and files an
    identity match under the step `ref` has, so the emitter can name it.

    Deliberately not `state_for`: that builds an import graph and costs ~17s,
    and the state cache holds two entries, both already spoken for here. This
    parses yaml and nothing else, and the identities are free once it has.
    """
    from .codemap.pipeline.buildkite import load_pipeline_configs, load_steps
    from .codemap.worktree import worktree_at

    tree = worktree_at(repo, ref)
    try:
        configs = load_pipeline_configs(tree)
    except FileNotFoundError:
        # No pipeline at that ref is not an answer about which steps exist,
        # only that we could not look. Empty means "do not restrict", so the
        # add side keeps working instead of silently switching itself off.
        return frozenset(), {}
    steps = [step for config in configs for step in load_steps(tree, config)]
    holders: dict[tuple, list] = defaultdict(list)
    for step in steps:
        holders[step.identity].append(step)
    return (
        frozenset(s.step_id for s in steps),
        {identity: tuple(held) for identity, held in holders.items()},
    )


def _apply_record(
    out: Decision,
    table: Table,
    selection,
    repo: Path,
    base: str,
    head: str | None,
    mode: PhaseMode = DEFAULT_MODE,
    state=None,
    deferred: frozenset[str] = frozenset(),
) -> None:
    from .codemap.worktree import state_for
    from .coverage.changed_funcs import build as build_query
    from .coverage.changed_funcs import mark_unfaithful, platform_mockers
    from .coverage.lines import attach_line_probes

    query = mark_unfaithful(build_query(repo, base, head), table.unfaithful_paths)
    out.line_probes = attach_line_probes(query, repo, base, head, table)

    recorded_at = newest_commit(table, repo)
    keys = RowKeys.resolve(table, repo, recorded_at)
    keys.restrict_to(*_steps_at(repo, base))

    stale: frozenset[str] = frozenset()
    if os.environ.get(FRESHNESS_ENV):
        # The one full state at the table's commit, built only when the gate
        # is on: `RowKeys.resolve` reads that commit's yaml alone.
        surfaces = freshness.build(state_for(repo, recorded_at), recorded_at)
        moved = freshness.changed_between(repo, recorded_at, base)
        stale = frozenset(surfaces.stale_steps(selection.selected, moved))

    union: dict[str, set[str]] = {}
    for row in table._rows.values():
        for path, names in row.functions.items():
            union.setdefault(path, set()).update(names)
    union_names = {p: frozenset(n) for p, n in union.items()}

    _append_op_proxies(query, repo, base, union_names, table, head)

    unresolved = unknown_names(query, union_names, {})
    resolved: dict[str, set[str]] = {}
    if unresolved and os.environ.get(RESOLVE_NEW_NAMES_ENV, "1") != "0":
        from .coverage import new_names

        resolved = new_names.resolve(repo, base, head, query, unresolved)
        for path, names in resolved.items():
            left = unresolved.get(path, set()) - names
            if left:
                unresolved[path] = left
            else:
                unresolved.pop(path, None)

    reading = read_pr(
        table,
        selection,
        query,
        unresolved,
        # A new file stops being unseen only when every name in it resolved,
        # or when `reached_via` names the files a step must import to run it.
        frozenset(union_names) | frozenset(p for p in resolved if p not in unresolved),
        keys,
        stale,
        mode=mode,
        reached_via=_reached_via(repo, base, head, unresolved, union_names, state),
        platform_mockers=platform_mockers(repo, base, query.files),
        deferred=deferred,
    )
    out.stale_steps = len(stale)
    out.reasons = dict(reading.reasons)
    if resolved:
        out.reasons["new-names-reached-only-through-changed-code"] = sum(
            len(n) for n in resolved.values()
        )
    out.added_by_coverage = set(reading.added)
    out.dropped_by_coverage = set(reading.dropped)
    out.executes_by_coverage = set(reading.executes)
    out.executes_by_proxy = set(reading.executes_by_proxy)
    out.cleared_by_coverage = set(reading.cleared)
    out.steps |= out.added_by_coverage
    out.steps -= out.dropped_by_coverage


def _reached_via(
    repo: Path, base: str, head: str | None, unresolved, union_names, state=None
) -> dict[str, frozenset[str]]:
    """New vllm/ files holding unknown code, each with the files a step must
    import to run any of it.

    A file absent at base has no row, so one unknown name in it held every
    step its HEAD closure reaches. vllm#58982 added triton_autotune.py, whose
    import-time registry kept its names unknown, and held 42 steps that never
    import kernel_warmup.py, the one file importing it. Every edge into a new
    file is new too, so a step reaches one only through a file that existed at
    base and gained an import edge into its HEAD closure: an importer, a file
    that now imports one, or one that moved such an import out of a function.
    When the record knows every such file, the new file's unknown code
    projects onto them, as a known file's does onto itself. No such file, or
    one the record does not know, leaves the new file unseen. A module-level
    `if` that now takes an import it skipped at base changes no edge and is
    not seen, as for a known file.
    """
    from .gitdiff import diff_files

    if head is None:
        return {}
    added = {
        f.path for f in diff_files(repo, base, head) if f.status in ("A", "R", "C")
    }
    fresh = [p for p in unresolved if p in added and p.startswith("vllm/")]
    if not fresh:
        return {}
    from .codemap.worktree import full_graph_for

    def edges(full) -> set[tuple[str, str, bool]]:
        # A lazy import into a file a parser routes by key leaves `imports`,
        # and still runs. Whether an edge runs on import is part of it: one
        # moved out of a function now runs wherever its file is imported.
        graph = full.graph
        pairs = {(src, dst) for src, dsts in graph.imports.items() for dst in dsts}
        pairs |= set(graph.dropped_lazy)
        return {(s, d, s in full.plain_reverse.get(d, ())) for s, d in pairs}

    at_head = edges(full_graph_for(repo, head))
    # `state` is the base's, as `select`'s is, and already holds its graph.
    at_base = edges(getattr(state, "full", None) or full_graph_for(repo, base))
    gained = {(s, d) for s, d, _ in at_head - at_base}
    importers: dict[str, set[str]] = {}
    for src, dst, _ in at_head:
        importers.setdefault(dst, set()).add(src)
    out: dict[str, frozenset[str]] = {}
    for path in fresh:
        closure, todo = {path}, [path]
        while todo:
            for src in importers.get(todo.pop(), set()) - closure:
                closure.add(src)
                todo.append(src)
        via = frozenset(s for s, d in gained if d in closure and s not in added)
        if via and via.issubset(union_names):
            out[path] = via
    return out


def _append_op_proxies(
    query, repo: Path, base: str, union_names, table, head: str | None = None
) -> None:
    """Stand-in queries for changed csrc files: the wrapper names the drop
    side weighs instead of the path, which is never recorded.

    A derived name the record has never seen marks the whole stand-in FAILED,
    which keeps the step. Reading it as "never ran" would be a wrong drop, and
    the per-file name gate cannot catch it when the file itself is recorded.
    """
    from .codemap import native_ops as native_ops_mod
    from .codemap.worktree import state_for
    from .coverage.changed_funcs import Attribution, FileQuery

    if native_ops_mod.mode() != "on":
        return
    if not any(f.path.startswith("csrc/") for f in query.files):
        return
    state = state_for(repo, base)
    no = getattr(state, "native_ops", None)
    if no is None or no.error:
        return
    from .codemap.classify import _narrowed_native_state
    from .codemap.state import DiffContext

    proxies: dict[str, set[str]] = {}
    for f in query.files:
        if f.proxy or not no.owns(f.path):
            continue
        # The ops the diff touched, as the map routed them: a header edit to
        # one op stands in for that op's wrappers, not all ~140.
        owner = no
        if head is not None:
            narrowed = _narrowed_native_state(
                state, f.path, DiffContext(base, head, {f.path: "M"})
            )
            if narrowed is not None:
                owner = narrowed.native_ops
        for wf, quals in (owner.proxies_for(f.path) or {}).items():
            proxies.setdefault(wf, set()).update(quals)
    for wf in sorted(proxies):
        quals = frozenset(proxies[wf])
        missing = quals - union_names.get(wf, frozenset())
        query.files.append(
            FileQuery(
                path=wf,
                status=Attribution.FAILED if missing else Attribution.ATTRIBUTED,
                head_names=quals,
                unfaithful=wf in table.unfaithful_paths,
                proxy=True,
                note=(
                    f"op-wrapper proxy; unrecorded names: {sorted(missing)[:3]}"
                    if missing
                    else "op-wrapper proxy"
                ),
            )
        )


def _pair_label(pair) -> str:
    try:
        backend = pair.symbol_map.backend
        if isinstance(backend, str) and backend:
            return backend
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not read kernel pair backend label: %s", exc)
    return "unknown"


def _prepare_kernel_context(
    out: Decision,
    selection,
    state,
    repo: Path,
    base: str,
    head: str | None,
) -> tuple[list[str], object, frozenset[str]]:
    """Shared context for reading kernel records over one PR."""
    from .gitdiff import changed_paths, diff_files

    if not getattr(state, "pipelines", None):
        raise RuntimeError("no pipeline state to resolve step keys against")
    changed = changed_paths(diff_files(repo, base, head))
    selection, sources = _as_cmake_sources(selection)
    changed += sorted(sources - set(changed))
    protected = _protected_from_kernel_drops(out) | _held_by_cmake(selection)
    return changed, selection, protected


def _read_kernel_pair(
    pair: KernelEvidence,
    selection,
    changed: list[str],
    protected: frozenset[str],
    out: Decision,
    state,
    repo: Path,
    base: str,
    head: str | None,
    attribution_mode: str = "kernel",
) -> tuple[object, set[str]]:
    """Apply one backend's kernel record (CUDA or ROCm) and return its reading
    plus the steps its rows actively held."""
    from .codemap.classify import csrc_held_steps
    from .coverage import kernels as kernel_rules

    keys = RowKeys.resolve_from_pipelines(set(pair.table._rows), state.pipelines)
    stale: frozenset[str] = frozenset()
    if os.environ.get(FRESHNESS_ENV):
        stale = _csrc_moved_since(repo, pair.symbol_map.commit, base, changed)
    reading = kernel_rules.read_pr(
        pair,
        selection,
        changed,
        keys,
        held=lambda path: csrc_held_steps(state, path),
        stale=stale,
        allow_drops=pair.matched or bool(os.environ.get(KERNEL_UNMATCHED_ENV)),
        protected=protected,
        python_cleared=frozenset(out.cleared_by_coverage),
        attribute=_kernel_attribution(repo, base, head, attribution_mode),
        declarations=_declaration_attribution(
            repo, base, head, pair.symbol_map, attribution_mode
        ),
    )
    # A second pair can veto a drop only for steps it actually recorded.
    # Missing rows in the other backend say nothing about this step.
    held_by_record = {
        step
        for step in reading.kept
        if (row := pair.table.row(keys.key_for(step))) is not None
        and row.backend in {pair.symbol_map.backend, "unknown"}
    }
    return reading, held_by_record


def _apply_kernel_record(
    out: Decision,
    kernels: list[KernelEvidence],
    selection,
    state,
    repo: Path,
    base: str,
    head: str | None,
    attribution_mode: str = "kernel",
) -> None:
    """The kernel record over the map's selection, after the Python record.

    Keys resolve at the PR's base from the state `decide` was handed, since
    the table's rows carry the generator's step keys and the emitter names
    steps from the base. Raises rather than guessing when there is no state
    to spell them with; `decide` turns that into a note.
    """
    changed, selection, protected = _prepare_kernel_context(
        out, selection, state, repo, base, head
    )
    added: set[str] = set()
    dropped: set[str] = set()
    executes: set[str] = set()
    held_by_record: set[str] = set()
    reasons = Counter()
    files: dict[str, list[str]] = {}
    for pair in kernels:
        reading, pair_held = _read_kernel_pair(
            pair,
            selection,
            changed,
            protected,
            out,
            state,
            repo,
            base,
            head,
            attribution_mode,
        )
        added.update(reading.added)
        dropped.update(reading.dropped)
        executes.update(reading.executes)
        held_by_record.update(pair_held)
        reasons.update(reading.reasons)
        for path, note in reading.files.items():
            files.setdefault(path, []).append(f"{pair.symbol_map.backend}: {note}")
    out.kernel_reasons = dict(reasons)
    out.kernel_files = {path: "; ".join(notes) for path, notes in files.items()}
    out.added_by_kernels = added
    out.dropped_by_kernels = dropped - added - held_by_record
    out.executes_by_kernels = executes
    out.steps |= out.added_by_kernels
    out.steps -= out.dropped_by_kernels


def _held_by_cmake(selection) -> frozenset[str]:
    """Steps a CMake edit selected that no kernel silence may clear.

    `classify._classify_cmake_edit` keeps the file among the evidence when the
    edit can make a source compile where it did not (anything but dropping
    arches), or reaches another family's build. A step that launched none of
    the sources' kernels says nothing then: it may be the one that starts to.
    """
    from .codemap.cmake_sources import is_build_file

    return frozenset(
        step
        for c in getattr(selection, "claims", ())
        if c.rule == "cmake-sources" and any(is_build_file(p) for p in c.evidence_paths)
        for step in c.step_ids
    )


def _as_cmake_sources(selection) -> tuple[object, set[str]]:
    """The selection with a CMake edit standing for its sources.

    `classify._classify_cmake_edit` routes such an edit as the csrc sources it
    reaches. Here those sources vote as changed files, whole, since the edit
    changed how every kernel in them compiles, and the steps the edit selected
    count as selected by them. An edit that may compile more, or reached
    another family's build, keeps the file itself among its evidence, which
    no kernel can clear (`_held_by_cmake`).
    """
    import dataclasses

    from .codemap.cmake_sources import CMAKELISTS, is_build_file

    claims = [c for c in getattr(selection, "claims", ()) if c.rule == "cmake-sources"]
    if not claims:
        return selection, set()
    sources = {p for c in claims for p in c.evidence_paths if p.startswith("csrc/")}
    if any(is_build_file(p) for c in claims for p in c.evidence_paths):
        return selection, sources
    by_file = {p: list(steps) for p, steps in selection.selected_by_file.items()}
    steps = by_file.pop(CMAKELISTS, [])
    for source in sorted(sources):
        seen = by_file.setdefault(source, [])
        seen.extend(s for s in steps if s not in seen)
    return dataclasses.replace(selection, selected_by_file=by_file), sources


def _apply_library_record(
    out: Decision, table: Table, selection, state, repo: Path, base, head
) -> None:
    """Steps the map picked only for a library's version pin, dropped when
    their rows never called it. Keys resolve at the base, as for kernels. A
    step either execution record observed running changed code stays."""
    from .coverage import libraries
    from .gitdiff import diff_files

    out.bumped = libraries.bumps(repo, base, head, diff_files(repo, base, head))
    if not out.bumped:
        return
    if not getattr(state, "pipelines", None):
        raise RuntimeError("no pipeline state to resolve step keys against")
    keys = RowKeys.resolve_from_pipelines(set(table._rows), state.pipelines)
    dropped, reasons = libraries.read_pr(
        table,
        selection,
        out.bumped,
        keys,
        frozenset(out.executes_by_coverage | out.executes_by_kernels),
        libraries.wrappers_at(repo, base),
    )
    out.library_reasons = dict(reasons)
    out.dropped_by_libraries = set(dropped) & out.steps


def _deferred_to_kernels(pairs: list[KernelEvidence], selection) -> frozenset[str]:
    """Changed csrc files the kernel record will answer for: the ones a usable
    pair's map compiled. Empty when no pair is usable, so nothing waits on it."""
    maps = []
    for pair in pairs:
        try:
            if not pair.unavailable:
                maps.append((_pair_label(pair), pair.symbol_map))
        except Exception as exc:  # noqa: BLE001 - isolate each backend
            logger.warning(
                "skipping %s kernel symbol map during csrc deferral: %s: %s",
                _pair_label(pair),
                type(exc).__name__,
                exc,
            )
            continue
    deferred = set()
    for p in selection.selected_by_file:
        if not p.startswith("csrc/"):
            continue
        for label, sm in maps:
            try:
                if sm.knows(p):
                    deferred.add(p)
                    break
            except Exception as exc:  # noqa: BLE001 - isolate each backend
                logger.warning(
                    "skipping %s kernel symbol map lookup for %s: %s: %s",
                    label,
                    p,
                    type(exc).__name__,
                    exc,
                )
                continue
    return frozenset(deferred)


def _protected_from_kernel_drops(out: Decision) -> frozenset[str]:
    """Steps the Python record saw running a changed function, which the
    kernel record may not drop. Evidence that came only through an op-wrapper
    stand-in does not count: the stand-in answers for the changed csrc file
    itself, which the kernel record answers for per kernel, and more coarsely.
    CI_SELECTOR_PROXY_HOLDS_KERNEL=1 restores the old reading."""
    if os.environ.get(PROXY_HOLDS_ENV) == "1":
        return frozenset(out.executes_by_coverage)
    return frozenset(out.executes_by_coverage - out.executes_by_proxy)


def _csrc_moved_since(
    repo: Path, map_commit: str, base: str, changed
) -> frozenset[str]:
    """Changed files whose source differs between the map's commit and the
    base, so the map may describe kernels that are no longer there, or miss
    ones that are. A commit the repo does not have makes every changed file
    stale: unknown freshness is not freshness."""
    import subprocess

    if not map_commit:
        return frozenset(changed)
    out = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", map_commit, base, "--", "csrc"],
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        return frozenset(changed)
    moved = set(out.stdout.split())
    return frozenset(p for p in changed if p in moved)


def _attribution_mode() -> str:
    """How a changed csrc file votes: "kernel" or "file". Resolved above the
    broad handler in `decide`, like the phase mode, so a typo kills the run
    instead of quietly reading as the whole-file baseline."""
    mode = os.environ.get(KERNEL_ATTRIBUTION_ENV) or "kernel"
    if mode not in ("kernel", "file"):
        raise ValueError(
            f"{KERNEL_ATTRIBUTION_ENV}={mode!r}, expected one of: kernel, file"
        )
    return mode


def _kernel_attribution(repo: Path, base: str, head: str | None, mode: str):
    """The per-file narrowing `kernels.read_pr` applies, or None for the
    whole-file reading."""
    if mode == "file":
        return None
    from .coverage.changed_kernels import attribute

    def narrow(path: str, symbols: frozenset[str]):
        a = attribute(repo, base, head, path, symbols)
        return (a.kernels if a.narrowed else frozenset()), a.why

    return narrow


def _declaration_attribution(repo: Path, base: str, head: str | None, sm, mode: str):
    """The narrowing for a header or bindings file whose diff only declares or
    registers functions (`coverage/changed_decls`), or None for the whole-file
    reading."""
    if mode == "file":
        return None
    from .coverage.changed_decls import attribute
    from .coverage.changed_kernels import kernel_names_in

    def narrow(path: str):
        if not path.startswith("csrc/"):
            return frozenset(), ""
        a = attribute(
            repo,
            base,
            head,
            path,
            sm.sources,
            lambda f: kernel_names_in(sm.symbols(f)),
        )
        return a.kernels, a.why

    return narrow

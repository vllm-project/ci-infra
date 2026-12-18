# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""ci-select: diff -> Buildkite job set, locally, in seconds."""

from __future__ import annotations

import argparse
import gc
import sys
from pathlib import Path

from .codemap.classify import select
from .codemap.state import RepoState
from .gitdiff import changed_paths, diff_files, resolve_diff_ref
from .handwritten import (
    PR_PIPELINE,
)
from .report import render_json

# Every flag defined once, so `--repo X codemap` and `codemap --repo X` agree.
# SUPPRESS is load-bearing: with `parents=`, a subparser re-applies its parents'
# defaults over what was already parsed, so a plain default would quietly reset
# `--repo` to "." and analyze the wrong checkout while still exiting 0.
_DEFAULTS = {
    "repo": Path("."),
    "diff": None,
    "emit_keys": False,
    "pipeline": PR_PIPELINE,
    "no_base_worktree": False,
    "codemap_only": False,
    "table": None,
    "kernel_table": None,
    "kernel_symbol_map": None,
}


def _common() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    p.add_argument("--repo", type=Path)
    p.add_argument(
        "--diff",
        help="a two-ended git range, BASE...HEAD (PR semantics) or BASE..HEAD",
    )
    p.add_argument(
        "--emit-keys",
        action="store_true",
        help="print the step-key list for CI instead of the full selection",
    )
    p.add_argument("--pipeline", help="which pipeline --emit-keys names steps for")
    p.add_argument(
        "--explain",
        type=Path,
        help="also write, per step, why it was selected and what each record "
        "did to it (JSON), for evaluating a decision afterwards",
    )
    p.add_argument(
        "--no-base-worktree",
        action="store_true",
        help="with --diff BASE..HEAD, analyze from the current checkout "
        "instead of a cached worktree at BASE (added-file routing and "
        "table scoping may then not fire)",
    )
    return p


def build_parser() -> argparse.ArgumentParser:
    """The whole command surface, in one place so tests parse exactly what
    the binary parses."""
    common = _common()
    parser = argparse.ArgumentParser(
        prog="ci-select",
        parents=[common],
        description=(
            "Which vLLM CI jobs a diff needs. With no subcommand, both inputs "
            "decide: the code map and the coverage record."
        ),
    )
    parser.set_defaults(_mode="both")
    sub = parser.add_subparsers(dest="mode")
    codemap_p = sub.add_parser(
        "codemap",
        parents=[common],
        help="what the code alone says (import graph, registries, build DAG)",
    )
    codemap_p.set_defaults(_mode="codemap")
    from .pr_comment import add_args as pr_add_args

    pr_p = sub.add_parser(
        "pr",
        parents=[common],
        help="what the selector would run for a vLLM PR, as a PR comment (shadow only)",
    )
    pr_add_args(pr_p)
    pr_p.set_defaults(_mode="pr")
    batch_p = sub.add_parser(
        "batch",
        parents=[common],
        argument_default=argparse.SUPPRESS,
        help="select per commit across BASE..HEAD, returning the union and PR attribution",
    )
    batch_p.add_argument(
        "--codemap-only",
        action="store_true",
        help="run the code map alone without coverage/kernel records",
    )
    batch_p.add_argument("--table", type=Path, help="coverage table to read")
    batch_p.add_argument(
        "--kernel-table",
        type=Path,
        help="explicit kernel table override (default: CUDA and ROCm pairs)",
    )
    batch_p.add_argument(
        "--kernel-symbol-map",
        type=Path,
        help="explicit kernel symbol map override (default: CUDA and ROCm pairs)",
    )
    batch_p.set_defaults(_mode="batch")
    parser.add_argument("--table", type=Path, help="coverage table to read")
    parser.add_argument(
        "--kernel-table",
        type=Path,
        help="explicit kernel table override (default: CUDA and ROCm pairs)",
    )
    parser.add_argument(
        "--kernel-symbol-map",
        type=Path,
        help="explicit kernel symbol map override (default: CUDA and ROCm pairs)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    # The cycle collector is off for the run. What a run builds, chiefly the
    # import graph and the coverage table, holds no cycles, so collecting only
    # rescans it: a whole run's collections freed a few thousand objects. The
    # caller's setting comes back after.
    enabled = gc.isenabled()
    gc.disable()
    try:
        return _main(argv)
    finally:
        if enabled:
            gc.enable()


def _main(argv: list[str] | None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for name, default in _DEFAULTS.items():
        if not hasattr(args, name):
            setattr(args, name, default)

    if args._mode == "pr":
        from .pr_comment import run as run_pr

        return run_pr(args)

    repo = args.repo.resolve()

    # Both commands need a two-ended range. The coverage half works from changed
    # FUNCTION names, which bare paths cannot give it. And a one-ended range is
    # worse than it looks: it quietly compares against the working tree, skips
    # the base worktree so added-file routing and table scoping never fire, and
    # cannot see untracked files at all. CI always has a range.
    if not args.diff:
        print(
            "error: --diff is required, as a two-ended range: "
            "--diff origin/main...HEAD",
            file=sys.stderr,
        )
        return 2
    base, head = resolve_diff_ref(repo, args.diff)
    if not base or head is None:
        print(
            f"error: --diff {args.diff!r} is not a two-ended range. Use "
            "BASE...HEAD (merge-base, what CI diffs) or BASE..HEAD.",
            file=sys.stderr,
        )
        return 2
    # Pin symbolic refs to commits in THIS repo: inside a detached base
    # worktree, "HEAD" and branch names resolve to the base and empty the diff.
    base = _rev_parse(repo, base)
    head = _rev_parse(repo, head)

    if args._mode == "batch":
        import json

        from .batch import run_batch

        result = run_batch(
            repo,
            base,
            head,
            args.pipeline,
            codemap_only=args.codemap_only,
            table_path=args.table,
            kernel_table=args.kernel_table,
            kernel_symbol_map=args.kernel_symbol_map,
            no_base_worktree=args.no_base_worktree,
            explain_path=getattr(args, "explain", None),
        )
        print(json.dumps(result, indent=1, sort_keys=True))
        return 0

    paths = changed_paths(diff_files(repo, base, head))
    if not paths:
        print("no changed files", file=sys.stderr)
        return 0

    # A ranged diff is analyzed at its BASE, because added-file routing and
    # table scoping assume state built there. The working tree is only right
    # when it happens to BE the base.
    if base and head and not args.no_base_worktree:
        from .codemap.worktree import state_for

        state = state_for(repo, base)
    else:
        if head is not None:
            _warn_if_stale_checkout(repo, head)
        state = RepoState.build(repo)
    pf = state.preflight
    for line in (*pf.run_all_reasons, *pf.warnings):
        print(line, file=sys.stderr)
    for why, n in pf.forced_by_reason.items():
        print(f"{why} [{n} steps]", file=sys.stderr)
    sel = select(state, paths, base=base, head=head)

    if args._mode != "codemap":
        from .coverage.source import coverage_table, fetch_kernel_records
        from .decide import decide

        table = coverage_table(args.table)
        if table.dead_interpreter:
            print(f"coverage: {table.dead_interpreter}", file=sys.stderr)
        kernels = fetch_kernel_records(args.kernel_table, args.kernel_symbol_map)
        d = decide(state, sel, repo, base, head, table=table, kernels=kernels)
        if d.coverage_note:
            print(f"coverage: {d.coverage_note}", file=sys.stderr)
        else:
            print(
                f"coverage: +{len(d.added_by_coverage)} added, "
                f"-{len(d.dropped_by_coverage)} dropped "
                f"({d.stale_steps} steps held by the freshness gate, "
                f"{d.unreadable_rows}/{d.rows} rows unreadable)",
                file=sys.stderr,
            )
        if d.kernel_note:
            print(f"kernels: {d.kernel_note}", file=sys.stderr)
        else:
            print(
                f"kernels: +{len(d.added_by_kernels)} added, "
                f"-{len(d.dropped_by_kernels)} dropped "
                f"({len(d.kernel_files)} changed files in the map; {d.kernel_pair})",
                file=sys.stderr,
            )
            for path, what in sorted(d.kernel_files.items()):
                print(f"kernels:   {path}: {what}", file=sys.stderr)
            for warning in d.kernel_warnings:
                print(f"kernels: warning: {warning}", file=sys.stderr)
        if d.library_note:
            print(f"libraries: {d.library_note}", file=sys.stderr)
        elif d.bumped:
            bumped = sorted({lib for libs in d.bumped.values() for lib in libs})
            print(
                f"libraries: -{len(d.dropped_by_libraries)} dropped "
                f"({', '.join(bumped)} bumped in {len(d.bumped)} files; "
                f"{d.library_reasons})",
                file=sys.stderr,
            )
        if getattr(args, "explain", None):
            write_explain(args.explain, state, sel, d)
        sel = _restrict(sel, d)

    if args.emit_keys:
        from .codemap.step_keys import emit, render

        print(render(emit(state, sel, args.pipeline)))
        return 0
    print(render_json(sel))
    return 0


def _restrict(sel, d):
    """The selection narrowed to the decision's steps, with every parallel
    field kept in step. `selected`, `selected_rules` and `selected_paths` are
    read by position against each other, so they can only be filtered
    together."""
    import dataclasses

    steps = d.steps

    def rule(s: str) -> str:
        return "kernels" if s in d.added_by_kernels else "coverage"

    why = {
        "kernels": "kernels: a row shows this step launched a kernel compiled from a changed file",
        "coverage": "coverage: a row shows this step ran a changed file",
    }
    added = {s: [why[rule(s)]] for s in steps - set(sel.selected)}
    return dataclasses.replace(
        sel,
        selected={**{k: v for k, v in sel.selected.items() if k in steps}, **added},
        selected_rules={
            **{k: v for k, v in sel.selected_rules.items() if k in steps},
            **{s: [rule(s)] for s in added},
        },
        selected_paths={
            **{k: v for k, v in sel.selected_paths.items() if k in steps},
            **{s: [None] for s in added},
        },
        selected_files={
            **{k: v for k, v in sel.selected_files.items() if k in steps},
            **{s: [None] for s in added},
        },
    )


def _rev_parse(repo: Path, ref: str) -> str:
    import subprocess

    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    return out.stdout.strip() if out.returncode == 0 else ref


def _warn_if_stale_checkout(repo: Path, head: str) -> None:
    import subprocess

    revs = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD", head],
        capture_output=True,
        text=True,
    )
    lines = revs.stdout.split()
    if revs.returncode == 0 and len(lines) == 2 and lines[0] != lines[1]:
        print(
            f"warning: working tree is not at {head}; graph and job data "
            "come from the checkout (mixed-snapshot analysis)",
            file=sys.stderr,
        )


if __name__ == "__main__":
    raise SystemExit(main())


#: Per step, how many of the map's reasons and how much of each to keep. A
#: hub file can give a step dozens of near-identical reasons.
EXPLAIN_REASONS = 5
EXPLAIN_REASON_CHARS = 300


def explain(state, sel, d) -> dict:
    """Why each step ran or did not: the map's reasons, and what the coverage,
    kernel and library records did to it. Keyed by Buildkite step key, the
    name the build's jobs carry, so a later failure can be looked up here."""
    keys: dict[str, str] = {}
    for pdata in getattr(state, "pipelines", ()):
        for step in pdata.steps:
            key = step.buildkite_key or step.key
            if key:
                keys[step.step_id] = key
    outcome = {}
    for sid in d.added_by_coverage:
        outcome[sid] = "added-by-coverage"
    for sid in d.added_by_kernels:
        outcome[sid] = "added-by-kernels"
    for sid in d.dropped_by_coverage:
        outcome[sid] = "dropped-by-coverage"
    for sid in d.dropped_by_kernels:
        outcome[sid] = "dropped-by-kernels"
    for sid in d.dropped_by_libraries:
        outcome[sid] = "dropped-by-libraries"
    steps = {}
    for sid in sorted(set(sel.selected) | set(outcome)):
        reasons = sel.selected.get(sid, [])
        steps[sid] = {
            "key": keys.get(sid),
            "selected": sid in d.steps,
            "outcome": outcome.get(sid, "kept" if sid in d.steps else "not-selected"),
            "map_reasons": [
                r[:EXPLAIN_REASON_CHARS] for r in reasons[:EXPLAIN_REASONS]
            ],
            "map_reason_count": len(reasons),
        }
    return {
        "version": 1,
        "run_all": dict(sel.run_all),
        "notes": list(sel.notes),
        "coverage": {"note": d.coverage_note, "reasons": dict(d.reasons)},
        "kernels": {
            "note": d.kernel_note,
            "warnings": list(d.kernel_warnings),
            "pair": d.kernel_pair,
            "reasons": dict(d.kernel_reasons),
            "files": dict(d.kernel_files),
        },
        "libraries": {"note": d.library_note, "reasons": dict(d.library_reasons)},
        "steps": steps,
    }


def write_explain(path: Path, state, sel, d) -> None:
    import json

    path.write_text(json.dumps(explain(state, sel, d), indent=1, sort_keys=True))

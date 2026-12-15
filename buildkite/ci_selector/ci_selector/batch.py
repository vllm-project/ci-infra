# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""Per-commit selection across a main-branch commit batch.

Loads the coverage table and kernel records once, selects steps for each
first-parent commit in `base..head`, and returns both the union of selected
step keys and the per-commit / per-step attribution map.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from .codemap import registry_diff
from .codemap.claim import docs_only
from .codemap.classify import select
from .codemap.pipeline.buildkite import CI_DIR, load_pipeline_configs, load_steps
from .codemap.pipeline.step import LoadReport
from .codemap.state import RepoState
from .codemap.step_keys import emit
from .gitdiff import changed_paths, diff_files


def list_batch_commits(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    """Return ordered `(parent_sha, commit_sha)` pairs along `--first-parent`
    from `base` (exclusive) to `head` (inclusive), oldest commit first."""
    base_oid = _rev_parse(repo, base)
    head_oid = _rev_parse(repo, head)
    if base_oid == head_oid:
        return []
    ancestor = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", base_oid, head_oid],
        capture_output=True,
        text=True,
        check=False,
    )
    if ancestor.returncode != 0:
        raise ValueError(
            f"batch base {base_oid[:12]} is not an ancestor of {head_oid[:12]}"
        )
    out = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "rev-list",
            "--first-parent",
            "--reverse",
            f"{base_oid}..{head_oid}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    commits = [line.strip() for line in out.splitlines() if line.strip()]
    pairs: list[tuple[str, str]] = []
    parent = base_oid
    for sha in commits:
        pairs.append((parent, sha))
        parent = sha
    return pairs


def _rev_parse(repo: Path, ref: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _head_pipeline_keys(
    repo: Path, head_oid: str, pipeline: str, *, no_base_worktree: bool = False
) -> set[str]:
    """Read only `.buildkite/` YAML step keys at `head_oid` without building a
    full Python AST/import RepoState."""
    from .codemap.worktree import worktree_at

    checkout_head = _rev_parse(repo, "HEAD")
    root = (
        repo
        if (no_base_worktree or checkout_head == head_oid)
        else worktree_at(repo, head_oid)
    )
    configs = load_pipeline_configs(root)
    report = LoadReport()
    keys: set[str] = set()
    for cfg in configs:
        if cfg.name != pipeline:
            continue
        for step in load_steps(root, cfg, report):
            if step.buildkite_key:
                keys.add(step.buildkite_key)
    return keys


def run_batch(
    repo: Path,
    base: str,
    head: str,
    pipeline: str,
    *,
    codemap_only: bool = False,
    table_path: Path | None = None,
    kernel_table: Path | None = None,
    kernel_symbol_map: Path | None = None,
    no_base_worktree: bool = False,
    explain_path: Path | None = None,
) -> dict[str, Any]:
    """Select steps per commit in `base..head` and return the union + attribution."""
    from .cli import _restrict, explain
    from .codemap.worktree import state_for

    repo = repo.resolve()
    base_oid = _rev_parse(repo, base)
    head_oid = _rev_parse(repo, head)
    pairs = list_batch_commits(repo, base_oid, head_oid)

    if not pairs:
        result: dict[str, Any] = {
            "version": 1,
            "batch": True,
            "base": base_oid,
            "head": head_oid,
            "docs_only": True,
            "omit": False,
            "reason": "no commits in range",
            "kept": 0,
            "emitted": 0,
            "keys": [],
            "changed_keys": [],
            "unnameable": [],
            "commits": [],
            "step_commits": {},
            "run_all_commits": [],
            "declined_commits": [],
            "dropped_removed_keys": [],
            "env": {},
        }
        if explain_path is not None:
            explain_path.write_text(
                json.dumps(
                    {"version": 1, "batch": True, "commits": {}},
                    indent=1,
                    sort_keys=True,
                )
            )
        return result

    table = None
    kernels = None
    if not codemap_only:
        from .coverage.source import coverage_table, fetch_kernel_records
        from .decide import decide

        table = coverage_table(table_path)
        if table.dead_interpreter:
            print(f"coverage: {table.dead_interpreter}", file=sys.stderr)
        kernels = fetch_kernel_records(kernel_table, kernel_symbol_map)

    state = RepoState.build(repo) if no_base_worktree else state_for(repo, pairs[0][0])
    dirty_buildkite = False
    any_buildkite_changed = False
    structural_paths: set[str] = set()

    commit_records: list[dict[str, Any]] = []
    per_commit_explain: dict[str, Any] = {}
    union_keys: set[str] = set()
    union_changed_keys: set[str] = set()
    step_commits: dict[str, list[str]] = defaultdict(list)
    run_all_commits: list[dict[str, str]] = []
    declined_commits: list[dict[str, str]] = []

    ci_prefix = f"{CI_DIR}/"

    for idx, (parent, sha) in enumerate(pairs):
        files = diff_files(repo, parent, sha)
        paths = changed_paths(files)

        if not paths or docs_only(paths):
            commit_records.append(
                {
                    "sha": sha,
                    "parent": parent,
                    "docs_only": True,
                    "changed_files": sorted(set(paths)),
                    "omit": False,
                    "reason": "docs-only" if paths else "no changed files",
                    "keys": [],
                    "changed_keys": [],
                    "unnameable": [],
                    "kept": 0,
                }
            )
        else:
            if (
                not no_base_worktree
                and idx > 0
                and (dirty_buildkite or any(p in structural_paths for p in paths))
            ):
                state = state_for(repo, parent)
                dirty_buildkite = False
                structural_paths.clear()

            sel = select(state, paths, base=parent, head=sha)
            if not codemap_only:
                d = decide(
                    state,
                    sel,
                    repo,
                    parent,
                    sha,
                    table=table,
                    kernels=kernels,
                )
                if explain_path is not None:
                    per_commit_explain[sha] = explain(state, sel, d)
                sel = _restrict(sel, d)

            em = emit(state, sel, pipeline)
            commit_records.append(
                {
                    "sha": sha,
                    "parent": parent,
                    "docs_only": False,
                    "changed_files": sorted(set(paths)),
                    "omit": em.omit,
                    "reason": em.reason,
                    "keys": list(em.keys),
                    "changed_keys": list(em.changed_keys),
                    "unnameable": list(em.unnameable),
                    "kept": em.kept,
                }
            )
            if em.omit:
                if em.reason.startswith("run-all:"):
                    run_all_commits.append({"sha": sha, "reason": em.reason})
                else:
                    declined_commits.append({"sha": sha, "reason": em.reason})
            else:
                union_keys.update(em.keys)
                union_changed_keys.update(em.changed_keys)
                for key in em.keys:
                    step_commits[key].append(sha)

        # Record structural mutations made by this commit for subsequent commits.
        for f in files:
            if f.path.startswith(ci_prefix) or (
                f.old_path and f.old_path.startswith(ci_prefix)
            ):
                dirty_buildkite = True
                any_buildkite_changed = True
            if f.status in ("A", "D", "R", "C") or f.path in registry_diff.TABLE_FILES:
                structural_paths.add(f.path)
                if f.old_path:
                    structural_paths.add(f.old_path)

    dropped_removed_keys: list[str] = []
    if any_buildkite_changed and union_keys:
        head_keys = _head_pipeline_keys(
            repo, head_oid, pipeline, no_base_worktree=no_base_worktree
        )
        removed = sorted(union_keys - head_keys)
        if removed:
            dropped_removed_keys = removed
            removed_set = set(removed)
            union_keys -= removed_set
            union_changed_keys -= removed_set
            for key in removed:
                step_commits.pop(key, None)
            for rec in commit_records:
                rec["keys"] = [k for k in rec["keys"] if k not in removed_set]
                rec["changed_keys"] = [
                    k for k in rec["changed_keys"] if k not in removed_set
                ]

    all_docs_only = all(rec["docs_only"] for rec in commit_records)
    if all_docs_only:
        omit = False
        reason = "all commits docs-only"
        final_keys: list[str] = []
    elif declined_commits:
        omit = True
        first = declined_commits[0]
        reason = f"{first['sha'][:12]}: {first['reason']}"
        final_keys = []
    elif run_all_commits:
        omit = True
        first = run_all_commits[0]
        detail = first["reason"].removeprefix("run-all:").strip()
        reason = f"run-all: {first['sha'][:12]}: {detail}"
        final_keys = []
    else:
        omit = False
        reason = ""
        final_keys = sorted(union_keys)

    if explain_path is not None:
        explain_path.write_text(
            json.dumps(
                {"version": 1, "batch": True, "commits": per_commit_explain},
                indent=1,
                sort_keys=True,
            )
        )

    env = (
        {}
        if omit or not final_keys
        else {"VLLM_CI_ONLY_STEP_KEYS": json.dumps(final_keys, separators=(",", ":"))}
    )

    return {
        "version": 1,
        "batch": True,
        "base": base_oid,
        "head": head_oid,
        "docs_only": all_docs_only,
        "omit": omit,
        "reason": reason,
        "kept": len(final_keys),
        "emitted": len(final_keys),
        "keys": final_keys,
        "changed_keys": sorted(union_changed_keys),
        "unnameable": sorted(
            {u for rec in commit_records for u in rec.get("unnameable", ())}
        ),
        "commits": commit_records,
        "step_commits": {k: step_commits[k] for k in sorted(step_commits)},
        "run_all_commits": run_all_commits,
        "declined_commits": declined_commits,
        "dropped_removed_keys": dropped_removed_keys,
        "env": env,
    }

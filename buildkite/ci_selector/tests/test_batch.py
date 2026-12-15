# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""Tests for `ci-select batch` per-commit selection and union attribution."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from ci_selector.batch import list_batch_commits, run_batch
from ci_selector.cli import _DEFAULTS, build_parser, main
from ci_selector.codemap.selection import Selection
from ci_selector.codemap.step_keys import Emission


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _commit(repo: Path, rel: str, content: str, msg: str) -> str:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _parse(argv):
    args = build_parser().parse_args(argv)
    for k, v in _DEFAULTS.items():
        if not hasattr(args, k):
            setattr(args, k, v)
    return args


def test_batch_cli_flags_before_or_after_subcommand():
    before = _parse(["--repo", "/tmp/x", "--diff", "a..b", "batch", "--codemap-only"])
    after = _parse(["batch", "--repo", "/tmp/x", "--diff", "a..b", "--codemap-only"])
    assert before._mode == after._mode == "batch"
    assert before.repo == after.repo == Path("/tmp/x")
    assert before.diff == after.diff == "a..b"
    assert before.codemap_only is True and after.codemap_only is True


def test_list_batch_commits_order_empty_and_non_ancestor(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    c0 = _commit(tmp_path, "a.py", "0\n", "c0")
    c1 = _commit(tmp_path, "a.py", "1\n", "c1")
    c2 = _commit(tmp_path, "a.py", "2\n", "c2")

    assert list_batch_commits(tmp_path, c0, c2) == [(c0, c1), (c1, c2)]
    assert list_batch_commits(tmp_path, c2, c2) == []

    _git(tmp_path, "checkout", "-b", "side", c0)
    side = _commit(tmp_path, "b.py", "1\n", "side")
    with pytest.raises(ValueError, match="not an ancestor"):
        list_batch_commits(tmp_path, side, c2)


def test_run_batch_loads_records_once_and_computes_union_and_attribution(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    c0 = _commit(tmp_path, "vllm/a.py", "a = 0\n", "init")
    c1 = _commit(tmp_path, "vllm/a.py", "a = 1\n", "edit a (#1)")
    _commit(tmp_path, "docs/x.md", "hello\n", "docs (#2)")
    c3 = _commit(tmp_path, "vllm/b.py", "b = 1\n", "add b (#3)")

    class _FakeTable:
        dead_interpreter = ""

    class _FakeState:
        pipelines = ()

    table_calls = 0
    kernel_calls = 0

    def fake_table(_path):
        nonlocal table_calls
        table_calls += 1
        return _FakeTable()

    def fake_kernels(_kt, _km):
        nonlocal kernel_calls
        kernel_calls += 1
        return []

    def fake_select(_state, paths, base=None, head=None):
        return Selection(selected={f"sel:{paths[0]}": [paths[0]]})

    class _FakeDecision:
        def __init__(self, steps):
            self.steps = steps
            self.added_by_coverage = set()
            self.added_by_kernels = set()
            self.dropped_by_coverage = set()
            self.dropped_by_kernels = set()
            self.dropped_by_libraries = set()
            self.coverage_note = ""
            self.reasons = {}
            self.kernel_note = ""
            self.kernel_warnings = []
            self.kernel_pair = ""
            self.kernel_reasons = {}
            self.kernel_files = {}
            self.library_note = ""
            self.library_reasons = {}

    def fake_decide(_state, sel, _repo, _base, _head, table=None, kernels=None):
        return _FakeDecision(set(sel.selected))

    def fake_emit(_state, sel, _pipeline):
        if "sel:vllm/a.py" in sel.selected:
            return Emission(omit=False, keys=["image-build", "step-a"], kept=2)
        return Emission(omit=False, keys=["image-build", "step-a", "step-b"], kept=3)

    explain_out = tmp_path / "explain.json"
    with patch(
        "ci_selector.coverage.source.coverage_table", side_effect=fake_table
    ), patch(
        "ci_selector.coverage.source.fetch_kernel_records", side_effect=fake_kernels
    ), patch(
        "ci_selector.codemap.worktree.state_for", return_value=_FakeState()
    ), patch("ci_selector.batch.select", side_effect=fake_select), patch(
        "ci_selector.decide.decide", side_effect=fake_decide
    ), patch("ci_selector.batch.emit", side_effect=fake_emit):
        result = run_batch(
            tmp_path,
            c0,
            c3,
            "vllm_ci",
            explain_path=explain_out,
        )

    assert table_calls == 1
    assert kernel_calls == 1
    assert result["omit"] is False
    assert result["docs_only"] is False
    assert result["keys"] == ["image-build", "step-a", "step-b"]
    assert result["step_commits"] == {
        "image-build": [c1, c3],
        "step-a": [c1, c3],
        "step-b": [c3],
    }
    assert [c["docs_only"] for c in result["commits"]] == [False, True, False]
    explain_doc = json.loads(explain_out.read_text())
    assert explain_doc["batch"] is True
    assert set(explain_doc["commits"]) == {c1, c3}


def test_run_batch_run_all_commit_preserves_other_commits_attribution(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    c0 = _commit(tmp_path, "vllm/a.py", "0\n", "init")
    _commit(tmp_path, "vllm/a.py", "1\n", "normal (#1)")
    c2 = _commit(tmp_path, "vllm/unclaimed.py", "2\n", "unclaimed (#2)")

    class _FakeState:
        pipelines = ()

    def fake_select(_state, paths, base=None, head=None):
        return Selection(selected={paths[0]: [paths[0]]})

    def fake_emit(_state, sel, _pipeline):
        if "vllm/unclaimed.py" in sel.selected:
            return Emission(omit=True, reason="run-all: fail-open: vllm/unclaimed.py")
        return Emission(omit=False, keys=["image-build", "step-a"], kept=2)

    with patch(
        "ci_selector.codemap.worktree.state_for", return_value=_FakeState()
    ), patch("ci_selector.batch.select", side_effect=fake_select), patch(
        "ci_selector.batch.emit", side_effect=fake_emit
    ):
        result = run_batch(tmp_path, c0, c2, "vllm_ci", codemap_only=True)

    assert result["omit"] is True
    assert result["reason"].startswith("run-all: ")
    assert result["run_all_commits"] == [
        {"sha": c2, "reason": "run-all: fail-open: vllm/unclaimed.py"}
    ]
    assert result["commits"][0]["keys"] == ["image-build", "step-a"]


def test_run_batch_drops_step_deleted_by_later_commit_in_same_batch(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    _commit(
        tmp_path,
        ".buildkite/ci_config.yaml",
        "name: vllm_ci\njob_dirs:\n  - .buildkite/test_areas\n"
        "registries: r\nrepositories:\n  main: m\n  premerge: p\n",
        "cfg",
    )
    c0 = _commit(
        tmp_path,
        ".buildkite/test_areas/core.yaml",
        "group: Core\nsteps:\n"
        "  - label: build\n    key: image-build\n    commands: ['echo']\n"
        "  - label: old\n    key: old-step\n    commands: ['pytest']\n",
        "init steps",
    )
    _commit(tmp_path, "vllm/a.py", "1\n", "edit a (#1)")
    c2 = _commit(
        tmp_path,
        ".buildkite/test_areas/core.yaml",
        "group: Core\nsteps:\n"
        "  - label: build\n    key: image-build\n    commands: ['echo']\n"
        "  - label: new\n    key: new-step\n    commands: ['pytest']\n",
        "rename step (#2)",
    )

    class _FakeState:
        pipelines = ()

    def fake_select(_state, paths, base=None, head=None):
        return Selection(selected={paths[0]: [paths[0]]})

    def fake_emit(_state, sel, _pipeline):
        if "vllm/a.py" in sel.selected:
            return Emission(omit=False, keys=["image-build", "old-step"], kept=2)
        return Emission(
            omit=False,
            keys=["image-build", "new-step"],
            changed_keys=["new-step"],
            kept=2,
        )

    with patch(
        "ci_selector.codemap.worktree.state_for", return_value=_FakeState()
    ), patch("ci_selector.batch.select", side_effect=fake_select), patch(
        "ci_selector.batch.emit", side_effect=fake_emit
    ):
        result = run_batch(tmp_path, c0, c2, "vllm_ci", codemap_only=True)

    assert result["omit"] is False
    assert result["keys"] == ["image-build", "new-step"]
    assert result["dropped_removed_keys"] == ["old-step"]
    assert "old-step" not in result["step_commits"]


def test_run_batch_all_docs_only_cli(tmp_path, capsys):
    _git(tmp_path, "init", "-b", "main")
    c0 = _commit(tmp_path, "docs/a.md", "0\n", "init")
    c1 = _commit(tmp_path, "docs/a.md", "1\n", "doc1")
    c2 = _commit(tmp_path, "docs/b.md", "2\n", "doc2")

    class _FakeState:
        pipelines = ()

    with patch("ci_selector.codemap.worktree.state_for", return_value=_FakeState()):
        rc = main(
            [
                "batch",
                "--repo",
                str(tmp_path),
                "--diff",
                f"{c0}..{c2}",
                "--pipeline",
                "vllm_ci",
                "--codemap-only",
            ]
        )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["docs_only"] is True
    assert doc["omit"] is False
    assert doc["keys"] == []
    assert [c["sha"] for c in doc["commits"]] == [c1, c2]

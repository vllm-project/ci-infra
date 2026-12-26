"""Tests for hourly batched post-merge CI on `main` (`main_batch.py`)."""

import json
import os
import subprocess
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest
import yaml

import buildkite_step
import global_config as global_config_mod
import main_batch
import pipeline_generator as pg_mod
import selector_gate
from constants import AgentQueue
from utils_lib import git_utils


def _git(cwd: Path, *args: str, env: Optional[dict] = None) -> str:
    merged_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=merged_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")


def _commit_file(
    repo: Path,
    rel_path: str,
    content: str,
    message: str,
    *,
    author: str = "Alice",
    timestamp: Optional[int] = None,
) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    _git(repo, "add", rel_path)
    env = {"GIT_AUTHOR_NAME": author}
    if timestamp is not None:
        env["GIT_AUTHOR_DATE"] = f"{timestamp} +0000"
        env["GIT_COMMITTER_DATE"] = f"{timestamp} +0000"
    _git(repo, "commit", "-m", message, env=env)
    return _git(repo, "rev-parse", "HEAD")


def _setup_minimal_pipeline(repo: Path) -> Path:
    cfg = {
        "name": "vllm_ci",
        "job_dirs": [".buildkite/test_areas"],
        "registries": "public.ecr.aws/q9t5s3a7",
        "repositories": {
            "main": "vllm-ci-postmerge-repo",
            "premerge": "vllm-ci-test-repo",
        },
        "run_all_patterns": ["setup.py"],
        "amd_run_all_patterns": ["csrc/"],
    }
    cfg_path = repo / ".buildkite" / "ci_config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(yaml.safe_dump(cfg))

    steps_doc = {
        "group": "Core Tests",
        "steps": [
            {
                "label": ":docker: build image",
                "key": "image-build",
                "device": "cpu",
                "commands": ["echo build"],
            },
            {
                "label": "Attention Tests",
                "key": "attention-tests",
                "depends_on": ["image-build"],
                "source_file_dependencies": ["vllm/attention/"],
                "commands": ["pytest tests/attention"],
                "mirror": {
                    "amd": {
                        "device": "mi325_1",
                        "commands": ["pytest tests/attention"],
                    }
                },
            },
            {
                "label": "LoRA Tests",
                "key": "lora-tests",
                "depends_on": ["image-build"],
                "source_file_dependencies": ["vllm/lora/"],
                "commands": ["pytest tests/lora"],
                "mirror": {
                    "amd": {
                        "device": "mi325_1",
                        "commands": ["pytest tests/lora"],
                    }
                },
            },
            {
                "label": ":docker: build amd image",
                "key": "image-build-amd",
                "device": "amd_cpu",
                "commands": ["echo build amd"],
            },
        ],
    }
    steps_path = repo / ".buildkite" / "test_areas" / "core.yaml"
    steps_path.parent.mkdir(parents=True, exist_ok=True)
    steps_path.write_text(yaml.safe_dump(steps_doc))
    return cfg_path


@pytest.fixture(autouse=True)
def _reset_global_config(monkeypatch):
    monkeypatch.setattr(global_config_mod, "config", None)
    for var in (
        main_batch.MAIN_BATCH_ENV_VAR,
        main_batch.MAIN_BATCH_BASE_ENV_VAR,
        main_batch.MAIN_BATCH_BUCKET_ENV_VAR,
        main_batch.MAIN_BATCH_URL_ENV_VAR,
        main_batch.MAIN_BATCH_WINDOW_MINUTES_ENV_VAR,
        main_batch.MAIN_BATCH_MAX_COMMITS_ENV_VAR,
        "BUILDKITE_JOB_ID",
        "BUILDKITE_REPO",
        "BUILDKITE_SOURCE",
        "BUILDKITE_TRIGGERED_FROM_BUILD_ID",
        "RUN_ALL",
        "NIGHTLY",
        "TORCH_NIGHTLY",
        "AITER_NIGHTLY",
        "ROCM_TOT",
        "VLLM_CI_ONLY_STEP_KEYS",
        "VLLM_CI_IMAGES_STEP",
        "VLLM_CI_EARLY_IMAGE_UPLOAD",
    ):
        monkeypatch.delenv(var, raising=False)


# ---- unit tests ------------------------------------------------------------


@pytest.mark.parametrize(
    "subject, expected",
    [
        ("[Attention] Fix MLA stride (#74123)", 74123),
        ("[Bugfix] Backport fix (#65131) (#65159)", 65159),
        ("Merge pull request #74200 from alice/fix", 74200),
        ("chore: direct push without PR", None),
        ("", None),
    ],
)
def test_parse_pr_number(subject, expected):
    assert main_batch.parse_pr_number(subject) == expected


def test_is_active_gates_on_main_non_pr_non_full(monkeypatch):
    assert not main_batch.is_active(branch="main", pull_request="false")
    monkeypatch.setenv(main_batch.MAIN_BATCH_ENV_VAR, "1")
    assert main_batch.is_active(branch="main", pull_request="false")
    assert main_batch.is_active(branch="main", pull_request=None)
    assert not main_batch.is_active(branch="feature", pull_request="false")
    assert not main_batch.is_active(branch="main", pull_request="12345")
    assert not main_batch.is_active(
        branch="main", pull_request="false", run_all_env=True
    )
    assert not main_batch.is_active(branch="main", pull_request="false", nightly="1")
    assert not main_batch.is_active(
        branch="main", pull_request="false", torch_nightly="1"
    )
    assert not main_batch.is_active(
        branch="main", pull_request="false", aiter_nightly="1"
    )
    assert not main_batch.is_active(branch="main", pull_request="false", rocm_tot="1")
    assert not main_batch.is_active(
        branch="main",
        pull_request="false",
        only_step_keys=frozenset({"attention-tests"}),
    )


def test_changed_files_include_both_sides_of_rename(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    _git(tmp_path, "config", "diff.renames", "true")
    base = _commit_file(tmp_path, "vllm/attention/old.py", "x = 1\n", "init")
    _git(tmp_path, "mv", "vllm/attention/old.py", "vllm/shared.py")
    _git(tmp_path, "commit", "-m", "Move helper out of attention")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(main_batch.MAIN_BATCH_BASE_ENV_VAR, base)

    expected = ["vllm/attention/old.py", "vllm/shared.py"]
    batch = main_batch.resolve_batch()
    assert batch["changed_files"] == expected
    for branch in ("main", "feature"):
        assert git_utils.get_list_file_diff(branch, base) == expected


def test_resolve_batch_explicit_base_and_empty(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    c0 = _commit_file(tmp_path, "README.md", "init\n", "init")
    c1 = _commit_file(
        tmp_path,
        "vllm/attention/mla.py",
        "x = 1\n",
        "[Attention] Fix MLA (#70001)",
        author="Alice",
    )
    c2 = _commit_file(
        tmp_path,
        "docs/guide.md",
        "doc\n",
        "[Docs] Update guide (#70002)",
        author="Bob",
    )
    c3 = _commit_file(
        tmp_path,
        "vllm/lora/mgr.py",
        "y = 2\n",
        "[LoRA] Add helper (#70003)",
        author="Carol",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(main_batch.MAIN_BATCH_BASE_ENV_VAR, c0)
    batch = main_batch.resolve_batch(c3)
    assert batch["base_commit"] == c0
    assert batch["head_commit"] == c3
    assert batch["base_source"] == "env"
    assert batch["empty"] is False
    assert batch["should_advance_cursor"] is False
    assert [c["sha"] for c in batch["commits"]] == [c1, c2, c3]
    assert [c["pr_number"] for c in batch["commits"]] == [70001, 70002, 70003]
    assert [c["docs_only"] for c in batch["commits"]] == [False, True, False]
    assert batch["changed_files"] == [
        "docs/guide.md",
        "vllm/attention/mla.py",
        "vllm/lora/mgr.py",
    ]

    # Empty batch when base == head
    monkeypatch.setenv(main_batch.MAIN_BATCH_BASE_ENV_VAR, c3)
    empty = main_batch.resolve_batch(c3)
    assert empty["empty"] is True
    assert empty["commits"] == []
    assert empty["changed_files"] == []


def test_resolve_batch_rejects_non_ancestor_explicit_base(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    c0 = _commit_file(tmp_path, "a.py", "1\n", "base")
    _git(tmp_path, "checkout", "-b", "other")
    other = _commit_file(tmp_path, "b.py", "2\n", "other")
    _git(tmp_path, "checkout", "main")
    c1 = _commit_file(tmp_path, "c.py", "3\n", "main")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(main_batch.MAIN_BATCH_BASE_ENV_VAR, other)
    with pytest.raises(ValueError, match="not an ancestor"):
        main_batch.resolve_batch(c1)
    assert c0


def test_resolve_batch_s3_pointer_and_trust_rules(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    c0 = _commit_file(tmp_path, "a.py", "1\n", "base")
    c1 = _commit_file(tmp_path, "vllm/attention/a.py", "2\n", "feat (#101)")
    c2 = _commit_file(tmp_path, "vllm/lora/b.py", "3\n", "feat (#102)")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BUILDKITE_BRANCH", "main")
    monkeypatch.setenv("BUILDKITE_PULL_REQUEST", "false")
    monkeypatch.setenv("BUILDKITE_REPO", "https://github.com/vllm-project/vllm.git")

    ptr = {"commit": c0, "build_number": "999", "build_url": "https://bk/999"}
    batch = main_batch.resolve_batch(c2, pointer_fetcher=lambda: ptr)
    assert batch["base_source"] == "s3_pointer"
    assert batch["previous_build_number"] == "999"
    assert batch["should_advance_cursor"] is True
    assert [c["sha"] for c in batch["commits"]] == [c1, c2]

    # Pointer already at HEAD -> empty batch
    same = main_batch.resolve_batch(
        c2, pointer_fetcher=lambda: {"commit": c2, "build_number": "1000"}
    )
    assert same["empty"] is True
    assert same["should_advance_cursor"] is False

    # Pointer ahead of HEAD (retrying old build) -> HEAD~1 without moving cursor
    old = main_batch.resolve_batch(
        c1, pointer_fetcher=lambda: {"commit": c2, "build_number": "1000"}
    )
    assert old["base_source"] == "already_covered_fallback"
    assert old["base_commit"] == c0
    assert old["should_advance_cursor"] is False

    # Untrusted fork repo must not advance cursor
    monkeypatch.setenv("BUILDKITE_REPO", "https://github.com/someone/vllm.git")
    fork_batch = main_batch.resolve_batch(c2, pointer_fetcher=lambda: ptr)
    assert fork_batch["should_advance_cursor"] is False


def test_resolve_batch_window_fallback_and_parent_floor(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    now = 1_800_000_000
    _commit_file(tmp_path, "a.py", "0\n", "old0", timestamp=now - 7200)
    c1 = _commit_file(tmp_path, "a.py", "1\n", "old1", timestamp=now - 5400)
    c2 = _commit_file(tmp_path, "a.py", "2\n", "recent1 (#201)", timestamp=now - 1800)
    c3 = _commit_file(tmp_path, "a.py", "3\n", "recent2 (#202)", timestamp=now - 300)

    monkeypatch.chdir(tmp_path)
    batch = main_batch.resolve_batch(c3, now_ts=now, pointer_fetcher=lambda: None)
    assert batch["base_source"] == "window_fallback"
    assert batch["base_commit"] == c1
    assert [c["sha"] for c in batch["commits"]] == [c2, c3]

    # When all commits are older than window, fall back to HEAD~1 (floor)
    late = main_batch.resolve_batch(c3, now_ts=now + 7200, pointer_fetcher=lambda: None)
    assert late["base_source"] == "parent_fallback"
    assert late["base_commit"] == c2
    assert [c["sha"] for c in late["commits"]] == [c3]


def test_resolve_batch_deepens_shallow_clone(tmp_path, monkeypatch):
    upstream = tmp_path / "upstream"
    _init_repo(upstream)
    c0 = _commit_file(upstream, "a.py", "0\n", "c0")
    c1 = _commit_file(upstream, "a.py", "1\n", "c1 (#1)")
    c2 = _commit_file(upstream, "a.py", "2\n", "c2 (#2)")
    c3 = _commit_file(upstream, "a.py", "3\n", "c3 (#3)")

    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{upstream}", str(shallow)],
        check=True,
        capture_output=True,
    )
    monkeypatch.chdir(shallow)
    batch = main_batch.resolve_batch(
        c3, pointer_fetcher=lambda: {"commit": c0, "build_number": "42"}
    )
    assert batch["base_source"] == "s3_pointer"
    assert [c["sha"] for c in batch["commits"]] == [c1, c2, c3]


def test_resolve_batch_overflow_sets_run_all(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    c0 = _commit_file(tmp_path, "a.py", "0\n", "c0")
    _commit_file(tmp_path, "a.py", "1\n", "c1 (#1)")
    _commit_file(tmp_path, "a.py", "2\n", "c2 (#2)")
    c3 = _commit_file(tmp_path, "a.py", "3\n", "c3 (#3)")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(main_batch.MAIN_BATCH_BASE_ENV_VAR, c0)
    monkeypatch.setenv(main_batch.MAIN_BATCH_MAX_COMMITS_ENV_VAR, "2")
    batch = main_batch.resolve_batch(c3)
    assert batch["overflow_run_all"] is True
    assert len(batch["commits"]) == 3


def test_build_attribution_and_annotation_mixed_selector_and_amd():
    batch = {
        "base_commit": "0" * 40,
        "head_commit": "3" * 40,
        "base_source": "s3_pointer",
        "previous_build_number": "500",
        "previous_build_url": "https://buildkite.com/vllm/ci/builds/500",
        "overflow_run_all": False,
        "max_commits": 100,
        "commits": [
            {
                "sha": "1" * 40,
                "short_sha": "1" * 12,
                "parent": "0" * 40,
                "pr_number": 74001,
                "subject": "[Attention] Fix MLA (#74001)",
                "author": "Alice",
                "changed_files": ["vllm/attention/mla.py"],
                "docs_only": False,
            },
            {
                "sha": "2" * 40,
                "short_sha": "2" * 12,
                "parent": "1" * 40,
                "pr_number": 74002,
                "subject": "[Docs] Typo (#74002)",
                "author": "Bob",
                "changed_files": ["docs/index.md"],
                "docs_only": True,
            },
            {
                "sha": "3" * 40,
                "short_sha": "3" * 12,
                "parent": "2" * 40,
                "pr_number": 74003,
                "subject": "[LoRA] Fix attention hook (#74003)",
                "author": "Carol",
                "changed_files": ["vllm/lora/mgr.py", "vllm/attention/sel.py"],
                "docs_only": False,
            },
        ],
    }
    selector_record = {
        "applied": True,
        "amd_applied": False,
        "selector": {
            "commits": [
                {
                    "sha": "1" * 40,
                    "omit": False,
                    "keys": ["attention-tests", "image-build"],
                    "changed_keys": [],
                },
                {
                    "sha": "2" * 40,
                    "docs_only": True,
                    "omit": False,
                    "keys": [],
                    "changed_keys": [],
                },
                {
                    "sha": "3" * 40,
                    "omit": False,
                    "keys": ["attention-tests", "lora-tests", "image-build"],
                    "changed_keys": [],
                },
            ]
        },
    }
    per_commit_legacy = {
        "1" * 40: {
            "run_all": False,
            "cuda_only_run_all": False,
            "amd_run_all_reason": None,
            "direct_keys": ["attention-tests", "amd-attention-tests"],
        },
        "2" * 40: {
            "run_all": False,
            "cuda_only_run_all": False,
            "amd_run_all_reason": None,
            "direct_keys": [],
        },
        "3" * 40: {
            "run_all": False,
            "cuda_only_run_all": False,
            "amd_run_all_reason": None,
            "direct_keys": [
                "attention-tests",
                "lora-tests",
                "amd-attention-tests",
                "amd-lora-tests",
            ],
        },
    }
    scheduled = [
        "image-build",
        "image-build-amd",
        "attention-tests",
        "lora-tests",
        "amd-attention-tests",
        "amd-lora-tests",
    ]
    amd_keys = frozenset({"image-build-amd", "amd-attention-tests", "amd-lora-tests"})
    deps = {
        "attention-tests": ["image-build"],
        "lora-tests": ["image-build"],
        "amd-attention-tests": ["image-build-amd"],
        "amd-lora-tests": ["image-build-amd"],
    }

    attr = main_batch.build_attribution(
        batch,
        pipeline="vllm_ci",
        scheduled_keys=scheduled,
        selector_record=selector_record,
        per_commit_legacy=per_commit_legacy,
        amd_keys=amd_keys,
        dependencies_by_key=deps,
    )
    assert [
        c["pr_number"] for c in attr["step_attribution"]["attention-tests"]["direct"]
    ] == [
        74001,
        74003,
    ]
    assert [
        c["pr_number"] for c in attr["step_attribution"]["lora-tests"]["direct"]
    ] == [74003]
    assert [
        c["pr_number"]
        for c in attr["step_attribution"]["amd-attention-tests"]["direct"]
    ] == [74001, 74003]
    assert [
        c["pr_number"] for c in attr["step_attribution"]["amd-lora-tests"]["direct"]
    ] == [74003]
    assert attr["step_attribution"]["image-build"]["always_run"] is True
    assert attr["step_attribution"]["image-build"]["prerequisite_for"] == [
        "attention-tests",
        "lora-tests",
    ]

    md = main_batch.format_annotation(attr)
    assert "3 commits" in md
    assert "[#74001](https://github.com/vllm-project/vllm/pull/74001)" in md
    assert "_docs-only_" in md
    assert "`attention-tests`" in md
    assert "`lora-tests`" in md
    # Floor steps omitted from the per-step PR attribution table
    assert "| `image-build` |" not in md
    assert "Since build [#500](https://buildkite.com/vllm/ci/builds/500)" in md


# ---- end-to-end PipelineGenerator tests ------------------------------------


def test_pipeline_generator_main_batch_end_to_end(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    cfg_path = _setup_minimal_pipeline(tmp_path)
    _git(tmp_path, "add", ".buildkite")
    _git(tmp_path, "commit", "-m", "add pipeline config")
    c0 = _git(tmp_path, "rev-parse", "HEAD")

    c1 = _commit_file(
        tmp_path, "vllm/attention/mla.py", "a = 1\n", "[Attention] MLA (#80001)"
    )
    c2 = _commit_file(tmp_path, "docs/foo.md", "doc\n", "[Docs] Doc update (#80002)")
    c3 = _commit_file(
        tmp_path, "vllm/lora/mgr.py", "b = 2\n", "[LoRA] Manager (#80003)"
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BUILDKITE_BRANCH", "main")
    monkeypatch.setenv("BUILDKITE_COMMIT", c3)
    monkeypatch.setenv("BUILDKITE_PULL_REQUEST", "false")
    monkeypatch.setenv("BUILDKITE_REPO", "https://github.com/vllm-project/vllm.git")
    monkeypatch.setenv(main_batch.MAIN_BATCH_ENV_VAR, "1")
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "on")
    monkeypatch.setenv("VLLM_CI_EARLY_IMAGE_UPLOAD", "0")

    seen_selector_calls = []

    def fake_run_selector(**kw):
        seen_selector_calls.append(kw)
        return {
            "emission": {
                "omit": False,
                "reason": "",
                "keys": ["attention-tests", "image-build", "lora-tests"],
                "changed_keys": [],
                "commits": [
                    {
                        "sha": c1,
                        "omit": False,
                        "keys": ["attention-tests", "image-build"],
                        "changed_keys": [],
                    },
                    {
                        "sha": c2,
                        "docs_only": True,
                        "omit": False,
                        "keys": [],
                        "changed_keys": [],
                    },
                    {
                        "sha": c3,
                        "omit": False,
                        "keys": ["lora-tests", "image-build"],
                        "changed_keys": [],
                    },
                ],
            },
            "records": {"fnrec": {"commit": c0}},
            "log": "",
            "ci_infra_commit": "d" * 40,
            "explain": {"version": 1, "batch": True, "commits": {}},
        }

    out_path = tmp_path / ".buildkite" / "pipeline.yaml"
    annotations = []
    with patch.object(
        main_batch, "fetch_pointer", return_value={"commit": c0, "build_number": "777"}
    ), patch.object(
        selector_gate, "run_ci_select", side_effect=fake_run_selector
    ), patch.object(
        buildkite_step, "get_ecr_cache_registry", return_value=("from:tag", "to:tag")
    ), patch.object(
        main_batch,
        "_annotate",
        side_effect=lambda text, style="info": annotations.append(text),
    ), patch.object(selector_gate, "annotate"):
        gen = pg_mod.PipelineGenerator(str(cfg_path), str(out_path))
        gen.generate()

    # Selector ran in batch mode over c0..c3
    assert len(seen_selector_calls) == 1
    assert seen_selector_calls[0]["batch"] is True
    assert seen_selector_calls[0]["base"] == c0
    assert seen_selector_calls[0]["head"] == c3

    # Generated pipeline schedules union of tests + cursor update step
    pipeline = yaml.safe_load(out_path.read_text())
    keys = {
        step["key"]
        for group in pipeline["steps"]
        for step in group.get("steps", [])
        if "key" in step
    }
    assert {
        "image-build",
        "attention-tests",
        "lora-tests",
        main_batch.CURSOR_STEP_KEY,
    } <= keys

    # Cursor step runs on small_cpu_queue_postmerge with concurrency=1
    cursor_step = next(
        step
        for group in pipeline["steps"]
        for step in group.get("steps", [])
        if step.get("key") == main_batch.CURSOR_STEP_KEY
    )
    assert cursor_step["agents"]["queue"] == AgentQueue.SMALL_CPU_POSTMERGE.value
    assert cursor_step["concurrency"] == 1
    assert cursor_step["soft_fail"] is True

    # Attribution artifact written with per-PR mapping
    attr_path = tmp_path / ".buildkite" / main_batch.ATTRIBUTION_FILE
    attr = json.loads(attr_path.read_text())
    assert attr["commit_count"] == 3
    assert [
        c["pr_number"] for c in attr["step_attribution"]["attention-tests"]["direct"]
    ] == [80001]
    assert [
        c["pr_number"] for c in attr["step_attribution"]["lora-tests"]["direct"]
    ] == [80003]
    assert len(annotations) == 1
    assert "#80001" in annotations[0] and "#80003" in annotations[0]


def test_pipeline_generator_empty_batch_skips_images_and_ci(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    cfg_path = _setup_minimal_pipeline(tmp_path)
    _git(tmp_path, "add", ".buildkite")
    _git(tmp_path, "commit", "-m", "init")
    c0 = _git(tmp_path, "rev-parse", "HEAD")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BUILDKITE_BRANCH", "main")
    monkeypatch.setenv("BUILDKITE_COMMIT", c0)
    monkeypatch.setenv("BUILDKITE_PULL_REQUEST", "false")
    monkeypatch.setenv(main_batch.MAIN_BATCH_ENV_VAR, "1")

    out_path = tmp_path / ".buildkite" / "pipeline.yaml"
    annotations = []
    with patch.object(
        main_batch, "fetch_pointer", return_value={"commit": c0, "build_number": "888"}
    ), patch.object(
        main_batch,
        "_annotate",
        side_effect=lambda text, style="info": annotations.append(text),
    ), patch.object(pg_mod, "_set_meta_data") as set_meta:
        gen = pg_mod.PipelineGenerator(str(cfg_path), str(out_path))
        gen.generate_images_only()
        set_meta.assert_called_once_with(pg_mod.EARLY_IMAGES_META_KEY, "")
        gen.generate()

    assert (tmp_path / ".buildkite" / ".docs_only").exists()
    assert not out_path.exists()
    assert any("no new commits" in a for a in annotations)


def test_pipeline_generator_docs_only_batch_advances_cursor_only(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    cfg_path = _setup_minimal_pipeline(tmp_path)
    _git(tmp_path, "add", ".buildkite")
    _git(tmp_path, "commit", "-m", "init")
    c0 = _git(tmp_path, "rev-parse", "HEAD")
    c1 = _commit_file(tmp_path, "docs/a.md", "hi\n", "[Docs] A (#81001)")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BUILDKITE_BRANCH", "main")
    monkeypatch.setenv("BUILDKITE_COMMIT", c1)
    monkeypatch.setenv("BUILDKITE_PULL_REQUEST", "false")
    monkeypatch.setenv("BUILDKITE_JOB_ID", "job-123")
    monkeypatch.setenv("BUILDKITE_REPO", "https://github.com/vllm-project/vllm.git")
    monkeypatch.setenv(main_batch.MAIN_BATCH_ENV_VAR, "1")

    out_path = tmp_path / ".buildkite" / "pipeline.yaml"
    with patch.object(
        main_batch, "fetch_pointer", return_value={"commit": c0, "build_number": "888"}
    ), patch.object(main_batch, "_annotate"):
        gen = pg_mod.PipelineGenerator(str(cfg_path), str(out_path))
        gen.generate()

    assert out_path.exists()
    assert not (tmp_path / ".buildkite" / ".docs_only").exists()
    pipeline = yaml.safe_load(out_path.read_text())
    keys = [
        step["key"] for group in pipeline["steps"] for step in group.get("steps", [])
    ]
    assert keys == [main_batch.CURSOR_STEP_KEY]


def test_cursor_updater_script_monotonic_advance(tmp_path):
    """Execute the real packed cursor-updater script with a stubbed `aws` CLI."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    c0 = _commit_file(repo, "a.py", "0\n", "c0")
    c1 = _commit_file(repo, "a.py", "1\n", "c1")
    c2 = _commit_file(repo, "a.py", "2\n", "c2")

    s3_dir = tmp_path / "s3"
    s3_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws_stub = bin_dir / "aws"
    aws_stub.write_text(
        f"""#!/usr/bin/env python3
import pathlib, shutil, sys
args = [a for a in sys.argv[1:] if not a.startswith("--") and a not in ("application/json", "no-cache")]
# expect: s3 cp SRC DST
assert args[0] == "s3" and args[1] == "cp", args
src, dst = args[2], args[3]
root = pathlib.Path({str(s3_dir)!r})
def to_local(uri):
    return root / uri.removeprefix("s3://")
if dst == "-":
    p = to_local(src)
    if not p.exists():
        sys.exit(1)
    sys.stdout.write(p.read_text())
else:
    p = to_local(dst)
    p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, p)
"""
    )
    aws_stub.chmod(0o755)

    def run_cursor(head_sha: str, base_sha: str, build_num: str) -> str:
        step = main_batch.cursor_update_step(
            {
                "head_commit": head_sha,
                "base_commit": base_sha,
                "commits": [{"sha": head_sha}],
            }
        )
        env = {
            **os.environ,
            **step.env,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "BUILDKITE_BUILD_NUMBER": build_num,
            "BUILDKITE_BUILD_URL": f"https://bk/{build_num}",
        }
        proc = subprocess.run(
            step.commands[0],
            shell=True,
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout

    latest = s3_dir / "vllm-ci-selector" / "ci" / "main-batch" / "latest.json"

    # 1. First write when no cursor exists
    out1 = run_cursor(c1, c0, "101")
    assert "Updated main-batch cursor" in out1
    assert json.loads(latest.read_text())["commit"] == c1

    # 2. Monotonic forward advance c1 -> c2
    out2 = run_cursor(c2, c1, "102")
    assert "Updated main-batch cursor" in out2
    assert json.loads(latest.read_text())["commit"] == c2

    # 3. Retrying older build c1 must NOT rewind c2 -> c1
    out3 = run_cursor(c1, c0, "101")
    assert "refusing to rewind" in out3
    assert json.loads(latest.read_text())["commit"] == c2

    # 4. Same commit c2 is a clean no-op
    out4 = run_cursor(c2, c1, "102")
    assert "already at" in out4
    assert json.loads(latest.read_text())["commit"] == c2

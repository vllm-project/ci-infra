import json
import subprocess

import pytest

import buildkite_step
import reuse_gate
from buildkite_step import BuildkiteCommandStep, BuildkiteGroupStep
from global_config import _matches_run_all_patterns


def _job(key, state="passed", total=None, retried=False, soft=False, url=None):
    return {
        "type": "script",
        "step_key": key,
        "state": state,
        "parallel_group_total": total,
        "retried": retried,
        "soft_failed": soft,
        "web_url": url or f"https://bk/{key}",
    }


def _config(**overrides):
    config = {
        "pull_request": "123",
        "branch": "someone:feature",
        "commit": "cur",
        "nightly": "0",
        "torch_nightly": "0",
        "aiter_nightly": "0",
        "rocm_tot": "0",
        "run_all": False,
        "only_step_keys": None,
        "run_all_patterns": [r"setup\.py"],
        "run_all_exclude_patterns": [],
        "amd_run_all_patterns": [r"docker/Dockerfile\.rocm"],
        "amd_run_all_exclude_patterns": [],
    }
    config.update(overrides)
    return config


@pytest.mark.parametrize(
    "value, expected",
    [(None, "shadow"), ("on", "on"), ("ON ", "on"), ("off", ""), ("typo", "shadow")],
)
def test_mode(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv(reuse_gate.REUSE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(reuse_gate.REUSE_ENV_VAR, value)
    assert reuse_gate.mode() == expected


@pytest.mark.parametrize(
    "overrides, labels, reason",
    [
        ({}, [], None),
        ({"pull_request": "false"}, [], "not a pull request build"),
        ({}, ["ci-no-reuse"], "PR label ci-no-reuse"),
        ({"nightly": "1"}, [], "nightly build"),
        ({"rocm_tot": "1"}, [], "rocm_tot build"),
        ({"run_all": True}, [], "run-all build"),
        ({"only_step_keys": frozenset({"a"})}, [], "VLLM_CI_ONLY_STEP_KEYS"),
    ],
)
def test_skip_reason(overrides, labels, reason):
    got = reuse_gate.skip_reason(_config(**overrides), labels)
    if reason is None:
        assert got is None
    else:
        assert reason in got


def test_previous_build_is_the_prs_newest_earlier_build():
    builds = [
        {"number": 12, "commit": "c12", "pull_request": {"id": "123"}},  # this build
        {"number": 11, "commit": "c11", "pull_request": {"id": "999"}},  # other PR
        {"number": 10, "commit": "c10", "pull_request": {"id": "123"}},
        {"number": 7, "commit": "c7", "pull_request": {"id": "123"}},
        {"number": 9, "commit": "c9", "pull_request": None},
    ]
    assert reuse_gate.previous_build(builds, "123", 12)["number"] == 10
    assert reuse_gate.previous_build(builds, "123", 7) is None


def test_passed_steps_needs_every_shard_and_last_attempt():
    build = {
        "number": 10,
        "jobs": [
            _job("one"),
            # Retried then passed: the retried attempt is ignored.
            _job("flaky", state="failed", retried=True),
            _job("flaky"),
            # Two of three shards: a shard is missing (e.g. canceled before upload).
            _job("sharded", total=3),
            _job("sharded", total=3),
            _job("all-shards", total=2),
            _job("all-shards", total=2),
            _job("one-shard-failed", total=2),
            _job("one-shard-failed", state="failed", total=2),
            _job("soft", soft=True),
            _job("canceled", state="canceled"),
            {"type": "waiter"},
            {"type": "manual", "step_key": "block"},
        ],
    }
    assert set(reuse_gate.passed_steps(build)) == {"one", "flaky", "all-shards"}
    assert reuse_gate.passed_steps(build)["one"] == {
        "build": 10,
        "url": "https://bk/one",
    }


def test_passed_steps_carries_over_what_the_previous_build_reused():
    inherited = {
        "old": {"build": 8, "url": "u8"},
        "ran-again": {"build": 8, "url": "u"},
    }
    build = {
        "number": 10,
        "meta_data": {reuse_gate.META_DATA_KEY: json.dumps(inherited)},
        "jobs": [_job("ran-again", state="failed")],
    }
    # A step that ran there counts by its own result, not the carried one.
    assert reuse_gate.passed_steps(build) == {"old": {"build": 8, "url": "u8"}}


@pytest.mark.parametrize("raw", ["not json", "[1]", json.dumps({"k": {"build": "x"}})])
def test_passed_steps_ignores_bad_meta_data(raw):
    build = {"number": 1, "meta_data": {reuse_gate.META_DATA_KEY: raw}, "jobs": []}
    assert reuse_gate.passed_steps(build) == {}


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def _commit(repo, files, message):
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _commit(tmp_path, {"vllm/a.py": "a0", "vllm/b.py": "b0", "vllm/c.py": "c0"}, "base")
    return tmp_path


def test_pr_own_files_drops_what_only_main_changed(repo):
    _git(repo, "checkout", "-q", "-b", "pr")
    prev = _commit(repo, {"vllm/a.py": "a1"}, "pr 1")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, {"vllm/b.py": "b-main", "vllm/c.py": "c-main"}, "main moves")
    _git(repo, "checkout", "-q", "pr")
    _git(repo, "merge", "-q", "--no-edit", "main")
    # The PR also edits c.py, which main changed too: it stays.
    cur = _commit(repo, {"vllm/c.py": "c-pr"}, "pr 2")

    def run_git(args):
        return _git(repo, *args)

    assert reuse_gate.pr_own_files(run_git, prev, cur, "main") == ["vllm/c.py"]
    assert reuse_gate.pr_own_files(run_git, prev, prev, "main") == []


def test_pr_own_files_same_base_is_the_plain_diff(repo):
    _git(repo, "checkout", "-q", "-b", "pr")
    prev = _commit(repo, {"vllm/a.py": "a1"}, "pr 1")
    cur = _commit(repo, {"vllm/b.py": "b1"}, "pr 2")
    files = reuse_gate.pr_own_files(lambda a: _git(repo, *a), prev, cur, "main")
    assert files == ["vllm/b.py"]


@pytest.mark.parametrize(
    "files, reason",
    [
        (["vllm/x.py"], None),
        ([".buildkite/test_areas/x.yaml"], "infrastructure"),
        (["requirements/cuda.txt"], "infrastructure"),
        (["csrc/ops.cu"], "infrastructure"),
        (["setup.py"], "infrastructure"),
        (["docker/Dockerfile.rocm"], "infrastructure"),
        (["tools/vllm-rocm/therock_wheels.py"], "infrastructure"),
    ],
)
def test_run_all_reason(files, reason):
    got = reuse_gate.run_all_reason(files, _config(), _matches_run_all_patterns)
    assert (got is None) if reason is None else (reason in got)


def test_run_all_reason_uses_the_pipeline_patterns():
    config = _config(run_all_patterns=[r"vllm/envs\.py"])
    got = reuse_gate.run_all_reason(["vllm/envs.py"], config, _matches_run_all_patterns)
    assert "run_all_patterns" in got


def test_reusable():
    passed = {
        k: {"build": 10, "url": k} for k in ("a", "b", "nodeps", "image-build", "x")
    }
    deps = {
        "a": ["vllm/a/"],
        "b": ["vllm/b/"],
        "nodeps": None,
        "image-build": ["vllm/"],
    }
    match = buildkite_step._source_file_dependencies_match
    candidates = ["a", "b", "nodeps", "image-build", "x", "never-passed"]

    got = reuse_gate.reusable(candidates, deps, passed, ["vllm/a/f.py"], match)
    # a: affected; nodeps: no rules, so any change runs it; image-build: never;
    # x: no rules known for the key; never-passed: did not pass.
    assert set(got) == {"b"}

    got = reuse_gate.reusable(candidates, deps, passed, [], match)
    assert set(got) == {"a", "b", "nodeps"}


class _Fakes:
    def __init__(self, builds, files="", token="t"):
        self.builds = builds
        self.files = files
        self.token = token
        self.git_calls = []

    def fetch(self, token, branch):
        assert token == "t" and branch == "someone:feature"
        return self.builds

    def git(self, args):
        self.git_calls.append(args)
        if args[0] == "merge-base":
            return "base\n"
        if args[0] == "diff":
            return self.files
        return ""


def _decide(fakes, config=None, labels=(), candidates=("a", "b")):
    return reuse_gate.decide(
        config or _config(),
        labels,
        list(candidates),
        {"a": ["vllm/a/"], "b": ["vllm/b/"]},
        buildkite_step._source_file_dependencies_match,
        _matches_run_all_patterns,
        fetch_builds=fakes.fetch,
        token_reader=lambda: fakes.token,
        run_git=fakes.git,
    )


PREV = {
    "number": 10,
    "commit": "prev",
    "pull_request": {"id": "123"},
    "jobs": [_job("a"), _job("b")],
}


def test_decide_reuses_unaffected_passed_steps(monkeypatch):
    monkeypatch.setenv("BUILDKITE_BUILD_NUMBER", "12")
    monkeypatch.setenv(reuse_gate.REUSE_ENV_VAR, "on")
    fakes = _Fakes([PREV], files="vllm/a/x.py\n")
    record = _decide(fakes)
    assert record["mode"] == "on"
    assert record["previous"] == {"build": 10, "commit": "prev"}
    assert record["files"] == ["vllm/a/x.py"]
    assert set(record["reused"]) == {"b"}
    # The previous commit is checked for (and fetched when missing) first.
    assert fakes.git_calls[0] == ["cat-file", "-e", "prev^{commit}"]


@pytest.mark.parametrize(
    "fakes, config, labels, reason",
    [
        (_Fakes([PREV], token=None), None, (), "no Buildkite API token"),
        (_Fakes([]), None, (), "no previous build"),
        (_Fakes([PREV], files="setup.py\n"), None, (), "infrastructure"),
        (_Fakes([PREV]), _config(pull_request="false"), (), "not a pull request"),
        (_Fakes([PREV]), None, ("ci-no-reuse",), "ci-no-reuse"),
    ],
)
def test_decide_reuses_nothing(monkeypatch, fakes, config, labels, reason):
    monkeypatch.setenv("BUILDKITE_BUILD_NUMBER", "12")
    record = _decide(fakes, config, labels)
    assert record["reused"] == {}
    assert reason in record["reason"]


def test_decide_never_raises(monkeypatch):
    monkeypatch.setenv("BUILDKITE_BUILD_NUMBER", "12")

    def broken(token, branch):
        raise RuntimeError("API down")

    record = reuse_gate.decide(
        _config(),
        [],
        ["a"],
        {"a": ["vllm/a/"]},
        buildkite_step._source_file_dependencies_match,
        _matches_run_all_patterns,
        fetch_builds=broken,
        token_reader=lambda: "t",
        run_git=lambda a: "",
    )
    assert record["reused"] == {}
    assert "API down" in record["reason"]


def _command(key, depends_on=None, deferred=False):
    return BuildkiteCommandStep(
        label=key, key=key, commands=["true"], depends_on=depends_on, deferred=deferred
    )


def test_apply_defers_reused_steps_but_keeps_what_running_steps_need():
    groups = [
        BuildkiteGroupStep(
            group="g",
            steps=[
                _command("image-build"),
                _command("reused", depends_on=["image-build"]),
                _command("needed-by-c"),
                _command("c", depends_on=["needed-by-c"]),
                _command("already-deferred", deferred=True),
            ],
        )
    ]
    reused = {k: {"build": 1} for k in ("reused", "needed-by-c", "already-deferred")}
    applied = reuse_gate.apply(groups, reused)
    assert applied == {"reused", "needed-by-c"}

    runnable, deferred = buildkite_step.split_deferred_steps(groups)
    run_keys = [s.key for g in runnable for s in g.steps]
    assert run_keys == ["image-build", "needed-by-c", "c"]
    assert [s.key for g in deferred for s in g.steps] == ["reused", "already-deferred"]


def test_annotation_lists_sources():
    record = {
        "mode": "on",
        "previous": {"build": 10},
        "files": ["vllm/a.py"],
        "reused": {"b": {"build": 9, "url": "https://bk/9#b"}},
    }
    text = reuse_gate.annotation(record, frozenset({"b"}))
    assert "[build #9](https://bk/9#b)" in text
    assert "ci-no-reuse" in text
    shadow = reuse_gate.annotation(dict(record, mode="shadow"), frozenset())
    assert "Shadow mode" in shadow
    assert "nothing reused (no Buildkite API token)" in reuse_gate.annotation(
        {"mode": "on", "reused": {}, "reason": "no Buildkite API token"}, frozenset()
    )


def test_publish_sets_meta_data_only_for_applied(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("BUILDKITE_JOB_ID", "job")
    monkeypatch.setattr(
        reuse_gate.subprocess, "run", lambda cmd, **kw: calls.append(cmd)
    )
    record = {
        "mode": "on",
        "previous": {"build": 10},
        "files": [],
        "reused": {
            "a": {"build": 10, "url": "u"},
            "b": {"build": 10, "url": "v"},
        },
    }
    reuse_gate.publish(record, frozenset({"a"}), str(tmp_path))
    meta = [c for c in calls if c[1] == "meta-data"]
    assert meta == [
        [
            "buildkite-agent",
            "meta-data",
            "set",
            reuse_gate.META_DATA_KEY,
            json.dumps({"a": {"build": 10, "url": "u"}}),
        ]
    ]
    saved = json.loads((tmp_path / "ci_reuse_decision.json").read_text())
    assert saved["applied"] == ["a"]


def test_a_reused_step_a_running_step_needs_is_not_recorded_as_reused(monkeypatch):
    """The record goes out after split_deferred_steps: a reused step pulled
    back in by a running step's depends_on ran here, so it is not reused."""
    import pipeline_generator

    monkeypatch.setenv(reuse_gate.REUSE_ENV_VAR, "on")
    monkeypatch.setattr(pipeline_generator, "get_global_config", lambda: {})
    record = {
        "mode": "on",
        "reused": {"needed-by-c": {"build": 1}, "reused": {"build": 1}},
    }
    monkeypatch.setattr(reuse_gate, "decide", lambda *args, **kwargs: record)
    groups = [
        BuildkiteGroupStep(
            group="g",
            steps=[
                _command("reused"),
                _command("needed-by-c"),
                _command("c", depends_on=["needed-by-c"]),
            ],
        )
    ]
    got, applied = pipeline_generator._reuse_passed_steps([], groups)
    assert got is record and applied == {"reused", "needed-by-c"}
    _, deferred = buildkite_step.split_deferred_steps(groups)
    assert applied & pipeline_generator._keys_of(deferred) == {"reused"}

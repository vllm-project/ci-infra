"""The selector gate: when the test selector may choose a PR build's steps,
what it records, and that it never makes a build fail."""

import gzip
import json
import os
import subprocess

import pytest
import yaml

import selector_gate
from constants import Platform

PR = {
    "name": "vllm_ci",
    "pull_request": "12345",
    "branch": "someone:feature",
    "nightly": "0",
    "run_all": False,
    "only_step_keys": None,
    "merge_base_commit": "a" * 40,
    "commit": "b" * 40,
    "list_file_diff": ["vllm/foo.py"],
}


def _emission(keys, omit=False, reason=""):
    return lambda **kw: {
        "emission": {"omit": omit, "reason": reason, "keys": keys},
        "records": {"fnrec": {"build": 1}},
        "log": "coverage: ...",
        "ci_infra_commit": "c" * 40,
        "explain": {"version": 1, "steps": {"vllm_ci:y": {"key": "y"}}},
    }


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "on")
    monkeypatch.delenv(selector_gate.SELECTOR_AMD_ENV_VAR, raising=False)


def test_on_unless_switched_off(monkeypatch):
    monkeypatch.delenv(selector_gate.SELECTOR_ENV_VAR)
    assert selector_gate.mode() == "on"
    # a typo must not quietly turn selection off
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "bogus")
    assert selector_gate.mode() == "on"
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "Shadow")
    assert selector_gate.mode() == "shadow"
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "OFF")
    assert selector_gate.mode() == ""


def test_amd_mode_defaults_to_shadow_and_follows_outer_gate(monkeypatch, caplog):
    assert selector_gate.amd_mode() == "shadow"
    assert selector_gate.amd_mode_warning() is None
    # a typo stays in shadow rather than quietly applying or silencing AMD,
    # and logs a clear warning
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "enabled")
    with caplog.at_level("WARNING", logger=selector_gate.__name__):
        assert selector_gate.amd_mode() == "shadow"
    assert any(
        selector_gate.SELECTOR_AMD_ENV_VAR in r.message and "enabled" in r.message
        for r in caplog.records
    )
    assert "enabled" in (selector_gate.amd_mode_warning() or "")
    # empty/whitespace values fall back to default shadow without warning
    caplog.clear()
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "  ")
    with caplog.at_level("WARNING", logger=selector_gate.__name__):
        assert selector_gate.amd_mode() == "shadow"
    assert not caplog.records
    assert selector_gate.amd_mode_warning() is None
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "ON")
    assert selector_gate.amd_mode() == "on"
    assert selector_gate.amd_mode_warning() is None
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "off")
    assert selector_gate.amd_mode() == ""
    assert selector_gate.amd_mode_warning() is None
    # global shadow caps AMD to shadow; global off turns AMD off too
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "shadow")
    assert selector_gate.amd_mode() == "shadow"
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "off")
    assert selector_gate.amd_mode() == ""


def test_mistyped_amd_mode_is_recorded_in_decision_json(monkeypatch, caplog):
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "enabled")
    with caplog.at_level("WARNING", logger=selector_gate.__name__):
        record = selector_gate.decide(PR, ["x"], _emission(["x"]))
    assert record["amd_mode"] == "shadow"
    assert record["amd_mode_warning"] is not None
    assert "enabled" in record["amd_mode_warning"]
    assert any("enabled" in r.message for r in caplog.records)


def test_a_pr_build_records_the_selectors_keys():
    record = selector_gate.decide(PR, ["x", "y", "z"], _emission(["y", "a"]))
    assert record["selector_keys"] == ["a", "y"]
    assert record["explain"]["steps"]["vllm_ci:y"]["key"] == "y"
    assert record["legacy_keys"] == ["x", "y", "z"]
    assert record["fallback"] is None and record["skipped"] is None
    assert record["base"] == PR["merge_base_commit"] and record["head"] == PR["commit"]
    assert record["records"] == {"fnrec": {"build": 1}}
    assert record["ci_infra_commit"] == "c" * 40


@pytest.mark.parametrize(
    "change, why",
    [
        ({"branch": "releases/v0.20"}, "release branch"),
        ({"nightly": "1"}, "nightly"),
        ({"aiter_nightly": "1"}, "AITER nightly"),
        ({"rocm_tot": "1"}, "ROCm tip-of-tree"),
        ({"run_all": True}, "run-all"),
        ({"only_step_keys": frozenset({"x"})}, "VLLM_CI_ONLY_STEP_KEYS"),
        ({"platform": Platform.AMD}, "AMD-only"),
    ],
)
def test_builds_that_keep_todays_rules(change, why):
    def boom(**kw):
        raise AssertionError("the selector must not run")

    record = selector_gate.decide({**PR, **change}, ["x"], boom)
    assert why in record["skipped"] and record["selector_keys"] is None


def test_a_cuda_only_build_is_still_selected():
    assert selector_gate.skip_reason({**PR, "platform": Platform.CUDA}) is None


def test_a_selector_failure_keeps_todays_rules():
    def boom(**kw):
        raise RuntimeError("clone failed")

    record = selector_gate.decide(PR, ["x"], boom)
    assert record["selector_keys"] is None
    assert "clone failed" in record["fallback"]


def test_the_selectors_own_refusal_keeps_todays_rules():
    record = selector_gate.decide(
        PR, ["x"], _emission([], omit=True, reason="run-all: rust")
    )
    assert record["selector_keys"] is None
    assert "run-all: rust" in record["fallback"]


def test_the_record_is_written_as_json(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")  # no buildkite-agent: the upload is skipped
    record = selector_gate.decide(PR, ["x"], _emission(["x"]))
    path = selector_gate.write_and_upload(record, str(tmp_path))
    assert os.path.basename(path) == selector_gate.DECISION_FILE
    assert json.load(open(path))["selector_keys"] == ["x"]


# ---- through the generator -------------------------------------------------

import buildkite_step  # noqa: E402
import pipeline_generator as pg  # noqa: E402
import unblock_jobs  # noqa: E402
from step import Step  # noqa: E402


def _steps():
    return [
        Step(label="Image", key="image-build", commands=["build"]),
        Step(
            label="A",
            key="test-a",
            depends_on=["image-build"],
            commands=["a"],
            source_file_dependencies=["vllm/"],
        ),
        Step(
            label="B",
            key="test-b",
            depends_on=["image-build"],
            commands=["b"],
            source_file_dependencies=["tests/b/"],
        ),
    ]


@pytest.fixture
def pr_config(fake_global_config, monkeypatch):
    fake_global_config.update(
        pull_request="123",
        merge_base_commit="a" * 40,
        commit="b" * 40,
        list_file_diff=["vllm/foo.py"],
    )
    monkeypatch.setattr(pg, "get_global_config", lambda: fake_global_config)
    return fake_global_config


def test_on_mode_hands_the_selectors_keys_to_the_generator(pr_config, monkeypatch):
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b"]))
    record = pg._selector_decision(_steps())
    assert record["applied"] is True
    assert pr_config.get("selector_step_keys") == frozenset({"test-b"})
    # today's rules: the image build always runs, and vllm/ matched test-a
    assert record["legacy_keys"] == ["image-build", "test-a"]
    selected, keys = pg.select_steps_and_dependencies(
        _steps(), pr_config.get("selector_step_keys")
    )
    assert keys == frozenset({"image-build", "test-b"}), "prerequisites come along"


def test_shadow_mode_records_but_changes_nothing(pr_config, monkeypatch):
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "shadow")
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b"]))
    record = pg._selector_decision(_steps())
    assert record["selector_keys"] == ["test-b"] and record["applied"] is False
    assert pr_config.get("selector_step_keys") is None


def test_an_unknown_key_keeps_todays_rules(pr_config, monkeypatch):
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b", "gone"]))
    record = pg._selector_decision(_steps())
    assert record["applied"] is False and "gone" in record["fallback"]
    assert pr_config.get("selector_step_keys") is None


def test_a_run_all_decline_runs_every_step(pr_config, monkeypatch):
    """The selector's fail-open means "run everything". Today's rules would
    run only test-a here (vllm/ matched), as vllm/ci #96609 ran 145 of ~360
    steps on a file no rule claimed."""
    monkeypatch.setattr(
        selector_gate,
        "run_ci_select",
        _emission([], omit=True, reason="run-all: fail-open: vllm/new.py is unclaimed"),
    )
    record = pg._selector_decision(_steps())
    assert record["applied"] is True and record["fallback"] is None
    assert record["selector_run_all"] == "fail-open: vllm/new.py is unclaimed"
    assert pr_config.get("selector_step_keys") == frozenset(
        {"image-build", "test-a", "test-b"}
    )


def test_a_run_all_decline_leaves_optional_and_amd_steps_alone(pr_config, monkeypatch):
    steps = _steps_with_mirrors() + [
        Step(label="Nightly", key="test-nightly", optional=True, commands=["n"]),
    ]
    monkeypatch.setattr(
        selector_gate,
        "run_ci_select",
        _emission([], omit=True, reason="run-all: fail-open: x"),
    )
    pg._selector_decision(steps)
    keys = pr_config.get("selector_step_keys")
    assert "test-nightly" not in keys, "optional stays optional"
    assert not {k for k in keys if k.startswith("amd-") or k == "native-amd"}, (
        "AMD keeps today's rules"
    )


def test_any_other_decline_still_keeps_todays_rules(pr_config, monkeypatch):
    monkeypatch.setattr(
        selector_gate,
        "run_ci_select",
        _emission(
            [], omit=True, reason="nothing selected; refusing to emit an empty list"
        ),
    )
    record = pg._selector_decision(_steps())
    assert record["applied"] is False and record["fallback"]
    assert pr_config.get("selector_step_keys") is None


def test_a_run_all_decline_in_shadow_changes_nothing(pr_config, monkeypatch):
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "shadow")
    monkeypatch.setattr(
        selector_gate, "run_ci_select", _emission([], omit=True, reason="run-all: x")
    )
    record = pg._selector_decision(_steps())
    assert record["applied"] is False
    assert pr_config.get("selector_step_keys") is None


def test_the_gate_is_inert_when_off(pr_config, monkeypatch):
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "off")
    assert pg._selector_decision(_steps()) is None
    assert pr_config.get("selector_step_keys") is None


def test_optional_steps_stay_optional(pr_config, monkeypatch):
    """The selector named a nightly-only step on a PR (vllm#61804): it is
    dropped, recorded, and the rest still applies."""
    steps = _steps() + [
        Step(
            label="Nightly",
            key="test-nightly",
            optional=True,
            commands=["n"],
            depends_on=["image-build"],
            mirror={"amd": {"device": "mi300_1"}},
        ),
    ]
    monkeypatch.setattr(
        selector_gate,
        "run_ci_select",
        _emission(["test-b", "test-nightly", "amd-test-nightly"]),
    )
    record = pg._selector_decision(steps)
    assert record["applied"] is True
    assert record["selector_keys"] == ["test-b"]
    assert record["selector_optional_dropped"] == ["amd-test-nightly", "test-nightly"]
    assert pr_config.get("selector_step_keys") == frozenset({"test-b"})


def test_steps_the_selector_skips_are_offered_in_run_more_jobs(
    pr_config, monkeypatch, tmp_path
):
    """The selector's keys pick what runs; every other step stays in the
    pipeline as deferred, so "Run more jobs" can still add it."""
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b"]))
    monkeypatch.setattr(pg, "read_steps_from_job_dir", lambda _: _steps())
    monkeypatch.delenv("BUILDKITE_JOB_ID", raising=False)
    monkeypatch.setenv("PATH", "")  # no buildkite-agent: uploads are skipped
    pr_config["job_dirs"] = ["jobs"]
    generator = object.__new__(pg.PipelineGenerator)
    generator.output_file_path = str(tmp_path / "pipeline.yaml")
    generator.generate()

    record = json.load(open(tmp_path / selector_gate.DECISION_FILE))
    assert record["applied"] is True
    assert record["scheduled_keys"] == ["image-build", "test-b"]
    pipeline = open(tmp_path / "pipeline.yaml").read()
    deferred = json.load(
        open(tmp_path / unblock_jobs.DEFERRED_DIR / unblock_jobs.DEFERRED_FILE)
    )
    assert [e["step"]["key"] for e in deferred["steps"]] == ["test-a"]
    assert "key: test-b" in pipeline and "key: test-a" not in pipeline


def test_todays_keys_include_the_amd_mirrors_that_would_run(pr_config):
    """legacy_keys is the baseline the selector is compared with, so it has to
    count the AMD mirrors today's rules run, as the selector's keys do."""
    steps = _steps() + [
        Step(
            label="M",
            key="test-m",
            commands=["m"],
            depends_on=["image-build"],
            source_file_dependencies=["vllm/"],
            mirror={"amd": {"device": "mi300_1", "depends_on": ["image-build-amd"]}},
        ),
    ]
    assert pg._legacy_keys(steps, ["vllm/foo.py"]) == [
        "image-build",
        "test-a",
        "test-m",
        "amd-test-m",
    ]


def _steps_with_mirrors():
    return _steps() + [
        Step(
            label="Mirrored",
            key="test-m",
            commands=["m"],
            depends_on=["image-build"],
            source_file_dependencies=["vllm/"],
            mirror={"amd": {"device": "mi300_1", "depends_on": ["image-build-amd"]}},
        ),
        Step(
            label="Quiet",
            key="test-q",
            commands=["q"],
            depends_on=["image-build"],
            source_file_dependencies=["tests/q/"],
            mirror={"amd": {"device": "mi300_1", "depends_on": ["image-build-amd"]}},
        ),
        Step(
            label="Native AMD",
            key="native-amd",
            device="mi355_1",
            commands=["n"],
            source_file_dependencies=["vllm/"],
        ),
        Step(label="Image AMD", key="image-build-amd", commands=["build"]),
    ]


def test_amd_steps_stay_on_todays_rules(pr_config, monkeypatch):
    """The selector decides NVIDIA steps only. An AMD step today's rules run
    still runs although the selector did not name it; one the selector named
    but today's rules do not run stays deferred."""
    monkeypatch.setattr(
        selector_gate, "run_ci_select", _emission(["test-b", "amd-test-q"])
    )
    steps = _steps_with_mirrors()
    record = pg._selector_decision(steps)
    assert record["applied"] is True
    assert record["selector_keys"] == ["test-b"]
    assert record["selector_amd_left_to_todays_rules"] == ["amd-test-q"]

    def runs(step, amd=None):
        if amd is not None:
            step = buildkite_step._get_amd_mirror_effective_step(step, amd)
        return buildkite_step._step_should_run(step, pr_config["list_file_diff"])

    by_key = {s.key: s for s in steps}
    assert runs(by_key["test-b"]) and not runs(by_key["test-a"]), (
        "NVIDIA: the selector's"
    )
    assert runs(by_key["test-m"], by_key["test-m"].mirror["amd"]), (
        "vllm/ matched its mirror"
    )
    assert not runs(by_key["test-q"], by_key["test-q"].mirror["amd"]), (
        "today's rules say no"
    )
    assert runs(by_key["native-amd"]), "native AMD: today's rules"


def test_a_main_build_is_selected_against_its_parent(monkeypatch):
    """Main builds use the selector too, diffing against the parent commit,
    as today's rules do there; the scheduled full runs (NIGHTLY/RUN_ALL)
    still run everything."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="p" * 40 + "\n", stderr="")

    monkeypatch.setattr(selector_gate.subprocess, "run", fake_run)
    main = dict(PR, branch="main", pull_request="false")
    seen = {}

    def emission(**kw):
        seen.update(kw)
        return _emission(["y"])(**kw)

    record = selector_gate.decide(main, ["x", "y"], emission)
    assert record["skipped"] is None and record["selector_keys"] == ["y"]
    assert record["base"] == "p" * 40 and seen["base"] == "p" * 40
    assert calls == [["git", "rev-parse", f"{main['commit']}^"]]
    full_run = selector_gate.decide(
        dict(main, nightly="1", run_all=True), ["x"], emission
    )
    assert full_run["skipped"].startswith("nightly")


def test_steps_whose_definition_changed_run_even_when_optional(pr_config, monkeypatch):
    """vllm#61832 added automatic_shard to three nightly-only steps; the
    selector names them in changed_keys, and they run. Other optional steps
    stay optional."""
    steps = _steps() + [
        Step(
            label="Nightly changed",
            key="nightly-changed",
            optional=True,
            commands=["n"],
            depends_on=["image-build"],
        ),
        Step(
            label="Nightly other",
            key="nightly-other",
            optional=True,
            commands=["n"],
            depends_on=["image-build"],
        ),
    ]

    def emission(**kw):
        return {
            "emission": {
                "omit": False,
                "reason": "",
                "keys": ["test-b", "nightly-other"],
                "changed_keys": ["nightly-changed", "gone-at-head"],
            },
            "records": {},
            "log": "",
            "ci_infra_commit": "c" * 40,
        }

    monkeypatch.setattr(selector_gate, "run_ci_select", emission)
    record = pg._selector_decision(steps)
    assert record["applied"] is True
    assert record["selector_changed_steps"] == ["nightly-changed"]
    assert record["selector_keys"] == ["nightly-changed", "test-b"]
    assert record["selector_optional_dropped"] == ["nightly-other"]


def _mirrored(key, optional, mirror_optional=None):
    amd = {"device": "mi300_1", "depends_on": ["image-build-amd"]}
    if mirror_optional is not None:
        amd["optional"] = mirror_optional
    return Step(
        label=key,
        key=key,
        optional=optional,
        commands=["x"],
        depends_on=["image-build"],
        mirror={"amd": amd},
    )


@pytest.mark.parametrize(
    "optional, mirror_optional, mirror_is_optional",
    [
        (True, False, False),
        (False, True, True),
        (True, None, True),  # the mirror inherits its step's
        (False, None, False),
    ],
)
def test_a_mirror_is_optional_as_the_generator_runs_it(
    optional, mirror_optional, mirror_is_optional
):
    steps = [_mirrored("x", optional, mirror_optional)]
    effective = buildkite_step._get_amd_mirror_effective_step(
        steps[0], steps[0].mirror["amd"]
    )
    assert effective.optional is mirror_is_optional
    assert ("amd-x" in selector_gate.optional_keys(steps)) is mirror_is_optional
    assert ("x" in selector_gate.optional_keys(steps)) is optional
    assert selector_gate.known_keys(steps) == {"x", "amd-x"}
    assert selector_gate.amd_keys(steps) == {"amd-x"}


def test_a_mirror_that_runs_on_prs_is_left_to_amds_rules_not_dropped_as_optional(
    pr_config, monkeypatch
):
    """A mirror that runs on PRs under a nightly-only step is AMD's to run,
    not an optional step to drop."""
    steps = _steps() + [_mirrored("eplb", optional=True, mirror_optional=False)]
    monkeypatch.setattr(
        selector_gate, "run_ci_select", _emission(["test-b", "eplb", "amd-eplb"])
    )
    record = pg._selector_decision(steps)
    assert record["applied"] is True
    assert record["selector_optional_dropped"] == ["eplb"]
    assert record["selector_amd_left_to_todays_rules"] == ["amd-eplb"]
    assert record["selector_keys"] == ["test-b"]
    assert pr_config.get("selector_step_keys") == frozenset({"test-b"})


def test_a_mirror_key_for_a_step_with_no_mirror_is_unknown(pr_config, monkeypatch):
    """Only real mirrors are known: a key for a missing one means the
    selector and the generator disagree, so the build keeps today's rules."""
    steps = _steps() + [
        Step(label="Nightly", key="test-nightly", optional=True, commands=["n"]),
    ]
    monkeypatch.setattr(
        selector_gate, "run_ci_select", _emission(["test-b", "amd-test-nightly"])
    )
    record = pg._selector_decision(steps)
    assert record["applied"] is False
    assert "amd-test-nightly" in record["fallback"]
    assert pr_config.get("selector_step_keys") is None


def test_a_step_without_a_key_is_not_classified():
    steps = [_mirrored("x", optional=True)]
    steps[0].key = None
    assert selector_gate.known_keys(steps) == frozenset()
    assert selector_gate.amd_keys(steps) == frozenset()
    assert selector_gate.optional_keys(steps) == frozenset()


# ---- which recordings a run uses -------------------------------------------


class _Response:
    """What `urllib.request.urlopen` returns, enough for `_latest` and
    `record_python`."""

    def __init__(self, body):
        self.body = body if isinstance(body, bytes) else body.encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        if size < 0:
            out, self.body = self.body, b""
        else:
            out, self.body = self.body[:size], self.body[size:]
        return out


def _table(python="3.14.10"):
    """The head of a published table.json.gz, as `record_python` reads it."""
    stamp = {"jobs": ["j"], "interpreters": [python] if python else []}
    table = {
        "version": 8,
        "source": {"commit": "f" * 40},
        "rows": {"a-step": {"keyed": True, "stamp": stamp, "functions": {}}},
    }
    return gzip.compress(json.dumps(table, indent=1).encode())


class _Publishing:
    """`latest.json` and `latest.rocm.json` for each recorder, as S3 serves
    them while a publish lands: the first read gets build 1, every later read
    build 2."""

    def __init__(self, rocm_error=None):
        self.reads = {"fnrec": 0, "kernrec": 0, "kernrec_rocm": 0}
        self.urls = []
        self.rocm_error = rocm_error

    @staticmethod
    def pointer(recorder, build):
        return {"build": build, "commit": f"{recorder}-{build}".ljust(40, "0")}

    def urlopen(self, url, timeout=None):
        self.urls.append(url)
        if url.endswith("/table.json.gz"):
            return _Response(_table())
        recorder = url.split("/ci/")[1].split("/")[0]
        if url.endswith(f"/{selector_gate.ROCM_KERNEL_POINTER}"):
            self.reads["kernrec_rocm"] += 1
            if self.rocm_error is not None:
                if isinstance(self.rocm_error, Exception):
                    raise self.rocm_error
                return _Response(json.dumps(self.rocm_error))
            return _Response(
                json.dumps(
                    self.pointer("kernrec_rocm", min(self.reads["kernrec_rocm"], 2))
                )
            )
        self.reads[recorder] += 1
        return _Response(
            json.dumps(self.pointer(recorder, min(self.reads[recorder], 2)))
        )


def _fake_selector_run(monkeypatch, publishing, rocm_fetch_fails=False):
    """Stub every process `run_ci_select` starts. A publish lands while
    `ci-select` runs: every pointer read after that sees build 2."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        if (
            rocm_fetch_fails
            and "ci-fetch-kernel-record" in cmd
            and "--backend" in cmd
            and "rocm" in cmd
        ):
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="nothing published"
            )
        if "ci-select" in cmd:
            # The publish: count a read even for a gate that has not read
            # yet, so its first read after the run already sees build 2.
            for recorder in publishing.reads:
                publishing.reads[recorder] = max(publishing.reads[recorder], 1)
            stdout = json.dumps({"omit": False, "reason": "", "keys": ["y"]})
        else:
            stdout = "c" * 40 + "\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(selector_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(selector_gate.shutil, "which", lambda _: "/bin/uv")
    monkeypatch.setattr(selector_gate.urllib.request, "urlopen", publishing.urlopen)
    return calls


def test_a_publish_mid_run_cannot_change_which_recordings_are_recorded(monkeypatch):
    """Each pointer (fnrec, CUDA kernrec, ROCm kernrec) is read once, before
    anything downloads. Every download is pinned to it and the record is that
    same read; ci-select receives both kernel pairs via env vars."""
    publishing = _Publishing()
    calls = _fake_selector_run(monkeypatch, publishing)

    result = selector_gate.run_ci_select("/vllm", "a" * 40, "b" * 40, "vllm_ci")

    first = {r: _Publishing.pointer(r, 1) for r in ("fnrec", "kernrec", "kernrec_rocm")}
    assert result["records"] == first
    assert publishing.reads == {"fnrec": 1, "kernrec": 1, "kernrec_rocm": 1}
    kernel_fetches = [cmd for cmd, _ in calls if "ci-fetch-kernel-record" in cmd]
    assert len(kernel_fetches) == 2
    cuda_fetch = [c for c in kernel_fetches if "--backend" not in c][0]
    rocm_fetch = [c for c in kernel_fetches if "--backend" in c and "rocm" in c][0]
    assert cuda_fetch[cuda_fetch.index("--commit") + 1] == first["kernrec"]["commit"]
    assert (
        rocm_fetch[rocm_fetch.index("--commit") + 1] == first["kernrec_rocm"]["commit"]
    )
    ((select, select_kw),) = [(c, kw) for c, kw in calls if "ci-select" in c]
    assert "--table" not in select, "ci-select downloads the table itself"
    assert "--kernel-table" not in select, "single-pair flag would drop ROCm"
    assert "--kernel-symbol-map" not in select, "single-pair flag would drop ROCm"
    assert select_kw["env"][selector_gate.FNREC_COMMIT_ENV] == first["fnrec"]["commit"]
    assert select_kw["env"][selector_gate.KERNEL_TABLE_ENV].endswith(
        "kernel_table.json.gz"
    )
    assert select_kw["env"][selector_gate.KERNEL_MAP_ENV].endswith(
        "kernel_symbol_map.json.gz"
    )
    assert select_kw["env"][selector_gate.ROCM_KERNEL_TABLE_ENV].endswith(
        "kernel_table.rocm.json.gz"
    )
    assert select_kw["env"][selector_gate.ROCM_KERNEL_MAP_ENV].endswith(
        "kernel_symbol_map.rocm.json.gz"
    )
    assert selector_gate.FNREC_COMMIT_ENV not in os.environ, "set on ci-select only"


@pytest.mark.parametrize(
    "rocm_error, rocm_fetch_fails",
    [
        (OSError("S3 404"), False),
        ({"build": 3}, False),
        (None, True),
    ],
    ids=["pointer-unreachable", "pointer-no-commit", "fetch-failed"],
)
def test_a_missing_rocm_kernel_record_is_non_fatal(
    monkeypatch, rocm_error, rocm_fetch_fails
):
    """If the ROCm kernel pointer or download fails, CUDA still decides alone
    and `records.kernrec_rocm` is recorded as None (never lying about a table
    that was not loaded)."""
    publishing = _Publishing(rocm_error=rocm_error)
    calls = _fake_selector_run(
        monkeypatch, publishing, rocm_fetch_fails=rocm_fetch_fails
    )

    result = selector_gate.run_ci_select("/vllm", "a" * 40, "b" * 40, "vllm_ci")

    assert result["emission"]["keys"] == ["y"]
    assert result["records"]["fnrec"] == _Publishing.pointer("fnrec", 1)
    assert result["records"]["kernrec"] == _Publishing.pointer("kernrec", 1)
    assert result["records"]["kernrec_rocm"] is None
    rocm_fetches = [
        c
        for c, _ in calls
        if "ci-fetch-kernel-record" in c and "--backend" in c and "rocm" in c
    ]
    assert len(rocm_fetches) == (1 if rocm_error is None else 0)


def test_amd_off_skips_rocm_kernel_pointer_fetch_and_load(monkeypatch):
    """When VLLM_CI_SELECTOR_AMD=off, the gate neither fetches latest.rocm.json
    nor downloads/loads the ROCm kernel record, avoiding ~0.95 GB peak memory."""
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "off")
    monkeypatch.setenv(selector_gate.ROCM_KERNEL_TABLE_ENV, "/stale/rocm_table.json.gz")
    monkeypatch.setenv(selector_gate.ROCM_KERNEL_MAP_ENV, "/stale/rocm_map.json.gz")
    publishing = _Publishing()
    calls = _fake_selector_run(monkeypatch, publishing)

    result = selector_gate.run_ci_select("/vllm", "a" * 40, "b" * 40, "vllm_ci")

    assert not any(
        u.endswith(f"/{selector_gate.ROCM_KERNEL_POINTER}") for u in publishing.urls
    )
    assert result["records"]["kernrec_rocm"] is None
    kernel_fetches = [cmd for cmd, _ in calls if "ci-fetch-kernel-record" in cmd]
    assert len(kernel_fetches) == 1
    assert "--backend" not in kernel_fetches[0]
    ((select, select_kw),) = [(c, kw) for c, kw in calls if "ci-select" in c]
    assert "--kernel-table" in select and "--kernel-symbol-map" in select
    assert selector_gate.ROCM_KERNEL_TABLE_ENV not in select_kw["env"]
    assert selector_gate.ROCM_KERNEL_MAP_ENV not in select_kw["env"]


def test_the_kernel_env_vars_match_ci_select_source():
    """The gate passes CUDA and ROCm kernel paths via the exact env var names
    `ci_selector/coverage/source.py` reads."""
    source_path = os.path.join(
        os.path.dirname(selector_gate.__file__),
        "..",
        "ci_selector",
        "ci_selector",
        "coverage",
        "source.py",
    )
    with open(source_path) as f:
        text = f.read()
    for name in (
        selector_gate.KERNEL_TABLE_ENV,
        selector_gate.KERNEL_MAP_ENV,
        selector_gate.ROCM_KERNEL_TABLE_ENV,
        selector_gate.ROCM_KERNEL_MAP_ENV,
    ):
        assert f'"{name}"' in text


# ---- AMD selection (VLLM_CI_SELECTOR_AMD) ----------------------------------


def test_amd_on_selects_amd_mirrors_and_defers_unselected_to_run_more_jobs(
    pr_config, monkeypatch, tmp_path
):
    """With VLLM_CI_SELECTOR_AMD=on, the selector chooses AMD mirrors and
    native AMD steps alongside CUDA, pulls in image-build-amd automatically,
    and offers unselected AMD mirrors under 'AMD - ...' in Run more jobs."""
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    monkeypatch.setattr(
        selector_gate, "run_ci_select", _emission(["test-b", "amd-test-q"])
    )
    monkeypatch.setattr(pg, "read_steps_from_job_dir", lambda _: _steps_with_mirrors())
    monkeypatch.delenv("BUILDKITE_JOB_ID", raising=False)
    monkeypatch.setenv("PATH", "")  # no buildkite-agent: uploads are skipped
    pr_config["job_dirs"] = ["jobs"]
    generator = object.__new__(pg.PipelineGenerator)
    generator.output_file_path = str(tmp_path / "pipeline.yaml")
    generator.generate()

    record = json.load(open(tmp_path / selector_gate.DECISION_FILE))
    assert record["applied"] is True
    assert record["amd_mode"] == "on"
    assert record["amd_applied"] is True
    assert record["amd_fallback"] is None
    assert record["selector_keys"] == ["amd-test-q", "test-b"]
    assert record["selector_amd_keys"] == ["amd-test-q"]
    assert record["selector_amd_left_to_todays_rules"] == []
    assert record["scheduled_keys"] == [
        "amd-test-q",
        "image-build",
        "image-build-amd",
        "test-b",
    ]
    pipeline = open(tmp_path / "pipeline.yaml").read()
    assert "key: amd-test-q" in pipeline
    assert "key: image-build-amd" in pipeline
    assert "key: amd-test-m" not in pipeline
    assert "key: native-amd" not in pipeline
    deferred = json.load(
        open(tmp_path / unblock_jobs.DEFERRED_DIR / unblock_jobs.DEFERRED_FILE)
    )
    deferred_by_key = {e["step"]["key"]: e for e in deferred["steps"]}
    assert "amd-test-m" in deferred_by_key
    assert "native-amd" in deferred_by_key
    assert deferred_by_key["amd-test-m"]["list"].startswith("AMD - ")


def test_amd_on_respects_amd_run_all_fail_open_while_keeping_cuda_selected(
    pr_config, monkeypatch
):
    """When amd_run_all_patterns matches (e.g. csrc/, CMakeLists.txt,
    Dockerfile.rocm), AMD fails open to today's rules even with
    VLLM_CI_SELECTOR_AMD=on, while CUDA stays narrowed by the selector."""
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    pr_config["amd_run_all"] = True
    monkeypatch.setattr(
        selector_gate, "run_ci_select", _emission(["test-b", "amd-test-q"])
    )
    steps = _steps_with_mirrors()
    record = pg._selector_decision(steps)

    assert record["applied"] is True
    assert record["amd_applied"] is False
    assert "amd_run_all_patterns" in record["amd_fallback"]
    assert record["selector_keys"] == ["test-b"]
    assert record["selector_amd_keys"] == ["amd-test-q"]
    assert record["selector_amd_left_to_todays_rules"] == ["amd-test-q"]
    assert pr_config.get("selector_amd_applied") is False

    by_key = {s.key: s for s in steps}
    # CUDA: selector's choice
    assert buildkite_step._step_should_run(
        by_key["test-b"], pr_config["list_file_diff"]
    )
    assert not buildkite_step._step_should_run(
        by_key["test-a"], pr_config["list_file_diff"]
    )
    # AMD: failed open to all non-optional AMD steps via amd_run_all
    assert buildkite_step._step_should_run(
        buildkite_step._get_amd_mirror_effective_step(
            by_key["test-m"], by_key["test-m"].mirror["amd"]
        ),
        pr_config["list_file_diff"],
    )
    assert buildkite_step._step_should_run(
        buildkite_step._get_amd_mirror_effective_step(
            by_key["test-q"], by_key["test-q"].mirror["amd"]
        ),
        pr_config["list_file_diff"],
    )
    assert buildkite_step._step_should_run(
        by_key["native-amd"], pr_config["list_file_diff"]
    )


@pytest.mark.parametrize(
    "rocm_stack_file",
    [
        "docker/Dockerfile.rocm_base",
        "tools/vllm-rocm/therock_wheels.py",
    ],
)
def test_amd_on_fails_open_including_optional_on_rocm_stack_files(
    pr_config, monkeypatch, rocm_stack_file
):
    """ROCm stack files rebuild the base image every AMD step runs on: even
    optional AMD steps must run, while CUDA stays selected."""
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    pr_config["list_file_diff"] = [rocm_stack_file]
    steps = _steps_with_mirrors() + [
        _mirrored("opt-amd", optional=True, mirror_optional=True),
    ]
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b"]))
    record = pg._selector_decision(steps)

    assert record["applied"] is True
    assert record["amd_applied"] is False
    assert "ROCm stack file" in record["amd_fallback"]
    opt_step = next(s for s in steps if s.key == "opt-amd")
    opt_mirror = buildkite_step._get_amd_mirror_effective_step(
        opt_step, opt_step.mirror["amd"]
    )
    assert buildkite_step._step_should_run(opt_mirror, pr_config["list_file_diff"])


@pytest.mark.parametrize(
    "runtime_file",
    [
        ".buildkite/scripts/hardware_ci/run-amd-test.sh",
        ".buildkite/scripts/hardware_ci/amd_ci_fast_exit.py",
    ],
)
def test_amd_on_fails_open_on_amd_native_runtime_scripts(
    pr_config, monkeypatch, runtime_file
):
    """Changes to run-amd-test.sh or amd_ci_* plugins affect every native AMD
    GPU pod: AMD fails open while CUDA stays selected."""
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    pr_config["list_file_diff"] = [runtime_file]
    native = Step(
        label="Native AMD pod",
        key="native-amd-pod",
        device="mi355_1",
        dind=False,
        commands=["n"],
        source_file_dependencies=["tests/other/"],
    )
    steps = _steps_with_mirrors() + [native]
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b"]))
    record = pg._selector_decision(steps)

    assert record["applied"] is True
    assert record["amd_applied"] is False
    assert "AMD native runtime script" in record["amd_fallback"]
    assert pr_config.get("selector_amd_applied") is False
    if runtime_file == ".buildkite/scripts/hardware_ci/run-amd-test.sh":
        assert buildkite_step._step_should_run(native, pr_config["list_file_diff"])


def test_amd_on_run_all_decline_runs_all_non_optional_amd_steps(pr_config, monkeypatch):
    """On a selector run-all decline with VLLM_CI_SELECTOR_AMD=on, non-optional
    AMD steps run alongside non-optional CUDA steps; optional ones stay off."""
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    steps = _steps_with_mirrors() + [
        Step(label="Nightly", key="test-nightly", optional=True, commands=["n"]),
        _mirrored("opt-mirror", optional=False, mirror_optional=True),
    ]
    monkeypatch.setattr(
        selector_gate,
        "run_ci_select",
        _emission([], omit=True, reason="run-all: fail-open: unclaimed.py"),
    )
    record = pg._selector_decision(steps)
    keys = pr_config.get("selector_step_keys")
    assert record["applied"] is True
    assert record["amd_applied"] is True
    assert "amd-test-m" in keys and "amd-test-q" in keys and "native-amd" in keys
    assert "test-a" in keys and "test-b" in keys and "opt-mirror" in keys
    assert "test-nightly" not in keys
    assert "amd-opt-mirror" not in keys


def test_amd_on_runs_edited_optional_amd_mirror(pr_config, monkeypatch):
    """When a PR edits an optional AMD mirror's definition, changed_keys keeps
    it running under VLLM_CI_SELECTOR_AMD=on while other optional mirrors stay
    optional."""
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    steps = _steps() + [
        _mirrored("edited", optional=True, mirror_optional=True),
        _mirrored("other", optional=True, mirror_optional=True),
    ]

    def emission(**kw):
        return {
            "emission": {
                "omit": False,
                "reason": "",
                "keys": ["test-b", "amd-other"],
                "changed_keys": ["amd-edited"],
            },
            "records": {},
            "log": "",
            "ci_infra_commit": "c" * 40,
        }

    monkeypatch.setattr(selector_gate, "run_ci_select", emission)
    record = pg._selector_decision(steps)
    assert record["applied"] is True
    assert record["amd_applied"] is True
    assert record["selector_keys"] == ["amd-edited", "test-b"]
    assert record["selector_amd_keys"] == ["amd-edited"]
    assert record["selector_optional_dropped"] == ["amd-other"]


def test_amd_only_platform_build_selected_when_amd_mode_is_on(pr_config, monkeypatch):
    """VLLM_CI_PLATFORM=amd builds are selected when VLLM_CI_SELECTOR_AMD=on,
    scheduling only AMD keys, and skipped if amd_run_all is set."""
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    assert selector_gate.skip_reason({**PR, "platform": Platform.AMD}) is None
    assert "amd_run_all_patterns" in selector_gate.skip_reason(
        {**PR, "platform": Platform.AMD, "amd_run_all": True}
    )

    pr_config["platform"] = Platform.AMD
    monkeypatch.setattr(
        selector_gate, "run_ci_select", _emission(["test-b", "amd-test-q"])
    )
    record = pg._selector_decision(_steps_with_mirrors())
    assert record["applied"] is True
    assert record["amd_applied"] is True
    assert record["selector_keys"] == ["amd-test-q"]
    assert pr_config.get("selector_step_keys") == frozenset({"amd-test-q"})


def test_cuda_only_platform_build_does_not_apply_amd_keys(pr_config, monkeypatch):
    monkeypatch.setenv(selector_gate.SELECTOR_AMD_ENV_VAR, "on")
    pr_config["platform"] = Platform.CUDA
    monkeypatch.setattr(
        selector_gate, "run_ci_select", _emission(["test-b", "amd-test-q"])
    )
    record = pg._selector_decision(_steps_with_mirrors())
    assert record["applied"] is True
    assert record["amd_applied"] is False
    assert record["amd_fallback"] == "CUDA-only build"
    assert record["selector_keys"] == ["test-b"]


def test_annotate_reports_amd_status(monkeypatch):
    notes = []

    def fake_run(cmd, **kw):
        notes.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(selector_gate.subprocess, "run", fake_run)
    base = {
        "applied": True,
        "mode": "on",
        "selector_keys": ["test-b", "amd-test-q"],
        "scheduled_keys": ["image-build", "image-build-amd", "test-b", "amd-test-q"],
        "legacy_keys": ["image-build", "test-a", "amd-test-m"],
        "selector_amd_keys": ["amd-test-q"],
        "skipped": None,
        "fallback": None,
    }
    selector_gate.annotate({**base, "amd_applied": True, "amd_mode": "on"})
    selector_gate.annotate(
        {**base, "amd_applied": False, "amd_mode": "shadow", "amd_fallback": None}
    )
    selector_gate.annotate(
        {
            **base,
            "amd_applied": False,
            "amd_mode": "on",
            "amd_fallback": "amd_run_all_patterns matched",
        }
    )
    assert "Includes 1 AMD steps." in notes[0]
    assert "AMD (shadow): would choose 1 steps." in notes[1]
    assert "AMD kept today's rules (amd_run_all_patterns matched)." in notes[2]


def test_ci_select_runs_under_the_python_that_made_the_record(monkeypatch):
    """vLLM's CI moved to 3.14 and its records with it; ci-select under 3.12
    read every row as another Python's and dropped nothing."""
    calls = _fake_selector_run(monkeypatch, _Publishing())

    result = selector_gate.run_ci_select("/vllm", "a" * 40, "b" * 40, "vllm_ci")

    uv_runs = [cmd for cmd, _ in calls if cmd[:2] == ["/bin/uv", "run"]]
    assert uv_runs and all(c[c.index("--python") + 1] == "3.14" for c in uv_runs)
    assert result["python"] == "3.14"


@pytest.mark.parametrize(
    "body, python",
    [
        (_table("3.14.10"), "3.14"),
        (_table("3.13.2"), "3.13"),
        # older than ci-select supports, or no interpreter on record
        (_table("3.11.9"), selector_gate.DEFAULT_SELECTOR_PYTHON),
        (_table(None), selector_gate.DEFAULT_SELECTOR_PYTHON),
        (b"not gzip", selector_gate.DEFAULT_SELECTOR_PYTHON),
        (OSError("S3 unreachable"), selector_gate.DEFAULT_SELECTOR_PYTHON),
    ],
    ids=["3.14", "3.13", "too-old", "unstamped", "corrupt", "unreachable"],
)
def test_the_record_python_is_read_off_the_table_head(monkeypatch, body, python):
    """A table the gate cannot read leaves ci-select on its oldest Python,
    where a record made by another one only adds steps: never a failed build."""
    seen = []

    def urlopen(url, timeout=None):
        seen.append(url)
        if isinstance(body, Exception):
            raise body
        return _Response(body)

    monkeypatch.setattr(selector_gate.urllib.request, "urlopen", urlopen)
    assert selector_gate.record_python("c" * 40) == python
    assert seen == [selector_gate.TABLE_URL.format(commit="c" * 40)]


def test_the_table_url_is_the_one_ci_select_downloads():
    """The gate reads the head of the very table ci-select fetches for the
    pinned commit (scripts/fetch_functions.py: DEFAULT_URL/<commit>/TABLE_NAME)."""
    selector = os.path.join(
        os.path.dirname(selector_gate.__file__),
        "..",
        "ci_selector",
        "ci_selector",
        "scripts",
        "fetch_functions.py",
    )
    with open(selector) as f:
        text = f.read()
    base = selector_gate.TABLE_URL.split("/{commit}/")[0]
    assert f'DEFAULT_URL = "{base}"' in text
    assert selector_gate.TABLE_URL.endswith("/table.json.gz")


@pytest.mark.parametrize(
    "pointer, error",
    [(OSError("S3 unreachable"), OSError), ({"build": 3}, ValueError)],
    ids=["unreachable", "no-commit"],
)
def test_an_unusable_pointer_stops_the_run_before_anything_downloads(
    monkeypatch, pointer, error
):
    """Without a commit there is no saying which recording would be used, so
    the run raises and the build keeps today's rules."""
    calls = _fake_selector_run(monkeypatch, _Publishing())

    def urlopen(url, timeout=None):
        if isinstance(pointer, Exception):
            raise pointer
        return _Response(json.dumps(pointer))

    monkeypatch.setattr(selector_gate.urllib.request, "urlopen", urlopen)
    with pytest.raises(error):
        selector_gate.run_ci_select("/vllm", "a" * 40, "b" * 40, "vllm_ci")
    assert not [
        c for c, _ in calls if "ci-fetch-kernel-record" in c or "ci-select" in c
    ]


def test_the_pin_uses_the_name_ci_select_reads():
    """The gate and `ci-select` ship separately and share only this name, so a
    typo on either side silently brings the race back."""
    selector = os.path.join(
        os.path.dirname(selector_gate.__file__),
        "..",
        "ci_selector",
        "ci_selector",
        "scripts",
        "fetch_functions.py",
    )
    with open(selector) as f:
        assert f'"{selector_gate.FNREC_COMMIT_ENV}"' in f.read()


# `/ci run --include <key> ...` (VLLM_CI_INCLUDE_STEP_KEYS)


def _steps_with_optional():
    return _steps() + [
        Step(
            label="Opt",
            key="test-opt",
            depends_on=["image-build"],
            commands=["opt"],
            source_file_dependencies=["vllm/"],
            optional=True,
        ),
    ]


def _generate(config, monkeypatch, tmp_path, steps=_steps_with_optional):
    monkeypatch.setattr(pg, "read_steps_from_job_dir", lambda _: steps())
    monkeypatch.delenv("BUILDKITE_JOB_ID", raising=False)
    monkeypatch.setenv("PATH", "")  # no buildkite-agent: uploads are skipped
    annotations = []
    monkeypatch.setattr(
        pg, "_annotate_best_effort", lambda msg, style=None: annotations.append(msg)
    )
    config["job_dirs"] = ["jobs"]
    generator = object.__new__(pg.PipelineGenerator)
    generator.output_file_path = str(tmp_path / "pipeline.yaml")
    generator.generate()
    return annotations


def _ready_keys(tmp_path):
    """Keys that run without anyone unblocking them."""
    pipeline = yaml.safe_load(open(tmp_path / "pipeline.yaml"))
    return {
        step.get("key")
        for group in pipeline["steps"]
        for step in group.get("steps", [group])
        if step.get("key")
    }


def test_requested_jobs_run_beside_the_selectors(pr_config, monkeypatch, tmp_path):
    """An included optional step runs with the selector's choice, and is
    recorded apart from today's rules, the baseline the selector is scored
    against."""
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b"]))
    pr_config["include_step_keys"] = frozenset({"test-opt"})
    _generate(pr_config, monkeypatch, tmp_path)

    record = json.load(open(tmp_path / selector_gate.DECISION_FILE))
    assert record["applied"] is True
    assert record["legacy_keys"] == ["image-build", "test-a"]
    assert record["included_keys"] == ["image-build", "test-opt"]
    assert record["scheduled_keys"] == ["image-build", "test-b", "test-opt"]
    assert {"test-b", "test-opt"} <= _ready_keys(tmp_path)
    assert "test-a" not in _ready_keys(tmp_path)


def test_requested_jobs_survive_a_malformed_selector_response(
    pr_config, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        selector_gate, "run_ci_select", lambda **kw: {"emission": ["bad"]}
    )
    pr_config["include_step_keys"] = frozenset({"test-opt"})
    _generate(pr_config, monkeypatch, tmp_path)

    record = json.load(open(tmp_path / selector_gate.DECISION_FILE))
    assert record["fallback"]
    assert record["legacy_keys"] == ["image-build", "test-a"]
    assert record["scheduled_keys"] == ["image-build", "test-a", "test-opt"]
    assert {"image-build", "test-a", "test-opt"} <= _ready_keys(tmp_path)


def test_noauto_records_requested_and_selected_jobs_as_deferred(
    pr_config, monkeypatch, tmp_path
):
    monkeypatch.setenv("NOAUTO", "1")
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b"]))
    pr_config["include_step_keys"] = frozenset({"test-opt"})
    _generate(pr_config, monkeypatch, tmp_path)

    record = json.load(open(tmp_path / selector_gate.DECISION_FILE))
    assert record["selector_keys"] == ["test-b"]
    assert record["included_keys"] == ["image-build", "test-opt"]
    assert record["scheduled_keys"] == []
    assert not {"image-build", "test-b", "test-opt"} & _ready_keys(tmp_path)


def test_requested_jobs_stay_out_of_todays_rules(pr_config):
    pr_config["include_step_keys"] = frozenset({"test-opt", "test-b"})
    assert pg._legacy_keys(_steps_with_optional(), ["vllm/foo.py"]) == [
        "image-build",
        "test-a",
    ]
    assert pr_config["include_step_keys"] == frozenset({"test-opt", "test-b"})


def test_an_unknown_requested_key_keeps_normal_ci(pr_config, monkeypatch, tmp_path):
    monkeypatch.setattr(selector_gate, "run_ci_select", _emission(["test-b"]))
    pr_config["include_step_keys"] = frozenset({"no-such-step"})
    annotations = _generate(pr_config, monkeypatch, tmp_path)

    assert any("Ignoring requested extra jobs" in a for a in annotations)
    record = json.load(open(tmp_path / selector_gate.DECISION_FILE))
    assert record["included_keys"] is None
    assert record["scheduled_keys"] == ["image-build", "test-b"]
    assert "test-opt" not in _ready_keys(tmp_path)


def test_requested_jobs_run_on_a_docs_only_change(pr_config, monkeypatch, tmp_path):
    pr_config.update(docs_only_disable="0", list_file_diff=["docs/index.md"])
    pr_config["include_step_keys"] = frozenset({"test-opt"})
    _generate(pr_config, monkeypatch, tmp_path)
    assert "test-opt" in _ready_keys(tmp_path)


def test_include_cannot_be_combined_with_only(pr_config, monkeypatch, tmp_path):
    pr_config["include_step_keys"] = frozenset({"test-opt"})
    pr_config["only_step_keys"] = frozenset({"test-a"})
    with pytest.raises(ValueError, match="cannot be combined"):
        _generate(pr_config, monkeypatch, tmp_path)

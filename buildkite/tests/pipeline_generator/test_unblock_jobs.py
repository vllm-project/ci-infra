import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

import buildkite_step
import runtime_shard
import unblock_jobs
from buildkite_step import BuildkiteCommandStep, BuildkiteGroupStep
from pipeline_generator import write_deferred_steps
from step import Step


def _command(key, depends_on=None, deferred=False):
    return BuildkiteCommandStep(
        label=key.title(),
        key=key,
        commands=[f"echo {key}"],
        depends_on=depends_on,
        deferred=deferred,
    )


def _entry(key, group="g", depends_on=None):
    step = {"label": key.title(), "key": key, "commands": [f"echo {key}"]}
    if depends_on:
        step["depends_on"] = depends_on
    return {"group": group, "step": step}


def test_split_keeps_deferred_steps_out_of_the_pipeline():
    groups = [
        BuildkiteGroupStep(
            group="g1",
            steps=[_command("runs"), _command("later", deferred=True)],
        ),
        BuildkiteGroupStep(group="g2", steps=[_command("also-later", deferred=True)]),
    ]

    runnable, deferred = buildkite_step.split_deferred_steps(groups)

    assert [(g.group, [s.key for s in g.steps]) for g in runnable] == [("g1", ["runs"])]
    assert [(g.group, [s.key for s in g.steps]) for g in deferred] == [
        ("g1", ["later"]),
        ("g2", ["also-later"]),
    ]


def test_split_runs_a_deferred_step_a_running_step_needs():
    """A running step waiting on a step that is not in the build never starts."""
    groups = [
        BuildkiteGroupStep(
            group="g",
            steps=[
                _command("image", deferred=True),
                _command("helper", depends_on=["image"], deferred=True),
                _command("test", depends_on=["helper"]),
                _command("other", depends_on=["image"], deferred=True),
            ],
        )
    ]

    runnable, deferred = buildkite_step.split_deferred_steps(groups)

    assert [s.key for s in runnable[0].steps] == ["image", "helper", "test"]
    assert [s.key for s in deferred[0].steps] == ["other"]


def test_deferred_flag_is_not_serialized():
    step = _command("later", deferred=True)
    assert "deferred" not in step.dict(exclude_none=True)
    group = BuildkiteGroupStep(group="g", steps=[step])
    assert "deferred" not in group.dict(exclude_none=True)["steps"][0]


def test_pick_brings_deferred_dependencies_only():
    entries = [
        _entry("image"),
        _entry("a", depends_on=["image", "image-build"]),
        _entry("b"),
    ]

    selected, remaining = unblock_jobs.pick(entries, {"a"})

    # image-build is not deferred: it is already in the build.
    assert [e["step"]["key"] for e in selected] == ["image", "a"]
    assert [e["step"]["key"] for e in remaining] == ["b"]


def test_pick_rejects_unknown_keys():
    with pytest.raises(SystemExit, match="nope"):
        unblock_jobs.pick([_entry("a")], {"nope"})


def test_more_jobs_group_lists_every_entry():
    group = unblock_jobs.more_jobs_group(
        [_entry("a", group="Kernels"), _entry("b", group="Models")],
        1,
        ".buildkite/deferred",
        "job-123",
        "small_cpu_queue_premerge",
    )

    input_step, upload_step = group["steps"]
    assert input_step["key"] == "run-more-jobs"
    assert input_step["depends_on"] == []
    text, a, b = input_step["fields"]
    assert text["key"] == "more-jobs"
    assert text["required"] is False
    # One checkbox per job, headed by its group's name.
    assert [(f["select"], f["key"]) for f in (a, b)] == [
        ("Kernels", "more-jobs-job-a"),
        ("Models", "more-jobs-job-b"),
    ]
    assert all(f["multiple"] and not f["required"] for f in (a, b))
    assert a["options"] == [{"label": "A", "value": "a"}]
    assert b["options"] == [{"label": "B", "value": "b"}]
    assert upload_step["depends_on"] == ["run-more-jobs"]
    assert upload_step["agents"] == {"queue": "small_cpu_queue_premerge"}
    (command,) = upload_step["commands"]
    assert "--step job-123" in command
    assert "python3 -I" in command
    assert '.buildkite/deferred/unblock_jobs.py" 1 "$$_d/.buildkite/deferred"' in command
    for name in unblock_jobs.ARTIFACT_FILES:
        assert f"'.buildkite/deferred/{name}'" in command


def test_later_rounds_get_their_own_keys():
    group = unblock_jobs.more_jobs_group([_entry("a")], 3, "d", "job", "q")
    input_step, upload_step = group["steps"]
    assert input_step["key"] == "run-more-jobs-3"
    assert [f["key"] for f in input_step["fields"]] == [
        "more-jobs-3",
        "more-jobs-3-job-a",
    ]
    assert upload_step["key"] == "upload-more-jobs-3"
    assert upload_step["depends_on"] == ["run-more-jobs-3"]


class FakeAgent:
    """Stands in for `buildkite-agent` meta-data and pipeline upload."""

    def __init__(self, meta_data):
        self.meta_data = dict(meta_data)
        self.uploads = []

    def run(self, command, check=False, **kwargs):
        assert command[0] == "buildkite-agent"
        stdout = ""
        returncode = 0
        if command[1:3] == ["meta-data", "keys"]:
            stdout = "\n".join(self.meta_data)
        elif command[1:3] == ["meta-data", "get"]:
            stdout = self.meta_data[command[3]]
        elif command[1:3] == ["meta-data", "set"]:
            self.meta_data[command[3]] = command[4]
        elif command[1:3] == ["pipeline", "upload"]:
            with open(command[3]) as f:
                self.uploads.append(json.load(f))
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, returncode, stdout=stdout)


def test_only_the_first_job_of_a_group_carries_its_heading():
    fields = unblock_jobs._job_fields(
        [
            _entry("a", group="CPU"),
            _entry("b", group="CPU"),
            _entry("c.d", group="GPU"),
        ],
        1,
    )
    assert [(key, label) for key, label, _ in fields] == [
        ("more-jobs-job-a", "CPU"),
        ("more-jobs-job-b", unblock_jobs.NO_LABEL),
        ("more-jobs-job-c_d", "GPU"),
    ]


def _manifest(entries):
    return {
        "source_job": "job-1",
        "queue": "q",
        "artifact_dir": ".buildkite/deferred",
        "coverage_group": "Coverage",
        "coverage_timeout_in_minutes": 17,
        "coverage_retry": {"automatic": True},
        "steps": entries,
    }


def test_main_uploads_picks_then_offers_the_rest(tmp_path, monkeypatch):
    entries = [
        _entry("image", group="Build"),
        _entry("a", depends_on=["image"]),
        _entry("b", depends_on=["image"]),
        _entry("c"),
    ]
    (tmp_path / unblock_jobs.DEFERRED_FILE).write_text(
        json.dumps(_manifest(entries))
    )
    agent = FakeAgent({"more-jobs-job-a": "a"})
    monkeypatch.setattr(unblock_jobs.subprocess, "run", agent.run)

    unblock_jobs.main(["unblock_jobs.py", "1", str(tmp_path)])

    (upload,) = agent.uploads
    assert [(g["group"], [s["key"] for s in g["steps"]]) for g in upload["steps"]] == [
        ("Build", ["image"]),
        ("g", ["a"]),
        (unblock_jobs.GROUP, ["run-more-jobs-2", "upload-more-jobs-2"]),
    ]
    fields = upload["steps"][-1]["steps"][0]["fields"]
    assert [o["value"] for f in fields[1:] for o in f["options"]] == ["b", "c"]
    assert agent.meta_data[unblock_jobs.UPLOADED_META_KEY] == "a\nimage"

    # Round two: "image" is in the build already, so it is not uploaded again,
    # and with nothing left there is no third input step. The text field
    # and the checkboxes add up.
    agent.meta_data["more-jobs-2"] = "b"
    agent.meta_data["more-jobs-2-job-c"] = "c"
    unblock_jobs.main(["unblock_jobs.py", "2", str(tmp_path)])

    upload = agent.uploads[-1]
    assert [(g["group"], [s["key"] for s in g["steps"]]) for g in upload["steps"]] == [
        ("g", ["b", "c"]),
    ]


def test_submitting_nothing_offers_the_same_jobs_again(tmp_path, monkeypatch):
    (tmp_path / unblock_jobs.DEFERRED_FILE).write_text(
        json.dumps(_manifest([_entry("a")]))
    )
    agent = FakeAgent({})
    monkeypatch.setattr(unblock_jobs.subprocess, "run", agent.run)

    unblock_jobs.main(["unblock_jobs.py", "1", str(tmp_path)])

    (upload,) = agent.uploads
    (group,) = upload["steps"]
    assert [s["key"] for s in group["steps"]] == [
        "run-more-jobs-2",
        "upload-more-jobs-2",
    ]
    assert unblock_jobs.UPLOADED_META_KEY not in agent.meta_data


def test_write_deferred_steps_saves_what_the_input_step_offers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BUILDKITE_JOB_ID", raising=False)
    groups = [
        BuildkiteGroupStep(group="g", steps=[_command("later", deferred=True)]),
    ]

    group = write_deferred_steps(groups, ".buildkite")

    artifact_dir = tmp_path / ".buildkite" / unblock_jobs.DEFERRED_DIR
    saved = json.loads((artifact_dir / unblock_jobs.DEFERRED_FILE).read_text())
    assert saved["steps"] == [
        {"group": "g", "step": groups[0].steps[0].dict(exclude_none=True)}
    ]
    assert (artifact_dir / unblock_jobs.SCRIPT_FILE).read_text() == open(
        unblock_jobs.__file__
    ).read()
    options = group["steps"][0]["fields"][1]["options"]
    assert options == [{"label": "Later", "value": "later"}]


def test_amd_steps_are_listed_under_their_nvidia_group(tmp_path, monkeypatch):
    """One AMD list would hold a few hundred checkboxes."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BUILDKITE_JOB_ID", raising=False)
    groups = [
        BuildkiteGroupStep(
            group=buildkite_step.AMD_GROUP,
            steps=[
                _command("amd-kern", deferred=True),
                _command("amd-direct", deferred=True),
            ],
        ),
        BuildkiteGroupStep(group="Kernels", steps=[_command("lora", deferred=True)]),
    ]

    group = write_deferred_steps(
        groups, ".buildkite", {"kern": "Kernels", "lora": "LoRA"}
    )

    fields = group["steps"][0]["fields"][1:]
    assert [(f["select"], [o["value"] for o in f["options"]]) for f in fields] == [
        ("Kernels", ["lora"]),
        ("AMD - Kernels", ["amd-kern"]),
        ("AMD - Other", ["amd-direct"]),
    ]
    saved = json.loads(
        (tmp_path / ".buildkite" / "deferred" / "deferred_steps.json").read_text()
    )
    # Uploaded into the AMD group all the same.
    assert {
        e["group"] for e in saved["steps"] if e["step"]["key"].startswith("amd-")
    } == {buildkite_step.AMD_GROUP}


def test_option_labels_drop_emoji_codes_and_job_placeholders():
    label = unblock_jobs.plain_label
    assert label(":nvidia: (H200) Basic Correctness Models %N") == (
        "(H200) Basic Correctness Models"
    )
    assert label(":amd: (MI300) V1 Attention Shard %N") == "(MI300) V1 Attention"
    assert label(":docker: Build arm64 image") == "Build arm64 image"


def _make_test_tree(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_a.py").write_text("def test_1(): pass\n")
    (tests_dir / "test_b.py").write_text("def test_2(): pass\n")
    return tests_dir


def _two_shard_timings():
    command = runtime_shard.command_preview("pytest -v -s test_a.py test_b.py")
    return {
        "buildNumber": 7,
        "buildNumbers": [7, 6],
        "setupMs": 60_000,
        "files": [
            {
                "command": command,
                "file": "tests/test_a.py",
                "observedMs": 800_000,
                "timingStatus": "passed",
            },
            {
                "command": command,
                "file": "tests/test_b.py",
                "observedMs": 800_000,
                "timingStatus": "passed",
            },
        ],
        "tests": [],
    }


def _step_from_groups(groups, key):
    for group in groups:
        for step in group["steps"]:
            if step.get("key") == key:
                return step
    raise AssertionError(f"step {key!r} not found")


@pytest.mark.parametrize(
    "target, queue, options",
    [
        (
            "kernels",
            "l4-k8s",
            {
                "label": ":nvidia: (L4) Kernels",
                "key": "kernels",
                "device": "l4",
                "timeout_in_minutes": 45,
            },
        ),
        (
            "amd-kernels",
            "amd_mi300_1",
            {
                "key": "kernels",
                "label": "Kernels",
                "device": "l4",
                "mirror": {
                    "amd": {
                        "device": "mi300_1",
                        "dind": False,
                        "automatic_shard": True,
                        "timeout_in_minutes": 60,
                    }
                },
            },
        ),
        (
            "mi300-kernels",
            "amd_mi300_1",
            {
                "label": "MI300 Kernels",
                "key": "mi300-kernels",
                "device": "mi300_1",
                "dind": False,
                "timeout_in_minutes": 60,
            },
        ),
    ],
    ids=["nvidia", "amd-mirror", "amd-standalone"],
)
def test_deferred_step_parity(
    tmp_path, monkeypatch, fake_global_config, target, queue, options
):
    """Picking a deferred step produces the same job as selecting it at bootstrap."""
    _make_test_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    for name in ("BUILDKITE_JOB_ID", "NOAUTO", "VLLM_CI_RUNTIME_SHARD"):
        monkeypatch.delenv(name, raising=False)

    fetches = []

    def fake_fetch(step_key, queue):
        fetches.append((step_key, getattr(queue, "value", queue)))
        return _two_shard_timings()

    monkeypatch.setattr(runtime_shard, "fetch_timings", fake_fetch)
    step = Step(
        working_dir="/vllm-workspace/tests",
        commands=["pytest -v -s test_a.py test_b.py"],
        automatic_shard=True,
        source_file_dependencies=["vllm/"],
        **options,
    )

    def render(changed_file):
        fake_global_config["list_file_diff"] = [changed_file]
        return buildkite_step.convert_group_step_to_buildkite_step({"Kernels": [step]})

    groups = render("vllm/foo.py")
    selected = next(s for group in groups for s in group.steps if s.key == target)
    assert selected.parallelism == 2
    assert fetches.count((target, queue)) == 1
    coverage_step = buildkite_step.shard_coverage_check_step(groups)
    bootstrap = coverage_step.model_dump(exclude_none=True)

    fetches.clear()
    runnable, deferred = buildkite_step.split_deferred_steps(render("unrelated.py"))
    assert runnable == []
    assert fetches == []
    write_deferred_steps(deferred, ".buildkite")
    artifacts = tmp_path / ".buildkite" / unblock_jobs.DEFERRED_DIR
    for name in unblock_jobs.ARTIFACT_FILES:
        assert (artifacts / name).is_file()

    agent = FakeAgent({f"more-jobs-job-{target}": target})
    monkeypatch.setattr(unblock_jobs.subprocess, "run", agent.run)
    unblock_jobs.main(["unblock_jobs.py", "1", str(artifacts)])
    assert fetches == [(target, queue)]
    (upload,) = agent.uploads
    picked = _step_from_groups(upload["steps"], target)
    assert "deferred_shard" not in picked
    assert picked == selected.model_dump(exclude_none=True)

    (coverage,) = [g for g in upload["steps"] if g.get("group") == "Coverage"]
    (check,) = coverage["steps"]
    assert check["key"] == "runtime-shard-coverage-check-more-jobs-1"
    assert check["label"] == ":mag: Check every test ran (more jobs #1)"
    assert check["agents"] == {"queue": "small_cpu_queue_premerge"}
    assert check["timeout_in_minutes"] == 15
    assert check["depends_on"] == [target]
    assert check["allow_dependency_failure"] is True
    assert check["soft_fail"] is False
    for field in ("commands", "retry"):
        assert check[field] == bootstrap[field]
    script = "RUNTIME_SHARD_COVERAGE_SCRIPT"
    steps = "RUNTIME_SHARD_COVERAGE_STEPS"
    assert check["env"][script] == bootstrap["env"][script]
    # Bootstrap can also include the mirror's parent. We picked just one job.
    expected = json.loads(bootstrap["env"][steps])
    assert json.loads(check["env"][steps]) == {target: expected[target]}


def _shard_entry(key, mode="on"):
    return {
        "group": "Kernels",
        "step": {
            "label": f"Step {key}",
            "key": key,
            "commands": [
                "echo '+++ :test_tube: Command (1/1): pytest test_a.py test_b.py'",
                "pytest test_a.py test_b.py",
            ],
        },
        "shard": {
            "mode": mode,
            "queue": "l4-k8s",
            "commands": ["pytest test_a.py test_b.py"],
            "working_dir": "/vllm-workspace/tests",
            "timeout_in_minutes": 45,
            "checkout": "/vllm-workspace",
        },
    }

@pytest.fixture
def two_shard_plan():
    return {
        "shards": 2,
        "commands": [
            {
                "position": 0,
                "label": "pytest test_a.py test_b.py",
                "args": ["test_a.py", "test_b.py"],
                "fallback": 0,
                "files": {"tests/test_a.py": 0, "tests/test_b.py": 1},
                "split": {},
            }
        ],
        "overBudget": False,
        "setupSeconds": 60,
    }


@pytest.mark.parametrize(
    "mode, override, expected",
    [
        ("shadow", None, "shadow"),
        ("on", "shadow", "shadow"),
        ("shadow", "on", "on"),
        ("on", "off", "off"),
        ("on", "OFF", "invalid"),
    ],
)
def test_sharding_mode(
    monkeypatch, tmp_path, capsys, two_shard_plan, mode, override, expected
):
    monkeypatch.delenv("VLLM_CI_RUNTIME_SHARD", raising=False)
    if override:
        monkeypatch.setenv("VLLM_CI_RUNTIME_SHARD", override)
    entry = _shard_entry("kernels", mode)
    entry["step"]["soft_fail"] = True
    plan = Mock(return_value=(two_shard_plan, "planned 2 shards"))
    annotate = Mock()
    monkeypatch.setattr(runtime_shard, "plan_step", plan)
    monkeypatch.setattr(runtime_shard, "annotate", annotate)

    result = unblock_jobs.shard_entry(entry, str(tmp_path))
    output = capsys.readouterr().out
    if expected == "on":
        key, commands = result
        assert key == "kernels"
        assert commands[0]["soft_fail"] is True
        assert entry["step"]["parallelism"] == 2
        return

    assert result is None
    assert "parallelism" not in entry["step"]
    if expected == "shadow":
        assert "planned 2 shards" in output
        annotate.assert_called_once_with("kernels", "(shadow) planned 2 shards", "info")
    else:
        plan.assert_not_called()
        assert ("is not on, shadow or off" in output) == (expected == "invalid")


@pytest.mark.parametrize(
    "changes, shards, warn",
    [
        (None, 1, True),
        ({"shards": 1}, 1, False),
        ({"overBudget": True}, 2, True),
        ({"setupSeconds": runtime_shard.MAX_SETUP_SECONDS + 1}, 2, True),
        ({"fallbackPlan": True}, 2, True),
    ],
    ids=["no-plan", "fits", "over-budget", "slow-setup", "fallback"],
)
def test_plan_warnings(monkeypatch, tmp_path, two_shard_plan, changes, shards, warn):
    monkeypatch.delenv("VLLM_CI_RUNTIME_SHARD", raising=False)
    plan = None if changes is None else {**two_shard_plan, **changes}
    monkeypatch.setattr(runtime_shard, "plan_step", Mock(return_value=(plan, "summary")))
    annotate = Mock()
    monkeypatch.setattr(runtime_shard, "annotate", annotate)

    entry = _shard_entry("kernels")
    result = unblock_jobs.shard_entry(entry, str(tmp_path))
    if shards == 1:
        assert result is None
        assert "parallelism" not in entry["step"]
    else:
        assert result is not None
        assert entry["step"]["parallelism"] == shards
    if warn:
        annotate.assert_called_once_with("kernels", "summary", "warning")
    else:
        annotate.assert_not_called()


@pytest.mark.parametrize(
    "missing",
    ["artifact_dir", "coverage_group", "coverage_retry", "coverage_timeout_in_minutes"],
)
def test_incomplete_manifest_stops_before_upload(
    tmp_path, monkeypatch, two_shard_plan, missing
):
    monkeypatch.delenv("VLLM_CI_RUNTIME_SHARD", raising=False)
    monkeypatch.setattr(
        runtime_shard, "plan_step", Mock(return_value=(two_shard_plan, "ok"))
    )
    manifest = _manifest([_shard_entry("a"), _shard_entry("b")])
    del manifest[missing]
    (tmp_path / unblock_jobs.DEFERRED_FILE).write_text(json.dumps(manifest))
    agent = FakeAgent({"more-jobs-job-a": "a"})
    monkeypatch.setattr(unblock_jobs.subprocess, "run", agent.run)

    with pytest.raises(KeyError, match=missing):
        unblock_jobs.main(["unblock_jobs.py", "1", str(tmp_path)])
    assert not agent.uploads
    assert unblock_jobs.UPLOADED_META_KEY not in agent.meta_data


def test_rounds_have_separate_coverage_checks(tmp_path, monkeypatch, two_shard_plan):
    monkeypatch.delenv("VLLM_CI_RUNTIME_SHARD", raising=False)
    monkeypatch.setattr(
        runtime_shard, "plan_step", lambda *a, **kw: (two_shard_plan, "planned 2 shards")
    )
    entries = [_shard_entry("a"), _shard_entry("b")]
    (tmp_path / unblock_jobs.DEFERRED_FILE).write_text(json.dumps(_manifest(entries)))
    agent = FakeAgent({"more-jobs-job-a": "a"})
    monkeypatch.setattr(unblock_jobs.subprocess, "run", agent.run)
    unblock_jobs.main(["unblock_jobs.py", "1", str(tmp_path)])
    cov1 = _step_from_groups(
        agent.uploads[-1]["steps"], "runtime-shard-coverage-check-more-jobs-1"
    )
    assert cov1["depends_on"] == ["a"]
    assert cov1["timeout_in_minutes"] == 17
    assert cov1["retry"] == {"automatic": True}
    assert any(g.get("group") == "Coverage" for g in agent.uploads[-1]["steps"])
    # Round 2's upload command uses the original artifact_dir, not tmp_path.
    upload2 = _step_from_groups(agent.uploads[-1]["steps"], "upload-more-jobs-2")
    assert "'.buildkite/deferred/deferred_steps.json'" in upload2["commands"][0]
    assert str(tmp_path) not in upload2["commands"][0]

    agent.meta_data["more-jobs-2-job-b"] = "b"
    unblock_jobs.main(["unblock_jobs.py", "2", str(tmp_path)])
    cov2 = _step_from_groups(
        agent.uploads[-1]["steps"], "runtime-shard-coverage-check-more-jobs-2"
    )
    assert cov2["depends_on"] == ["b"]
    assert cov2["label"] == ":mag: Check every test ran (more jobs #2)"


def test_unblock_jobs_runs_standalone_without_pipeline_generator_on_sys_path(
    tmp_path, monkeypatch, fake_global_config
):
    """The copied files in deferred/ must run with stdlib only (no constants.py
    or pydantic), as they do on a plain CPU agent."""
    _make_test_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BUILDKITE_JOB_ID", raising=False)

    fake_global_config["list_file_diff"] = ["unrelated.py"]
    step = Step(
        label=":nvidia: (L4) Kernels",
        key="kernels",
        device="l4",
        working_dir="/vllm-workspace/tests",
        commands=["pytest -v -s test_a.py test_b.py"],
        automatic_shard=True,
        timeout_in_minutes=45,
        source_file_dependencies=["vllm/"],
    )
    groups = buildkite_step.convert_group_step_to_buildkite_step({"Kernels": [step]})
    _, deferred = buildkite_step.split_deferred_steps(groups)
    write_deferred_steps(deferred, ".buildkite")
    artifact_dir = tmp_path / ".buildkite" / unblock_jobs.DEFERRED_DIR

    # Run in a clean subprocess with PYTHONPATH cleared and a fake buildkite-agent
    # on PATH; no timings server needed (fallback plan still exercises runtime_shard).
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uploaded_file = tmp_path / "uploaded.json"
    fake_bk = bin_dir / "buildkite-agent"
    fake_bk.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "meta-data" ] && [ "$2" = "keys" ]; then echo "more-jobs-job-kernels"; exit 0; fi\n'
        'if [ "$1" = "meta-data" ] && [ "$2" = "get" ]; then echo "kernels"; exit 0; fi\n'
        'if [ "$1" = "meta-data" ] && [ "$2" = "set" ]; then exit 0; fi\n'
        f'if [ "$1" = "pipeline" ] && [ "$2" = "upload" ]; then cp "$3" "{uploaded_file}"; exit 0; fi\n'
        'if [ "$1" = "annotate" ]; then exit 0; fi\n'
        "exit 1\n"
    )
    fake_bk.chmod(0o755)

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        # Force fallback plan immediately without hitting the network.
        "VLLM_CI_RUNTIME_SHARD": "on",
    }
    # Patch TIMINGS_URL in the copied runtime_shard.py to an invalid local port
    # so the test never touches the network and falls back cleanly.
    copied_rs = artifact_dir / "runtime_shard.py"
    copied_rs.write_text(
        copied_rs.read_text().replace(
            'TIMINGS_URL = "https://ci.vllm.ai/api/timings/latest"',
            'TIMINGS_URL = "http://127.0.0.1:1/timings"',
        )
    )

    # Place shadow stdlib modules in both the checkout root and artifact_dir to
    # prove `python3 -I` never imports PR-controlled modules from either place.
    shadow_marker = tmp_path / "shadow_ran"
    shadow_code = f'open({str(shadow_marker)!r}, "w").write("pwned")\nraise RuntimeError("shadow imported")\n'
    (tmp_path / "statistics.py").write_text(shadow_code)
    (artifact_dir / "statistics.py").write_text(shadow_code)

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(artifact_dir / unblock_jobs.SCRIPT_FILE),
            "1",
            str(artifact_dir),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert not shadow_marker.exists()
    uploaded = json.loads(uploaded_file.read_text())
    sharded = _step_from_groups(uploaded["steps"], "kernels")
    assert sharded["parallelism"] >= 2
    assert sharded["label"].endswith(" Shard %N/%t")
    assert runtime_shard.PLAN_ENV in sharded["env"]
    assert runtime_shard.PLUGIN_ENV in sharded["env"]
    cov = _step_from_groups(uploaded["steps"], "runtime-shard-coverage-check-more-jobs-1")
    assert cov["depends_on"] == ["kernels"]
    # Verify the packed coverage script decodes and parses as valid Python.
    cov_source = runtime_shard.unpack(cov["env"]["RUNTIME_SHARD_COVERAGE_SCRIPT"])
    compile(cov_source, "runtime_shard_coverage.py", "exec")


def test_deferred_step_does_not_pollute_one_job_reasons(monkeypatch, fake_global_config):
    fake_global_config["automatic_shard_default"] = True
    fake_global_config["list_file_diff"] = ["unrelated.py"]
    buildkite_step.ONE_JOB_REASONS.clear()

    step = Step(
        label="Custom script",
        key="custom-script",
        device="l4",
        commands=["bash run.sh"],
        source_file_dependencies=["vllm/"],
    )
    groups = buildkite_step.convert_group_step_to_buildkite_step({"Misc": [step]})
    assert groups[0].steps[0].deferred is True
    assert "custom-script" not in buildkite_step.ONE_JOB_REASONS

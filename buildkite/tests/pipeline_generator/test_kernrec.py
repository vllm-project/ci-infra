"""The kernel-launch recorder opt-in (VLLM_CI_KERNREC).

Off, nothing changes: no setup command, no artifact paths. On, every GPU step
sources the setup script from the generating ci-infra branch and uploads
`.kernrec/**` with an explicit CUDA or ROCm backend. Docker-build and
no-plugin steps stay untouched.
"""

import buildkite_step
import pytest
import recorder_switches
import subprocess
from step import Step

pytestmark = pytest.mark.usefixtures("fake_global_config")


def _gpu_step(**overrides):
    fields = {
        "label": ":nvidia: (H100) Kernels",
        "key": "kernels",
        "group": "kernels",
        "commands": ["pytest -v -s kernels/core"],
        "device": "h100",
        "num_devices": 1,
        "working_dir": "tests",
    }
    fields.update(overrides)
    return Step(**fields)


def _render(step):
    group = buildkite_step.convert_group_step_to_buildkite_step({step.group: [step]})[0]
    steps = group["steps"] if isinstance(group, dict) else group.steps
    return next(
        s
        for s in steps
        if getattr(s, "key", None) == step.key
        or (isinstance(s, dict) and s.get("key") == step.key)
    )


def _commands(rendered):
    return rendered["commands"] if isinstance(rendered, dict) else rendered.commands


def _artifact_paths(rendered):
    return (
        rendered.get("artifact_paths")
        if isinstance(rendered, dict)
        else rendered.artifact_paths
    )


def test_off_by_default(monkeypatch):
    monkeypatch.delenv(recorder_switches.KERNREC_ENV_VAR, raising=False)
    rendered = _render(_gpu_step())
    assert not any("kernrec" in c for c in _commands(rendered))
    assert not _artifact_paths(rendered)


def test_on_arms_gpu_steps_from_the_generating_branch(monkeypatch):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv("VLLM_CI_BRANCH", "my-branch")
    rendered = _render(_gpu_step())
    commands = _commands(rendered)

    setup = [c for c in commands if "ci_setup.sh" in c]
    assert len(setup) == 1
    assert (
        "ci-infra/my-branch/buildkite/ci_selector/recorders/kernrec/ci_setup.sh"
        in setup[0]
    )
    # Setup runs before the step's own commands and after the cd, so the
    # script itself must find the checkout root (it uses git for that).
    assert commands.index(setup[0]) < commands.index(
        next(c for c in commands if "pytest -v -s kernels/core" in c)
    )
    # A download failure must not fail the step.
    assert setup[0].rstrip().endswith('echo "kernrec: setup skipped"; }')
    assert "KERNREC_BACKEND=cuda" in setup[0]
    assert 'KERNREC_BRANCH="my-branch"' in setup[0]
    # _prepare_commands turns single quotes into double quotes; the command
    # must not depend on any.
    assert "'" not in setup[0]
    assert _artifact_paths(rendered) == [buildkite_step.KERNREC_ARTIFACT_PATH]


def test_on_defaults_to_main_branch(monkeypatch):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.delenv("VLLM_CI_BRANCH", raising=False)
    rendered = _render(_gpu_step())
    setup = next(c for c in _commands(rendered) if "kernrec" in c)
    assert "ci-infra/main/buildkite/ci_selector/recorders/kernrec/ci_setup.sh" in setup


def test_on_leaves_docker_build_steps_alone(monkeypatch):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    rendered = _render(
        _gpu_step(
            label=":docker: build image",
            key="image-build",
            device=None,
            working_dir=None,
        )
    )
    assert not any("kernrec" in c for c in _commands(rendered))
    assert not _artifact_paths(rendered)


def test_on_leaves_no_plugin_steps_alone(monkeypatch):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    rendered = _render(_gpu_step(no_plugin=True))
    assert not any("kernrec" in c for c in _commands(rendered))
    assert not _artifact_paths(rendered)


@pytest.mark.parametrize(
    "key,switch,other",
    [
        ("image-build", "KERNREC_ENV_VAR", "KERNREC_AMD_ENV_VAR"),
        ("image-build-amd", "KERNREC_AMD_ENV_VAR", "KERNREC_ENV_VAR"),
    ],
)
def test_recorder_opt_in_requests_matching_build_symbol_maps(
    monkeypatch, fake_global_config, key, switch, other
):
    monkeypatch.setenv(getattr(recorder_switches, switch), "1")
    monkeypatch.delenv(getattr(recorder_switches, other), raising=False)
    fake_global_config["run_amd"] = True
    step = _gpu_step(key=key, label=":docker: build image", env={"EXISTING": "value"})
    rendered = _render(step)
    assert rendered.env == {"EXISTING": "value", "VLLM_KERNEL_SYMBOL_MAP": "1"}
    assert not any("kernrec" in command for command in _commands(rendered))
    monkeypatch.delenv(getattr(recorder_switches, switch))
    monkeypatch.setenv(getattr(recorder_switches, other), "1")
    assert _render(step).env == {"EXISTING": "value"}


def test_on_leaves_skipped_steps_alone(monkeypatch):
    """A step in KERNREC_SKIP_STEPS runs as if the recorder were off: no setup,
    no artifact paths, so no row, and the selector keeps it."""
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    (key,) = [k for k in buildkite_step.KERNREC_SKIP_STEPS if k == "quantization"]
    rendered = _render(_gpu_step(key=key, label=":nvidia: (H200) Quantization"))
    assert not any("kernrec" in c for c in _commands(rendered))
    assert not _artifact_paths(rendered)
    # and a neighbour still records
    assert any("kernrec" in c for c in _commands(_render(_gpu_step())))


def _rendered_groups(*steps):
    groups = {}
    for s in steps:
        groups.setdefault(s.group, []).append(s)
    return buildkite_step.convert_group_step_to_buildkite_step(groups)


def test_collect_group_depends_on_the_recording_steps(monkeypatch, fake_global_config):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv("VLLM_CI_BRANCH", "my-branch")
    fake_global_config["nightly"] = "1"  # every step runs, none is blocked
    groups = _rendered_groups(
        _gpu_step(key="kernels", group="kernels"),
        _gpu_step(key="fusion", group="compile", label=":nvidia: (H100) Fusion"),
    )
    collect = buildkite_step.kernrec_collect_group(groups)
    assert collect.group == buildkite_step.KERNREC_COLLECT_GROUP
    (step,) = collect.steps
    assert step.key == buildkite_step.KERNREC_COLLECT_KEY
    assert set(step.env["CI_SELECTOR_COLLECT_WAIT_FOR"].split()) == {
        "kernels",
        "fusion",
    }
    assert step.depends_on == [], "waited for in the command, not by depends_on"
    assert step.allow_dependency_failure is True, (
        "a failed job's recording is still evidence"
    )
    assert step.soft_fail is True, "publishing must not turn the build red"
    assert (
        "ci-infra/my-branch/buildkite/ci_selector/recorders/kernrec/collect.sh"
        in step.commands[-1]
    )
    assert step.agents["queue"] == buildkite_step.AgentQueue.SMALL_CPU_PREMERGE.value


def test_collect_group_waits_for_both_recording_backends_and_their_images(
    monkeypatch, fake_global_config
):
    """Armed AMD mirrors now contribute recordings, host-only steps do not."""
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, "1")
    fake_global_config["nightly"] = "1"
    fake_global_config["run_amd"] = True
    groups = _rendered_groups(
        _gpu_step(
            key="image-build",
            group="build",
            label=":docker: build image",
            commands=["docker build ."],
        ),
        _gpu_step(
            key="kernels",
            depends_on=["image-build"],
            mirror={"amd": {"device": "mi300_1"}},
        ),
        _gpu_step(key="host", group="host", label="Host step", no_plugin=True),
    )
    keys = [s.key for g in groups for s in g.steps if hasattr(s, "commands")]
    assert {"amd-kernels", "host"} <= set(keys), f"premise: {keys}"
    (step,) = buildkite_step.kernrec_collect_group(groups).steps
    assert step.depends_on == ["image-build"], "the image build uploads the symbol map"
    assert set(step.env["CI_SELECTOR_COLLECT_WAIT_FOR"].split()) == {
        "kernels",
        "amd-kernels",
    }, "both recording backends"


@pytest.mark.parametrize("mirror", [False, True])
def test_amd_uses_rocm_setup_artifacts_and_finish(
    monkeypatch, fake_global_config, mirror
):
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, "1")
    fake_global_config["run_amd"] = True
    fake_global_config["nightly"] = "1"
    step = _gpu_step(
        **(
            {"mirror": {"amd": {"device": "mi300_1"}}}
            if mirror
            else {"device": "mi300_1"}
        )
    )
    groups = _rendered_groups(step)
    key = "amd-kernels" if mirror else "kernels"
    rendered = next(s for g in groups for s in g.steps if s.key == key)
    commands = _commands(rendered)
    joined = "\n".join([*commands, *rendered.env.values()])
    assert "KERNREC_BACKEND=rocm" in joined
    assert "KERNREC_BACKEND=cuda" not in joined
    assert joined.index("KERNREC_BACKEND=rocm") < joined.index(
        "pytest -v -s kernels/core"
    )
    assert joined.index("pytest -v -s kernels/core") < joined.index("kernrec_finish")
    assert buildkite_step.KERNREC_ARTIFACT_PATH in _artifact_paths(rendered)


@pytest.mark.parametrize("nodes", [None, 1, 2])
def test_amd_multinode_mirrors_stay_unarmed_without_affecting_cuda(
    monkeypatch, fake_global_config, nodes
):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, "1")
    fake_global_config["run_amd"] = True
    fake_global_config["nightly"] = "1"
    groups = _rendered_groups(
        _gpu_step(mirror={"amd": {"device": "mi300_1", "num_nodes": nodes}})
    )
    steps = {step.key: step for group in groups for step in group.steps}
    assert buildkite_step._carries(steps["kernels"], "kernrec")
    amd = steps["amd-kernels"]
    armed = nodes != 2
    assert buildkite_step._carries(amd, "kernrec") is armed
    assert (buildkite_step.KERNREC_ARTIFACT_PATH in amd.artifact_paths) is armed
    assert ("kernrec_finish" in amd.env["VLLM_TEST_COMMANDS"]) is armed
    (collect,) = buildkite_step.kernrec_collect_group(groups).steps
    waits_for = collect.env["CI_SELECTOR_COLLECT_WAIT_FOR"].split()
    assert ("amd-kernels" in waits_for) is armed


def test_amd_skip_prefix_unarms_only_the_amd_mirror(monkeypatch, fake_global_config):
    """rocprofiler-sdk dispatch tracing segfaults the TurboQuant eval server, so
    its AMD mirror runs unrecorded and the CUDA step still records."""
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, "1")
    fake_global_config["run_amd"] = True
    fake_global_config["nightly"] = "1"
    (prefix,) = buildkite_step.KERNREC_AMD_SKIP_STEP_PREFIXES
    key = f"{prefix}k8v4"
    groups = _rendered_groups(
        _gpu_step(key=key, mirror={"amd": {"device": "mi355_dpx"}}),
        _gpu_step(key="kernels", mirror={"amd": {"device": "mi355_dpx"}}),
    )
    steps = {step.key: step for group in groups for step in group.steps}
    assert buildkite_step._carries(steps[key], "kernrec")
    skipped = steps[f"amd-{key}"]
    assert not buildkite_step._carries(skipped, "kernrec")
    assert buildkite_step.KERNREC_ARTIFACT_PATH not in (skipped.artifact_paths or [])
    assert buildkite_step._carries(steps["amd-kernels"], "kernrec")
    (collect,) = buildkite_step.kernrec_collect_group(groups).steps
    waits_for = collect.env["CI_SELECTOR_COLLECT_WAIT_FOR"].split()
    assert f"amd-{key}" not in waits_for
    assert "amd-kernels" in waits_for


def test_amd_skip_steps_unarm_only_their_exact_amd_mirror(
    monkeypatch, fake_global_config
):
    """Steps that can never give a usable ROCm row (no GPU work, or a fork
    after GPU use) run unrecorded on AMD; their CUDA steps, and AMD mirrors
    whose keys extend or share a prefix with theirs, still record."""
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, "1")
    fake_global_config["run_amd"] = True
    fake_global_config["nightly"] = "1"
    skipped = set(buildkite_step.KERNREC_AMD_SKIP_STEPS)
    assert skipped == {
        "torch-stable-abi-audit",
        "pytorch-nightly-dependency-override-check",
        "engine-preprocess-error-handling",
    }
    armed = {"engine", "engine-1-gpu", "engine-preprocess-error-handling-2"}
    groups = _rendered_groups(
        *(
            _gpu_step(key=key, mirror={"amd": {"device": "mi355_dpx"}})
            for key in sorted(skipped | armed)
        )
    )
    steps = {step.key: step for group in groups for step in group.steps}
    for key in skipped | armed:
        assert buildkite_step._carries(steps[key], "kernrec")
        amd = steps[f"amd-{key}"]
        assert buildkite_step._carries(amd, "kernrec") is (key in armed)
        assert (buildkite_step.KERNREC_ARTIFACT_PATH in (amd.artifact_paths or [])) is (
            key in armed
        )
    (collect,) = buildkite_step.kernrec_collect_group(groups).steps
    waits_for = set(collect.env["CI_SELECTOR_COLLECT_WAIT_FOR"].split())
    assert waits_for == skipped | armed | {f"amd-{key}" for key in armed}


@pytest.mark.parametrize("device", sorted(buildkite_step.KERNREC_AMD_SKIP_DEVICES))
@pytest.mark.parametrize("mirror", [False, True])
def test_amd_skip_devices_stay_unarmed(monkeypatch, fake_global_config, device, mirror):
    """A device the ROCm recorder has not run on stays unrecorded, as its own
    step or as a mirror; the mirrored CUDA step still records."""
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, "1")
    fake_global_config["run_amd"] = True
    fake_global_config["nightly"] = "1"
    step = _gpu_step(
        **({"mirror": {"amd": {"device": device}}} if mirror else {"device": device})
    )
    steps = {s.key: s for group in _rendered_groups(step) for s in group.steps}
    amd = steps["amd-kernels" if mirror else "kernels"]
    assert not buildkite_step._carries(amd, "kernrec")
    assert buildkite_step.KERNREC_ARTIFACT_PATH not in (amd.artifact_paths or [])
    if mirror:
        assert buildkite_step._carries(steps["kernels"], "kernrec")


@pytest.mark.parametrize("cuda,amd", [(1, 0), (0, 1)])
def test_cuda_and_amd_switches_arm_their_backend_alone(
    monkeypatch, fake_global_config, cuda, amd
):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, str(cuda))
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, str(amd))
    fake_global_config["run_amd"] = True
    fake_global_config["nightly"] = "1"
    groups = _rendered_groups(
        _gpu_step(key="image-build", label=":docker: build image"),
        _gpu_step(key="image-build-amd", label=":docker: build image"),
        _gpu_step(
            key="kernels",
            depends_on=["image-build"],
            mirror={"amd": {"device": "mi300_1", "depends_on": ["image-build-amd"]}},
        ),
    )
    steps = {step.key: step for group in groups for step in group.steps}
    assert buildkite_step._carries(steps["kernels"], "kernrec") is bool(cuda)
    assert buildkite_step._carries(steps["amd-kernels"], "kernrec") is bool(amd)
    (collect,) = buildkite_step.kernrec_collect_group(groups).steps
    armed = ["amd-kernels"] if amd else ["kernels"]
    assert collect.env["CI_SELECTOR_COLLECT_WAIT_FOR"].split() == armed
    assert collect.depends_on == [steps[armed[0]].depends_on[0]]
    assert collect.env["KERNREC_EXPECTED_JOBS_CUDA"] == str(cuda)
    assert collect.env["KERNREC_EXPECTED_JOBS_ROCM"] == str(amd)


def test_collect_step_counts_armed_jobs_per_backend(monkeypatch, fake_global_config):
    """Each backend publishes on its own, so each needs its own denominator:
    vllm/ci #97886 published ROCm with every CUDA recording lost, and passed."""
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, "1")
    fake_global_config["nightly"] = "1"
    fake_global_config["run_amd"] = True
    groups = _rendered_groups(
        _gpu_step(key="kernels", mirror={"amd": {"device": "mi300_1"}}),
        _gpu_step(key="sharded", group="g2", label="Sharded", parallelism=3),
        _gpu_step(key="host", group="host", label="Host step", no_plugin=True),
    )
    (collect,) = buildkite_step.kernrec_collect_group(groups).steps
    assert collect.env["KERNREC_EXPECTED_JOBS_CUDA"] == "4", "a shard is a job"
    assert collect.env["KERNREC_EXPECTED_JOBS_ROCM"] == "1", "the mirror"


def test_collect_group_skips_deferred_steps(monkeypatch, fake_global_config):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    # Not a nightly and no matching file diff: the generator leaves the step
    # out as deferred, so the collect step must not depend on it.
    groups = _rendered_groups(_gpu_step(key="kernels", group="kernels"))
    assert all(s.deferred for s in groups[0].steps)
    (step,) = buildkite_step.kernrec_collect_group(groups).steps
    assert step.depends_on == [], (
        "a dependency that never starts would hold the step forever"
    )


def test_collect_group_uses_postmerge_queue_on_main(monkeypatch, fake_global_config):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    fake_global_config["branch"] = "main"
    fake_global_config["nightly"] = "1"
    (step,) = buildkite_step.kernrec_collect_group(_rendered_groups(_gpu_step())).steps
    assert step.agents["queue"] == buildkite_step.AgentQueue.SMALL_CPU_POSTMERGE.value


def test_collect_step_serializes_allow_dependency_failure(monkeypatch):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    (step,) = buildkite_step.kernrec_collect_group(_rendered_groups(_gpu_step())).steps
    assert step.to_yaml()["allow_dependency_failure"] is True
    assert step.dict(exclude_none=True)["allow_dependency_failure"] is True


def test_on_finishes_the_sidecar_as_the_last_command(monkeypatch):
    """The EXIT trap in ci_setup.sh is replaced by vLLM's OTel prelude, so the
    generator records the exit status itself: after the step's commands,
    right before the exit."""
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.setenv("CONTINUE_ON_FAILURE", "1")
    commands = _commands(_render(_gpu_step()))
    finish = [c for c in commands if "kernrec_finish" in c]
    assert len(finish) == 1
    assert "'" not in finish[0]
    assert "CI_OVERALL_STATUS" in finish[0], "records the status the step exits with"
    test_cmd = next(c for c in commands if "pytest -v -s kernels/core" in c)
    exit_cmd = next(
        c for c in commands if c.startswith("exit ") and "CI_OVERALL_STATUS" in c
    )
    assert (
        commands.index(test_cmd)
        < commands.index(finish[0])
        == commands.index(exit_cmd) - 1
    )


def test_on_finishes_the_sidecar_without_continue_on_failure(monkeypatch):
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    monkeypatch.delenv("CONTINUE_ON_FAILURE", raising=False)
    commands = _commands(_render(_gpu_step()))
    assert "kernrec_finish" in commands[-1], (
        "last, since there is no exit line to precede"
    )


def test_finish_stays_off_with_the_recorder(monkeypatch):
    monkeypatch.delenv(recorder_switches.KERNREC_ENV_VAR, raising=False)
    monkeypatch.setenv("CONTINUE_ON_FAILURE", "1")
    assert not any("kernrec_finish" in c for c in _commands(_render(_gpu_step())))


@pytest.mark.parametrize(
    "command",
    [
        buildkite_step._kernrec_setup_command("rocm"),
        buildkite_step._kernrec_finish_command(),
    ],
)
def test_amd_recorder_helpers_do_not_mask_an_earlier_command_failure(command):
    result = subprocess.run(["bash", "-c", "false && " + command.replace("$$", "$")])
    assert result.returncode == 1


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("kernrec,fnrec", [(0, 0), (1, 0), (0, 1), (1, 1)])
@pytest.mark.parametrize(
    "command,returncode",
    [
        ("case yes in yes) export RECORDER_TEST_VALUE=ready ;; esac\n", 0),
        ("export RECORDER_TEST_VALUE=ready # trailing comment", 0),
        ("read -r RECORDER_TEST_VALUE <<'EOF'\nready\nEOF\n", 0),
        ("export RECORDER_TEST_VALUE=ready\nfalse # final failure", 1),
    ],
)
def test_amd_multiline_commands_preserve_state_status_and_recorder_epilogues(
    monkeypatch,
    fake_global_config,
    tmp_path,
    mirror,
    kernrec,
    fnrec,
    command,
    returncode,
):
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, str(kernrec))
    monkeypatch.setenv(recorder_switches.FNREC_ENV_VAR, str(fnrec))
    monkeypatch.delenv("CONTINUE_ON_FAILURE", raising=False)
    fake_global_config["run_all"] = True
    monkeypatch.setattr(buildkite_step, "get_amd_setup_commands", lambda: [])
    monkeypatch.setattr(
        buildkite_step,
        "_kernrec_setup_command",
        lambda backend="cuda": (
            'kernrec_finish() { printf "kernrec:%s:%s\\n" '
            '"$$1" "$$RECORDER_TEST_VALUE"; }'
        ),
    )
    monkeypatch.setattr(buildkite_step, "_fnrec_setup_commands", lambda *args: [])
    monkeypatch.setattr(
        buildkite_step,
        "_fnrec_pack_command",
        lambda: 'printf "fnrec:%s\\n" "$$RECORDER_TEST_VALUE"',
    )
    step = _gpu_step(
        working_dir=str(tmp_path),
        commands=[command, 'test "$$RECORDER_TEST_VALUE" = ready'],
        **(
            {"mirror": {"amd": {"device": "mi300_1", "dind": False}}}
            if mirror
            else {"device": "mi300_1", "dind": False}
        ),
    )
    key = "amd-kernels" if mirror else "kernels"
    rendered = next(s for g in _rendered_groups(step) for s in g.steps if s.key == key)
    script = rendered.env["VLLM_TEST_COMMANDS"].replace("$$", "$")
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == returncode, result.stderr
    lines = result.stdout.splitlines()
    assert ("kernrec:0:ready" in lines) is bool(kernrec and returncode == 0)
    assert ("fnrec:ready" in lines) is bool(fnrec and returncode == 0)


def _timeout(rendered):
    return (
        rendered.get("timeout_in_minutes")
        if isinstance(rendered, dict)
        else rendered.timeout_in_minutes
    )


def test_recording_gives_steps_a_timeout_margin(monkeypatch):
    """A recording run timed out steps whose tests all passed, because they
    finish within a minute of their limit even without a recorder."""
    step = _gpu_step(timeout_in_minutes=40)
    monkeypatch.delenv(recorder_switches.KERNREC_ENV_VAR, raising=False)
    # The last assertion below is about kernrec only: fnrec arms no_plugin steps.
    monkeypatch.delenv(recorder_switches.FNREC_ENV_VAR, raising=False)
    assert _timeout(_render(step)) == 40
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    assert _timeout(_render(step)) == 60, "RECORDING_MIN_EXTRA_MINUTES beats 1.25x here"
    assert _timeout(_render(_gpu_step(timeout_in_minutes=40, no_plugin=True))) == 40, (
        "no recorder on the step, no margin"
    )


def test_collect_waits_for_recording_steps_in_its_command_up_to_a_cap(
    monkeypatch, fake_global_config
):
    """The collect waits for the recording steps in its command, not through
    depends_on, and fixes no deadline in its env (test_collect_step.py runs
    the wait)."""
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    fake_global_config["nightly"] = "1"
    (step,) = buildkite_step.kernrec_collect_group(_rendered_groups(_gpu_step())).steps
    assert not any("DEADLINE" in name for name in step.env), (
        "nothing time-dependent is fixed when the pipeline is generated"
    )
    assert step.commands[0] == buildkite_step.COLLECT_WAIT
    assert step.timeout_in_minutes > buildkite_step.COLLECT_AFTER_MINUTES
    # every runtime variable is escaped from upload-time interpolation
    import re

    assert not re.search(
        r"(?<!\$)\$(?!\$)[A-Za-z_({]", step.commands[0].replace("$$", "")
    )


def _clear_recorders(monkeypatch):
    for name in ("KERNREC_ENV_VAR", "KERNREC_AMD_ENV_VAR", "FNREC_ENV_VAR"):
        monkeypatch.delenv(getattr(recorder_switches, name), raising=False)


def _amd_limits(minutes):
    """Rendered limits of a native AMD step and an AMD mirror, keyed by step key."""
    groups = _rendered_groups(
        _gpu_step(mirror={"amd": {"device": "mi300_1", "timeout_in_minutes": minutes}}),
        _gpu_step(
            key="native",
            label=":amd: (MI300) Native",
            device="mi300_1",
            dind=False,
            timeout_in_minutes=minutes,
        ),
    )
    return {s.key: s.timeout_in_minutes for g in groups for s in g.steps}


@pytest.mark.parametrize("minutes, expected", [(20, 40), (100, 125)])
def test_recorded_nvidia_step_gets_the_larger_margin(
    monkeypatch, fake_global_config, minutes, expected
):
    """At least RECORDING_MIN_EXTRA_MINUTES, else the NVIDIA factor."""
    _clear_recorders(monkeypatch)
    monkeypatch.setenv(recorder_switches.KERNREC_ENV_VAR, "1")
    fake_global_config["nightly"] = "1"
    assert _render(_gpu_step(timeout_in_minutes=minutes)).timeout_in_minutes == expected


@pytest.mark.parametrize("minutes, expected", [(20, 40), (55, 110), (200, 360)])
def test_recorded_amd_steps_get_the_amd_margin(
    monkeypatch, fake_global_config, minutes, expected
):
    """Native AMD steps and AMD mirrors, after the three-hour AMD cap
    (vllm/ci #96785 timed out two recorded AMD jobs at their plain limits)."""
    _clear_recorders(monkeypatch)
    monkeypatch.setenv(recorder_switches.KERNREC_AMD_ENV_VAR, "1")
    fake_global_config["nightly"] = "1"
    fake_global_config["run_amd"] = True
    limits = _amd_limits(minutes)
    assert limits["amd-kernels"] == expected
    assert limits["native"] == expected


def test_unrecorded_steps_keep_their_limits(monkeypatch, fake_global_config):
    _clear_recorders(monkeypatch)
    fake_global_config["nightly"] = "1"
    fake_global_config["run_amd"] = True
    assert _render(_gpu_step(timeout_in_minutes=20)).timeout_in_minutes == 20
    limits = _amd_limits(55)
    assert (limits["amd-kernels"], limits["native"]) == (55, 55)

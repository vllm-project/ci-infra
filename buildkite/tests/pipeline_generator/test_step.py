import http.client
import io
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import buildkite_step
from constants import AgentQueue, Platform
from pipeline_generator import select_steps_and_dependencies
from step import Step, group_steps, read_steps_from_job_dir

pytestmark = pytest.mark.usefixtures("fake_global_config")

TEST_JOB_DIR = Path(__file__).resolve().parent / "test_files" / "test_jobs"


def _render_single_step(step):
    return buildkite_step.convert_group_step_to_buildkite_step(
        {
            step.group: [step],
        }
    )[0]


def test_read_steps_from_job_dir():
    steps = read_steps_from_job_dir(str(TEST_JOB_DIR))
    steps_by_label = {step.label: step for step in steps}

    assert len(steps) == 8
    assert steps_by_label["Test A"].group == "bb"
    assert steps_by_label["Test A"].commands == [
        'echo "Test A"',
        'echo "Test A.B"',
    ]
    assert steps_by_label["Test D"].num_nodes == 2
    assert steps_by_label["Test D"].num_devices == 4
    assert steps_by_label["Test E"].group == "a"


def test_group_steps_sorts_steps_within_each_group():
    steps = read_steps_from_job_dir(str(TEST_JOB_DIR))
    grouped_steps = group_steps(steps)

    assert set(grouped_steps) == {"a", "bb"}
    assert [step.label for step in grouped_steps["a"]] == [
        "Test E",
        "Test F",
        "Test G",
        "Test H",
    ]
    assert [step.label for step in grouped_steps["bb"]] == [
        "Test A",
        "Test B",
        "Test C",
        "Test D",
    ]


def test_selected_steps_include_transitive_dependencies():
    steps = [
        Step(label="Image", key="image-build", commands=["build"]),
        Step(
            label="Prepare",
            key="prepare",
            depends_on=["image-build"],
            commands=["prepare"],
        ),
        Step(
            label="Test",
            key="test",
            depends_on=["prepare"],
            commands=["test"],
        ),
        Step(label="Other", key="other", commands=["other"]),
    ]

    selected, selected_keys = select_steps_and_dependencies(steps, frozenset({"test"}))

    assert [step.key for step in selected] == [
        "image-build",
        "prepare",
        "test",
    ]
    assert selected_keys == frozenset({"image-build", "prepare", "test"})


def test_selected_steps_reject_unknown_key():
    with pytest.raises(ValueError, match="Unknown CI step key.*missing"):
        select_steps_and_dependencies(
            [Step(label="Test", key="test", commands=["test"])],
            frozenset({"missing"}),
        )


def test_selected_steps_support_label_generated_keys():
    # Steps without an explicit key are uploaded with a label-derived key, so
    # retry builds reference them by that generated key.
    steps = [
        Step(label="Image", key="image-build", commands=["build"]),
        Step(
            label=":nvidia: (H200) Rust Frontend OpenAI Coverage",
            depends_on=["image-build"],
            commands=["test"],
        ),
    ]

    selected, selected_keys = select_steps_and_dependencies(
        steps, frozenset({"-nvidia--h200-rust-frontend-openai-coverage"})
    )

    assert [step.key for step in selected] == [
        "image-build",
        "-nvidia--h200-rust-frontend-openai-coverage",
    ]
    assert selected_keys == frozenset(
        {"image-build", "-nvidia--h200-rust-frontend-openai-coverage"}
    )


@pytest.mark.parametrize(
    ("key", "generated_key"),
    [
        ("multi-modal-processor", "multi-modal-processor"),
        (None, "multimodal-processor"),
    ],
)
def test_selected_steps_support_amd_mirror_keys(fake_global_config, key, generated_key):
    steps = [
        Step(label="AMD image", key="image-build-amd", commands=["build"]),
        Step(
            label="Multimodal Processor",
            group="Models - Multimodal",
            key=key,
            commands=["test"],
            mirror={
                "amd": {
                    "device": "mi355_1",
                    "dind": False,
                    "depends_on": ["image-build-amd"],
                }
            },
        ),
        Step(label="Other", key="other", commands=["other"]),
    ]

    selected, selected_keys = select_steps_and_dependencies(
        steps, frozenset({f"amd-{generated_key}"})
    )
    fake_global_config["only_step_keys"] = selected_keys
    groups = buildkite_step.convert_group_step_to_buildkite_step(group_steps(selected))
    generated_keys = [job.key for group in groups for job in group.steps]

    assert [step.key for step in selected] == [
        "image-build-amd",
        generated_key,
    ]
    assert selected_keys == frozenset({"image-build-amd", f"amd-{generated_key}"})
    # The NVIDIA parent is neither emitted nor blocked; the mirror runs unblocked.
    assert generated_keys == ["image-build-amd", f"amd-{generated_key}"]


def test_an_optional_step_named_by_the_selector_runs_unblocked(fake_global_config):
    """The selector treats optional steps as ordinary ones and names them in
    VLLM_CI_ONLY_STEP_KEYS when the evidence reaches them. That relies on this:
    a named step runs, optional or not. Deferred, it would be selected and still
    never run."""
    steps = [
        Step(
            label="Nightly eval", key="nightly-eval", commands=["eval"], optional=True
        ),
        Step(label="Other", key="other", commands=["other"]),
    ]
    fake_global_config["only_step_keys"] = frozenset({"nightly-eval"})
    groups = buildkite_step.convert_group_step_to_buildkite_step(group_steps(steps))
    emitted = [job for group in groups for job in group.steps]

    assert [job.key for job in emitted] == ["nightly-eval"]
    assert not any(job.deferred for job in emitted)


def test_a100_steps_are_not_emitted_but_amd_mirrors_are():
    step = Step(
        label="A100 test",
        group="GPU",
        key="a100-test",
        device="a100",
        commands=["test"],
        mirror={"amd": {"device": "mi300_2"}},
    )

    groups = buildkite_step.convert_group_step_to_buildkite_step(group_steps([step]))
    generated_keys = [job.key for group in groups for job in group.steps]

    assert "a100-test" not in generated_keys
    assert "amd-a100-test" in generated_keys


def test_selected_steps_reject_duplicate_generated_key():
    steps = [
        Step(label="Test", key="test", commands=["a"]),
        Step(label="test", commands=["b"]),
    ]

    with pytest.raises(ValueError, match="Duplicate CI step key: test"):
        select_steps_and_dependencies(steps, frozenset({"test"}))


def test_selected_steps_reject_unknown_dependency():
    step = Step(
        label="Test",
        key="test",
        depends_on=["missing"],
        commands=["test"],
    )

    with pytest.raises(
        ValueError, match="CI step test depends on unknown step missing"
    ):
        select_steps_and_dependencies([step], frozenset({"test"}))


def test_selected_steps_reject_amd_gpu_key_on_cuda_platform():
    step = Step(label="AMD GPU test", key="amd-gpu-test", device="mi300_2")

    with pytest.raises(ValueError, match="only cuda steps: amd-gpu-test"):
        select_steps_and_dependencies(
            [step], frozenset({"amd-gpu-test"}), platform=Platform.CUDA
        )


def test_selected_steps_reject_amd_mirror_key_on_cuda_platform():
    step = Step(
        label="Multimodal Processor",
        key="multimodal-processor",
        commands=["test"],
        mirror={"amd": {"device": "mi355_1"}},
    )

    with pytest.raises(ValueError, match="amd-multimodal-processor"):
        select_steps_and_dependencies(
            [step], frozenset({"amd-multimodal-processor"}), platform=Platform.CUDA
        )


def test_selected_steps_allow_non_amd_key_on_cuda_platform():
    step = Step(label="CUDA test", key="cuda-test", commands=["test"])

    selected, selected_keys = select_steps_and_dependencies(
        [step], frozenset({"cuda-test"}), platform=Platform.CUDA
    )

    assert [s.key for s in selected] == ["cuda-test"]
    assert selected_keys == frozenset({"cuda-test"})


def test_selected_steps_on_amd_platform_reject_cuda_key_but_allow_its_mirror():
    steps = [
        Step(label="AMD image build", key="image-build-amd", device="amd_cpu"),
        Step(
            label="Multimodal Processor",
            key="multimodal-processor",
            device="h100",
            commands=["test"],
            mirror={"amd": {"device": "mi355_1"}},
        ),
    ]

    with pytest.raises(ValueError, match="only amd steps: multimodal-processor"):
        select_steps_and_dependencies(
            steps, frozenset({"multimodal-processor"}), platform=Platform.AMD
        )
    _, selected_keys = select_steps_and_dependencies(
        steps, frozenset({"amd-multimodal-processor"}), platform=Platform.AMD
    )
    assert selected_keys == frozenset({"amd-multimodal-processor", "image-build-amd"})


def test_selected_step_runs_without_source_match(fake_global_config):
    fake_global_config["only_step_keys"] = frozenset({"selected"})
    step = Step(
        label="Selected",
        key="selected",
        source_file_dependencies=["unrelated.py"],
        commands=["test"],
    )

    assert buildkite_step._step_should_run(step, ["changed.py"])


def test_every_generated_job_has_a_unique_key():
    steps = read_steps_from_job_dir(str(TEST_JOB_DIR))

    buildkite_groups = buildkite_step.convert_group_step_to_buildkite_step(
        group_steps(steps)
    )
    jobs = [job for group in buildkite_groups for job in group.steps]
    keys = [job.key for job in jobs]

    assert all(keys)
    assert len(keys) == len(set(keys))
    assert "test-a" in keys


def test_explicit_step_key_is_preserved():
    step = Step(
        label="Label-derived key should not win",
        group="Keys",
        key="configured-key",
        commands=["true"],
    )

    command_step = next(
        job
        for job in _render_single_step(step).steps
        if isinstance(job, buildkite_step.BuildkiteCommandStep)
    )

    assert command_step.key == "configured-key"


def test_continue_on_failure_exits_nonzero_after_command_failure(monkeypatch):
    monkeypatch.setenv("CONTINUE_ON_FAILURE", "1")
    step = Step(
        label="Continue on failure",
        group="Failure handling",
        commands=[
            "echo before",
            "false",
            "echo after",
        ],
    )

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )
    script = " && ".join(commands).replace("$$CI_OVERALL_STATUS", "$CI_OVERALL_STATUS")

    result = subprocess.run(
        ["bash", "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert "__CI_OVERALL_STATUS" not in script
    assert "CI_OVERALL_STATUS=1" in script
    assert "after" in result.stdout
    assert result.returncode == 1


def test_otel_trace_wraps_every_command_on_trusted_main(fake_global_config):
    fake_global_config["branch"] = "main"
    step = Step(
        label="Traced",
        group="Tracing",
        commands=["export VALUE=ready", 'test "$VALUE" = ready'],
    )

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )

    assert ".buildkite/scripts/ci-otel" in commands[0]
    assert "base64 --decode" not in commands[0]
    assert len(commands[0]) < 520
    assert '. "$$CI_INFRA_OTEL_DIR/ci_otel.sh"' in commands[0]
    assert "ci_otel_start 1 " in commands[2]
    assert "export VALUE=ready" in commands[2]
    assert "ci_otel_finish" in commands[2]
    assert "ci_otel_start 2 " in commands[4]
    assert 'test "$VALUE" = ready' in commands[4]
    match = re.search(r'ci_otel_start 2 ("[^"]*"|\S+)', commands[4])
    assert match is not None
    (quoted_label,) = match.groups()
    assert shlex.split(quoted_label)[0] == "test VALUE = ready"
    assert "'" not in commands[4]


def test_otel_trace_allows_exact_api_treatment_branch(fake_global_config, monkeypatch):
    fake_global_config["branch"] = "khluu/otel"
    monkeypatch.setenv("BUILDKITE_SOURCE", "api")
    monkeypatch.setenv("CI_INFRA_OTEL_TREATMENT_BRANCH", "khluu/otel")
    step = Step(label="Treatment", commands=["pytest tests"])

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )

    assert any("ci_otel_start" in command for command in commands)


def test_otel_trace_uses_ci_otel_run_for_simple_commands(fake_global_config):
    fake_global_config["branch"] = "main"
    step = Step(
        label="Traced",
        group="Tracing",
        commands=["pytest tests", "export VALUE=ready", "python script.py"],
    )

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )

    # Simple commands use ci_otel_run
    assert "ci_otel_run 1 " in commands[2]
    assert "pytest tests" in commands[2]
    # Shell builtins use the explicit start/finish pair
    assert "ci_otel_start 2 " in commands[4]
    assert "export VALUE=ready" in commands[4]
    assert "ci_otel_finish" in commands[4]
    # Simple commands use ci_otel_run
    assert "ci_otel_run 3 " in commands[6]
    assert "python script.py" in commands[6]


def test_otel_trace_keeps_assignment_prefixed_commands_in_shell(fake_global_config):
    # Leading POSIX assignment words must run in the shell so the variables
    # apply as the job author wrote them; env would scope them to the child.
    fake_global_config["branch"] = "main"
    step = Step(
        label="Traced",
        group="Tracing",
        commands=[
            "TP_SIZE=1 pytest tests/entrypoints",
            "TP_SIZE=1 DP_SIZE=2 pytest tests/distributed",
        ],
    )

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )

    for index, command_index in ((1, 2), (2, 4)):
        command = commands[command_index]
        assert f"ci_otel_start {index} " in command
        assert "ci_otel_finish" in command
        assert "ci_otel_run" not in command
    assert "TP_SIZE=1 pytest tests/entrypoints" in commands[2]
    assert "TP_SIZE=1 DP_SIZE=2 pytest tests/distributed" in commands[4]


def test_otel_trace_labels_long_commands_in_full(fake_global_config):
    fake_global_config["branch"] = "main"
    long = "pytest -s -v evals/gsm8k/test_gsm8k_correctness.py --config-list-file=evals/gsm8k/"
    step = Step(label="Traced", commands=[long + "fp8.txt", long + "int8.txt"])

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )

    labels = [
        shlex.split(re.search(r"ci_otel_run \d+ (.*?) pytest", c).group(1))[0]
        for c in (commands[2], commands[4])
    ]
    assert labels[0] != labels[1]
    assert labels == step.commands
    assert commands[3].endswith(f'Command (2/2): {labels[1]}"')
    assert commands[2].endswith(step.commands[0])
    assert commands[4].endswith(step.commands[1])


def test_is_simple_command():
    assert buildkite_step._is_simple_command("pytest tests")
    assert buildkite_step._is_simple_command("python script.py")
    assert buildkite_step._is_simple_command("docker build .")
    assert not buildkite_step._is_simple_command("export FOO=bar")
    assert not buildkite_step._is_simple_command("cd /tmp")
    assert not buildkite_step._is_simple_command("source env.sh")
    assert not buildkite_step._is_simple_command(". env.sh")
    assert not buildkite_step._is_simple_command("pytest tests | grep pass")
    assert not buildkite_step._is_simple_command("pytest tests > out.txt")
    assert not buildkite_step._is_simple_command("pytest tests && echo done")
    assert not buildkite_step._is_simple_command("echo $HOME")
    assert not buildkite_step._is_simple_command("echo `date`")
    # Leading POSIX assignment words (single and multiple) stay in the shell
    assert not buildkite_step._is_simple_command("FOO=bar pytest tests")
    assert not buildkite_step._is_simple_command("FOO=bar BAZ=qux pytest tests")
    assert not buildkite_step._is_simple_command("FOO=bar")
    # Assignments after the program name are plain arguments, not assignments
    assert buildkite_step._is_simple_command("pytest tests FOO=bar")


def test_otel_trace_rejects_non_api_treatment_branch(fake_global_config, monkeypatch):
    fake_global_config["branch"] = "khluu/otel"
    monkeypatch.setenv("BUILDKITE_SOURCE", "webhook")
    monkeypatch.setenv("CI_INFRA_OTEL_TREATMENT_BRANCH", "khluu/otel")
    step = Step(label="Untrusted treatment", commands=["pytest tests"])

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )

    assert not any("ci_otel" in command for command in commands)


def test_otel_trace_preserves_generator_variable_injection(fake_global_config):
    fake_global_config["branch"] = "main"
    step = Step(
        label="Traced image build",
        group="Tracing",
        commands=["build $REGISTRY $REPO $BUILDKITE_COMMIT"],
    )

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={
            "$REGISTRY": "registry.example.com",
            "$REPO": "vllm-ci",
            "$BUILDKITE_COMMIT": "$$BUILDKITE_COMMIT",
        },
        setup_profile="none",
    )

    assert "build registry.example.com vllm-ci $$BUILDKITE_COMMIT" in commands[2]


def test_otel_setup_has_no_unescaped_dollar_for_pipeline_interpolation():
    # Buildkite interpolates $VAR / ${VAR} when uploading pipeline.yaml; a bare
    # $@ or $? is a hard parse error that fails the whole pipeline upload.
    # Every literal $ in the generated setup must be escaped as $$.
    setup = buildkite_step._otel_setup_command()
    stripped = setup.replace("$$", "")
    assert not re.search(r"\$(?![A-Za-z_{])", stripped)


def test_otel_setup_sources_repo_helpers(tmp_path):
    helper = tmp_path / "ci_otel.sh"
    helper.write_text(
        "ci_otel_start() { return 11; }; ci_otel_finish() { return 12; }; :\n",
        encoding="utf-8",
    )
    command = buildkite_step._otel_setup_command().replace("$$", "$")
    result = subprocess.run(
        [
            "bash",
            "-c",
            command
            + ' && test "$PYTHONPATH" = original-pythonpath'
            + ' && test "$PYTEST_ADDOPTS" = original-pytest-options'
            + " && ci_otel_start; test $? = 11"
            + " && ci_otel_finish; test $? = 12",
        ],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "CI_INFRA_OTEL_DIR": str(tmp_path),
            "PYTHONPATH": "original-pythonpath",
            "PYTEST_ADDOPTS": "original-pytest-options",
        },
    )

    assert result.returncode == 0, result.stderr


def test_otel_setup_stays_fail_open_without_git_checkout(tmp_path):
    # When CI_INFRA_OTEL_DIR is unset and the working directory is not a git
    # checkout (no .git baked into the image), the setup command must still
    # succeed under `sh -e` so the job runs untraced instead of failing.
    command = buildkite_step._otel_setup_command().replace("$$", "$")
    env = {
        key: value for key, value in os.environ.items() if key != "CI_INFRA_OTEL_DIR"
    }
    result = subprocess.run(
        ["/bin/sh", "-e", "-c", command + "\necho setup-survived"],
        check=False,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "setup-survived" in result.stdout
    assert "tracing setup skipped" in result.stderr


def test_noop_ci_otel_run_handles_assignment_prefixed_commands(tmp_path):
    # With the helper directory missing, the generated setup leaves the no-op
    # ci_otel_run in place. It must route through env so assignment-prefixed
    # commands (FOO=bar cmd) do not try to execute the assignment as a program.
    command = buildkite_step._otel_setup_command().replace("$$", "$")
    script = command + "\nci_otel_run 1 label FOO=bar env"
    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "CI_INFRA_OTEL_DIR": str(tmp_path / "missing")},
    )

    assert result.returncode == 0, result.stderr
    assert "FOO=bar" in result.stdout.splitlines()
    assert "tracing setup skipped" in result.stderr


def test_otel_setup_failure_is_soft_and_direct_command_runs(
    fake_global_config, tmp_path
):
    fake_global_config["branch"] = "main"
    output = tmp_path / "command-ran"
    step = Step(
        label="Traced",
        group="Tracing",
        commands=['printf ran > "$OUTPUT_FILE"'],
    )
    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )
    script = "\n".join(commands).replace("$$", "$")

    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "CI_INFRA_OTEL_DIR": str(tmp_path / "missing"),
            "OUTPUT_FILE": str(output),
        },
    )

    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8") == "ran"
    assert "tracing setup skipped" in result.stderr


def test_otel_does_not_change_errexit_behavior(fake_global_config, tmp_path):
    fake_global_config["branch"] = "main"
    output = tmp_path / "must-not-run"
    step = Step(
        label="Traced failure",
        group="Tracing",
        commands=['false\nprintf bad > "$OUTPUT_FILE"'],
    )
    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )
    script = "\n".join(commands).replace("$$", "$")

    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "CI_INFRA_OTEL_DIR": str(tmp_path / "missing"),
            "OUTPUT_FILE": str(output),
        },
    )

    assert result.returncode == 1
    assert not output.exists()


def test_otel_setup_finds_helpers_in_checkout_outside_git(tmp_path):
    # Native AMD pods run from /vllm-workspace, which is not a git checkout.
    checkout = tmp_path / "checkout"
    helper_dir = checkout / ".buildkite" / "scripts" / "ci-otel"
    helper_dir.mkdir(parents=True)
    (helper_dir / "ci_otel.sh").write_text("echo helper-loaded >&2\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "CI_INFRA_OTEL_DIR"}
    env["BUILDKITE_BUILD_CHECKOUT_PATH"] = str(checkout)
    env["GIT_CEILING_DIRECTORIES"] = str(tmp_path)
    script = buildkite_step._otel_setup_command().replace("$$", "$")

    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script],
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "helper-loaded" in result.stderr


def test_otel_setup_finds_helpers_in_image_workspace(tmp_path):
    # The CPU test image has no .git, and the docker plugin doesn't pass the
    # checkout path in: the helpers are only in the image's own workspace.
    workspace = tmp_path / "vllm-workspace"
    helper_dir = workspace / ".buildkite" / "scripts" / "ci-otel"
    helper_dir.mkdir(parents=True)
    (helper_dir / "ci_otel.sh").write_text("echo helper-loaded >&2\n")
    tests_dir = workspace / "tests"
    tests_dir.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CI_INFRA_OTEL_DIR", "BUILDKITE_BUILD_CHECKOUT_PATH")
    }
    env["GIT_CEILING_DIRECTORIES"] = str(tmp_path)
    script = buildkite_step._otel_setup_command().replace("$$", "$")
    assert script.count("/vllm-workspace") == 1
    script = script.replace("/vllm-workspace", str(workspace))

    result = subprocess.run(
        ["/bin/sh", "-e", "-c", script],
        cwd=tests_dir,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "helper-loaded" in result.stderr
    assert "tracing setup skipped" not in result.stderr


@pytest.mark.parametrize("dind, traced", [(False, True), (True, False)])
def test_otel_trace_covers_native_amd_mirrors_only(fake_global_config, dind, traced):
    fake_global_config["branch"] = "main"
    step = Step(
        label="AMD mirror",
        group="Mirrors",
        commands=["pytest tests"],
        device="h200_18gb",
        mirror={"amd": {"device": "mi300_1", "dind": dind}},
    )

    group_steps = buildkite_step.convert_group_step_to_buildkite_step(
        {step.group: [step]}
    )
    amd_group = next(
        group for group in group_steps if group.group == "Hardware-AMD Tests"
    )

    amd_step = next(
        s for s in amd_group.steps if isinstance(s, buildkite_step.BuildkiteCommandStep)
    )
    assert ("ci_otel" in amd_step.model_dump_json()) is traced


def test_otel_trace_is_disabled_for_pull_requests(fake_global_config):
    fake_global_config["branch"] = "main"
    fake_global_config["pull_request"] = "123"
    step = Step(label="Untrusted", commands=["pytest tests"])

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )

    assert not any("ci_otel" in command for command in commands)


def test_otel_trace_is_disabled_for_non_vllm_pipelines(fake_global_config):
    fake_global_config["branch"] = "main"
    fake_global_config["github_repo_name"] = "vllm-project/other"
    step = Step(label="Other repository", commands=["pytest tests"])

    commands = buildkite_step._prepare_commands(
        step,
        variables_to_inject={},
        setup_profile="none",
    )

    assert not any("ci_otel" in command for command in commands)


def test_generated_steps_retry_when_the_agent_is_lost():
    step = Step(
        label="Agent retry",
        group="Failure handling",
        key="image-build-agent-retry",
        device="h100",
        commands=["pytest tests/basic.py"],
    )

    command_step = _render_single_step(step).steps[0]

    assert command_step.retry == {
        "automatic": [
            {"exit_status": -1, "limit": 1},
            {"exit_status": 255, "limit": 1},
            {"exit_status": 94, "limit": 1},
            {"exit_status": [201, 202, 203, 204, 205], "limit": 1},
        ],
    }


def test_agent_lost_retry_preserves_step_retry_conditions():
    step = Step(
        label="Agent retry with policy",
        group="Failure handling",
        key="image-build-agent-retry-with-policy",
        device="h100",
        commands=["pytest tests/basic.py"],
        retry={"automatic": {"exit_status": 143, "limit": 2}},
    )

    command_step = _render_single_step(step).steps[0]

    assert command_step.retry == {
        "automatic": [
            {"exit_status": -1, "limit": 1},
            {"exit_status": 255, "limit": 1},
            {"exit_status": 94, "limit": 1},
            {"exit_status": [201, 202, 203, 204, 205], "limit": 1},
            {"exit_status": 143, "limit": 2},
        ],
    }


def test_default_retries_leave_a_git_failure_alone():
    # Exit 128 is git's own fatal error. It was rare once checkouts settled, the
    # agent already tries a checkout several times itself, and what remained
    # (a bad ref) fails again on a retry.
    automatic = buildkite_step.ensure_infra_failure_retry(None)["automatic"]
    assert all(rule["exit_status"] != 128 for rule in automatic)


def test_infra_retry_tolerates_exit_status_arrays():
    # exit_status also accepts an array of codes; the dedup must not crash on it.
    step = Step(
        label="Agent retry with array policy",
        group="Failure handling",
        key="image-build-agent-retry-with-array-policy",
        device="h100",
        commands=["pytest tests/basic.py"],
        retry={"automatic": [{"exit_status": [1, 2], "limit": 1}]},
    )

    command_step = _render_single_step(step).steps[0]

    assert command_step.retry == {
        "automatic": [
            {"exit_status": -1, "limit": 1},
            {"exit_status": 255, "limit": 1},
            {"exit_status": 94, "limit": 1},
            {"exit_status": [201, 202, 203, 204, 205], "limit": 1},
            {"exit_status": [1, 2], "limit": 1},
        ],
    }


def test_infra_retry_dedupes_statuses_inside_arrays():
    step = Step(
        label="Agent retry with overlapping array policy",
        group="Failure handling",
        key="image-build-agent-retry-with-overlapping-array-policy",
        device="h100",
        commands=["pytest tests/basic.py"],
        retry={"automatic": [{"exit_status": [2, 255], "limit": 1}]},
    )

    command_step = _render_single_step(step).steps[0]

    assert command_step.retry == {
        "automatic": [
            {"exit_status": -1, "limit": 1},
            {"exit_status": 94, "limit": 1},
            {"exit_status": [201, 202, 203, 204, 205], "limit": 1},
            {"exit_status": [2, 255], "limit": 1},
        ],
    }


def test_infra_retry_keeps_a_steps_own_rule_for_a_git_mirror_timeout():
    # 94 is the agent's own "checkout timed out waiting for a Git mirrors
    # lock"; a step that already says how to retry it keeps its rule.
    step = Step(
        label="Agent retry with its own 94 policy",
        group="Failure handling",
        key="image-build-agent-retry-with-94-policy",
        device="h100",
        commands=["pytest tests/basic.py"],
        retry={"automatic": [{"exit_status": 94, "limit": 3}]},
    )

    command_step = _render_single_step(step).steps[0]

    assert command_step.retry == {
        "automatic": [
            {"exit_status": -1, "limit": 1},
            {"exit_status": 255, "limit": 1},
            {"exit_status": [201, 202, 203, 204, 205], "limit": 1},
            {"exit_status": 94, "limit": 3},
        ],
    }



def test_infra_retry_keeps_yaml_agent_lost_rule_without_duplicates():
    # A step that lists -1 itself keeps its own limit; the timeout rule is
    # deduped with the general -1 rule, so no duplicate -1 rule appears.
    step = Step(
        label="Agent retry with its own -1 rule",
        group="Failure handling",
        key="image-build-agent-retry-with-own-rule",
        device="h100",
        commands=["pytest tests/basic.py"],
        retry={"automatic": [{"exit_status": -1, "limit": 2}]},
    )

    command_step = _render_single_step(step).steps[0]

    assert command_step.retry == {
        "automatic": [
            {"exit_status": 255, "limit": 1},
            {"exit_status": 94, "limit": 1},
            {"exit_status": [201, 202, 203, 204, 205], "limit": 1},
            {"exit_status": -1, "limit": 2},
        ],
    }

def test_multi_gpu_step_dumps_nvidia_topology():
    step = Step(
        label="Distributed Comm Ops Test",
        group="Distributed",
        key="distributed-comm-ops",
        depends_on=["image-build"],
        device="h100",
        num_devices=2,
        working_dir="/vllm-workspace/tests",
        commands=["pytest tests/distributed/test_comm_ops.py"],
    )

    commands = buildkite_step._prepare_commands(step, variables_to_inject={})

    assert "(command nvidia-smi topo -m || true)" in commands
    # Topology dump comes after the base GPU info and before coredump setup.
    topo_index = commands.index("(command nvidia-smi topo -m || true)")
    smi_index = commands.index("(command nvidia-smi || true)")
    assert smi_index < topo_index


def test_multi_node_step_dumps_nvidia_topology():
    step = Step(
        label="Multi-node Test",
        group="Distributed",
        key="multi-node",
        depends_on=["image-build"],
        device="h100",
        num_nodes=2,
        num_devices=4,
        working_dir="/vllm-workspace/tests",
        commands=["pytest tests/distributed/test_multi_node.py"],
    )

    commands = buildkite_step._prepare_commands(step, variables_to_inject={})

    assert "(command nvidia-smi topo -m || true)" in commands


def test_single_gpu_step_skips_nvidia_topology():
    step = Step(
        label="Single GPU Test",
        group="Single",
        key="single-gpu",
        depends_on=["image-build"],
        device="h100",
        num_devices=1,
        working_dir="/vllm-workspace/tests",
        commands=["pytest tests/basic.py"],
    )

    commands = buildkite_step._prepare_commands(step, variables_to_inject={})

    # Base GPU info is still emitted, but the topology dump is multi-GPU only.
    assert "(command nvidia-smi || true)" in commands
    assert "(command nvidia-smi topo -m || true)" not in commands


def test_torch_nightly_flag_no_separate_group(fake_global_config):
    # TORCH_NIGHTLY=1 now runs the entire existing pipeline against the nightly
    # base image (built by image_build.sh when TORCH_NIGHTLY=1, CUDA/GPU lane).
    # It must NOT synthesize a separate "vLLM Against PyTorch Nightly" group.
    fake_global_config["torch_nightly"] = "1"
    step = Step(
        label="Untagged test",
        group="Some Group",
        key="untagged-test",
        depends_on=["image-build"],
        working_dir="/vllm-workspace/tests",
        commands=["pytest tests/untagged.py"],
        source_file_dependencies=["tests/untagged.py"],
        device="h200_18gb",
    )

    group_steps = buildkite_step.convert_group_step_to_buildkite_step(
        {
            step.group: [step],
        }
    )

    # No dedicated torch-nightly group is synthesized anymore.
    assert not any(g.group == "vLLM Against PyTorch Nightly" for g in group_steps)

    # The step stays in its normal group and is built once (no nightly duplicate).
    normal_group = next(g for g in group_steps if g.group == "Some Group")
    labels = [
        s.label
        for s in normal_group.steps
        if isinstance(s, buildkite_step.BuildkiteCommandStep)
    ]
    assert "Untagged test" in labels
    assert not any(lbl.startswith("Torch Nightly ") for lbl in labels)


def _amd_and_cuda_steps():
    return [
        Step(
            label="AMD image build",
            group="Build",
            key="image-build-amd",
            device="amd_cpu",
            commands=["build"],
        ),
        Step(
            label="AMD native test",
            group="GPU",
            key="amd-native",
            device="mi300_2",
            depends_on=["image-build-amd"],
            commands=["test"],
        ),
        Step(
            label="Multimodal Processor",
            group="Models",
            key="multimodal-processor",
            device="h100",
            commands=["test"],
            mirror={"amd": {"device": "mi355_1", "depends_on": ["image-build-amd"]}},
        ),
        Step(
            label="CUDA image build",
            group="Build",
            key="image-build",
            commands=["build"],
        ),
        Step(
            label="CPU test",
            group="Misc",
            key="cpu-test",
            device="cpu-small",
            commands=["test"],
        ),
        Step(
            label="Intel CPU test",
            group="Hardware",
            key="intel-cpu-test",
            device="intel_cpu",
            no_plugin=True,
            commands=["test"],
        ),
    ]


def _generated_keys(platform):
    config = buildkite_step.get_global_config()
    config["platform"] = platform
    groups = buildkite_step.convert_group_step_to_buildkite_step(
        group_steps(_amd_and_cuda_steps())
    )
    return {job.key for group in groups for job in group.steps}


def test_cuda_platform_omits_only_amd_build_gpu_and_mirror_steps():
    assert _generated_keys(Platform.CUDA) == {
        "image-build",
        "multimodal-processor",
        "cpu-test",
        "intel-cpu-test",
    }


def test_amd_platform_keeps_only_amd_build_gpu_and_mirror_steps():
    assert _generated_keys(Platform.AMD) == {
        "image-build-amd",
        "amd-native",
        "amd-multimodal-processor",
    }


def test_no_platform_generates_every_step():
    assert _generated_keys(None) == {
        "image-build-amd",
        "amd-native",
        "amd-multimodal-processor",
        "multimodal-processor",
        "image-build",
        "cpu-test",
        "intel-cpu-test",
    }


def test_image_tag_matches_get_image_and_latest_suppressed_on_nightly(
    fake_global_config,
):
    fake_global_config["branch"] = "main"
    # Build target ($IMAGE_TAG) mirrors what test steps pull (get_image()).
    vars_ = buildkite_step._get_variables_to_inject()
    assert vars_["$IMAGE_TAG"] == buildkite_step.get_image()
    assert (
        vars_["$IMAGE_TAG_LATEST"] == "example.com/vllm/vllm-ci-postmerge-repo:latest"
    )

    # A nightly run must not publish :latest (and still mirrors get_image()).
    fake_global_config["torch_nightly"] = "1"
    vars_ = buildkite_step._get_variables_to_inject()
    assert vars_["$IMAGE_TAG"] == buildkite_step.get_image()
    assert vars_["$IMAGE_TAG_LATEST"] is None


def test_timeout_in_minutes_propagates_to_command_step():
    step = Step(
        label="Timed test",
        group="Timing",
        key="timed-test",
        depends_on=["image-build"],
        working_dir="/vllm-workspace/tests",
        commands=["pytest tests/timed.py"],
        device="h200_18gb",
        timeout_in_minutes=42,
    )

    group_step = _render_single_step(step)
    command_step = next(
        s
        for s in group_step.steps
        if isinstance(s, buildkite_step.BuildkiteCommandStep)
    )

    assert command_step.timeout_in_minutes == 42


def test_skip_timeout_omits_timeout_from_command_step(monkeypatch):
    monkeypatch.setenv(buildkite_step.SKIP_TIMEOUT_ENV_VAR, "1")
    step = Step(
        label="Skipped timeout",
        group="Timing",
        commands=["pytest tests/timed.py"],
        device="h200_18gb",
        timeout_in_minutes=42,
    )

    group_step = _render_single_step(step)
    command_step = next(
        s
        for s in group_step.steps
        if isinstance(s, buildkite_step.BuildkiteCommandStep)
    )

    assert command_step.timeout_in_minutes is None
    assert "timeout_in_minutes" not in command_step.model_dump(exclude_none=True)


def test_missing_timeout_in_minutes_is_omitted_from_pipeline():
    step = Step(
        label="Untimed test",
        group="Timing",
        key="untimed-test",
        depends_on=["image-build"],
        working_dir="/vllm-workspace/tests",
        commands=["pytest tests/untimed.py"],
        device="h200_18gb",
    )

    group_step = _render_single_step(step)
    command_step = next(
        s
        for s in group_step.steps
        if isinstance(s, buildkite_step.BuildkiteCommandStep)
    )

    assert command_step.timeout_in_minutes is None
    # exclude_none is used when dumping the pipeline, so an unset timeout must
    # not surface as a key at all.
    assert "timeout_in_minutes" not in command_step.model_dump(exclude_none=True)


def test_source_file_dependencies_match_without_exclusions():
    deps = ["vllm/", "tests/models/multimodal"]
    assert buildkite_step._source_file_dependencies_match(
        deps, ["vllm/model_executor/models/llama.py"]
    )
    assert not buildkite_step._source_file_dependencies_match(deps, ["docs/foo.md"])


def test_exclusion_carves_out_subtree_from_broad_include():
    deps = ["vllm/", "!vllm/distributed/kv_transfer/"]
    # A change confined to the excluded subtree does not select the step.
    assert not buildkite_step._source_file_dependencies_match(
        deps, ["vllm/distributed/kv_transfer/kv_connector/v1/nixl/worker.py"]
    )
    # A change elsewhere under the broad include still selects it.
    assert buildkite_step._source_file_dependencies_match(
        deps, ["vllm/model_executor/models/llama.py"]
    )
    # Sibling distributed code (not under the exclusion) still selects it.
    assert buildkite_step._source_file_dependencies_match(
        deps, ["vllm/distributed/parallel_state.py"]
    )


def test_exclusion_only_applies_per_file():
    # A diff touching both an excluded file and an included file still matches:
    # the included file is enough on its own.
    deps = ["vllm/", "!vllm/distributed/kv_transfer/"]
    assert buildkite_step._source_file_dependencies_match(
        deps,
        [
            "vllm/distributed/kv_transfer/kv_connector/v1/nixl/worker.py",
            "vllm/config/__init__.py",
        ],
    )


def test_step_explicitly_listing_excluded_subtree_still_matches():
    # A dedicated step that includes the subtree directly is unaffected.
    deps = ["vllm/distributed/kv_transfer/kv_connector/v1/nixl/"]
    assert buildkite_step._source_file_dependencies_match(
        deps, ["vllm/distributed/kv_transfer/kv_connector/v1/nixl/worker.py"]
    )


if __name__ == "__main__":
    sys.exit(pytest.main(["-v", __file__]))


@pytest.mark.parametrize(
    "diff, docs_only",
    [
        (["docs/a.md", "mkdocs.yaml"], True),
        (["recipes/models/Qwen/Qwen3-4B.yaml"], True),
        (["recipes/models/Qwen/Qwen3-4B.yaml", "docs/b.md"], True),
        (["recipes/models/Qwen/Qwen3-4B.yaml", "vllm/x.py"], False),
        (["tools/recipes/gen.py"], False),
        ([], False),
    ],
)
def test_docs_and_recipe_only_changes_skip_ci(diff, docs_only):
    """recipes/ is read only by a GitHub workflow, so a change made of recipes
    and docs builds nothing, NVIDIA or ROCm."""
    from pipeline_generator import is_docs_only_change

    assert is_docs_only_change(diff) is docs_only


@pytest.mark.parametrize(
    ("key", "label", "branch", "queue"),
    [
        (
            "image-build",
            ":docker: Build image",
            "main",
            AgentQueue.CPU_POSTMERGE_US_EAST_1,
        ),
        (
            "image-build",
            ":docker: Build image",
            "user:feature",
            AgentQueue.CPU_PREMERGE_US_EAST_1,
        ),
        (
            "image-build-cpu",
            ":docker: Build CPU image",
            "user:feature",
            AgentQueue.MEDIUM_CPU_PREMERGE,
        ),
        (
            "image-build-smoke-test",
            ":docker: :smoking: Non-root smoke tests",
            "user:feature",
            AgentQueue.MEDIUM_CPU_PREMERGE,
        ),
        (
            "image-build-arm64",
            ":docker: Build arm64 image",
            "user:feature",
            AgentQueue.ARM64_CPU_PREMERGE,
        ),
    ],
)
def test_docker_step_queue_routing(monkeypatch, key, label, branch, queue):
    config = {**buildkite_step.get_global_config(), "branch": branch}
    monkeypatch.setattr(buildkite_step, "get_global_config", lambda: config)
    step = Step(label=label, key=key, commands=["true"])
    assert buildkite_step.get_agent_queue(step) == queue


def test_the_precommit_gate_retries_infra_failures():
    # A checkout that times out on the Git mirror lock would otherwise fail
    # the gate and block every test that depends on it.
    group = buildkite_step.create_precommit_group_step("vllm-project/vllm", "abc123")
    (gate,) = group.steps
    assert gate.retry == {
        "automatic": [
            {"exit_status": -1, "limit": 1},
            {"exit_status": 255, "limit": 1},
            {"exit_status": 94, "limit": 1},
            {"exit_status": [201, 202, 203, 204, 205], "limit": 1},
        ],
    }


class _BodyCutOff:
    """A response whose connection closes before the whole body arrives."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        raise http.client.IncompleteRead(b'{"check_ru')


def _run_precommit_gate(monkeypatch, *answers):
    """Run the gate's generated `python3 -c` program in-process, with GitHub
    answering each poll from `answers` in turn: an exception to raise (a
    TimeoutError also costs the 30 s request timeout), a response to return,
    or the check runs to return. Returns (exit code, seconds slept,
    annotations, seconds on the clock when the gate ended)."""
    (gate,) = buildkite_step.create_precommit_group_step("vllm-project/vllm", "abc123").steps
    (command,) = gate.commands
    program = shlex.split(command)[2]
    answers = list(answers)
    slept, annotations, clock = [], [], [0.0]

    def urlopen(request, timeout):
        assert timeout == 30
        answer = answers.pop(0) if answers else OSError("no more answers")
        if isinstance(answer, TimeoutError):
            clock[0] += timeout
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, _BodyCutOff):
            return answer
        return io.BytesIO(json.dumps({"check_runs": answer}).encode())

    def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(subprocess, "run", lambda args, check: annotations.append(args[2]))
    with pytest.raises(SystemExit) as exited:
        exec(program, {})
    return exited.value.code, sum(slept), annotations, clock[0]


def _github_error(status):
    return urllib.error.HTTPError("https://api.github.com/x", status, "error", {}, None)


PRECOMMIT_PASSED = [{"name": "pre-commit", "status": "completed", "conclusion": "success"}]
PRECOMMIT_FAILED = [{"name": "pre-commit", "status": "completed", "conclusion": "failure"}]


def test_the_precommit_gate_reads_the_job_that_ran_pre_commit(monkeypatch):
    # The `pre-commit` check is a relay job on a GitHub-hosted runner that can
    # wait long for a runner; `run / pre-commit` already holds the result.
    relay_queued = {"name": "pre-commit", "status": "queued", "conclusion": None}
    real_passed = {"name": "run / pre-commit", "status": "completed", "conclusion": "success"}
    code, slept, _, _ = _run_precommit_gate(monkeypatch, [relay_queued, real_passed])
    assert code == 0 and slept == 0


def test_the_precommit_gate_fails_when_the_job_that_ran_pre_commit_failed(monkeypatch):
    relay_queued = {"name": "pre-commit", "status": "queued", "conclusion": None}
    real_failed = {"name": "run / pre-commit", "status": "completed", "conclusion": "failure"}
    code, _, annotations, _ = _run_precommit_gate(monkeypatch, [relay_queued, real_failed])
    assert code and "pre-commit check failed" in code and "failed" in annotations[0]


def test_the_precommit_gate_waits_while_neither_pre_commit_check_has_finished(monkeypatch, capsys):
    both_running = [
        {"name": "run / pre-commit", "status": "in_progress", "conclusion": None},
        {"name": "pre-commit", "status": "queued", "conclusion": None},
    ]
    code, slept, _, _ = _run_precommit_gate(monkeypatch, both_running, PRECOMMIT_PASSED)
    assert code == 0 and slept == buildkite_step.PRECOMMIT_WAIT_INTERVAL
    assert "(status: in_progress)" in capsys.readouterr().out


def test_the_precommit_gate_polls_through_a_github_outage(monkeypatch, capsys):
    # GitHub 500s and a dropped connection are no answer: the gate keeps
    # polling instead of failing and blocking every test after it.
    code, slept, _, _ = _run_precommit_gate(
        monkeypatch,
        _github_error(500),
        urllib.error.URLError("reset"),
        TimeoutError(),
        _BodyCutOff(),
        PRECOMMIT_PASSED,
    )
    assert code == 0 and slept == 4 * buildkite_step.PRECOMMIT_WAIT_INTERVAL
    log = capsys.readouterr().out
    assert log.count("polling again") == 4 and log.count("(status: unknown)") == 4


def test_the_precommit_gate_still_fails_on_a_precommit_failure_after_an_outage(monkeypatch):
    code, _, annotations, _ = _run_precommit_gate(monkeypatch, _github_error(503), PRECOMMIT_FAILED)
    assert code and "pre-commit check failed" in code and "failed" in annotations[0]


def test_the_precommit_gate_lets_ci_proceed_when_github_stays_down(monkeypatch):
    # An outage longer than the wait limit ends like any other timeout:
    # CI goes ahead, and the PR's own pre-commit check still reports.
    code, slept, annotations, _ = _run_precommit_gate(monkeypatch, *[_github_error(502)] * 100)
    assert code == 0 and slept == buildkite_step.PRECOMMIT_MAX_WAIT
    assert "Timed out" in annotations[0]


def test_requests_that_time_out_count_against_the_precommit_wait_limit(monkeypatch):
    # Every request hangs for its full 30 s: the gate still ends within one
    # request of the limit, not after the limit's worth of sleeps on top.
    code, _, annotations, ended = _run_precommit_gate(monkeypatch, *[TimeoutError()] * 100)
    assert code == 0 and "Timed out" in annotations[0]
    assert buildkite_step.PRECOMMIT_MAX_WAIT <= ended <= buildkite_step.PRECOMMIT_MAX_WAIT + 30


def test_the_precommit_gate_never_sleeps_past_its_wait_limit(monkeypatch):
    # One 30 s timeout puts every later poll 30 s off the minute, so the last
    # wait is cut to 30 s and the final poll lands on the limit, not past it.
    code, _, _, ended = _run_precommit_gate(monkeypatch, TimeoutError(), *[_github_error(502)] * 100)
    assert code == 0 and ended == buildkite_step.PRECOMMIT_MAX_WAIT


def test_the_precommit_gate_fails_on_a_github_4xx(monkeypatch):
    with pytest.raises(urllib.error.HTTPError):
        _run_precommit_gate(monkeypatch, _github_error(404))


def test_a_step_that_retries_a_hook_code_keeps_its_own_rule_for_it():
    step = Step(
        label="Agent retry with its own hook-code policy",
        group="Failure handling",
        key="image-build-agent-retry-with-hook-code-policy",
        device="h100",
        commands=["pytest tests/basic.py"],
        retry={"automatic": [{"exit_status": [2, 203], "limit": 2}]},
    )

    command_step = _render_single_step(step).steps[0]

    assert command_step.retry == {
        "automatic": [
            {"exit_status": -1, "limit": 1},
            {"exit_status": 255, "limit": 1},
            {"exit_status": 94, "limit": 1},
            {"exit_status": [201, 202, 204, 205], "limit": 1},
            {"exit_status": [2, 203], "limit": 2},
        ],
    }


@pytest.mark.parametrize(
    ("device", "no_gpu", "command", "fills"),
    [
        (None, False, "pytest tests", True),
        ("h200_35gb", False, "pytest tests", True),
        ("h200_35gb", True, "pytest tests", False),
        ("cpu", False, "pytest tests", False),
        ("arm_cpu", False, "pytest tests", False),
        ("l4", False, "bash python_only_compile.sh", False),
    ],
)
def test_nvidia_gpu_jobs_fill_the_model_info_cache_in_the_background(
    device, no_gpu, command, fills
):
    step = Step(label="Fill", device=device, no_gpu=no_gpu, commands=[command])

    commands = buildkite_step._prepare_commands(
        step, variables_to_inject={}, setup_profile="nvidia"
    )

    fill = [c for c in commands if "fill_model_info_cache" in c]
    assert bool(fill) == fills
    if fills:
        assert fill[0].endswith("&")
        assert commands.index(fill[0]) < commands.index(command)
        subprocess.run(["sh", "-n", "-c", "\n".join(commands)], check=True)

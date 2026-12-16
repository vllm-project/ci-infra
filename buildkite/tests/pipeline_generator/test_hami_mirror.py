import pytest
import yaml

import buildkite_step
from constants import AgentQueue
from pipeline_generator import select_steps_and_dependencies
from step import group_steps, read_steps_from_job_dir


@pytest.fixture
def jobs(tmp_path, fake_global_config):
    fake_global_config["branch"] = "main"

    def load(**overrides):
        step = {
            "label": "Original",
            "key": "example",
            "device": "b200-k8s",
            "commands": ["pytest tests/example.py"],
            "timeout_in_minutes": 27,
            "automatic_shard": True,
            "mirror": {
                "b300": {"label": "B300 example", "gpu_memory_mib": 5120},
                "amd": {"label": "AMD example", "device": "mi355_1"},
            },
            **overrides,
        }
        group = {"group": "Tests", "depends_on": ["image-build"], "steps": [step]}
        (tmp_path / "tests.yaml").write_text(yaml.safe_dump(group))
        return read_steps_from_job_dir(str(tmp_path))

    return load


def test_mirror_preserves_source_and_uses_declared_quota(jobs, fake_global_config):
    source, mirror = jobs()
    assert source.automatic_shard and "amd" in source.mirror
    assert buildkite_step.get_agent_queue(source) == AgentQueue.B200_K8S
    assert mirror.key == "b300-example" and mirror.label == "B300 example"
    assert mirror.mirror is None and not mirror.automatic_shard
    assert mirror.commands == source.commands
    assert mirror.depends_on == ["image-build"]
    assert mirror.timeout_in_minutes == 27
    assert mirror.source_file_dependencies == source.source_file_dependencies
    assert buildkite_step._get_step_agents(mirror) == {"queue": "b300-k8s-hami"}
    plugin = buildkite_step._get_step_plugin(mirror)["kubernetes"]
    assert plugin["metadata"]["labels"]["vllm.ci/gpu-sharing"] == "hami"
    pod = plugin["podSpec"]
    assert pod["nodeSelector"] == {"gpu": "on"}
    assert pod["serviceAccountName"] == "b300-job"
    assert pod["automountServiceAccountToken"] is False
    assert "imagePullSecrets" not in pod
    container = pod["containers"][0]
    assert container["resources"]["limits"]["nvidia.com/gpumem"] == 5120
    assert container["resources"]["limits"]["nvidia.com/gpu"] == 1
    assert not {"NCCL_IB_HCA", "UCX_NET_DEVICES"} & {
        e["name"] for e in container["env"]
    }


@pytest.mark.parametrize("skip_timeout", [False, True])
def test_timeout_override_only_affects_mirror(jobs, fake_global_config, skip_timeout):
    spec = {"label": "B300", "gpu_memory_mib": 8192, "skip_timeout": skip_timeout}
    source, mirror = jobs(mirror={"b300": spec})
    fake_global_config["run_all"] = True
    groups = buildkite_step.convert_group_step_to_buildkite_step(
        group_steps([source, mirror])
    )
    rendered = {
        job.key: job.model_dump(exclude_none=True)
        for group in groups
        for job in group.steps
    }
    assert rendered[source.key]["timeout_in_minutes"] == 27
    if skip_timeout:
        assert "timeout_in_minutes" not in rendered[mirror.key]
    else:
        assert rendered[mirror.key]["timeout_in_minutes"] == 27


def test_reject_non_boolean_timeout_flag(jobs):
    spec = {"label": "B300", "gpu_memory_mib": 8192, "skip_timeout": "false"}
    with pytest.raises(ValueError, match="skip_timeout"):
        jobs(mirror={"b300": spec})


def test_selection_and_retry(jobs, fake_global_config, monkeypatch):
    source, mirror = jobs(device="h100")
    image = source.model_copy(
        update={"key": "image-build", "depends_on": None, "mirror": None}
    )
    steps = [image, source, mirror]
    _, scheduled = select_steps_and_dependencies(
        steps, {source.key}, include_hami_mirrors=True
    )
    assert scheduled == {"image-build", "example", "b300-example"}
    _, source_only = select_steps_and_dependencies(steps, {source.key})
    assert source_only == {"image-build", "example"}
    selected, keys = select_steps_and_dependencies(steps, {mirror.key})
    assert keys == {"image-build", "b300-example"}
    assert source not in selected
    fake_global_config["only_step_keys"] = keys
    monkeypatch.setenv("VLLM_CI_FNREC", "1")
    monkeypatch.setenv("VLLM_CI_KERNREC", "1")
    groups = buildkite_step.convert_group_step_to_buildkite_step(group_steps([mirror]))
    job = groups[0].steps[0]
    assert job.key == mirror.key and not job.deferred
    assert not job.artifact_paths
    assert any("pytest tests/example.py" in cmd for cmd in job.commands)


@pytest.mark.parametrize(
    "config",
    [
        {"branch": "feature"},
        {"pull_request": "123"},
        {"pull_request": None},
        {"github_repo_name": "vllm-project/other"},
        {"torch_nightly": "1"},
    ],
)
def test_mirror_not_generated_outside_postmerge(jobs, fake_global_config, config):
    fake_global_config.update(config)
    assert [step.key for step in jobs()] == ["example"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"num_devices": 2},
        {"no_plugin": True},
        {"device": "cpu"},
        {"mirror": {"b300": {"label": "test", "gpu_memory_mib": 0}}},
        {
            "mirror": {
                "b300": {"label": "test", "gpu_memory_mib": 1024, "queue": "other"}
            }
        },
    ],
)
def test_reject_invalid_mirror(jobs, overrides):
    with pytest.raises(ValueError):
        jobs(**overrides)

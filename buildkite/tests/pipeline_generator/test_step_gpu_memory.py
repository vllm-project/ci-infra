"""A step's own `gpu_memory_gib` / `whole_gpu` decide its HAMi share.

The vLLM step YAML is the source of truth; ci-infra's HAMI_GPUMEM_MIB tables
are the fallback for steps that do not declare a limit.
"""

from unittest.mock import patch

import buildkite_step
import pytest
import yaml
from constants import AgentQueue
from plugin import k8s_plugin
from step import HamiMirrorStep, Step, _hami_mirror, read_steps_from_job_dir


def _limits(step):
    """The pod's GPU limits (H100 shares also get CPU and RAM limits)."""
    with patch("plugin.k8s_plugin.subprocess.run"):
        plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")
    limits = plugin["kubernetes"]["podSpec"]["containers"][0]["resources"]["limits"]
    return {name: value for name, value in limits.items() if name.startswith("nvidia")}


@pytest.mark.parametrize(
    ("device", "num_devices", "queue"),
    [
        ("b200-k8s", None, AgentQueue.B200_K8S_HAMI),
        ("b200-k8s", 2, AgentQueue.B200_K8S_HAMI),
        ("h100", 1, AgentQueue.H100_K8S_HAMI),
        ("h100", 2, AgentQueue.H100_K8S_HAMI),
    ],
)
def test_declared_limit_shares_an_unlisted_step(
    fake_global_config, device, num_devices, queue
):
    step = Step(
        label="New",
        key="not-in-any-table",
        device=device,
        num_devices=num_devices,
        gpu_memory_gib=12,
    )

    assert buildkite_step.get_agent_queue(step) == queue
    assert _limits(step) == {
        "nvidia.com/gpu": num_devices or 1,
        "nvidia.com/gpumem": 12 * 1024,
    }


@pytest.mark.parametrize(
    ("device", "key", "num_devices"),
    [
        ("b200-k8s", "v1-attention-b200", 1),
        ("h100", "v1-attention-h100-mi300", 1),
    ],
)
def test_declared_limit_overrides_the_table(fake_global_config, device, key, num_devices):
    step = Step(
        label=key, key=key, device=device, num_devices=num_devices, gpu_memory_gib=7
    )

    assert _limits(step)["nvidia.com/gpumem"] == 7 * 1024


def test_declared_limit_skips_the_h100_vllm_fix_guard(fake_global_config):
    # The guard protects old checkouts from the table's limit. A checkout that
    # declares its own limit carries the matching tests.
    step = Step(
        label="ReplaySSM", key="replayssm-e2e", device="h100", gpu_memory_gib=26
    )

    with patch.object(k8s_plugin, "_head_includes_commit", return_value=False):
        assert buildkite_step.get_agent_queue(step) == AgentQueue.H100_K8S_HAMI
        assert _limits(step)["nvidia.com/gpumem"] == 26 * 1024


def test_declared_limit_on_a_two_gpu_step_needs_no_table_gpu_count(
    fake_global_config,
):
    # The tables only share a step at the GPU count it was staged at; a
    # declared limit sits next to the step's own num_devices.
    step = Step(
        label="Kimi",
        key="kimi-k3-unit-tests-b200",
        device="b200-k8s",
        num_devices=2,
        gpu_memory_gib=6,
    )

    assert buildkite_step.get_agent_queue(step) == AgentQueue.B200_K8S_HAMI
    assert _limits(step) == {"nvidia.com/gpu": 2, "nvidia.com/gpumem": 6 * 1024}


@pytest.mark.parametrize(
    ("device", "key", "num_devices", "queue"),
    [
        ("b200-k8s", "v1-attention-b200", 1, AgentQueue.B200_K8S),
        ("h100", "v1-attention-h100-mi300", 1, AgentQueue.MITHRIL_H100),
    ],
)
def test_whole_gpu_keeps_a_listed_step_on_whole_cards(
    fake_global_config, device, key, num_devices, queue
):
    step = Step(
        label=key, key=key, device=device, num_devices=num_devices, whole_gpu=True
    )

    assert buildkite_step.get_agent_queue(step) == queue
    assert _limits(step) == {"nvidia.com/gpu": num_devices}


@pytest.mark.parametrize(
    ("device", "key", "num_devices", "mib"),
    [
        ("b200-k8s", "v1-attention-b200", None, 24576),
        ("h100", "v1-attention-h100-mi300", None, 10240),
    ],
)
def test_undeclared_listed_step_falls_back_to_the_table(
    fake_global_config, device, key, num_devices, mib
):
    step = Step(label=key, key=key, device=device, num_devices=num_devices)

    assert _limits(step)["nvidia.com/gpumem"] == mib


def test_undeclared_unlisted_step_keeps_whole_cards(fake_global_config):
    step = Step(label="Other", key="not-in-any-table", device="b200-k8s")

    assert buildkite_step.get_agent_queue(step) == AgentQueue.B200_K8S
    assert _limits(step) == {"nvidia.com/gpu": 1}


@pytest.mark.parametrize(
    ("device", "largest_gib"),
    [("b200-k8s", 89), ("h100", 39)],
)
def test_largest_limit_still_fits_two_jobs_per_card(device, largest_gib):
    Step(label="Fits", device=device, gpu_memory_gib=largest_gib)

    with pytest.raises(ValueError, match=f"at most {largest_gib} or whole_gpu"):
        Step(label="Too big", device=device, gpu_memory_gib=largest_gib + 1)


def test_smallest_limit_is_one_gib():
    assert Step(label="Tiny", device="h100", gpu_memory_gib=1).gpu_memory_gib == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"device": "h100", "gpu_memory_gib": 12, "whole_gpu": True},
        {"device": "l4", "gpu_memory_gib": 12},
        {"device": "h100", "gpu_memory_gib": 12, "num_devices": 4},
        {"device": "h100", "gpu_memory_gib": 40},
    ],
)
def test_error_names_the_step_key(fields):
    with pytest.raises(ValueError, match="Value error, my-step-key: "):
        Step(label="Label", key="my-step-key", **fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"device": "b200-k8s", "gpu_memory_gib": 0},
        {"device": "b200-k8s", "gpu_memory_gib": -4},
        {"device": "b200-k8s", "gpu_memory_gib": "12"},
        {"device": "b200-k8s", "gpu_memory_gib": 12.5},
        {"device": "b200-k8s", "gpu_memory_gib": 12, "whole_gpu": True},
        {"device": "l4", "gpu_memory_gib": 12},
        {"device": "h200_35gb", "gpu_memory_gib": 12},
        {"device": None, "gpu_memory_gib": 12},
        {"device": "h100", "gpu_memory_gib": 12, "num_devices": 4},
        {"device": "h100", "gpu_memory_gib": 12, "num_devices": 0},
        {"device": "h100", "gpu_memory_gib": 12, "num_devices": 2, "num_nodes": 2},
        {"device": "h100", "gpu_memory_gib": 12, "no_plugin": True},
        {"device": "h100", "gpu_memory_gib": 12, "no_gpu": True},
    ],
)
def test_invalid_declarations_stop_the_pipeline(fields):
    with pytest.raises(ValueError):
        Step(label="Bad", **fields)


def test_docker_label_cannot_declare_a_limit():
    with pytest.raises(ValueError):
        Step(label=":docker: build image", device="h100", gpu_memory_gib=12)


def test_whole_gpu_alone_is_valid_on_any_step():
    Step(label="Big", device="h100", num_devices=8, whole_gpu=True)
    Step(label="Other GPU", device="l4", whole_gpu=True)


def test_b300_mirror_does_not_inherit_the_source_limit(fake_global_config):
    fake_global_config.update(
        github_repo_name="vllm-project/vllm", branch="main", pull_request="false"
    )
    step = Step(
        label="Kernels",
        key="kernels",
        device="b200-k8s",
        gpu_memory_gib=8,
        mirror={"b300": {"label": "(B300) Kernels", "gpu_memory_mib": 4096}},
    )

    mirror = _hami_mirror(step, "b300", fake_global_config)

    assert isinstance(mirror, HamiMirrorStep)
    assert mirror.gpu_memory_gib is None
    assert mirror.gpu_memory_mib == 4096


def test_documentation_build_label_cannot_declare_a_limit():
    # That label is routed to a CPU queue before the device is looked at.
    with pytest.raises(ValueError, match="Documentation Build"):
        Step(label="Documentation Build", device="h100", gpu_memory_gib=12)


@pytest.mark.parametrize("field", ["gpu_memory_gib", "whole_gpu"])
def test_an_empty_yaml_value_is_rejected_not_ignored(field):
    data = yaml.safe_load(f"label: L\nkey: k\ndevice: h100\n{field}:\n")

    with pytest.raises(ValueError, match=f"k: .*{field}"):
        Step.from_yaml(data)


def test_an_omitted_field_stays_valid():
    step = Step.from_yaml(yaml.safe_load("label: L\nkey: k\ndevice: h100\n"))

    assert step.gpu_memory_gib is None and step.whole_gpu is None


@pytest.mark.parametrize("value", ["0", "-4", "'12'", "12.5", "true"])
def test_a_bad_yaml_value_names_the_step(value):
    data = yaml.safe_load(f"label: L\nkey: my-step-key\ndevice: h100\ngpu_memory_gib: {value}\n")

    with pytest.raises(ValueError, match="^my-step-key: "):
        Step.from_yaml(data)


def test_declared_b200_limit_skips_the_kernel_fix_fallback(fake_global_config):
    step = Step(label="Kernels", key="kernels-b200", device="b200-k8s", gpu_memory_gib=40)

    with patch.object(k8s_plugin, "_head_includes_commit", return_value=False):
        assert _limits(step)["nvidia.com/gpumem"] == 40 * 1024


def test_b300_mirror_does_not_inherit_whole_gpu(fake_global_config):
    fake_global_config.update(
        github_repo_name="vllm-project/vllm", branch="main", pull_request="false"
    )
    step = Step(
        label="Kernels",
        key="kernels",
        device="b200-k8s",
        whole_gpu=True,
        mirror={"b300": {"label": "(B300) Kernels", "gpu_memory_mib": 4096}},
    )

    assert _hami_mirror(step, "b300", fake_global_config).whole_gpu is None


@pytest.mark.parametrize(("device", "largest_gib"), [("b200-k8s", 89), ("h100", 39)])
@pytest.mark.parametrize("value", [0, -4])
def test_a_non_positive_limit_states_the_allowed_range(device, largest_gib, value):
    with pytest.raises(ValueError, match=f"outside 1 to {largest_gib} "):
        Step(label="Bad", device=device, gpu_memory_gib=value)


def test_an_unselected_bad_step_stops_reading_the_job_dir(fake_global_config, tmp_path):
    (tmp_path / "area.yaml").write_text(
        "group: G\nsteps:\n"
        "- label: Good\n  key: good\n  device: h100\n  gpu_memory_gib: 12\n"
        "- label: Bad\n  key: bad-step\n  device: h100\n  gpu_memory_gib: 40\n"
    )

    with pytest.raises(ValueError, match="bad-step"):
        read_steps_from_job_dir(str(tmp_path))


def test_a_declared_h100_share_gets_the_shared_pod_cpu_and_ram(fake_global_config):
    step = Step(label="New", key="not-in-any-table", device="h100", gpu_memory_gib=12)

    resources = k8s_plugin.get_k8s_plugin(step, "example/image:latest")["kubernetes"][
        "podSpec"
    ]["containers"][0]["resources"]

    assert resources["requests"] == {"cpu": "4", "memory": "32Gi"}
    assert resources["limits"]["cpu"] == "20"
    assert resources["limits"]["memory"] == "96Gi"


def _env(step):
    with patch("plugin.k8s_plugin.subprocess.run"):
        plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")
    container = plugin["kubernetes"]["podSpec"]["containers"][0]
    return {e["name"]: e.get("value") for e in container.get("env", [])}


@pytest.mark.parametrize(
    "step",
    [
        Step(label="Declared", key="not-in-any-table", device="b200-k8s", gpu_memory_gib=8),
        Step(label="Listed", key="v1-attention-b200", device="b200-k8s"),
    ],
    ids=["declared", "listed"],
)
def test_b200_share_keeps_jit_caches_off_the_root_disk(fake_global_config, step):
    assert _env(step)["HOME"] == "/dev/shm"


@pytest.mark.parametrize(
    "step",
    [
        Step(label="Whole", key="not-in-any-table", device="b200-k8s"),
        Step(label="H100", key="not-in-any-table", device="h100", gpu_memory_gib=8),
    ],
    ids=["b200-whole-card", "h100-share"],
)
def test_other_pods_keep_their_home(fake_global_config, step):
    assert "HOME" not in _env(step)


@pytest.mark.parametrize(
    ("step", "queue"),
    [
        (Step(label="Declared", key="not-in-any-table", device="b200-k8s", gpu_memory_gib=8), AgentQueue.B200_K8S_HAMI),
        (Step(label="Listed", key="v1-attention-b200", device="b200-k8s"), AgentQueue.B200_K8S_HAMI),
        (Step(label="Declared", key="not-in-any-table", device="h100", gpu_memory_gib=8, num_devices=2), AgentQueue.H100_K8S_HAMI),
        (Step(label="Listed", key="v1-attention-h100-mi300", device="h100"), AgentQueue.H100_K8S_HAMI),
    ],
    ids=["b200-declared", "b200-listed", "h100-declared", "h100-listed"],
)
def test_torch_nightly_runs_shared_steps_as_whole_cards_on_hami_nodes(
    fake_global_config, step, queue
):
    # Limits were measured on the release torch; nightly torch needs more memory.
    # Without gpumem, HAMi gives the pod whole cards and loads no HAMi-core.
    fake_global_config["torch_nightly"] = "1"

    with patch("plugin.k8s_plugin.subprocess.run"):
        k8s = k8s_plugin.get_k8s_plugin(step, "example/image:latest")["kubernetes"]
    container = k8s["podSpec"]["containers"][0]
    env = {e["name"] for e in container.get("env", [])}

    assert buildkite_step.get_agent_queue(step) == queue
    assert k8s["metadata"]["labels"]["vllm.ci/gpu-sharing"] == "hami"
    assert k8s["podSpec"]["nodeSelector"]["gpu"] == "on"
    assert {"key": "nvidia.com/gpu", "operator": "Equal", "value": "hami", "effect": "NoSchedule"} in k8s["podSpec"]["tolerations"]
    assert "nvidia.com/gpumem" not in container["resources"]["limits"]
    assert "VLLM_CI_HAMI_GPUMEM_MIB" not in env
    # Whole-card pods keep the template's CPU and RAM, not the shared 96 GiB pod cap.
    assert container["resources"]["limits"].get("memory") != "96Gi"


@pytest.mark.parametrize(
    ("step", "queue"),
    [
        (Step(label="Unlisted", key="not-in-any-table", device="b200-k8s"), AgentQueue.B200_K8S_HAMI),
        (Step(label="Whole", key="not-in-any-table", device="b200-k8s", num_devices=2, whole_gpu=True), AgentQueue.B200_K8S_HAMI),
        (Step(label="Whole", key="v1-attention-h100-mi300", device="h100", whole_gpu=True), AgentQueue.H100_K8S_HAMI),
        (Step(label="Unlisted", key="not-in-any-table", device="h100", num_devices=2), AgentQueue.H100_K8S_HAMI),
    ],
    ids=["b200-unlisted", "b200-whole-gpu", "h100-whole-gpu-listed", "h100-unlisted"],
)
def test_torch_nightly_runs_every_small_step_on_the_sharing_nodes(fake_global_config, step, queue):
    # Exclusive whole cards there leave the ordinary nodes for 4 and 8 GPU jobs.
    fake_global_config["torch_nightly"] = "1"

    with patch("plugin.k8s_plugin.subprocess.run"):
        k8s = k8s_plugin.get_k8s_plugin(step, "example/image:latest")["kubernetes"]

    assert buildkite_step.get_agent_queue(step) == queue
    assert k8s["metadata"]["labels"]["vllm.ci/gpu-sharing"] == "hami"
    assert _limits(step) == {"nvidia.com/gpu": step.num_devices or 1}


@pytest.mark.parametrize(
    ("step", "queue"),
    [
        (Step(label="Big", key="not-in-any-table", device="b200-k8s", num_devices=4), AgentQueue.B200_K8S),
        (Step(label="Big", key="not-in-any-table", device="h100", num_devices=8), AgentQueue.MITHRIL_H100),
        (Step(label="Multi-node", key="not-in-any-table", device="h100", num_devices=2, num_nodes=2), AgentQueue.MITHRIL_H100),
        (Step(label="No plugin", key="not-in-any-table", device="b200-k8s", no_plugin=True), AgentQueue.B200_K8S),
        (Step(label="No GPU", key="not-in-any-table", device="b200-k8s", no_gpu=True), AgentQueue.B200_K8S),
    ],
    ids=["b200-4gpu", "h100-8gpu", "multi-node", "no-plugin", "no-gpu"],
)
def test_torch_nightly_keeps_large_and_podless_steps_on_ordinary_nodes(fake_global_config, step, queue):
    fake_global_config["torch_nightly"] = "1"

    assert buildkite_step.get_agent_queue(step) == queue


def test_regular_builds_keep_whole_gpu_steps_on_ordinary_nodes(fake_global_config):
    step = Step(label="Whole", key="v1-attention-b200", device="b200-k8s", whole_gpu=True)

    assert buildkite_step.get_agent_queue(step) == AgentQueue.B200_K8S
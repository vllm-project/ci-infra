import subprocess
from unittest.mock import patch

import buildkite_step
import pytest
from constants import AgentQueue
from plugin import docker_plugin, k8s_plugin
from plugin.analytics import (
    BUILDKITE_ANALYTICS_SECRET,
    BUILDKITE_ANALYTICS_TOKEN,
)
from step import Step


@pytest.mark.parametrize(
    "template",
    [
        docker_plugin.docker_plugin_template,
        docker_plugin.h200_18gb_plugin_template,
        docker_plugin.h200_35gb_plugin_template,
        docker_plugin.h200_plugin_template,
        docker_plugin.p5en_plugin_template,
        docker_plugin.b200_plugin_template,
        docker_plugin.arm_cpu_plugin_template,
    ],
)
def test_standard_docker_templates_forward_buildkite_analytics_token(template):
    assert BUILDKITE_ANALYTICS_TOKEN in template["environment"]


@pytest.mark.parametrize("device", ["h200_18gb", "h200_35gb"])
def test_mig_steps_get_a_cpu_quota_and_matching_thread_caps(
    fake_global_config, device
):
    step = Step(label="MIG", device=device)

    plugin = docker_plugin.get_docker_plugin(step, "example/image:latest")

    cpus = plugin["cpus"]
    assert 0 < int(cpus) <= 8
    assert f"OMP_NUM_THREADS={cpus}" in plugin["environment"]


def test_every_trusted_main_step_mounts_buildkite_agent(fake_global_config):
    fake_global_config["branch"] = "main"
    step = Step(label="Traced", device="h200_35gb")

    plugin = docker_plugin.get_docker_plugin(step, "example/image:latest")

    assert plugin["mount_buildkite_agent"] is True


def test_pull_request_step_does_not_mount_agent_for_tracing(fake_global_config):
    fake_global_config["branch"] = "main"
    fake_global_config["pull_request"] = "123"
    step = Step(label="Untrusted", device="h200_35gb")

    plugin = docker_plugin.get_docker_plugin(step, "example/image:latest")

    assert not plugin.get("mount_buildkite_agent", False)


@pytest.mark.parametrize(
    "template",
    [
        k8s_plugin.nebius_h200_plugin_template,
        k8s_plugin.h100_plugin_template,
        k8s_plugin.a100_plugin_template,
        k8s_plugin.b200_plugin_template,
        k8s_plugin.h100_rh_plugin_template,
    ],
)
def test_standard_k8s_templates_inject_buildkite_analytics_token(template):
    container = template["kubernetes"]["podSpec"]["containers"][0]
    env = {entry["name"]: entry for entry in container["env"]}

    assert env[BUILDKITE_ANALYTICS_TOKEN] == {
        "name": BUILDKITE_ANALYTICS_TOKEN,
        "valueFrom": {
            "secretKeyRef": {
                "name": BUILDKITE_ANALYTICS_SECRET,
                "key": "token",
                "optional": True,
            }
        },
    }


def test_arm_cpu_plugin_has_no_gpus_and_mounts_the_agent_hf_cache(
    fake_global_config,
):
    plugin = docker_plugin.get_docker_plugin(
        Step(label="Arm CPU", device="arm_cpu"), "example/image:latest"
    )

    assert "gpus" not in plugin
    assert plugin["volumes"] == [
        "/var/lib/buildkite-agent/.cache/huggingface:/root/.cache/huggingface"
    ]


def test_p5en_plugin_exposes_efa_devices_and_memlock(fake_global_config):
    step = Step(label="EFA test", device="p5en", num_devices=2)
    plugin = docker_plugin.get_docker_plugin(step, "example/image:latest")

    assert buildkite_step.get_agent_queue(step) == AgentQueue.P5EN
    assert plugin["gpus"] == "all"
    assert "/dev/infiniband" in plugin["devices"]
    assert "IPC_LOCK" in plugin["add-caps"]
    assert "SYS_RESOURCE" in plugin["add-caps"]
    assert "memlock=-1:-1" in plugin["ulimits"]


# Each listed step, the GPU count its quota was staged at, and the quota per GPU.
@pytest.mark.parametrize(
    ("key", "gpus", "gpumem_mib"),
    [
        ("v1-attention-b200", 1, 24576),
        ("kernels-root-misc-test-b200", 1, 24576),
        ("kimi-k3-unit-tests-b200", 1, 6144),
        ("kernels-mhc-test-b200", 1, 4096),
        ("kernels-b200", 1, 49152),
        ("deepseek-v4-kernel-test-b200", 1, 8192),
        ("kernels-minimax-m3-attention-b200", 1, 8192),
        ("fusion-and-compile-unit-tests-2xb200", 1, 8192),
        ("kernels-fusedmoe-layer-test-2-b200s", 2, 16384),
        ("fusion-e2e-tp2-b200", 2, 24576),
        ("preload-mooncake-store-2xb200", 2, 32768),
        ("nemotron-shortcut-unit-tests-b200", 2, 18432),
    ],
)
def test_listed_b200_step_gets_a_hami_share_on_the_sharing_node(
    fake_global_config, key, gpus, gpumem_mib
):
    step = Step(label=key, key=key, device="b200-k8s", num_devices=gpus)

    with patch("plugin.k8s_plugin.subprocess.run") as git:
        plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")
    if key in ("kernels-root-misc-test-b200", "kernels-b200"):
        git.assert_called_once()
        assert git.call_args.args[0] == [
            "git",
            "merge-base",
            "--is-ancestor",
            k8s_plugin._KERNEL_TEST_MEMORY_FIX,
            "HEAD",
        ]
    else:
        git.assert_not_called()

    k8s = plugin["kubernetes"]
    assert k8s["metadata"] == {"labels": {"vllm.ci/gpu-sharing": "hami"}}
    pod_spec = k8s["podSpec"]
    assert pod_spec["nodeSelector"] == {
        "vllm.ai/ci-pool": "b200-isolated",
        "gpu": "on",
    }
    assert pod_spec["hostNetwork"] is False
    assert pod_spec["serviceAccountName"] == "b200-job"
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["runtimeClassName"] == "nvidia"
    assert pod_spec["tolerations"] == [
        {
            "key": "nvidia.com/gpu",
            "operator": "Equal",
            "value": "hami",
            "effect": "NoSchedule",
        }
    ]
    container = pod_spec["containers"][0]
    assert container["resources"]["limits"] == {
        "nvidia.com/gpu": gpus,
        "nvidia.com/gpumem": gpumem_mib,
    }
    env = {
        entry["name"]: entry["value"] for entry in container["env"] if "value" in entry
    }
    assert env["VLLM_CI_HAMI_GPUMEM_MIB"] == str(gpumem_mib)


@pytest.mark.parametrize(
    ("key", "quota"),
    [("kernels-root-misc-test-b200", 73728), ("kernels-b200", 90000)],
)
@pytest.mark.parametrize("git_exit", [1, 128], ids=["older-pr", "unknown-commit"])
def test_kernel_quotas_require_the_vllm_memory_fix(
    fake_global_config, key, quota, git_exit
):
    step = Step(label=key, key=key, device="b200-k8s", num_devices=1)
    error = subprocess.CalledProcessError(git_exit, "git")
    with patch("plugin.k8s_plugin.subprocess.run", side_effect=error):
        plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")

    container = plugin["kubernetes"]["podSpec"]["containers"][0]
    assert container["resources"]["limits"]["nvidia.com/gpumem"] == quota
    assert {"name": "VLLM_CI_HAMI_GPUMEM_MIB", "value": str(quota)} in container["env"]


def test_every_b200_hami_quota_leaves_room_to_colocate():
    # Physical B200 card memory reported by HAMi is 183,359 MiB.
    min_quota = min(k8s_plugin.HAMI_GPUMEM_MIB.values())
    for key, quota in k8s_plugin.HAMI_GPUMEM_MIB.items():
        assert quota + min_quota <= 183359, (
            f"{key} ({quota} MiB) cannot share a card with any listed step"
        )


def test_hami_merges_existing_pod_metadata_selector_and_tolerations(
    fake_global_config, monkeypatch
):
    import copy

    template = copy.deepcopy(k8s_plugin.b200_plugin_template)
    template["kubernetes"]["metadata"] = {
        "annotations": {"existing": "keep"},
        "labels": {"existing-label": "keep"},
    }
    template["kubernetes"]["podSpec"]["nodeSelector"] = {"existing-node": "keep"}
    template["kubernetes"]["podSpec"]["tolerations"] = [
        {"key": "existing", "operator": "Exists", "effect": "NoSchedule"}
    ]
    monkeypatch.setattr(k8s_plugin, "b200_plugin_template", template)

    plugin = k8s_plugin.get_k8s_plugin(
        Step(label="Kimi", key="kimi-k3-unit-tests-b200", device="b200-k8s"),
        "example/image:latest",
    )

    assert plugin["kubernetes"]["metadata"] == {
        "annotations": {"existing": "keep"},
        "labels": {"existing-label": "keep", "vllm.ci/gpu-sharing": "hami"},
    }
    pod_spec = plugin["kubernetes"]["podSpec"]
    assert pod_spec["nodeSelector"] == {"existing-node": "keep", "gpu": "on"}
    assert pod_spec["tolerations"] == [
        {"key": "existing", "operator": "Exists", "effect": "NoSchedule"},
        {
            "key": "nvidia.com/gpu",
            "operator": "Equal",
            "value": "hami",
            "effect": "NoSchedule",
        },
    ]


def test_every_listed_step_has_a_test_row():
    assert len(k8s_plugin.HAMI_GPUMEM_MIB) == 12
    assert set(k8s_plugin.HAMI_GPUS) <= set(k8s_plugin.HAMI_GPUMEM_MIB)


def test_unlisted_b200_step_keeps_a_whole_card_anywhere(fake_global_config):
    step = Step(
        label="Other", key="moe-refactor-dp-ep-test-b200-deepep-v2", device="b200-k8s"
    )

    plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")

    assert plugin == {
        "kubernetes": {
            **k8s_plugin.b200_plugin_template["kubernetes"],
            "podSpec": plugin["kubernetes"]["podSpec"],
        }
    }
    pod_spec = plugin["kubernetes"]["podSpec"]
    assert pod_spec["nodeSelector"] == {"vllm.ai/ci-pool": "b200-isolated"}
    assert "tolerations" not in pod_spec
    assert pod_spec["containers"][0]["resources"]["limits"] == {"nvidia.com/gpu": 1}


def test_hami_list_applies_to_b200_only(fake_global_config):
    step = Step(label="Same key", key="v1-attention-b200", device="h100")

    plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")

    assert "metadata" not in plugin["kubernetes"]
    limits = plugin["kubernetes"]["podSpec"]["containers"][0]["resources"]["limits"]
    assert "nvidia.com/gpumem" not in limits


def test_listed_b200_step_asking_for_two_gpus_keeps_whole_cards(fake_global_config):
    step = Step(
        label="Kimi", key="kimi-k3-unit-tests-b200", device="b200-k8s", num_devices=2
    )

    plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")

    assert "metadata" not in plugin["kubernetes"]
    limits = plugin["kubernetes"]["podSpec"]["containers"][0]["resources"]["limits"]
    assert limits == {"nvidia.com/gpu": 2}
    assert buildkite_step.get_agent_queue(step) == AgentQueue.B200_K8S


def test_b200_hami_steps_route_to_hami_queue_only_when_enrolled(fake_global_config):
    assert AgentQueue.B200_K8S_HAMI.value == "b200-k8s-hami"

    for key in k8s_plugin.HAMI_GPUMEM_MIB:
        step = Step(
            label=key,
            key=key,
            device="b200-k8s",
            num_devices=k8s_plugin.HAMI_GPUS.get(key, 1),
        )
        assert buildkite_step.get_agent_queue(step) == AgentQueue.B200_K8S_HAMI
        assert buildkite_step._get_step_agents(step) == {
            "queue": AgentQueue.B200_K8S_HAMI
        }

    unlisted = Step(
        label="Other", key="moe-refactor-dp-ep-test-b200-deepep-v2", device="b200-k8s"
    )
    assert buildkite_step.get_agent_queue(unlisted) == AgentQueue.B200_K8S

    other_device = Step(label="Same key", key="v1-attention-b200", device="h100")
    assert buildkite_step.get_agent_queue(other_device) == AgentQueue.MITHRIL_H100


@pytest.mark.parametrize("num_devices", [1, 4])
def test_multi_gpu_step_staged_at_two_gpus_keeps_whole_cards_at_other_counts(
    fake_global_config, num_devices
):
    step = Step(
        label="Fused MoE",
        key="kernels-fusedmoe-layer-test-2-b200s",
        device="b200-k8s",
        num_devices=num_devices,
    )

    plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")

    assert "metadata" not in plugin["kubernetes"]
    limits = plugin["kubernetes"]["podSpec"]["containers"][0]["resources"]["limits"]
    assert limits == {"nvidia.com/gpu": num_devices}
    assert buildkite_step.get_agent_queue(step) == AgentQueue.B200_K8S


def test_listed_step_without_a_gpu_count_is_a_one_gpu_share(fake_global_config):
    # Most step definitions omit num_devices; that means one GPU.
    step = Step(label="V1 attention", key="v1-attention-b200", device="b200-k8s")

    plugin = k8s_plugin.get_k8s_plugin(step, "example/image:latest")

    limits = plugin["kubernetes"]["podSpec"]["containers"][0]["resources"]["limits"]
    assert limits == {"nvidia.com/gpu": 1, "nvidia.com/gpumem": 24576}
    assert buildkite_step.get_agent_queue(step) == AgentQueue.B200_K8S_HAMI


@pytest.mark.parametrize(
    ("key", "count", "quota_mib"),
    [
        ("v1-attention-h100-mi300", None, 10240),
        ("fusion-e2e-tp2-quick-h100", 2, 19456),
        ("kernels-deepgemm-test-h100", 1, 19456),
        ("deepseek-v4-kernel-test-h100", 1, 12288),
        ("distributed-compile-unit-tests-2xh100", 2, 4096),
        ("kernels-minimax-reduce-rms-test-2-gpus", 2, 2048),
        ("replayssm-e2e", 1, 26624),
        ("replayssm-e2e-tp2", 2, 24576),
        ("kernels-fusedmoe-layer-test-2-h100s", 2, 13312),
        ("deepseek-shardq-sequence-parallel", 2, 13312),
    ],
)
def test_h100_hami_routing_and_pod(fake_global_config, key, count, quota_mib):
    step = Step(label=key, key=key, device="h100", num_devices=count)
    with patch("plugin.k8s_plugin.subprocess.run") as git:
        queue = buildkite_step.get_agent_queue(step)
        k8s = k8s_plugin.get_k8s_plugin(step, "test")["kubernetes"]
    assert queue.value == "h100-k8s-hami"
    expected_commit = k8s_plugin._H100_REQUIRED_COMMITS.get(key)
    if expected_commit is not None:
        git.assert_called_once_with(
            ["git", "merge-base", "--is-ancestor", expected_commit, "HEAD"],
            check=True,
            capture_output=True,
            timeout=5,
        )
    else:
        git.assert_not_called()
    assert k8s["metadata"]["labels"]["vllm.ci/gpu-sharing"] == "hami"
    pod = k8s["podSpec"]
    assert pod["nodeSelector"] == {"vllm.ai/ci-pool": "h100-isolated", "gpu": "on"}
    assert pod["serviceAccountName"] == "h100-job"
    assert pod["automountServiceAccountToken"] is False
    assert pod["hostNetwork"] is False
    assert pod["tolerations"] == [
        {
            "key": "nvidia.com/gpu",
            "operator": "Equal",
            "value": "hami",
            "effect": "NoSchedule",
        }
    ]
    container = pod["containers"][0]
    resources = container["resources"]
    assert resources["requests"]["cpu"] == ("8" if count == 2 else "4")
    assert resources["limits"]["cpu"] == ("40" if count == 2 else "20")
    assert resources["requests"]["memory"] == ("64Gi" if count == 2 else "32Gi")
    assert resources["limits"]["memory"] == "96Gi"
    assert resources["limits"]["nvidia.com/gpu"] == (count or 1)
    assert resources["limits"]["nvidia.com/gpumem"] == quota_mib
    assert {"name": "VLLM_CI_HAMI_GPUMEM_MIB", "value": str(quota_mib)} in container[
        "env"
    ]


@pytest.mark.parametrize(
    ("key", "count", "required_commit"),
    [
        ("replayssm-e2e", 1, "45fe6b1aba65b357fa2b920860aee1ac323965f3"),
        ("replayssm-e2e-tp2", 2, "45fe6b1aba65b357fa2b920860aee1ac323965f3"),
        (
            "deepseek-shardq-sequence-parallel",
            2,
            "52ba6222983c6400ad8c3374dd4c8dc17b88e116",
        ),
    ],
)
@pytest.mark.parametrize(
    "git_error",
    [
        subprocess.CalledProcessError(1, "git"),
        subprocess.CalledProcessError(128, "git"),
        subprocess.TimeoutExpired("git", 5),
        FileNotFoundError("git"),
    ],
    ids=["older-pr", "unknown-commit", "git-timeout", "missing-git"],
)
def test_h100_guarded_steps_keep_whole_cards_without_vllm_fix(
    fake_global_config, key, count, required_commit, git_error
):
    step = Step(label=key, key=key, device="h100", num_devices=count)
    with patch("plugin.k8s_plugin.subprocess.run", side_effect=git_error) as git:
        assert buildkite_step.get_agent_queue(step) == AgentQueue.MITHRIL_H100
        k8s = k8s_plugin.get_k8s_plugin(step, "test")["kubernetes"]
    git.assert_called_once_with(
        ["git", "merge-base", "--is-ancestor", required_commit, "HEAD"],
        check=True,
        capture_output=True,
        timeout=5,
    )
    assert "metadata" not in k8s
    assert k8s["podSpec"]["nodeSelector"] == {"vllm.ai/ci-pool": "h100-isolated"}
    assert "tolerations" not in k8s["podSpec"]
    assert k8s["podSpec"]["containers"][0]["resources"] == {
        "limits": {"nvidia.com/gpu": count}
    }


@pytest.mark.parametrize(
    ("side_effect", "expect_shared"),
    [
        (
            [
                subprocess.TimeoutExpired("git", 5),
                subprocess.CompletedProcess("git", 0),
            ],
            False,
        ),
        (
            [
                subprocess.CompletedProcess("git", 0),
                subprocess.TimeoutExpired("git", 5),
            ],
            True,
        ),
    ],
    ids=["timeout-then-ok", "ok-then-timeout"],
)
def test_h100_guard_stays_consistent_across_queue_pod_and_sharding(
    fake_global_config, side_effect, expect_shared
):
    step = Step(label="ReplaySSM", key="replayssm-e2e", device="h100", num_devices=1)
    with patch("plugin.k8s_plugin.subprocess.run", side_effect=side_effect) as git:
        queue = buildkite_step.get_agent_queue(step)
        k8s = k8s_plugin.get_k8s_plugin(step, "test")["kubernetes"]
        sharding_queue = buildkite_step.get_agent_queue(step)

    git.assert_called_once()
    assert sharding_queue == queue
    if expect_shared:
        assert queue == AgentQueue.H100_K8S_HAMI
        assert k8s["metadata"]["labels"]["vllm.ci/gpu-sharing"] == "hami"
        assert (
            k8s["podSpec"]["containers"][0]["resources"]["limits"]["nvidia.com/gpumem"]
            == 26624
        )
    else:
        assert queue == AgentQueue.MITHRIL_H100
        assert "metadata" not in k8s
        assert (
            "nvidia.com/gpumem"
            not in k8s["podSpec"]["containers"][0]["resources"]["limits"]
        )


@pytest.mark.parametrize(
    ("key", "count"),
    [
        ("fusion-e2e-tp2-quick-h100", 1),
        ("fusion-e2e-tp2-quick-h100", 4),
        ("v1-attention-h100-mi300", 2),
        ("v1-attention-h100-mi300-extra", 1),
        ("kernels-fusedmoe-layer-test-2-h100s", 1),
        ("kv-offload-medium", 2),
    ],
)
def test_other_h100_steps_keep_whole_cards(fake_global_config, key, count):
    step = Step(label=key, key=key, device="h100", num_devices=count)
    assert buildkite_step.get_agent_queue(step) == AgentQueue.MITHRIL_H100
    k8s = k8s_plugin.get_k8s_plugin(step, "test")["kubernetes"]
    assert "metadata" not in k8s
    assert k8s["podSpec"]["nodeSelector"] == {"vllm.ai/ci-pool": "h100-isolated"}
    assert k8s["podSpec"]["containers"][0]["resources"] == {
        "limits": {"nvidia.com/gpu": count}
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"num_devices": 0},
        {"no_plugin": True},
        {"num_devices": 1, "num_nodes": 2},
        {"label": ":docker: build"},
    ],
    ids=["zero-gpus", "no-plugin", "two-nodes", "docker-label"],
)
def test_listed_h100_step_without_a_shared_pod_stays_off_the_shared_queue(
    fake_global_config, fields
):
    # These configurations get no k8s plugin, or no GPU, so they cannot carry
    # the HAMi limit, selector and toleration the shared queue relies on.
    key = "v1-attention-h100-mi300"
    step = Step(**{"label": key, "key": key, "device": "h100", **fields})
    assert k8s_plugin.h100_hami_quota_mib(step) is None
    assert buildkite_step.get_agent_queue(step) != AgentQueue.H100_K8S_HAMI


def test_h100_quota_does_not_follow_a_key_to_b200(fake_global_config):
    step = Step(label="Other GPU", key="v1-attention-h100-mi300", device="b200-k8s")
    assert buildkite_step.get_agent_queue(step) == AgentQueue.B200_K8S
    pod = k8s_plugin.get_k8s_plugin(step, "test")["kubernetes"]["podSpec"]
    assert pod["containers"][0]["resources"] == {"limits": {"nvidia.com/gpu": 1}}

import copy
import functools
import subprocess
from typing import Optional

from constants import DeviceType
from plugin.analytics import get_buildkite_analytics_token_env
from plugin.hf_token import get_hf_readonly_token_env
from global_config import get_global_config
from step import HamiMirrorStep, Step

HF_HOME = "/root/.cache/huggingface"

nebius_h200_plugin_template = {
    "kubernetes": {
        "podSpec": {
            "containers": [
                {
                    "image": "",
                    "resources": {"limits": {"nvidia.com/gpu": 8}},
                    "volumeMounts": [
                        {"name": "devshm", "mountPath": "/dev/shm"},
                        {"name": "hf-cache", "mountPath": "/root/.cache/huggingface"},
                    ],
                    "env": [
                        {"name": "VLLM_USAGE_SOURCE", "value": "ci-test"},
                        {"name": "NCCL_CUMEM_HOST_ENABLE", "value": "0"},
                        {"name": "HF_HOME", "value": "/root/.cache/huggingface"},
                        {
                            "name": "HF_TOKEN",
                            "valueFrom": {
                                "secretKeyRef": {
                                    "name": "hf-token-secret",
                                    "key": "token",
                                }
                            },
                        },
                        get_buildkite_analytics_token_env(),
                    ],
                }
            ],
            "nodeSelector": {"node.kubernetes.io/instance-type": "gpu-h200-sxm"},
            "volumes": [
                {"name": "devshm", "emptyDir": {"medium": "Memory"}},
                {
                    "name": "hf-cache",
                    "hostPath": {"path": "/mnt/hf-cache", "type": "DirectoryOrCreate"},
                },
            ],
        }
    }
}

h100_plugin_template = {
    "kubernetes": {
        "podSpec": {
            "runtimeClassName": "nvidia",
            "hostNetwork": False,
            "automountServiceAccountToken": False,
            "serviceAccountName": "h100-job",
            "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
            "nodeSelector": {"vllm.ai/ci-pool": "h100-isolated"},
            "dnsPolicy": "ClusterFirst",
            "imagePullSecrets": [
                {"name": "k8s-ecr-login-renew-docker-secret"},
            ],
            "containers": [
                {
                    "image": "",
                    "resources": {"limits": {"nvidia.com/gpu": ""}},
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {
                            "drop": ["ALL"],
                            "add": ["IPC_LOCK", "SYS_RESOURCE"],
                        },
                    },
                    "volumeMounts": [
                        {"name": "devshm", "mountPath": "/dev/shm"},
                        {"name": "hf-cache", "mountPath": HF_HOME},
                    ],
                    "env": [
                        {"name": "VLLM_USAGE_SOURCE", "value": "ci-test"},
                        {"name": "NCCL_CUMEM_HOST_ENABLE", "value": "0"},
                        {"name": "HF_HOME", "value": HF_HOME},
                        get_hf_readonly_token_env(),
                        get_buildkite_analytics_token_env(),
                    ],
                }
            ],
            "volumes": [
                {"name": "devshm", "emptyDir": {"medium": "Memory"}},
                {
                    # H100 nodes have only ~204 GiB allocatable root ephemeral-storage
                    # (~50-100 GiB free after container images), so disk-backed emptyDir
                    # gets kubelet-evicted on large models like DeepSeek-V4-Flash.
                    # Back hf-cache with tmpfs using the node's 1.66 TiB host RAM.
                    "name": "hf-cache",
                    "emptyDir": {"medium": "Memory"},
                },
            ],
        }
    }
}

a100_plugin_template = {
    "kubernetes": {
        "podSpec": {
            "priorityClassName": "ci",
            "containers": [
                {
                    "image": "",
                    "resources": {"limits": {"nvidia.com/gpu": ""}},
                    "volumeMounts": [
                        {"name": "devshm", "mountPath": "/dev/shm"},
                        {"name": "hf-cache", "mountPath": HF_HOME},
                    ],
                    "env": [
                        {"name": "VLLM_USAGE_SOURCE", "value": "ci-test"},
                        {"name": "NCCL_CUMEM_HOST_ENABLE", "value": "0"},
                        {"name": "HF_HOME", "value": HF_HOME},
                        {
                            "name": "HF_TOKEN",
                            "valueFrom": {
                                "secretKeyRef": {
                                    "name": "hf-token-secret",
                                    "key": "token",
                                }
                            },
                        },
                        get_buildkite_analytics_token_env(),
                    ],
                }
            ],
            "nodeSelector": {"nvidia.com/gpu.product": "NVIDIA-A100-SXM4-80GB"},
            "volumes": [
                {"name": "devshm", "emptyDir": {"medium": "Memory"}},
                {
                    "name": "hf-cache",
                    "hostPath": {"path": "/mnt/hf-cache", "type": "DirectoryOrCreate"},
                },
            ],
        }
    }
}

# B200 admission requires isolated per-job storage; never remount host caches.
b200_plugin_template = {
    "kubernetes": {
        "podSpec": {
            "runtimeClassName": "nvidia",
            "hostNetwork": False,
            "automountServiceAccountToken": False,
            "serviceAccountName": "b200-job",
            "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
            "nodeSelector": {"vllm.ai/ci-pool": "b200-isolated"},
            "dnsPolicy": "ClusterFirst",
            "imagePullSecrets": [
                {"name": "k8s-ecr-login-renew-docker-secret"},
            ],
            "containers": [
                {
                    "image": "",
                    "resources": {"limits": {"nvidia.com/gpu": ""}},
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {
                            "drop": ["ALL"],
                            "add": ["IPC_LOCK", "SYS_RESOURCE"],
                        },
                    },
                    "volumeMounts": [
                        {"name": "devshm", "mountPath": "/dev/shm"},
                        {"name": "raid", "mountPath": "/raid"},
                        {"name": "shared", "mountPath": "/mnt/shared"},
                    ],
                    "env": [
                        {"name": "VLLM_USAGE_SOURCE", "value": "ci-test"},
                        {"name": "NCCL_CUMEM_HOST_ENABLE", "value": "0"},
                        # Isolated B200 pods run with hostNetwork=False, so the
                        # host-netns RoCEv2 Ethernet NIC (mlx5_12) has no valid
                        # GID in the pod netns and breaks NCCL GIN / UCX. Pin
                        # both transports to the node-local full-PKey IB HCA
                        # (mlx5_0) so single-node DeepEP v2 and NIXL work
                        # without host networking.
                        {"name": "NCCL_IB_HCA", "value": "=mlx5_0"},
                        {"name": "UCX_NET_DEVICES", "value": "mlx5_0:1,eth0,lo"},
                        {"name": "HF_HOME", "value": "/raid/hf_cache"},
                        get_hf_readonly_token_env(),
                        get_buildkite_analytics_token_env(),
                    ],
                }
            ],
            "volumes": [
                {"name": "devshm", "emptyDir": {"medium": "Memory"}},
                {
                    "name": "raid",
                    "emptyDir": {},
                },
                {
                    "name": "shared",
                    "emptyDir": {},
                },
            ],
        }
    }
}

h100_rh_plugin_template = {
    "kubernetes": {
        "podSpec": {
            "serviceAccountName": "buildkite-anyuid",
            "securityContext": {"fsGroup": 0},
            "containers": [
                {
                    "image": "",
                    "resources": {"limits": {"nvidia.com/gpu": ""}},
                    "securityContext": {"runAsUser": 0, "runAsGroup": 0},
                    "volumeMounts": [
                        {"name": "devshm", "mountPath": "/dev/shm"},
                        {"name": "ci-cache", "mountPath": "/ci-cache"},
                    ],
                    "env": [
                        {"name": "VLLM_USAGE_SOURCE", "value": "ci-test"},
                        {"name": "NCCL_CUMEM_HOST_ENABLE", "value": "0"},
                        {"name": "HF_HOME", "value": "/ci-cache/hf_home"},
                        {
                            "name": "HF_TOKEN",
                            "valueFrom": {
                                "secretKeyRef": {
                                    "name": "hf-token-secret",
                                    "key": "token",
                                }
                            },
                        },
                        get_buildkite_analytics_token_env(),
                    ],
                }
            ],
            "nodeSelector": {"vllm.ci/gpu-pool": "upstream-ci-h100"},
            "volumes": [
                {"name": "devshm", "emptyDir": {"medium": "Memory"}},
                {
                    "name": "ci-cache",
                    "hostPath": {
                        "path": "/var/mnt/ci-cache",
                        "type": "DirectoryOrCreate",
                    },
                },
            ],
        }
    }
}


# Per-GPU sizing constants (g6.12xlarge = 48 vCPU / 192 GiB / 4 GPUs).
L4_CPU_PER_GPU = 10  # requests only; no cpu limit (jobs are GPU-bound)
L4_MEM_PER_GPU = "40Gi"  # requests only; scheduling honesty, not a cap
L4_SHM_PER_GPU = "24Gi"  # 4-GPU job -> 96Gi = today's effective node RAM/2

l4_plugin_template = {
    "kubernetes": {
        "metadata": {
            "annotations": {
                # Never let the autoscaler evict a running CI job.
                "cluster-autoscaler.kubernetes.io/safe-to-evict": "false",
                "karpenter.sh/do-not-disrupt": "true",
            }
        },
        "podSpec": {
            "priorityClassName": "ci",
            "serviceAccountName": "l4-job",
            "tolerations": [
                {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}
            ],
            "nodeSelector": {"vllm.ai/ci-pool": "l4-isolated"},
            "containers": [
                {
                    "image": "",
                    "resources": {
                        "limits": {"nvidia.com/gpu": ""},
                        "requests": {"nvidia.com/gpu": "", "cpu": "", "memory": ""},
                    },
                    "volumeMounts": [
                        {"name": "devshm", "mountPath": "/dev/shm"},
                        {"name": "hf-cache", "mountPath": "/fsx/hf_cache"},
                    ],
                    "env": [
                        {"name": "VLLM_USAGE_SOURCE", "value": "ci-test"},
                        {"name": "NCCL_CUMEM_HOST_ENABLE", "value": "0"},
                        {"name": "HF_HOME", "value": "/fsx/hf_cache"},
                        {"name": "HF_HUB_ENABLE_HF_TRANSFER", "value": "1"},
                        get_hf_readonly_token_env(),
                    ],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {
                            "drop": ["ALL"],
                            "add": ["IPC_LOCK", "SYS_RESOURCE"],
                        },
                    },
                }
            ],
            "volumes": [
                {"name": "devshm", "emptyDir": {"medium": "Memory", "sizeLimit": ""}},
                {"name": "hf-cache", "emptyDir": {}},
            ],
            "automountServiceAccountToken": False,
            "hostNetwork": False,
            "dnsPolicy": "ClusterFirst",
            "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
        },
    }
}


# Per-GPU sizing for intel-gpu-k8s.
INTEL_CPU_REQUEST_PER_GPU = 8
INTEL_CPU_LIMIT_PER_GPU = 32
INTEL_MEM_REQUEST_PER_GPU = 32
INTEL_MEM_LIMIT_PER_GPU = 64
INTEL_SHM_PER_GPU = 8

intel_gpu_k8s_plugin_template = {
    "kubernetes": {
        "checkout": {"skip": True},
        "podSpec": {
            "resourceClaims": [
                {"name": "gpu", "resourceClaimTemplateName": ""},
            ],
            "containers": [
                {
                    "image": "",
                    "env": [
                        {"name": "VLLM_USAGE_SOURCE", "value": "ci-test"},
                        {"name": "VLLM_TEST_DEVICE", "value": "xpu"},
                        {"name": "VLLM_DISABLE_COMPILE_CACHE", "value": "1"},
                        {"name": "HF_HOME", "value": "/data/huggingface"},
                        {
                            "name": "HF_TOKEN",
                            "valueFrom": {
                                "secretKeyRef": {
                                    "name": "hf-token-secret",
                                    "key": "token",
                                },
                            },
                        },
                        get_buildkite_analytics_token_env(),
                    ],
                    "resources": {
                        "claims": [{"name": "gpu"}],
                        "requests": {"cpu": "", "memory": ""},
                        "limits": {"cpu": "", "memory": ""},
                    },
                    "volumeMounts": [
                        {"name": "dshm", "mountPath": "/dev/shm"},
                        {
                            "name": "hf-cache",
                            "mountPath": "/data/huggingface",
                        },
                    ],
                },
            ],
            "volumes": [
                {
                    "name": "dshm",
                    "emptyDir": {"medium": "Memory", "sizeLimit": ""},
                },
                {
                    "name": "hf-cache",
                    "hostPath": {
                        "path": "/data/huggingface",
                        "type": "DirectoryOrCreate",
                    },
                },
            ],
        },
    },
}


# GPU-sharing pilot: B200 step key -> HAMi GPU memory quota in MiB. These steps
# run as a share of one card on the HAMi node (labelled gpu=on, tainted
# nvidia.com/gpu=hami) instead of taking a whole card. For engines requiring
# 92% free at startup, the quota must be at least 12.5x what earlier tests
# still hold (about 1.4 GiB for Miscellaneous Kernels after vllm#74633).
# shortcut: a hand list for one node; move the quota into the step config if
# the pilot is extended.
HAMI_GPUMEM_MIB = {
    "v1-attention-b200": 24576,
    "kernels-root-misc-test-b200": 24576,
    "kimi-k3-unit-tests-b200": 6144,
    "kernels-mhc-test-b200": 4096,
    "kernels-b200": 49152,
    "deepseek-v4-kernel-test-b200": 8192,
    "kernels-minimax-m3-attention-b200": 8192,
    "fusion-and-compile-unit-tests-2xb200": 8192,
    "kernels-fusedmoe-layer-test-2-b200s": 16384,
    "fusion-e2e-tp2-b200": 24576,
    "preload-mooncake-store-2xb200": 32768,
    "nemotron-shortcut-unit-tests-b200": 18432,
}

# Steps whose quota was staged on more than one GPU, with that GPU count. Every
# other listed step was staged on one. A step whose GPU count changes keeps
# whole cards until it is staged again.
HAMI_GPUS = {
    "kernels-fusedmoe-layer-test-2-b200s": 2,
    "fusion-e2e-tp2-b200": 2,
    "preload-mooncake-store-2xb200": 2,
    "nemotron-shortcut-unit-tests-b200": 2,
}

# Per-device limits in MiB, keyed by the step and its tested GPU count.
HAMI_GPUMEM_MIB_H100 = {
    ("v1-attention-h100-mi300", 1): 10240,
    ("fusion-e2e-tp2-quick-h100", 2): 19456,
    ("kernels-deepgemm-test-h100", 1): 19456,
    ("deepseek-v4-kernel-test-h100", 1): 12288,
    ("distributed-compile-unit-tests-2xh100", 2): 4096,
    ("kernels-minimax-reduce-rms-test-2-gpus", 2): 2048,
    ("replayssm-e2e", 1): 26624,
    ("replayssm-e2e-tp2", 2): 24576,
    ("kernels-fusedmoe-layer-test-2-h100s", 2): 13312,
    ("deepseek-shardq-sequence-parallel", 2): 13312,
}

# Older PRs, release branches and bisects lack these test-memory fixes and
# would fail at collection (ReplaySSM 40 GB gate) or startup (ShardQ
# 0.1 * 13 GiB KV cache). Retire each entry once builds no longer target
# pre-fix checkouts.
_REPLAYSSM_MEMORY_GATE_FIX = "45fe6b1aba65b357fa2b920860aee1ac323965f3"  # vllm#74976
_SHARDQ_FIXED_KV_CACHE_FIX = "52ba6222983c6400ad8c3374dd4c8dc17b88e116"  # vllm#74977
_H100_REQUIRED_COMMITS = {
    "replayssm-e2e": _REPLAYSSM_MEMORY_GATE_FIX,
    "replayssm-e2e-tp2": _REPLAYSSM_MEMORY_GATE_FIX,
    "deepseek-shardq-sequence-parallel": _SHARDQ_FIXED_KV_CACHE_FIX,
}


@functools.lru_cache(maxsize=None)
def _head_includes_commit(commit: str) -> bool:
    try:
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, "HEAD"],
            check=True,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        # Missing or shallow history cannot establish that the fix is present.
        return False
    return True


def _torch_nightly_build() -> bool:
    """Whether shared steps run as whole cards (on the sharing nodes) this build.

    Limits were measured on the release torch; nightly torch needs more memory.
    """
    try:
        config = get_global_config()
    except ValueError:
        # "Global config not initialized": only unit tests that build a plugin
        # directly; every pipeline run initializes it before generating steps.
        return False
    return config.get("torch_nightly") == "1"


def h100_hami_quota_mib(step: Step) -> Optional[int]:
    """Return the step's declared quota, else the listed H100 configuration's.

    A step that gets no k8s plugin (``no_plugin``, multi-node or a ``:docker:``
    label; see ``buildkite_step``) cannot carry the HAMi pod fields, so it keeps
    its whole-card queue. An explicit zero GPU count is not a one-GPU share.
    Steps whose quota relies on a vLLM test fix keep whole cards on checkouts
    that do not include that commit.
    """
    if step.device != DeviceType.H100:
        return None
    if step.no_plugin or (step.num_nodes and step.num_nodes >= 2):
        return None
    if step.label.startswith(":docker:"):
        return None
    if step.whole_gpu:
        return None
    if step.gpu_memory_gib is not None:
        return step.gpu_memory_gib * 1024
    num_devices = 1 if step.num_devices is None else step.num_devices
    quota_mib = HAMI_GPUMEM_MIB_H100.get((step.key, num_devices))
    if quota_mib is None:
        return None
    required_commit = _H100_REQUIRED_COMMITS.get(step.key)
    if required_commit is not None and not _head_includes_commit(required_commit):
        return None
    return quota_mib


# Older PRs still run the memory-heavy FlexAttention and MXFP4 MoE tests.
# Retire this fallback once builds no longer target pre-vllm#74633 checkouts.
_KERNEL_TEST_MEMORY_FIX = "e871157ce04b2c15276c12f5678fc910ed8fdfe2"
_PRE_FIX_KERNEL_QUOTAS_MIB = {
    "kernels-root-misc-test-b200": 73728,
    "kernels-b200": 90000,
}


def _b200_hami_quota_mib(step: Step) -> int:
    if step.gpu_memory_gib is not None:
        return step.gpu_memory_gib * 1024
    key = step.key
    if key in _PRE_FIX_KERNEL_QUOTAS_MIB and not _head_includes_commit(
        _KERNEL_TEST_MEMORY_FIX
    ):
        return _PRE_FIX_KERNEL_QUOTAS_MIB[key]
    return HAMI_GPUMEM_MIB[key]


def uses_b200_hami(step: Step) -> bool:
    """Whether `step` runs as a HAMi GPU share on the B200 sharing pool.

    Args:
        step: Pipeline step definition.

    Returns:
        True when `step` targets `b200-k8s` and declares `gpu_memory_gib`, or
        does not set `whole_gpu`, is listed in `HAMI_GPUMEM_MIB` and requests
        the exact GPU count its quota was staged at.
    """
    if step.device != DeviceType.B200_K8S or step.whole_gpu:
        return False
    if step.gpu_memory_gib is not None:
        return True
    return (
        step.key in HAMI_GPUMEM_MIB
        and (step.num_devices or 1) == HAMI_GPUS.get(step.key, 1)
    )


def _small_k8s_gpu_step(step: Step) -> bool:
    """A 1 or 2 GPU b200-k8s/h100 step that runs in a single-node k8s pod."""
    return (
        step.device in (DeviceType.B200_K8S, DeviceType.H100)
        and step.num_devices in (None, 1, 2)
        and step.num_nodes in (None, 1)
        and not step.no_plugin
        and not step.no_gpu
        and not step.label.startswith(":docker:")
        # get_agent_queue sends this label to a CPU queue.
        and step.label != "Documentation Build"
    )


def runs_on_hami(step: Step) -> bool:
    """Whether `step` runs on its device's HAMi sharing nodes this build.

    Steps with a share always do. On torch-nightly builds every small step does,
    as exclusive whole cards, which leaves the ordinary nodes to 4 and 8 GPU jobs.
    """
    if uses_b200_hami(step) or h100_hami_quota_mib(step) is not None:
        return True
    return _torch_nightly_build() and _small_k8s_gpu_step(step)


def get_k8s_plugin(step: Step, image: str):
    if step.device == DeviceType.INTEL_GPU_K8S:
        num_gpus = step.num_devices or 1
        plugin = copy.deepcopy(intel_gpu_k8s_plugin_template)
        pod_spec = plugin["kubernetes"]["podSpec"]
        pod_spec["resourceClaims"][0]["resourceClaimTemplateName"] = f"b70-{num_gpus}"
        pod_spec["containers"][0]["image"] = image
        resources = pod_spec["containers"][0]["resources"]
        resources["requests"] = {
            "cpu": str(INTEL_CPU_REQUEST_PER_GPU * num_gpus),
            "memory": f"{INTEL_MEM_REQUEST_PER_GPU * num_gpus}Gi",
        }
        resources["limits"] = {
            "cpu": str(INTEL_CPU_LIMIT_PER_GPU * num_gpus),
            "memory": f"{INTEL_MEM_LIMIT_PER_GPU * num_gpus}Gi",
        }
        pod_spec["volumes"][0]["emptyDir"]["sizeLimit"] = (
            f"{INTEL_SHM_PER_GPU * num_gpus}Gi"
        )
        return plugin

    plugin = None
    if step.device == DeviceType.H100:
        plugin = copy.deepcopy(h100_plugin_template)
    elif step.device == DeviceType.H200:
        plugin = copy.deepcopy(nebius_h200_plugin_template)
    elif step.device == DeviceType.A100.value:
        plugin = copy.deepcopy(a100_plugin_template)
    elif step.device == DeviceType.B200_K8S or isinstance(step, HamiMirrorStep):
        plugin = copy.deepcopy(b200_plugin_template)
    elif step.device == DeviceType.L4:
        plugin = copy.deepcopy(l4_plugin_template)

    if isinstance(step, HamiMirrorStep):
        # The dedicated queue selects the cluster. Use public ECR and omit
        # the B200 pool's host-specific RDMA settings.
        pod = plugin["kubernetes"]["podSpec"]
        pod.pop("imagePullSecrets")
        pod["serviceAccountName"] = f"{step.target}-job"
        pod["nodeSelector"] = {}
        pod["schedulerName"] = "hami-scheduler"
        command = pod["containers"][0]
        command["securityContext"]["capabilities"] = {"drop": ["ALL"]}
        command["env"] = [
            entry
            for entry in command["env"]
            if entry["name"] not in ("NCCL_IB_HCA", "UCX_NET_DEVICES")
        ]
        command["resources"]["requests"] = {"cpu": "4", "memory": "16Gi"}
        command["resources"]["limits"].update(cpu="24", memory="96Gi")
    elif step.device in (DeviceType.H100, DeviceType.B200_K8S):
        image = image.replace(
            "public.ecr.aws",
            "936637512419.dkr.ecr.us-west-2.amazonaws.com/vllm-ci-pull-through-cache",
        )
    plugin["kubernetes"]["podSpec"]["containers"][0]["image"] = image
    plugin["kubernetes"]["podSpec"]["containers"][0]["resources"]["limits"][
        "nvidia.com/gpu"
    ] = step.num_devices or 1

    if isinstance(step, HamiMirrorStep):
        quota_mib = step.gpu_memory_mib
    elif uses_b200_hami(step):
        quota_mib = _b200_hami_quota_mib(step)
    else:
        quota_mib = h100_hami_quota_mib(step)
        if quota_mib is not None and not _torch_nightly_build():
            # Account for the in-memory model cache and /dev/shm on shared pods.
            num_gpus = step.num_devices or 1
            resources = plugin["kubernetes"]["podSpec"]["containers"][0]["resources"]
            resources["requests"] = {
                "cpu": str(4 * num_gpus),
                "memory": f"{32 * num_gpus}Gi",
            }
            resources["limits"].update(cpu=str(20 * num_gpus), memory="96Gi")

    if isinstance(step, HamiMirrorStep) or runs_on_hami(step):
        # HAMi's webhook only handles Pods carrying this label.
        metadata = plugin["kubernetes"].setdefault("metadata", {})
        metadata.setdefault("labels", {})["vllm.ci/gpu-sharing"] = "hami"
        pod_spec = plugin["kubernetes"]["podSpec"]
        pod_spec.setdefault("nodeSelector", {})["gpu"] = "on"
        # The GPU Operator and HAMi daemonsets already tolerate this taint key.
        pod_spec.setdefault("tolerations", []).append(
            {
                "key": "nvidia.com/gpu",
                "operator": "Equal",
                "value": "hami",
                "effect": "NoSchedule",
            }
        )
        container = pod_spec["containers"][0]
        env = container.setdefault("env", [])
        # Torch nightly: no gpumem, so HAMi assigns whole cards and loads no
        # HAMi-core (DISABLE_HAMI_CORE_FOR_WHOLE_GPU on both clusters' plugin).
        if quota_mib is not None and (
            isinstance(step, HamiMirrorStep) or not _torch_nightly_build()
        ):
            container["resources"]["limits"]["nvidia.com/gpumem"] = quota_mib
            env.append({"name": "VLLM_CI_HAMI_GPUMEM_MIB", "value": str(quota_mib)})
        if step.device == DeviceType.B200_K8S:
            # JIT caches (DeepJIT ~/.dj, ~/.cache/vllm) on the root disk time out
            # while a busy sharing node unpacks images; keep them in memory.
            env.append({"name": "HOME", "value": "/dev/shm"})

    if step.device == DeviceType.L4:
        num_gpus = step.num_devices or 1
        pod_spec = plugin["kubernetes"]["podSpec"]
        requests = pod_spec["containers"][0]["resources"]["requests"]
        requests["nvidia.com/gpu"] = num_gpus
        requests["cpu"] = str(num_gpus * L4_CPU_PER_GPU)
        requests["memory"] = f"{num_gpus * int(L4_MEM_PER_GPU[:-2])}Gi"
        pod_spec["volumes"][0]["emptyDir"]["sizeLimit"] = (
            f"{num_gpus * int(L4_SHM_PER_GPU[:-2])}Gi"
        )
    return plugin

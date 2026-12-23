import os
import re
import subprocess
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    TypedDict,
)

import yaml

from constants import AgentQueue, DeviceType, Platform
from global_config import get_global_config

if TYPE_CHECKING:
    from step import Step

AMD_TEST_COMMAND = "bash .buildkite/scripts/hardware_ci/run-amd-test.sh"
AMD_STABLE_CI_BASE_IMAGE = "rocm/vllm-dev:ci_base"
AMD_NATIVE_BASE_IMAGE = "rocm/vllm-dev:ci_base-build-$BUILDKITE_BUILD_ID"
AMD_CI_IMAGE = "rocm/vllm-ci:build-$BUILDKITE_BUILD_ID"


AMD_ARTIFACT_GLOB = "artifacts/vllm-rocm-install/vllm-rocm-install.tar.gz"
AMD_ARTIFACT_CHECKSUM_GLOB = f"{AMD_ARTIFACT_GLOB}.sha256"
AMD_ARTIFACT_STEP = "image-build-amd"
AMD_RESULTS_ROOT = "/home/buildkite-agent/huggingface/amd-ci-results"
AMD_DIAGNOSTICS_DIR = "artifacts/amd-gpu-diagnostics"
AMD_DIAGNOSTICS_ARTIFACT_GLOB = f"{AMD_DIAGNOSTICS_DIR}/*/diagnostics.log"
AMD_HF_HOME = "/home/buildkite-agent/huggingface"
AMD_NATIVE_WORKSPACE = "/vllm-workspace"
AMD_NATIVE_WORKSPACE_VOLUME = "vllm-workspace"
AMD_NATIVE_SHM_SIZE = "16Gi"
AMD_NATIVE_POD_IDENTITY_ENV = {
    "VLLM_CI_K8S_POD_NAME": "metadata.name",
    "VLLM_CI_K8S_NAMESPACE": "metadata.namespace",
    "VLLM_CI_K8S_NODE_NAME": "spec.nodeName",
}
AMD_NATIVE_RUNTIME_SOURCE_DEPENDENCIES = (
    ".buildkite/scripts/hardware_ci/run-amd-test.sh",
    # A prefix: the pytest plugins run-amd-test.sh loads into every AMD pytest
    # run (build.sh layout), e.g. amd_ci_fast_exit.py.
    ".buildkite/scripts/hardware_ci/amd_ci_",
)
AMD_STANDARD_TIMEOUT_MINUTES = 3 * 60
AMD_ROCM_BASE_REFRESH_STEP_KEY = "refresh-rocm-base-amd"
# What vLLM's .buildkite/scripts/rocm/build.sh keys the ROCm stack image on,
# the image every AMD step runs in: a change to either file rebuilds it.
AMD_ROCM_STACK_FILES = (
    "docker/Dockerfile.rocm_base",
    "tools/vllm-rocm/therock_wheels.py",
)
AMD_ROCM_BASE_REFRESH_TIMEOUT_MINUTES = 9 * 60
AMD_ROCM_BASE_REFRESH_NOOP_TIMEOUT_MINUTES = 15
# vLLM builds AITER only for these (AITER_ROCM_ARCH in docker/Dockerfile.rocm_base).
AITER_GPU_ARCHS = frozenset({"gfx942", "gfx950"})
AMD_ALWAYS_RUN_STEP_KEYS = frozenset(
    {
        "ensure-ci-base-amd",
        AMD_ROCM_BASE_REFRESH_STEP_KEY,
    }
)
AMD_STACK_ERROR_RETRY = {"signal_reason": "stack_error", "limit": 1}
AMD_RETRY = {
    "automatic": [
        dict(AMD_STACK_ERROR_RETRY),
        {"exit_status": -1, "limit": 1},
        {"exit_status": 1, "limit": 1},
        {"exit_status": 128, "limit": 1},
        # ROCm/KFD reports GPU hangs by aborting the process (SIGABRT).
        {"exit_status": 134, "limit": 1},
        # The agent's Git mirror lock timeout, raised before the command runs.
        {"exit_status": 94, "limit": 1},
        {"signal_reason": "agent_stop", "limit": 1},
        {"signal_reason": "agent_refused", "limit": 1},
    ],
}
ROCM_DEBUG_AGENT_ENV_VAR = "VLLM_CI_ENABLE_ROCM_DEBUG_AGENT"
ROCM_DEBUG_AGENT_LIB = "/opt/rocm/lib/librocm-debug-agent.so.2"


def get_amd_timeout_in_minutes(timeout_in_minutes: Optional[int]) -> int:
    """Default and cap standard AMD jobs at three hours."""
    requested_timeout = (
        AMD_STANDARD_TIMEOUT_MINUTES
        if timeout_in_minutes is None
        else timeout_in_minutes
    )
    return min(requested_timeout, AMD_STANDARD_TIMEOUT_MINUTES)


def ensure_amd_stack_error_retry(
    retry: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Add the AMD stack provisioning retry without replacing YAML policy."""
    retry_policy = deepcopy(dict(retry or {}))
    automatic = retry_policy.get("automatic")

    # Buildkite accepts a boolean, one condition, or a list of conditions.
    # `true` already covers infrastructure failures, including stack errors.
    if automatic is True:
        return retry_policy

    if automatic is None or automatic is False:
        automatic_conditions = []
    elif isinstance(automatic, Mapping):
        if automatic.get("signal_reason") == "stack_error":
            return retry_policy
        automatic_conditions = [automatic]
    elif isinstance(automatic, list):
        automatic_conditions = automatic
        if any(
            isinstance(condition, Mapping)
            and condition.get("signal_reason") == "stack_error"
            for condition in automatic_conditions
        ):
            return retry_policy
    else:
        raise ValueError("AMD retry.automatic must be a boolean, mapping, or list.")

    retry_policy["automatic"] = [
        dict(AMD_STACK_ERROR_RETRY),
        *automatic_conditions,
    ]
    return retry_policy


def rocm_build_layout() -> bool:
    """The vLLM checkout builds its ROCm images with build.sh (else the old chain)."""
    return os.path.exists(".buildkite/scripts/rocm/build.sh")


def rocm_ci_repo() -> str:
    """The trust rule: only non-PR builds of vllm-project/vllm main, not the
    AITER or ROCm nightly, write rocm/vllm-ci. A build triggered from another
    build is excluded: a PR job can upload a trigger step with any branch and
    commit."""
    repo = os.getenv("BUILDKITE_REPO", "")
    trusted = (
        os.getenv("BUILDKITE_PULL_REQUEST") == "false"
        and os.getenv("BUILDKITE_BRANCH") == "main"
        and os.getenv("BUILDKITE_SOURCE") != "trigger_job"
        and not os.getenv("BUILDKITE_TRIGGERED_FROM_BUILD_ID")
        and re.search(r"[/:]vllm-project/vllm(\.git)?$", repo)
        and os.getenv("AITER_NIGHTLY") != "1"
        and os.getenv("ROCM_TOT") != "1"
    )
    return "rocm/vllm-ci" if trusted else "rocm/vllm-dev"


def get_amd_pod_image() -> str:
    if rocm_build_layout():
        return f"{rocm_ci_repo()}:build-$BUILDKITE_BUILD_ID"
    return AMD_NATIVE_BASE_IMAGE


def get_rocm_base_refresh_timeout() -> int:
    if os.getenv("ROCM_BASE_REFRESH_SKIP", "0") == "1" and not rocm_build_layout():
        return AMD_ROCM_BASE_REFRESH_NOOP_TIMEOUT_MINUTES
    return AMD_ROCM_BASE_REFRESH_TIMEOUT_MINUTES


def get_rocm_base_refresh_env() -> Dict[str, str]:
    """Bind the refresh script controls to the timeout decision."""
    if rocm_build_layout():
        return {}
    return {
        "ROCM_BASE_REFRESH_SKIP": os.getenv("ROCM_BASE_REFRESH_SKIP", "0"),
        "ROCM_BASE_REFRESH_FORCE": os.getenv("ROCM_BASE_REFRESH_FORCE", "0"),
    }


@dataclass(frozen=True)
class AmdDeviceConfig:
    queue: AgentQueue
    default_gpu_count: int
    arch: str
    uses_dra: bool = False
    # One queue serves every GPU count; the agent stacks behind it are told
    # apart by their gpu_size tag, so the step must target it explicitly.
    gpu_size_tag: bool = False


AMD_DEVICE_CONFIGS = {
    DeviceType.AMD_MI250_1.value: AmdDeviceConfig(
        AgentQueue.AMD_MI250, 1, "gfx90a", gpu_size_tag=True
    ),
    DeviceType.AMD_MI250_2.value: AmdDeviceConfig(
        AgentQueue.AMD_MI250, 2, "gfx90a", gpu_size_tag=True
    ),
    DeviceType.AMD_MI250_4.value: AmdDeviceConfig(
        AgentQueue.AMD_MI250, 4, "gfx90a", gpu_size_tag=True
    ),
    DeviceType.AMD_MI250_8.value: AmdDeviceConfig(
        AgentQueue.AMD_MI250, 8, "gfx90a", gpu_size_tag=True
    ),
    DeviceType.AMD_MI300_1.value: AmdDeviceConfig(AgentQueue.AMD_MI300_1, 1, "gfx942"),
    DeviceType.AMD_MI300_2.value: AmdDeviceConfig(AgentQueue.AMD_MI300_2, 2, "gfx942"),
    DeviceType.AMD_MI300_4.value: AmdDeviceConfig(AgentQueue.AMD_MI300_4, 4, "gfx942"),
    DeviceType.AMD_MI300_8.value: AmdDeviceConfig(AgentQueue.AMD_MI300_8, 8, "gfx942"),
    DeviceType.AMD_MI300_DPX.value: AmdDeviceConfig(
        AgentQueue.AMD_MI300_DPX, 1, "gfx942", uses_dra=True, gpu_size_tag=True
    ),
    DeviceType.AMD_MI300_DPX_2.value: AmdDeviceConfig(
        AgentQueue.AMD_MI300_DPX, 2, "gfx942", uses_dra=True, gpu_size_tag=True
    ),
    DeviceType.AMD_MI300_DPX_4.value: AmdDeviceConfig(
        AgentQueue.AMD_MI300_DPX, 4, "gfx942", uses_dra=True, gpu_size_tag=True
    ),
    DeviceType.AMD_MI325_1.value: AmdDeviceConfig(AgentQueue.AMD_MI325_1, 1, "gfx942"),
    DeviceType.AMD_MI325_2.value: AmdDeviceConfig(AgentQueue.AMD_MI325_2, 2, "gfx942"),
    DeviceType.AMD_MI325_4.value: AmdDeviceConfig(AgentQueue.AMD_MI325_4, 4, "gfx942"),
    DeviceType.AMD_MI325_8.value: AmdDeviceConfig(AgentQueue.AMD_MI325_8, 8, "gfx942"),
    DeviceType.AMD_MI355_DPX.value: AmdDeviceConfig(
        AgentQueue.AMD_MI355_DPX, 1, "gfx950", uses_dra=True
    ),
    DeviceType.AMD_MI355_1.value: AmdDeviceConfig(AgentQueue.AMD_MI355_1, 1, "gfx950"),
    DeviceType.AMD_MI355_2.value: AmdDeviceConfig(AgentQueue.AMD_MI355_2, 2, "gfx950"),
    DeviceType.AMD_MI355_4.value: AmdDeviceConfig(AgentQueue.AMD_MI355_4, 4, "gfx950"),
    DeviceType.AMD_MI355_8.value: AmdDeviceConfig(AgentQueue.AMD_MI355_8, 8, "gfx950"),
    DeviceType.AMD_GFX1151.value: AmdDeviceConfig(AgentQueue.AMD_GFX1151, 1, "gfx1151"),
    DeviceType.AMD_GFX1201.value: AmdDeviceConfig(AgentQueue.AMD_GFX1201, 1, "gfx1201"),
}

AMD_RDNA_LABEL_TAGS = {
    DeviceType.AMD_GFX1151.value: "Strix Halo",
    DeviceType.AMD_GFX1201.value: "R9700",
}


class AmdStepOptions(TypedDict):
    label: str
    commands: List[str]
    depends_on: List[str]
    agents: Dict[str, str]
    env: Optional[Dict[str, str]]
    plugins: Optional[List[Dict[str, Any]]]
    artifact_paths: Optional[List[str]]
    priority: int
    retry: Dict[str, List[Dict[str, Any]]]


def _device_value(device: Optional[str]) -> Optional[str]:
    if isinstance(device, DeviceType):
        return device.value
    return device


def get_amd_device_config(device: Optional[str]) -> Optional[AmdDeviceConfig]:
    return AMD_DEVICE_CONFIGS.get(_device_value(device))


def is_amd_gpu_device(device: Optional[str]) -> bool:
    return get_amd_device_config(device) is not None


def is_amd_device(device: Optional[str]) -> bool:
    """True for the AMD build lane (amd_cpu) or any native AMD GPU device."""
    return _device_value(device) == DeviceType.AMD_CPU.value or is_amd_gpu_device(
        device
    )


def runs_on(platform: Optional[Platform], device: Optional[str]) -> bool:
    """Whether a build restricted to `platform` runs a job on `device`: `amd`
    runs the AMD jobs, `cuda` every other job. No platform runs every job."""
    return platform is None or is_amd_device(device) == (platform == Platform.AMD)


def valid_amd_gpu_devices() -> List[str]:
    return list(AMD_DEVICE_CONFIGS)


# The vLLM script each AMD nightly needs; without it the nightly would test the pinned stack.
AMD_NIGHTLY_SCRIPTS = {
    "AITER_NIGHTLY": ".buildkite/scripts/rocm/build.sh",
    "ROCM_TOT": ".buildkite/scripts/rocm/select_rocm_nightly.py",
}


def amd_nightly(config: dict) -> Optional[str]:
    """The flag of the scheduled AMD nightly this build is, if any: the newest
    ROCm (ROCM_TOT) or AITER (AITER_NIGHTLY)."""
    if config.get("rocm_tot") == "1":
        return "ROCM_TOT"
    if config.get("aiter_nightly") == "1":
        return "AITER_NIGHTLY"
    return None


def runs_in_aiter_nightly(device: Optional[str]) -> bool:
    """AMD build steps, and GPU jobs on an AITER arch."""
    if _device_value(device) == DeviceType.AMD_CPU.value:
        return True
    config = get_amd_device_config(device)
    return config is not None and config.arch in AITER_GPU_ARCHS


def get_amd_agent_queue(device: Optional[str]) -> Optional[AgentQueue]:
    config = get_amd_device_config(device)
    return config.queue if config else None


_LABEL_HARDWARE_PREFIX = re.compile(r"^:[a-z0-9_+-]+: \([^)]*\) ")


def get_amd_label_tag(device: Optional[str]) -> str:
    """The hardware tag of an AMD GPU label: "<FAMILY> DPX" for any *_dpx*
    device ("mi300_dpx" -> "MI300 DPX", "mi300_dpx_2" -> "MI300 DPX"), else the
    pool's family ("mi300_1" -> "MI300"); the product name for an RDNA device
    ("gfx1201" -> "R9700"); empty for non-GPU devices."""
    value = _device_value(device) or ""
    if value in AMD_RDNA_LABEL_TAGS:
        return AMD_RDNA_LABEL_TAGS[value]
    if not value.startswith("mi"):
        return ""
    parts = value.split("_")
    if "dpx" in parts:
        return f"{parts[0].upper()} DPX"
    return parts[0].upper()


def get_amd_label(label: str, device: Optional[str]) -> str:
    """Every AMD job reads ":amd: (<tag>) <title>", like the :nvidia: ones.
    A label already in that form is kept; any other hardware prefix is
    replaced with the AMD device's."""
    if label.startswith(":amd: ("):
        return label
    tag = get_amd_label_tag(device)
    if not tag:
        return label
    return f":amd: ({tag}) {_LABEL_HARDWARE_PREFIX.sub('', label, count=1)}"


def normalize_amd_depends_on(depends_on: Optional[List[str]]) -> List[str]:
    normalized = []
    for dependency in depends_on or []:
        if dependency == "image-build":
            dependency = AMD_ARTIFACT_STEP
        if dependency not in normalized:
            normalized.append(dependency)
    if AMD_ARTIFACT_STEP not in normalized:
        normalized.insert(0, AMD_ARTIFACT_STEP)
    return normalized


def resolve_amd_gpu_count(
    device: Optional[str],
    num_devices: Optional[int],
    no_gpu: bool,
) -> int:
    if no_gpu:
        return 0
    config = get_amd_device_config(device)
    if config is None:
        raise ValueError(
            f"Invalid AMD device: {device}. Valid devices: {valid_amd_gpu_devices()}"
        )
    if num_devices is not None and num_devices != config.default_gpu_count:
        raise ValueError(
            f"AMD device {_device_value(device)} provides "
            f"{config.default_gpu_count} GPUs, but num_devices={num_devices}."
        )
    return config.default_gpu_count


def get_amd_agents(
    device: Optional[str],
    agent_tags: Optional[Dict[str, str]],
    dind: bool,
) -> Dict[str, str]:
    config = get_amd_device_config(device)
    if config is None:
        raise ValueError(
            f"Invalid AMD device: {device}. Valid devices: {valid_amd_gpu_devices()}"
        )

    agents = {"queue": config.queue}
    if config.gpu_size_tag:
        agents["gpu_size"] = str(config.default_gpu_count)
    if agent_tags is not None and not isinstance(agent_tags, dict):
        raise ValueError("AMD agent_tags must be a mapping.")
    if not agent_tags:
        return agents
    if dind:
        raise ValueError("AMD agent_tags are only supported for native CI jobs.")

    for key, value in agent_tags.items():
        if (
            not isinstance(key, str)
            or not key.strip()
            or not isinstance(value, str)
            or not value.strip()
        ):
            raise ValueError(
                "AMD agent_tags keys and values must be non-empty strings."
            )
        if key == "queue" or (config.gpu_size_tag and key == "gpu_size"):
            continue
        agents[key] = value
    return agents


def _get_rocm_debug_agent_setup_command() -> str:
    if os.getenv(ROCM_DEBUG_AGENT_ENV_VAR, "0") != "1":
        return (
            "echo 'ROCm debug agent disabled; set "
            f"{ROCM_DEBUG_AGENT_ENV_VAR}=1 at pipeline generation time "
            "to enable coredump setup'"
        )

    return (
        f"if test -f {ROCM_DEBUG_AGENT_LIB}; then "
        f"export HSA_TOOLS_LIB={ROCM_DEBUG_AGENT_LIB} && export HSA_ENABLE_DEBUG=1 "
        f"&& echo ROCm debug agent enabled: {ROCM_DEBUG_AGENT_LIB}; "
        f"else echo 'WARNING: ROCm debug agent not found at {ROCM_DEBUG_AGENT_LIB}; "
        "skipping coredump setup'; "
        "fi"
    )


def get_amd_setup_commands() -> List[str]:
    return [
        "echo '--- :amd: GPU Info'",
        "(command amd-smi || true)",
        "echo '--- :gear: ROCm Debug Agent Setup'",
        _get_rocm_debug_agent_setup_command(),
    ]


_AMD_ARTIFACT_WORKSPACE_ENV = (
    "VLLM_CI_ARTIFACT_STEP",
    "VLLM_CI_ARTIFACT_CHECKSUM_GLOB",
    "VLLM_CI_USE_ARTIFACTS",
    "VLLM_CI_ARTIFACT_GLOB",
    "VLLM_CI_WORKSPACE",
    "VLLM_CI_REQUIRE_WORKSPACE_MOUNT",
)


def _get_amd_env(
    *,
    commands: str,
    extra_env: Optional[Dict[str, str]],
    dind: bool,
    gpu_count: int,
) -> Dict[str, str]:
    env = dict(extra_env or {})
    env["BUILDKITE_ARTIFACT_UPLOAD_SKIP_SYMLINKS"] = "true"
    env["VLLM_CI_DIAGNOSTICS_DIR"] = AMD_DIAGNOSTICS_DIR
    env["VLLM_CI_EXPECTED_GPU_COUNT"] = str(gpu_count)
    if not dind:
        # Native agents have no DinD sidecar, so Docker hook inputs must not
        # escape into this execution mode.
        env.pop("DOCKER_IMAGE_NAME", None)
        env.pop("DOCKER_BUILDKIT", None)
        env.pop("VLLM_CI_FALLBACK_IMAGE", None)
        env.setdefault("VLLM_CI_ARTIFACT_STEP", AMD_ARTIFACT_STEP)
        env.setdefault("VLLM_CI_ARTIFACT_CHECKSUM_GLOB", AMD_ARTIFACT_CHECKSUM_GLOB)
        env.setdefault("VLLM_CI_REQUIRE_PERSISTENT_HF_CACHE", "1")
        env.setdefault("HF_HOME", AMD_HF_HOME)
        env.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "300")
        env.setdefault("HF_HUB_ETAG_TIMEOUT", "60")
        env.update(
            {
                "VLLM_CI_BASE_IMAGE": get_amd_pod_image(),
                "VLLM_CI_USE_ARTIFACTS": "1",
                "VLLM_CI_ARTIFACT_GLOB": AMD_ARTIFACT_GLOB,
                "VLLM_CI_RESULTS_ROOT": AMD_RESULTS_ROOT,
                "VLLM_CI_WORKSPACE": AMD_NATIVE_WORKSPACE,
                "VLLM_CI_REQUIRE_WORKSPACE_MOUNT": "1",
                "VLLM_TEST_COMMANDS": commands,
                "AMD_CI_RUNTIME": "native",
                "NATIVE_CI": "true",
                "VLLM_CI_DOCKER_DISABLED": "1",
                "PYTORCH_ROCM_ARCH": "",
            }
        )
        if rocm_build_layout():
            # The per-build image already holds vLLM and /vllm-workspace: no test
            # artifact to install and no workspace volume.
            for name in _AMD_ARTIFACT_WORKSPACE_ENV:
                env.pop(name, None)
    else:
        env.update(
            {
                "DOCKER_BUILDKIT": "1",
                "DOCKER_IMAGE_NAME": AMD_STABLE_CI_BASE_IMAGE,
                "VLLM_CI_BASE_IMAGE": AMD_STABLE_CI_BASE_IMAGE,
                "VLLM_CI_FALLBACK_IMAGE": AMD_CI_IMAGE,
                "VLLM_CI_USE_ARTIFACTS": "1",
                "VLLM_CI_ARTIFACT_GLOB": AMD_ARTIFACT_GLOB,
                "VLLM_CI_RESULTS_ROOT": AMD_RESULTS_ROOT,
                "VLLM_TEST_COMMANDS": commands,
            }
        )
    return env


def get_amd_k8s_plugin(
    *,
    image: str,
    gpu_count: int,
    workspace: str,
    workspace_volume_name: str,
    shm_size: str,
    container_env: Mapping[str, str],
    uses_dra: bool = False,
) -> Dict[str, Any]:
    """Build the Kubernetes pod patch for native AMD test execution."""
    plugin = {
        "kubernetes": {
            "podSpecPatch": {
                "automountServiceAccountToken": False,
                "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
                "imagePullSecrets": [{"name": "docker-config"}],
                "containers": [
                    {
                        "name": "container-0",
                        "image": image,
                        "imagePullPolicy": "Always",
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            # SYS_PTRACE: vLLM's amd_ci_fast_exit.py dumps the stacks
                            # of a hung test's child processes with py-spy.
                            "capabilities": {"add": ["IPC_LOCK", "SYS_PTRACE"]},
                        },
                        "volumeMounts": [
                            {"name": "devshm", "mountPath": "/dev/shm"},
                            {
                                "name": workspace_volume_name,
                                "mountPath": workspace,
                            },
                        ],
                        "env": [
                            *(
                                {"name": name, "value": value}
                                for name, value in container_env.items()
                            ),
                            *(
                                {
                                    "name": name,
                                    "valueFrom": {
                                        "fieldRef": {"fieldPath": field_path}
                                    },
                                }
                                for name, field_path in (
                                    AMD_NATIVE_POD_IDENTITY_ENV.items()
                                )
                            ),
                        ],
                    }
                ],
                "volumes": [
                    {
                        "name": "devshm",
                        "emptyDir": {
                            "medium": "Memory",
                            "sizeLimit": shm_size,
                        },
                    },
                    {"name": workspace_volume_name, "emptyDir": {}},
                ],
            }
        }
    }
    # DPX controllers allocate partitions through DRA resourceClaims. Adding
    # amd.com/gpu would request a second allocation alongside that partition.
    if not uses_dra:
        # An explicit zero overrides the typed controller PodSpec's inherited
        # GPU request for no_gpu jobs; omitting it would retain that request.
        gpu_resource = str(gpu_count)
        plugin["kubernetes"]["podSpecPatch"]["containers"][0]["resources"] = {
            "limits": {"amd.com/gpu": gpu_resource},
            "requests": {"amd.com/gpu": gpu_resource},
        }
    return plugin


def build_amd_step_options(
    *,
    label: str,
    device: Optional[str],
    num_devices: Optional[int],
    commands: str,
    depends_on: Optional[List[str]],
    extra_env: Optional[Dict[str, str]],
    dind: bool,
    no_plugin: bool,
    no_gpu: bool,
    num_nodes: Optional[int],
    agent_tags: Optional[Dict[str, str]],
) -> AmdStepOptions:
    config = get_amd_device_config(device)
    if config is None:
        raise ValueError(
            f"Invalid AMD device: {device}. Valid devices: {valid_amd_gpu_devices()}"
        )

    if not isinstance(dind, bool):
        raise ValueError("AMD dind must be a boolean.")
    if rocm_build_layout():
        # The build.sh layout has no DinD path: every GPU job is a native pod,
        # as test-template-amd.j2 renders it.
        dind, no_plugin = False, False
    if not dind and no_plugin:
        raise ValueError(
            "Native AMD jobs cannot use no_plugin; the wrapper installs the test artifact."
        )
    if not dind and num_nodes and num_nodes > 1:
        raise ValueError("Native AMD jobs do not support multi-node execution.")

    gpu_count = resolve_amd_gpu_count(device, num_devices, no_gpu)
    plugins = None
    if not dind:
        container_env = {
            "AMD_CI_RUNTIME": "native",
            "NATIVE_CI": "true",
            "VLLM_CI_DOCKER_DISABLED": "1",
            "VLLM_CI_EXPECTED_GPU_COUNT": str(gpu_count),
            "VLLM_CI_WORKSPACE": AMD_NATIVE_WORKSPACE,
            "VLLM_CI_REQUIRE_WORKSPACE_MOUNT": "1",
            "PYTORCH_ROCM_ARCH": "",
        }
        if rocm_build_layout():
            for name in _AMD_ARTIFACT_WORKSPACE_ENV:
                container_env.pop(name, None)
        plugins = [
            get_amd_k8s_plugin(
                image=get_amd_pod_image(),
                gpu_count=gpu_count,
                workspace=AMD_NATIVE_WORKSPACE,
                workspace_volume_name=AMD_NATIVE_WORKSPACE_VOLUME,
                shm_size=AMD_NATIVE_SHM_SIZE,
                container_env=container_env,
                uses_dra=config.uses_dra,
            )
        ]
        if rocm_build_layout():
            # The per-build image holds /vllm-workspace; an emptyDir would hide it.
            pod = plugins[0]["kubernetes"]["podSpecPatch"]
            vm = pod["containers"][0]["volumeMounts"]
            pod["containers"][0]["volumeMounts"] = [
                m for m in vm if m["name"] != AMD_NATIVE_WORKSPACE_VOLUME
            ]
            pod["volumes"] = [
                v for v in pod["volumes"] if v["name"] != AMD_NATIVE_WORKSPACE_VOLUME
            ]

    if no_plugin:
        env = dict(extra_env or {}) or None
        step_commands = [commands]
    else:
        env = _get_amd_env(
            commands=commands,
            extra_env=extra_env,
            dind=dind,
            gpu_count=gpu_count,
        )
        step_commands = [AMD_TEST_COMMAND]

    return {
        "label": get_amd_label(label, device),
        "commands": step_commands,
        "depends_on": normalize_amd_depends_on(depends_on),
        "agents": get_amd_agents(device, agent_tags, dind),
        "env": env,
        "plugins": plugins,
        "artifact_paths": (None if no_plugin else [AMD_DIAGNOSTICS_ARTIFACT_GLOB]),
        "priority": 200,
        "retry": AMD_RETRY,
    }


def amd_dependencies(step: "Step", list_file_diff: List[str]) -> List[str]:
    """The step's source_file_dependencies, without its own yaml when the diff
    edits that yaml but not the step's entry."""
    dependencies = step.source_file_dependencies or []
    if step.source_file_declared:
        return dependencies
    redefined = _redefined_keys(step, list_file_diff)
    if redefined is None or step.key in redefined:
        return dependencies
    return [d for d in dependencies if d != step.source_file]


def amd_step_redefined(step: "Step", list_file_diff: List[str]) -> bool:
    """Whether the diff changes or adds the step's own yaml entry."""
    redefined = _redefined_keys(step, list_file_diff)
    return redefined is not None and step.key in redefined


def _redefined_keys(
    step: "Step", list_file_diff: List[str]
) -> Optional[FrozenSet[str]]:
    """Keys the diff's edit to the step's yaml redefines. None when the yaml
    is not edited or the edit can't be pinned to steps: either way the step's
    dependencies apply as written."""
    if step.source_file not in list_file_diff:
        return None
    return changed_step_keys_in_file(step.source_file, _diff_base_ref())


def _diff_base_ref() -> Optional[str]:
    """The commit get_list_file_diff diffs against."""
    global_config = get_global_config()
    batch = global_config.get("main_batch")
    if batch and batch.get("base_commit"):
        return batch["base_commit"]
    if global_config["branch"] == "main":
        return "HEAD~1"
    merge_base = global_config.get("merge_base_commit")
    return merge_base.strip() if merge_base else None


@lru_cache(maxsize=None)
def changed_step_keys_between(
    path: str, base_ref: Optional[str], head_ref: Optional[str]
) -> Optional[FrozenSet[str]]:
    """`changed_step_keys` between two commits (for per-commit batch attribution)."""
    if not base_ref or not head_ref:
        return None
    base = subprocess.run(
        ["git", "show", f"{base_ref}:{path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    head = subprocess.run(
        ["git", "show", f"{head_ref}:{path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if base.returncode == 0 and head.returncode == 0:
        return changed_step_keys(base.stdout, head.stdout)
    return None


@lru_cache(maxsize=None)
def changed_step_keys_in_file(
    path: str, base_ref: Optional[str]
) -> Optional[FrozenSet[str]]:
    """`changed_step_keys` between `base_ref` and the checkout. Cached: every
    AMD step in the file asks, on each of its _step_should_run calls."""
    base = subprocess.run(
        ["git", "show", f"{base_ref}:{path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if base.returncode == 0:
        with open(path, encoding="utf-8") as f:
            keys = changed_step_keys(base.stdout, f.read())
        shown = (
            "not pinned to steps" if keys is None else ", ".join(sorted(keys)) or "none"
        )
    else:  # a new file (git diff already ran against base_ref)
        keys, shown = None, f"not pinned to steps (no base: {base.stderr.strip()})"
    print(f"{path}: AMD steps count the edit only if redefined: {shown}")
    return keys


def changed_step_keys(base_text: str, head_text: str) -> Optional[FrozenSet[str]]:
    """Keys whose entry changed, plus `amd-<key>` if it has a `mirror.amd`
    block (only that for a mirror-only change). None if the edit can't be
    pinned to steps."""
    head = yaml.safe_load(head_text)
    try:
        base = yaml.safe_load(base_text)
    except yaml.YAMLError:
        # Main's copy is broken: don't fail the PR that fixes it.
        return None
    base_steps, head_steps = _steps_by_key(base), _steps_by_key(head)
    if (
        base_steps is None
        or head_steps is None
        or _without(base, "steps") != _without(head, "steps")
    ):
        return None
    changed = set()
    for key, entry in head_steps.items():
        old = base_steps.get(key)
        edited = old is None or _without(old, "mirror") != _without(entry, "mirror")
        if edited:
            changed.add(key)
        amd = _amd_block(entry)
        if amd is not None and (edited or _amd_block(old) != amd):
            changed.add(f"amd-{key}")
    return frozenset(changed)


def _steps_by_key(doc: Any) -> Optional[Dict[str, Dict[str, Any]]]:
    entries = doc.get("steps") if isinstance(doc, dict) else None
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) and entry.get("key") for entry in entries
    ):
        return None
    steps = {entry["key"]: entry for entry in entries}
    return steps if len(steps) == len(entries) else None


def _without(entry: Dict[str, Any], field: str) -> Dict[str, Any]:
    return {name: value for name, value in entry.items() if name != field}


def _amd_block(entry: Dict[str, Any]) -> Any:
    return (entry.get("mirror") or {}).get("amd")

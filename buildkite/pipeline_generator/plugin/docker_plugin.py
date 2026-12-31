from step import Step
from constants import DeviceType
from recorder_switches import fnrec_enabled
import copy

DOCKER_CHECKOUT_MOUNT_PATH = "/workdir"

docker_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "gpus": "all",
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "NCCL_CUMEM_HOST_ENABLE=0",
        "HF_HOME=/fsx/hf_cache",
        "HF_TOKEN",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
        "RAY_COMPAT_SLACK_WEBHOOK_URL",
    ],
    "volumes": [
        "/dev/shm:/dev/shm",
        "/fsx/hf_cache:/fsx/hf_cache",
    ],
}

# MIG jobs share a host's CPUs (56 slices on 152-176 cores) with no isolation,
# so every job's PyTorch/OpenMP pools sized themselves to all cores and peak
# load slowed CPU-bound startup (e.g. CUDA graph capture) 20-50x. Cap each job
# near its fair share; vLLM sizes its pools from the cgroup quota, and the
# thread variables cap the libraries that read only the core count.
MIG_JOB_CPUS = "4"
MIG_JOB_THREAD_ENV = [
    f"OMP_NUM_THREADS={MIG_JOB_CPUS}",
    f"MKL_NUM_THREADS={MIG_JOB_CPUS}",
    f"TORCHINDUCTOR_COMPILE_THREADS={MIG_JOB_CPUS}",
]

h200_18gb_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "cpus": MIG_JOB_CPUS,
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "NCCL_CUMEM_HOST_ENABLE=0",
        "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:False",
        "HF_TOKEN",
        "HF_HOME",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
        "CUDA_VISIBLE_DEVICES",
        "NVIDIA_VISIBLE_DEVICES",
        *MIG_JOB_THREAD_ENV,
    ],
    "volumes": [
        "/dev/shm:/dev/shm",
        "/mnt/vllm-ci:/mnt/vllm-ci",
        "/dev/nvidiactl:/dev/nvidiactl",
    ],
}

h200_35gb_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "cpus": MIG_JOB_CPUS,
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "NCCL_CUMEM_HOST_ENABLE=0",
        "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:False",
        "HF_TOKEN",
        "HF_HOME",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
        "CUDA_VISIBLE_DEVICES",
        "NVIDIA_VISIBLE_DEVICES",
        *MIG_JOB_THREAD_ENV,
    ],
    "volumes": [
        "/dev/shm:/dev/shm",
        "/mnt/vllm-ci:/mnt/vllm-ci",
        "/mnt/hf-cache-af-south1-a:/mnt/hf-cache-af-south1-a",
        "/dev/nvidiactl:/dev/nvidiactl",
    ],
}

h200_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "gpus": "all",
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "NCCL_CUMEM_HOST_ENABLE=0",
        "HF_TOKEN",
        "HF_HOME",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
    ],
    "volumes": [
        "/dev/shm:/dev/shm",
        "/mnt/vllm-ci:/mnt/vllm-ci",
    ],
}

# Self-hosted AWS p5en EC2 agents (H200 + EFA). Expose /dev/infiniband and
# unlock memlock so libfabric / aws-ofi-nccl (DeepEPv2 GIN and NIXL LIBFABRIC)
# can register GPU and host memory over EFA.
p5en_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "gpus": "all",
    "devices": ["/dev/infiniband"],
    "add-caps": ["IPC_LOCK", "SYS_RESOURCE"],
    "ulimits": ["memlock=-1:-1"],
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "NCCL_CUMEM_HOST_ENABLE=0",
        "HF_TOKEN",
        "HF_HOME",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
    ],
    "volumes": [
        "/dev/shm:/dev/shm",
    ],
}

b200_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "NCCL_CUMEM_HOST_ENABLE=0",
        "HF_HOME",
        "HF_TOKEN",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
    ],
    "volumes": [
        "/dev/shm:/dev/shm",
        "/raid:/raid",
        "/mnt/shared:/mnt/shared",
    ],
}

# Standalone Axis DGX B300 (8 GPUs, Docker plugin). Does not assume AWS /fsx;
# bind-mounts a host HF cache into the container so models persist across jobs.
# Confirm on dgxB300-01 that /root/.cache/huggingface is backed by large storage
# (or update this mount to match the host's NVMe/RAID volume) and that HF_TOKEN
# is exported in the agent environment.
b300_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "gpus": "all",
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "NCCL_CUMEM_HOST_ENABLE=0",
        "HF_HOME=/root/.cache/huggingface",
        "HF_TOKEN",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
    ],
    "volumes": [
        "/dev/shm:/dev/shm",
        "/root/.cache/huggingface:/root/.cache/huggingface",
    ],
}

amd_zen5_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "NCCL_CUMEM_HOST_ENABLE=0",
        "HF_HOME",
        "HF_TOKEN",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
    ],
    "volumes": [
        "/dev/shm:/dev/shm",
        "/mnt/ci-cache:/mnt/ci-cache",
    ],
}


# Arm's CPU agents: one per instance, no GPUs and no /fsx. The HF cache is the
# buildkite-agent user's, kept across jobs so shards don't download models again.
arm_cpu_plugin_template = {
    "image": "",
    "always-pull": True,
    "propagate-environment": True,
    "shm-size": "4g",
    "environment": [
        "VLLM_USAGE_SOURCE=ci-test",
        "VLLM_CPU_KVCACHE_SPACE=16",
        "VLLM_CPU_CI_ENV=1",
        "HF_TOKEN",
        "CODECOV_TOKEN",
        "BUILDKITE_ANALYTICS_TOKEN",
    ],
    "volumes": [
        "/var/lib/buildkite-agent/.cache/huggingface:/root/.cache/huggingface",
    ],
}


def get_docker_plugin(step: Step, image: str):
    plugin = None
    if step.device == DeviceType.H200_18GB:
        plugin = copy.deepcopy(h200_18gb_plugin_template)
    elif step.device == DeviceType.H200_35GB:
        plugin = copy.deepcopy(h200_35gb_plugin_template)
    elif step.device == DeviceType.H200:
        plugin = copy.deepcopy(h200_plugin_template)
    elif step.device == DeviceType.P5EN:
        plugin = copy.deepcopy(p5en_plugin_template)
    elif step.device == DeviceType.B200:
        plugin = copy.deepcopy(b200_plugin_template)
    elif step.device == DeviceType.B300:
        plugin = copy.deepcopy(b300_plugin_template)
    elif step.device == DeviceType.AMD_ZEN5_CPU:
        plugin = copy.deepcopy(amd_zen5_plugin_template)
    elif step.device == DeviceType.ARM_CPU:
        plugin = copy.deepcopy(arm_cpu_plugin_template)
    else:
        plugin = copy.deepcopy(docker_plugin_template)
    plugin["image"] = image

    if step.device in (DeviceType.H200_18GB, DeviceType.H200_35GB):
        image = image.replace(
            "public.ecr.aws",
            "936637512419.dkr.ecr.us-west-2.amazonaws.com/vllm-ci-pull-through-cache",
        )
        plugin["image"] = image

    if fnrec_enabled():
        plugin["mount-checkout"] = True
        plugin["workdir"] = DOCKER_CHECKOUT_MOUNT_PATH

    if (
        step.label == "Benchmarks"
        or step.mount_buildkite_agent
        or step.otel_tracing_enabled()
    ):
        plugin["mount_buildkite_agent"] = True
    if step.device in (
        DeviceType.CPU,
        DeviceType.CPU_SMALL,
        DeviceType.CPU_MEDIUM,
    ) and plugin.get("gpus"):
        del plugin["gpus"]
    return plugin

from pydantic import BaseModel, Field, ValidationError
from typing import Optional, List, Dict, Any
from pydantic import model_validator
from typing_extensions import Self
from collections import defaultdict
from constants import AgentQueue, DeviceType
from global_config import get_global_config
import os
import yaml


# Card memory in MiB as the HAMi device plugin registers it (node annotation
# hami.io/node-nvidia-register), for the devices whose steps can share a card.
HAMI_CARD_MIB = {DeviceType.B200_K8S.value: 183359, DeviceType.H100.value: 81559}


class Step(BaseModel):
    label: str
    group: str = ""
    working_dir: Optional[str] = None
    key: Optional[str] = None
    depends_on: Optional[List[str]] = None
    commands: Optional[List[str]] = None
    device: Optional[str] = None
    agent_tags: Optional[Dict[str, str]] = None
    num_devices: Optional[int] = None
    num_nodes: Optional[int] = None
    source_file_dependencies: Optional[List[str]] = None
    soft_fail: Optional[bool] = False
    parallelism: Optional[int] = None
    concurrency: Optional[int] = Field(default=None, gt=0, strict=True)
    concurrency_group: Optional[str] = None
    timeout_in_minutes: Optional[int] = None
    mount_buildkite_agent: Optional[bool] = False
    env: Optional[Dict[str, str]] = None
    retry: Optional[Dict[str, Any]] = None
    optional: Optional[bool] = False
    no_plugin: Optional[bool] = False
    no_gpu: Optional[bool] = False
    dind: bool = True
    mirror: Optional[Dict[str, Dict[str, Any]]] = None
    # Plan this step's tests into shards from main's timings (runtime_shard.py).
    # Unset follows the pipeline config's automatic_shard_default.
    automatic_shard: Optional[bool] = None
    # Extra amd_run_all excludes for this step or its AMD mirror, e.g. "csrc/".
    amd_run_all_exclude_patterns: Optional[List[str]] = None
    # HAMi GPU memory limit per GPU in binary GiB for a 1-2 GPU b200-k8s or h100
    # step: the step runs as a share of a card. Takes precedence over
    # ci-infra's HAMI_GPUMEM_MIB tables, which remain the fallback.
    gpu_memory_gib: Optional[int] = Field(default=None, strict=True)
    # Keep whole cards even if a ci-infra table lists the step.
    whole_gpu: Optional[bool] = None
    # Set by read_steps_from_job_dir: the step's yaml file, and whether the step
    # lists that file itself.
    source_file: Optional[str] = Field(default=None, exclude=True)
    source_file_declared: bool = Field(default=False, exclude=True)

    def otel_tracing_enabled(self) -> bool:
        config = get_global_config()
        treatment_branch = os.getenv("CI_INFRA_OTEL_TREATMENT_BRANCH", "")
        trusted_branch = config["branch"] == "main" or bool(
            treatment_branch
            and treatment_branch == config["branch"]
            and os.getenv("BUILDKITE_SOURCE") == "api"
        )
        return bool(
            config["github_repo_name"] == "vllm-project/vllm"
            and trusted_branch
            and config["pull_request"] == "false"
        )

    @model_validator(mode="after")
    def validate_multi_node(self) -> Self:
        if self.num_nodes and not self.num_devices:
            raise ValueError("'num_devices' must be defined if 'num_nodes' is defined.")
        if (self.concurrency is None) != (self.concurrency_group is None):
            raise ValueError(
                "'concurrency' and 'concurrency_group' must be defined together."
            )
        if self.concurrency_group is not None and not self.concurrency_group.strip():
            raise ValueError("'concurrency_group' must be a nonempty string.")
        for field in ("gpu_memory_gib", "whole_gpu"):
            # An empty YAML value is a mistake, not a request for the default.
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(
                    f"{self.key or self.label}: {field} is empty; set a value "
                    "or remove the line."
                )
        if self.gpu_memory_gib is not None:
            self._validate_gpu_memory_gib()
        return self

    def _validate_gpu_memory_gib(self) -> None:
        name = self.key or self.label
        if self.whole_gpu:
            raise ValueError(f"{name}: set gpu_memory_gib or whole_gpu, not both.")
        card_mib = HAMI_CARD_MIB.get(self.device)
        if card_mib is None:
            raise ValueError(
                f"{name}: gpu_memory_gib is supported only on devices "
                f"{sorted(HAMI_CARD_MIB)}, not {self.device!r}."
            )
        if (
            self.num_devices not in (None, 1, 2)
            or self.num_nodes not in (None, 1)
            or self.no_plugin
            or self.no_gpu
            or self.label.startswith(":docker:")
            # get_agent_queue sends this label to a CPU queue.
            or self.label == "Documentation Build"
        ):
            raise ValueError(
                f"{name}: gpu_memory_gib needs a single-node 1 or 2 GPU step "
                "that runs in a Kubernetes pod; use whole_gpu: true otherwise."
            )
        # The largest limit that still leaves room for a second job on the card.
        largest_gib = card_mib // (2 * 1024)
        if not 1 <= self.gpu_memory_gib <= largest_gib:
            raise ValueError(
                f"{name}: gpu_memory_gib {self.gpu_memory_gib} is outside 1 to "
                f"{largest_gib} for a {self.device} share; use at most "
                f"{largest_gib} or whole_gpu: true."
            )

    @classmethod
    def from_yaml(cls, yaml_data: dict):
        try:
            return cls(**yaml_data)
        except ValidationError as e:
            # Name the step: a field error alone does not say which one.
            name = yaml_data.get("key") or yaml_data.get("label")
            raise ValueError(f"{name}: {e}") from e


# YAML can opt in to a supported target, never supply a queue or pod spec.
HAMI_MIRROR_QUEUES = {"b300": AgentQueue.B300_K8S_HAMI}


class HamiMirror(BaseModel, extra="forbid"):
    label: str = Field(min_length=1)
    gpu_memory_mib: int = Field(strict=True, gt=0)


class HamiMirrorStep(Step):
    source_key: str
    target: str
    gpu_memory_mib: int


def _hami_mirror(step: Step, target: str, config: dict) -> Optional[HamiMirrorStep]:
    spec = HamiMirror.model_validate(step.mirror[target])
    if (
        not step.key
        or step.device not in (DeviceType.B200_K8S, DeviceType.H100)
        or step.num_devices not in (None, 1)
        or step.num_nodes not in (None, 1)
        or step.no_plugin
        or step.no_gpu
    ):
        raise ValueError(
            f"{step.label}: mirror.{target} needs a keyed single-GPU CUDA K8s step"
        )
    # A PR can edit its own YAML. Never generate a job for the postmerge pool
    # on that path, even as a deferred step.
    if (
        config.get("github_repo_name") != "vllm-project/vllm"
        or config.get("branch") != "main"
        or config.get("pull_request") != "false"
        or config.get("torch_nightly") == "1"
    ):
        return None
    return HamiMirrorStep(
        **step.model_dump(
            exclude={
                "key",
                "label",
                "device",
                "mirror",
                "automatic_shard",
                "gpu_memory_gib",
                "whole_gpu",
            }
        ),
        key=f"{target}-{step.key}",
        target=target,
        source_key=step.key,
        label=spec.label,
        device=HAMI_MIRROR_QUEUES[target].value,
        gpu_memory_mib=spec.gpu_memory_mib,
        automatic_shard=False,
        source_file=step.source_file,
        source_file_declared=step.source_file_declared,
    )


def parse_steps_from_yaml(yaml_data: dict):
    group = yaml_data.get("group", None)
    yaml_steps = yaml_data.get("steps", [])
    steps = [Step.from_yaml(step) for step in yaml_steps]
    if group:
        for step in steps:
            step.group = group
    return steps


def read_steps_from_job_dir(job_dir: str):
    global_config = get_global_config()
    steps = []
    for root, _, files in os.walk(job_dir):
        for file in files:
            if not file.endswith(".yaml"):
                continue
            yaml_path = os.path.join(root, file)
            with open(yaml_path, "r") as f:
                data = yaml.safe_load(f)
            group_depends_on = data.get("depends_on")
            file_steps = parse_steps_from_yaml(data)
            source_file = os.path.relpath(yaml_path)
            for step in file_steps:
                step.source_file = source_file
                step.source_file_declared = source_file in (
                    step.source_file_dependencies or []
                )
            if group_depends_on:
                for step in file_steps:
                    if not step.depends_on:
                        step.depends_on = group_depends_on
                    if (
                        not step.working_dir
                        and global_config["github_repo_name"] == "vllm-project/vllm"
                    ):
                        step.working_dir = "/vllm-workspace/tests"
                    step.source_file_dependencies = getattr(
                        step, "source_file_dependencies", []
                    )
                    if not step.source_file_dependencies:
                        step.source_file_dependencies = []
                    step.source_file_dependencies.append(source_file)
            # Expand after inheriting group defaults, before selection and retries.
            for step in file_steps:
                steps.append(step)
                for target in step.mirror or {}:
                    if target in HAMI_MIRROR_QUEUES:
                        mirror = _hami_mirror(step, target, global_config)
                        if mirror:
                            steps.append(mirror)
    return steps


def group_steps(steps: List[Step]) -> Dict[str, List[Step]]:
    grouped_steps = defaultdict(list)
    for step in steps:
        if step.group:
            grouped_steps[step.group].append(step)
        else:
            grouped_steps["ungrouped"].append(step)
    sorted_grouped_steps = {}
    for group, steps in grouped_steps.items():
        sorted_grouped_steps[group] = sorted(steps, key=lambda x: x.label)
    return sorted_grouped_steps

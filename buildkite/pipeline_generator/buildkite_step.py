from pydantic import BaseModel, Field, computed_field
from typing import Dict, List, Optional, Any, Literal, Tuple
from copy import deepcopy
import json
import math
import os
import re
import shlex

from amd import (
    AMD_ALWAYS_RUN_STEP_KEYS,
    AMD_NATIVE_RUNTIME_SOURCE_DEPENDENCIES,
    AMD_ROCM_BASE_REFRESH_STEP_KEY,
    AMD_ROCM_STACK_FILES,
    amd_dependencies,
    amd_nightly,
    amd_step_redefined,
    build_amd_step_options,
    ensure_amd_stack_error_retry,
    get_amd_agent_queue,
    get_amd_label,
    get_amd_setup_commands,
    get_amd_timeout_in_minutes,
    get_rocm_base_refresh_env,
    get_rocm_base_refresh_timeout,
    is_amd_device,
    is_amd_gpu_device,
    rocm_build_layout,
    rocm_ci_repo,
    runs_on,
)
from step import HAMI_MIRROR_QUEUES, HamiMirrorStep, Step
from utils_lib.docker_utils import (
    get_image,
    get_ecr_cache_registry,
    get_torch_nightly_image,
)
from global_config import get_global_config, _matches_run_all_patterns
from plugin.k8s_plugin import get_k8s_plugin, uses_b200_hami
from plugin.docker_plugin import DOCKER_CHECKOUT_MOUNT_PATH, get_docker_plugin
from constants import AgentQueue, DeviceType
from recorder_switches import fnrec_enabled, kernrec_amd_enabled, kernrec_enabled
import runtime_shard
from unblock_jobs import plain_label

# Key for the dedicated pre-commit step. Test steps that depend on an image
# build also depend on this so pre-commit and image build can run in parallel.
PRECOMMIT_STEP_KEY = "pre-commit"
PRECOMMIT_GROUP = "GitHub pre-commit check"
# The CUDA image build. Every PR test step waits on it.
CUDA_IMAGE_BUILD_STEP_KEY = "image-build"
AMD_GROUP = "Hardware-AMD Tests"
PRECOMMIT_MAX_WAIT = 3600  # 1 hour
PRECOMMIT_WAIT_INTERVAL = 60

SKIP_TIMEOUT_ENV_VAR = "SKIP_TIMEOUT"
# A job that hits its timeout also reports -1, with signal_reason "cancel",
# and this rule retries it once. It gets no rule of its own: Buildkite counts
# each rule's limit separately, so a second -1 rule would give a job that lost
# its agent and then timed out a third run. Count timeouts by signal_reason.
EXIT_STATUS_NEGATIVE_ONE_RETRY = {"exit_status": -1, "limit": 1}
# 255 is the agent being terminated, and what the self-hosted GPU agent hooks
# exited with on any provider failure before they had codes of their own.
EXIT_STATUS_255_RETRY = {"exit_status": 255, "limit": 1}
# The hooks' own codes for a provider call that failed every in-hook retry,
# one per call so each failure is told apart in Buildkite: 201 GitHub token
# (pre-checkout), 202 ECR public login, 203 ECR cache login, 204 GPU discovery,
# 205 docker pull (environment). No test or agent exits in this range.
HOOK_FAILURE_EXIT_STATUSES = [201, 202, 203, 204, 205]
EXIT_STATUS_HOOK_RETRY = {"exit_status": HOOK_FAILURE_EXIT_STATUSES, "limit": 1}
# The agent's own "checkout timed out waiting for a Git mirrors lock", raised
# before the step's command runs, so a retry can't hide a test failure. Of 8
# such failures in two days, 7 passed when retried by hand. Crash statuses
# (134, 139) are deliberately not here: they were mostly one real,
# recurring crash that a retry would only repeat.
EXIT_STATUS_94_RETRY = {"exit_status": 94, "limit": 1}

# Pod-level failures on EKS surface as agent stops / lost pods rather than
# clean non-zero exits, which exit-code-only retries would miss.
K8S_RETRY = {
    "automatic": [
        EXIT_STATUS_NEGATIVE_ONE_RETRY,
        {"exit_status": 1, "limit": 1},
        {"exit_status": 128, "limit": 1},
        {"signal_reason": "agent_stop", "limit": 1},
        {"signal_reason": "agent_refused", "limit": 1},
    ],
}

# Shell builtins and metacharacters that require the explicit start/finish pair
# because ci_otel_run uses "$@" which cannot invoke them.
_SHELL_STATE_BUILTINS = frozenset(
    {"export", "cd", "source", ".", "set", "unset", "alias", "umask", "eval", "exec"}
)
_SHELL_METACHARS = frozenset("|&;<>`(){}[]$\\")
_POSIX_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_simple_command(cmd: str) -> bool:
    """Return True if cmd is safe to wrap with ci_otel_run.

    ci_otel_run execs its arguments via env, which works for plain external
    commands but not for shell builtins that modify state (export, cd, etc.),
    commands with shell metacharacters (pipes, redirects, etc.), or commands
    with leading POSIX assignment words (VAR=value cmd) — env would apply the
    assignments only to its own child instead of the invoking shell, and a
    bare assignment like `FOO=bar` would silently become a no-op.
    """
    words = cmd.split()
    if not words:
        return False
    if any(_POSIX_ASSIGNMENT.match(word) for word in words[:1]):
        return False
    if words[0] in _SHELL_STATE_BUILTINS:
        return False
    return not any(char in _SHELL_METACHARS for char in cmd)


def _otel_setup_command() -> str:
    """Best-effort activation of the tracing helpers in the vLLM checkout."""
    # No-ops keep every generated wrapper safe when setup is unavailable.
    return (
        "ci_otel_start() { :; }; ci_otel_finish() { :; }; "
        'ci_otel_run() { shift 2; env "$$@"; return $$?; }; '
        'CI_INFRA_OTEL_DIR="$${CI_INFRA_OTEL_DIR:-'
        # Native AMD pods run from /vllm-workspace, which has no .git; their
        # checkout is BUILDKITE_BUILD_CHECKOUT_PATH. The CPU test image has no
        # .git either and the docker plugin passes no checkout path in, so the
        # last resort is the image's own copy. The fallback keeps the
        # assignment successful under `sh -e`; a missing helper stays fail-open.
        "$$(git rev-parse --show-toplevel 2>/dev/null || "
        'printf %s "$${BUILDKITE_BUILD_CHECKOUT_PATH:-'
        f'{runtime_shard.CONTAINER_WORKSPACE}}}")/'
        '.buildkite/scripts/ci-otel}"; export CI_INFRA_OTEL_DIR; '
        'if [ -f "$$CI_INFRA_OTEL_DIR/ci_otel.sh" ] && '
        'sh -n "$$CI_INFRA_OTEL_DIR/ci_otel.sh" && '
        '. "$$CI_INFRA_OTEL_DIR/ci_otel.sh"; then :; else '
        'echo "vLLM CI OTel: tracing setup skipped" >&2 || :; fi'
    )


# Self-contained poll of the pre-commit GitHub Actions check run. Baked with the
# commit/repo at generation time and run on a CI agent as its own step, so it
# carries no shell variables (nothing for `buildkite-agent pipeline upload` to
# interpolate) and needs no third-party Python packages on the agent.
_PRECOMMIT_POLL_PROGRAM = """\
import http.client, json, subprocess, time, urllib.error, urllib.request
commit = "{commit}"
repo = "{repo}"
api_url = "https://api.github.com/repos/" + repo + "/commits/" + commit + "/check-runs"
max_wait = {max_wait}
wait_interval = {wait_interval}
# Time from a fixed start, so requests that time out count against max_wait too.
start = time.monotonic()
while True:
    request = urllib.request.Request(api_url)
    request.add_header("User-Agent", "vllm-ci-precommit-check")
    request.add_header("Accept", "application/vnd.github+json")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            check_runs = json.load(response).get("check_runs", [])
    except (OSError, http.client.HTTPException) as error:
        # A GitHub 5xx, timeout or dropped connection (also mid-body, which
        # raises IncompleteRead) is no answer, so poll again within max_wait;
        # a 4xx is a real error and still fails.
        if isinstance(error, urllib.error.HTTPError) and error.code < 500:
            raise
        print("GitHub API request failed (" + type(error).__name__ + ": " + str(error) + "); polling again.")
        check_runs = None
    # "run / pre-commit" is the job that runs pre-commit; "pre-commit" only
    # relays its result from a GitHub-hosted runner, which can wait long for
    # a runner. Read the real job, or the relay where there is no real job.
    for name in ("run / pre-commit", "pre-commit"):
        precommit_run = next((run for run in check_runs or [] if run["name"] == name), None)
        if precommit_run:
            break
    if precommit_run and precommit_run["status"] == "completed":
        conclusion = precommit_run["conclusion"]
        if conclusion == "success":
            print("pre-commit check passed on commit " + commit + ".")
            raise SystemExit(0)
        # Only block downstream tests on a confirmed pre-commit failure. Other
        # conclusions (skipped, cancelled, neutral, stale, ...) are not real
        # failures, and pre-commit is also a required check on the PR, so let CI
        # proceed rather than false-failing the whole build.
        if conclusion in ("failure", "timed_out", "action_required"):
            subprocess.run(["buildkite-agent", "annotate", ":x: pre-commit check failed on this PR (conclusion: " + str(conclusion) + "). Please fix pre-commit issues before running CI.", "--style", "error"], check=False)
            raise SystemExit("pre-commit check failed on commit " + commit + " (conclusion: " + str(conclusion) + ").")
        print("pre-commit check did not fail (conclusion: " + str(conclusion) + "); allowing CI to proceed.")
        raise SystemExit(0)
    elapsed = int(time.monotonic() - start)
    if elapsed >= max_wait:
        # Do not block CI if the check never completes; the pre-commit check on
        # the PR still surfaces a genuine failure independently.
        subprocess.run(["buildkite-agent", "annotate", ":warning: Timed out waiting for the pre-commit check to complete; allowing CI to proceed. See the pre-commit check on the PR for its status.", "--style", "warning"], check=False)
        print("Timed out after " + str(max_wait) + "s waiting for pre-commit check on commit " + commit + "; allowing CI to proceed.")
        raise SystemExit(0)
    status = precommit_run["status"] if precommit_run else ("unknown" if check_runs is None else "not found")
    print("pre-commit check is not yet complete (status: " + status + "). Waiting " + str(wait_interval) + "s... (" + str(elapsed) + "/" + str(max_wait) + "s)")
    # Never sleep past max_wait, so the gate ends within one request of it.
    time.sleep(min(wait_interval, max_wait - elapsed))
"""


def create_precommit_group_step(repo_name: str, commit: str) -> "BuildkiteGroupStep":
    """Dedicated step that waits on the pre-commit GitHub Actions check.

    It has no dependencies so it runs in parallel with the image build. It only
    fails (and so blocks the downstream tests that depend on it) on a confirmed
    pre-commit failure; benign conclusions (skipped, cancelled, ...) and a poll
    timeout let CI proceed, since pre-commit is also a required check on the PR.
    """
    program = _PRECOMMIT_POLL_PROGRAM.format(
        commit=commit,
        repo=repo_name,
        max_wait=PRECOMMIT_MAX_WAIT,
        wait_interval=PRECOMMIT_WAIT_INTERVAL,
    )
    precommit_step = BuildkiteCommandStep(
        label=":github: GitHub pre-commit check",
        key=PRECOMMIT_STEP_KEY,
        commands=["python3 -c '" + program + "'"],
        depends_on=[],
        agents={"queue": AgentQueue.SMALL_CPU_PREMERGE},
        priority=1000 if os.getenv("PRIORITY", "") == "HIGH" else 0,
        # A failed gate blocks every test after it, so an infra failure
        # before its check runs must retry, not fail the build.
        retry=ensure_infra_failure_retry(None),
    )
    return BuildkiteGroupStep(group=PRECOMMIT_GROUP, steps=[precommit_step])


def add_precommit_dependency(
    buildkite_group_steps: List["BuildkiteGroupStep"],
) -> None:
    """Make every step that depends on an image build also depend on pre-commit.

    Image build steps themselves are left untouched so they keep running in
    parallel with pre-commit.
    """
    for group_step in buildkite_group_steps:
        for step in group_step.steps:
            if not isinstance(step, BuildkiteCommandStep) or not step.depends_on:
                continue
            # Don't gate the image build steps themselves on pre-commit.
            if step.key and "image-build" in step.key:
                continue
            if not any("image-build" in dep for dep in step.depends_on):
                continue
            if PRECOMMIT_STEP_KEY not in step.depends_on:
                step.depends_on.append(PRECOMMIT_STEP_KEY)


def _get_step_agents(step: Step) -> Dict[str, str]:
    agents = {"queue": get_agent_queue(step)}
    if step.device in [DeviceType.INTEL_GPU, DeviceType.INTEL_CPU] and step.agent_tags:
        agents.update(
            {key: value for key, value in step.agent_tags.items() if key != "queue"}
        )
    elif step.device == DeviceType.INTEL_CPU and not step.agent_tags:
        agents.update({"label": "functional"})
    return agents


SetupProfile = Literal["nvidia", "amd", "none"]


def _get_setup_profile(step: Step) -> SetupProfile:
    if step.device == DeviceType.INTEL_GPU_K8S:
        return "none"
    return "nvidia"


def _get_timeout_in_minutes(
    timeout_in_minutes: Optional[int],
) -> Optional[int]:
    """Return the timeout unless per-step timeout fields should be omitted."""
    if os.getenv(SKIP_TIMEOUT_ENV_VAR) == "1":
        return None
    return timeout_in_minutes


# Each step gets its own GitHub commit status next to the build's. Buildkite
# posts a step-level status per step, its parallel jobs folded. On PR builds
# the condition keeps pending when the step is uploaded (state
# waiting_for_dependencies, even without depends_on), so queued steps show;
# non-PR builds (main, nightly) skip pending to avoid large upload bursts.
# Every build posts the result on finished, canceled, or errored (a soft fail
# posts success "Soft failed"), so a step that runs, errors, or is canceled
# doesn't stay pending. A step whose dependency failed gets no further write:
# it stays pending on a PR until the dependency is retried and the step runs.
# Dropping the "Started..." write on running keeps at most two requests per
# step. A retry that passes turns a red status green.
STEP_STATUS_PREFIX = "ci/step: "


class BuildkiteCommandStep(BaseModel):
    label: str
    group: Optional[str] = None
    key: str
    agents: Dict[str, str] = {}
    commands: List[str] = []
    depends_on: Optional[List[str]] = None
    soft_fail: Optional[bool] = False
    retry: Optional[Dict[str, Any]] = None
    plugins: Optional[List[Dict[str, Any]]] = None
    env: Optional[Dict[str, str]] = None
    artifact_paths: Optional[List[str]] = None
    parallelism: Optional[int] = None
    concurrency: Optional[int] = None
    concurrency_group: Optional[str] = None
    timeout_in_minutes: Optional[int] = None
    priority: Optional[int] = None
    allow_dependency_failure: Optional[bool] = None
    # Not selected to run: left out of the pipeline and offered in the
    # "Run more jobs" input step instead (see split_deferred_steps).
    deferred: bool = Field(default=False, exclude=True)

    @computed_field
    def notify(self) -> List[Dict[str, Any]]:
        """The step's pending (PR builds) and result status, named by its label
        as written, so after " Shard %N/%t" is added; GitHub doesn't render
        Buildkite's emoji."""
        name = plain_label(self.label)
        return [
            {
                "github_commit_status": {"context": STEP_STATUS_PREFIX + name},
                "if": (
                    '(step.state == "waiting_for_dependencies"'
                    " && build.pull_request.id != null)"
                    ' || step.state == "finished" || step.state == "canceled"'
                    ' || step.outcome == "errored"'
                ),
            }
        ]

    def to_yaml(self):
        return {
            "label": self.label,
            "key": self.key,
            "group": self.group,
            "agents": self.agents,
            "commands": self.commands,
            "depends_on": self.depends_on,
            "soft_fail": self.soft_fail,
            "retry": self.retry,
            "plugins": self.plugins,
            "env": self.env,
            "artifact_paths": self.artifact_paths,
            "parallelism": self.parallelism,
            "concurrency": self.concurrency,
            "concurrency_group": self.concurrency_group,
            "timeout_in_minutes": self.timeout_in_minutes,
            "priority": self.priority,
            "allow_dependency_failure": self.allow_dependency_failure,
        }


class BuildkiteGroupStep(BaseModel):
    group: str
    steps: List[BuildkiteCommandStep]


def split_deferred_steps(
    groups: List[BuildkiteGroupStep],
) -> Tuple[List[BuildkiteGroupStep], List[BuildkiteGroupStep]]:
    """Split the groups into the steps that run and the deferred ones.

    A deferred step that a running step depends on, directly or not, runs
    too: the running step would otherwise wait on a step that is not there.
    """
    by_key = {s.key: s for g in groups for s in g.steps}
    pending = [s for s in by_key.values() if not s.deferred]
    while pending:
        for dependency in pending.pop().depends_on or []:
            needed = by_key.get(dependency)
            if needed is not None and needed.deferred:
                needed.deferred = False
                pending.append(needed)
    runnable, deferred = [], []
    for group in groups:
        for wanted, out in ((False, runnable), (True, deferred)):
            steps = [s for s in group.steps if s.deferred == wanted]
            if steps:
                out.append(BuildkiteGroupStep(group=group.group, steps=steps))
    return runnable, deferred


# Devices routed to agent-stack-k8s. Shared with the fnrec checkout decision
# below so the two cannot disagree: the wrong root writes the recording where
# the agent never looks, and nothing reports it.
K8S_PLUGIN_DEVICES = (
    DeviceType.H100.value,
    DeviceType.A100.value,
    DeviceType.B200_K8S.value,
    DeviceType.L4.value,
    DeviceType.INTEL_GPU_K8S.value,
)


def _uses_k8s_plugin(step: Step) -> bool:
    return isinstance(step, HamiMirrorStep) or step.device in K8S_PLUGIN_DEVICES


def _get_step_plugin(step: Step):
    # Use K8s plugin
    use_cpu = step.device in (
        DeviceType.CPU,
        DeviceType.CPU_SMALL,
        DeviceType.CPU_MEDIUM,
    )
    use_arm64 = step.device in (DeviceType.DGX_SPARK, DeviceType.GH200)
    use_xpu = step.device == DeviceType.INTEL_GPU_K8S
    if _uses_k8s_plugin(step):
        return get_k8s_plugin(step, get_image(use_cpu, xpu=use_xpu))
    elif step.device == DeviceType.ARM_CPU:
        return {"docker#v5.2.0": get_docker_plugin(step, get_image(True, True))}
    else:
        return {"docker#v5.2.0": get_docker_plugin(step, get_image(use_cpu, use_arm64))}


def get_agent_queue(step: Step):
    if isinstance(step, HamiMirrorStep):
        return HAMI_MIRROR_QUEUES[step.target]
    branch = get_global_config()["branch"]
    if step.device == DeviceType.AMD_CPU or step.device == DeviceType.AMD_CPU.value:
        return AgentQueue.AMD_CPU
    if step.label.startswith(":docker:"):
        if "arm64" in step.label:
            if branch == "main":
                return AgentQueue.ARM64_CPU_POSTMERGE
            else:
                return AgentQueue.ARM64_CPU_PREMERGE
        if branch == "main":
            return AgentQueue.CPU_POSTMERGE_US_EAST_1
        # On the us-east-1 warm-cache AMI the CUDA image reuses local layers
        # instead of pulling them cold (~16 min -> ~6 min on a cache hit).
        # The other PR images are cheap enough to stay on the medium queue.
        if step.key == CUDA_IMAGE_BUILD_STEP_KEY:
            return AgentQueue.CPU_PREMERGE_US_EAST_1
        return AgentQueue.MEDIUM_CPU_PREMERGE
    elif step.label == "Documentation Build":
        return AgentQueue.SMALL_CPU_PREMERGE
    elif step.device == DeviceType.CPU_SMALL:
        return AgentQueue.SMALL_CPU_PREMERGE
    elif step.device == DeviceType.CPU_MEDIUM:
        return AgentQueue.MEDIUM_CPU_PREMERGE
    elif step.device == DeviceType.CPU:
        return AgentQueue.CPU_PREMERGE_US_EAST_1
    elif step.device == DeviceType.L4:
        return AgentQueue.L4_K8S
    elif step.device == DeviceType.A100:
        return AgentQueue.A100
    elif step.device == DeviceType.H100:
        # Route multi-GPU H100 tests to RedHat Frankfurt queue
        if step.num_devices is not None and step.num_devices >= 4:
            return AgentQueue.MITHRIL_H100
        else:
            return AgentQueue.MITHRIL_H100
    elif step.device == DeviceType.H200:
        return AgentQueue.H200
    elif step.device == DeviceType.H200_18GB:
        return AgentQueue.H200_18GB
    elif step.device == DeviceType.H200_35GB:
        return AgentQueue.H200_35GB
    elif step.device == DeviceType.B200:
        return AgentQueue.B200
    elif step.device == DeviceType.B200_K8S:
        if uses_b200_hami(step):
            return AgentQueue.B200_K8S_HAMI
        return AgentQueue.B200_K8S
    elif step.device == DeviceType.B300:
        return AgentQueue.B300_8
    elif step.device == DeviceType.INTEL_CPU:
        return AgentQueue.INTEL_CPU
    elif step.device == DeviceType.INTEL_HPU:
        return AgentQueue.INTEL_HPU
    elif step.device == DeviceType.INTEL_GPU:
        return AgentQueue.INTEL_GPU
    elif step.device == DeviceType.INTEL_GPU_K8S:
        return AgentQueue.INTEL_GPU_K8S
    elif step.device == DeviceType.ARM_CPU:
        return AgentQueue.ARM_CPU
    elif amd_gpu_queue := get_amd_agent_queue(step.device):
        return amd_gpu_queue
    elif step.device == DeviceType.GH200:
        return AgentQueue.GH200
    elif step.device == DeviceType.ASCEND:
        return AgentQueue.ASCEND
    elif step.device == DeviceType.DGX_SPARK:
        return AgentQueue.DGX_SPARK
    elif step.num_devices == 2 or step.num_devices == 4:
        return AgentQueue.GPU_4
    elif step.device == DeviceType.AMD_ZEN5_CPU:
        return AgentQueue.AMD_ZEN5_CPU
    else:
        return AgentQueue.GPU_1


def _first_configured(*values: Optional[int]) -> Optional[int]:
    return next((value for value in values if value is not None), None)


def _get_variables_to_inject() -> Dict[str, str]:
    global_config = get_global_config()
    if global_config["name"] != "vllm_ci":
        return {}

    cache_from_tag, cache_to_tag = get_ecr_cache_registry()
    registries = global_config["registries"]
    repositories = global_config["repositories"]
    repo = (
        repositories["main"]
        if global_config["branch"] == "main"
        else repositories["premerge"]
    )

    # Build target ($IMAGE_TAG) must match what the test steps pull (get_image()).
    # get_image() already switches to the dedicated -torch-nightly tag when
    # torch_nightly==1, so the whole run uses a distinct tag that can't overwrite
    # or race with the shared postmerge image. Don't publish :latest from nightly.
    image_tag = get_image()
    image_tag_latest = (
        f"{registries}/{repositories['main']}:latest"
        if global_config["branch"] == "main" and global_config["torch_nightly"] != "1"
        else None
    )

    return {
        "$REGISTRY": registries,
        "$REPO": repo,
        "$BUILDKITE_COMMIT": "$$BUILDKITE_COMMIT",
        "$BRANCH": global_config["branch"],
        "$CACHE_FROM": cache_from_tag,
        "$CACHE_TO": cache_to_tag,
        "$IMAGE_TAG": image_tag,
        "$IMAGE_TAG_LATEST": image_tag_latest,
        "$IMAGE_TAG_TORCH_NIGHTLY": get_torch_nightly_image(),
    }


def _is_multi_gpu_step(step: Step) -> bool:
    """Whether a step exercises more than one GPU.

    Multi-GPU (tensor/pipeline parallel) and multi-node steps rely on the
    cross-GPU fabric (NVLink/NVSwitch) and P2P being healthy on whichever node
    they land on. Single-GPU steps don't, so the topology dump is only worth the
    log noise for these.
    """
    if step.num_nodes and step.num_nodes >= 2:
        return True
    return bool(step.num_devices and step.num_devices >= 2)


# Kernel-launch recorder (buildkite/ci_selector/recorders/kernrec). Its setup
# script and library come from the ci-infra branch that generated this
# pipeline. The switch is in recorder_switches, beside fnrec's.
KERNREC_ARTIFACT_PATH = ".kernrec/**/*"


# Steps the kernel recorder stays off, and why. A CUPTI client changes what
# some tests see, and a recording run must not turn a green step red. With no
# recording the step has no row, so the selector keeps it: only savings lost.
KERNREC_SKIP_STEPS = {
    # quantization/test_per_token_kv_cache.py::test_reshape_and_cache_per_token_head
    # [int4-*] fails its tolerance on shards 1 and 3 in every recording run
    # (daily 90513, nightly 90589, vllm/ci #90641) and in no recorder-free main
    # build (90574, 90608, 90617, 90628, the last at 90641's commit). Likely a
    # latent read of uninitialised memory or a race that CUPTI's allocations or
    # timing expose; back on once a kernel owner has looked.
    "quantization": "int4 per-token KV cache test fails under CUPTI",
}

# Key prefixes of steps the ROCm recorder stays off, and why. Applies to the
# AMD mirror and leaves the CUDA step recording. Matched with startswith, so
# an entry also covers every key it prefixes.
KERNREC_AMD_SKIP_STEP_PREFIXES = {
    # Dispatch tracing swaps each completion signal for a pooled one, and
    # rocprofiler-sdk (1.3.5, 1.4.1, 1.4.2) can release it while HIP still uses it:
    # SIGSEGV in pool<signal_t>::release <- AsyncSignalHandler after the
    # first mid-serving Triton JIT (vllm/ci #101909, #102057). 2 in ~58
    # recorded runs, 0 in ~900 unrecorded. Back on once the image's SDK
    # carries ROCm/rocm-systems#14385.
    "lm-eval-turboquant-": "rocprofiler-sdk dispatch-signal SIGSEGV",
}

# Keys of steps the ROCm recorder stays off, matched exactly against the
# step's own key (the CUDA key for a mirror), so no other step shares an
# entry. An armed step needs a complete recording from every GPU-active
# process to give a usable row; these never can, so arming them only pads
# the ROCm table's denominator with rows that stay unusable. With no row the
# selector keeps them, as it does any unrecorded step.
KERNREC_AMD_SKIP_STEPS = {
    # Launch no kernels, so they upload no recordings (nightly 103780).
    "torch-stable-abi-audit": "static ELF audit, no GPU work",
    "pytorch-nightly-dependency-override-check": "dependency pin check, no GPU work",
    # test_preprocess_error_handling.py patches EngineCore in the parent, so
    # it needs VLLM_WORKER_MULTIPROC_METHOD=fork and its forked EngineCore
    # records "# error=gpu_use_after_fork" (nightly 103780, engine-1-gpu).
    "engine-preprocess-error-handling": "forks after GPU use",
}

# AMD devices the ROCm recorder stays off, and why. A PR build never arms it,
# so a new device's first job under rocprofiler-sdk dispatch tracing would be
# in the nightly. Back on once a recorded run of the device's steps passes.
KERNREC_AMD_SKIP_DEVICES = {
    DeviceType.AMD_GFX1151.value: "not yet run under rocprofiler-sdk",
    DeviceType.AMD_GFX1201.value: "not yet run under rocprofiler-sdk",
}


def _amd_device(step: Step) -> Optional[str]:
    """The AMD device the step runs on: its own, or its AMD mirror's."""
    if is_amd_gpu_device(step.device):
        return step.device
    return ((step.mirror or {}).get("amd") or {}).get("device")


def _kernrec_applies(step: Step, setup_profile: SetupProfile = "nvidia") -> bool:
    """Whether the step can load a backend-specific kernel recorder."""
    # The primary job owns selector recordings. Mirrors run the tests once
    # without producing duplicate recorder artifacts.
    if isinstance(step, HamiMirrorStep):
        return False
    if setup_profile == "amd":
        enabled = (
            kernrec_amd_enabled()
            and not (step.num_nodes and step.num_nodes > 1)
            and not (step.key or "").startswith(tuple(KERNREC_AMD_SKIP_STEP_PREFIXES))
            and step.key not in KERNREC_AMD_SKIP_STEPS
            and _amd_device(step) not in KERNREC_AMD_SKIP_DEVICES
        )
    elif setup_profile == "none":
        enabled = False
    else:
        enabled = kernrec_enabled()
    return (
        enabled
        and not step.no_plugin
        and not step.label.startswith(":docker:")
        and step.key not in KERNREC_SKIP_STEPS
    )


# Recording costs time on some steps, and several already finish within a
# minute of their limit on main: a recording run (vllm/ci #90641) timed out
# entrypoints-unit-tests, examples and pipeline-context-parallelism-4-gpus
# while every test passed. On AMD the ROCProfiler SDK intercepts every kernel
# dispatch: vllm/ci #96785 ran launch-bound jobs up to 2.4x their main time
# (v1-spec-decode 16.5 -> 39.8 min) and timed out e2e-scheduling-accuracy and
# minimax-m3-monokernel. A recorded step gets the larger of the factor and
# RECORDING_MIN_EXTRA_MINUTES on top of its limit. The margin applies only
# where a recorder is armed, so ordinary builds keep their limits.
RECORDING_TIMEOUT_FACTOR = {"nvidia": 1.25, "amd": 2.0}
RECORDING_MIN_EXTRA_MINUTES = 20


def _recording_timeout(
    step: Step, minutes: int, setup_profile: SetupProfile = "nvidia"
) -> int:
    if _kernrec_applies(step, setup_profile) or _fnrec_applies(step, setup_profile):
        return max(
            math.ceil(minutes * RECORDING_TIMEOUT_FACTOR[setup_profile]),
            minutes + RECORDING_MIN_EXTRA_MINUTES,
        )
    return minutes


# In the URL an armed step curls, so the collect step can read what was armed
# back off the commands. See _carries.
KERNREC_SETUP_PATH = "recorders/kernrec/ci_setup.sh"


def _kernrec_setup_command(backend: Literal["cuda", "rocm"] = "cuda") -> str:
    """Source the recorder's setup script at the start of the step.

    Double quotes only: _prepare_commands rewrites single quotes. The chain
    ends in an echo so a download failure never fails the step.
    """
    branch = os.getenv("VLLM_CI_BRANCH") or "main"
    url = (
        "https://raw.githubusercontent.com/vllm-project/ci-infra/"
        f"{branch}/buildkite/ci_selector/{KERNREC_SETUP_PATH}"
    )
    return (
        '{ echo "--- :satellite: Kernel launch recorder"; '
        f"export KERNREC_BACKEND={backend}; "
        f'export KERNREC_BRANCH="{branch}"; '
        'export KERNREC_CACHE_DIR="/tmp/kernrec/$${BUILDKITE_JOB_ID:-local}"; '
        'mkdir -p "$$KERNREC_CACHE_DIR" && '
        "curl -sSfL --retry 3 --max-time 60 "
        f'-o "$$KERNREC_CACHE_DIR/ci_setup.sh" "{url}" && '
        '. "$$KERNREC_CACHE_DIR/ci_setup.sh" || '
        'echo "kernrec: setup skipped"; }'
    )


# Python function recorder (buildkite/ci_selector/recorders/fnrec). Writes to
# its own `.fnrec/<job-id>`, beside the kernel recorder's `.kernrec/`, so
# neither can touch the other's files and their order does not matter.
#
# Two globs: the tarball is the common case, the raw files are what a step
# killed mid-run leaves. Raw is `*/*` rather than `*.txt` so install.err comes
# too -- it is the only thing separating a failed install from a job that ran
# no vLLM code.
FNREC_ARTIFACT_PATHS = (".fnrec/*.tar.gz", ".fnrec/*/*")

# Where the step keeps the fetched payload; the recording itself goes to the
# checkout. Job-scoped because a plugin-less step runs on the agent host, where
# concurrent jobs would otherwise overwrite each other's download mid-read.
FNREC_TMP_DIR = "/tmp/fnrec.$${BUILDKITE_JOB_ID:-local}"
# In the URL an armed step curls, so counting armed jobs can read it back off
# the commands rather than re-deciding and risking a different answer.
FNREC_SETUP_PATH = "recorders/fnrec/ci_setup.sh"


def _fnrec_checkout_path(step: Step, setup_profile: SetupProfile) -> str:
    """Where this step can see the Buildkite checkout.

    Keyed on `setup_profile`, not `step.device`: an AMD mirror is copied from
    its NVIDIA parent and keeps that device, so going by device would send it
    to `/workdir`, which a ROCm pod does not have.

    Decided here, never read at runtime. The docker plugin does not forward
    BUILDKITE_BUILD_CHECKOUT_PATH, and where it is forwarded it names a host
    directory the container cannot reach, so a step that trusted it would
    record into a path nothing collects and still pass. Under k8s and ROCm
    pods the checkout, command and artifact phases share one volume, so the
    agent's own value is right there.
    """
    if (
        setup_profile == "amd"
        or step.no_plugin
        or _uses_k8s_plugin(step)
        or is_amd_gpu_device(step.device)
    ):
        # Defaulted because legacy AMD dind forwards no BUILDKITE_* inward.
        # An empty value would make FNREC_BASE "/.fnrec" and setup would
        # `rm -rf` that.
        return "$${BUILDKITE_BUILD_CHECKOUT_PATH:-/tmp/fnrec-no-checkout}"
    return DOCKER_CHECKOUT_MOUNT_PATH


# Hardware runner scripts that start their own container without passing the
# recorder's environment in, so a step calling one records nothing: every
# hardware_ci runner but the AMD one. Arming such a step only made the collect
# step wait for it: nightly vllm/ci #92249 published its table 25 hours late,
# held by intel-hpu-test, which never started and expired.
# Update when: a runner forwards FNREC_* into its container; narrow the
# pattern so that runner's steps are armed again.
FNREC_BLIND_RUNNER = re.compile(r"\.buildkite/scripts/hardware_ci/run-(?!amd-)")


def _fnrec_applies(step: Step, setup_profile: SetupProfile) -> bool:
    """Every step whose Python the recorder can reach.

    Unlike the kernel recorder this keeps plugin-less steps: they run on the
    agent host, so ci_setup.sh installs into a per-job directory instead of
    site-packages. Multi-node steps stay out, because nothing scopes an
    install to one job across several hosts, and so do steps that hand their
    tests to a hardware runner's own container (FNREC_BLIND_RUNNER).
    """
    return (
        fnrec_enabled()
        and not isinstance(step, HamiMirrorStep)
        and setup_profile != "none"
        and not step.label.startswith(":docker:")
        and not (step.num_nodes and step.num_nodes >= 2)
        and not any(FNREC_BLIND_RUNNER.search(c) for c in step.commands or [])
    )


def _fnrec_setup_commands(step: Step, setup_profile: SetupProfile) -> List[str]:
    """Fetch and source the recorder's setup script at the start of the step.

    Assumes the step is armed; `_prepare_commands` decides that once for both
    this and the pack command.

    Double quotes only: _prepare_commands rewrites single quotes, and a `$`
    must be written `$$` to survive pipeline upload. The checkout path and
    install mode are exported because the step cannot work them out itself.

    Braced: the AMD path joins commands with `&&`, and the `;` separators
    inside would otherwise end that chain, so an earlier failure would stop
    aborting the step.
    """
    branch = os.getenv("VLLM_CI_BRANCH") or "main"
    url = (
        "https://raw.githubusercontent.com/vllm-project/ci-infra/"
        f"{branch}/buildkite/ci_selector/{FNREC_SETUP_PATH}"
    )
    checkout = _fnrec_checkout_path(step, setup_profile)
    mode = "host" if step.no_plugin else "container"
    return [
        '{ echo "--- :dna: Python function recorder"; '
        f'export FNREC_CHECKOUT="{checkout}"; export FNREC_MODE="{mode}"; '
        f"mkdir -p {FNREC_TMP_DIR} && "
        f"curl -sSfL --retry 3 --max-time 60 -o {FNREC_TMP_DIR}/ci_setup.sh "
        f'"{url}" && '
        f". {FNREC_TMP_DIR}/ci_setup.sh || "
        'echo "fnrec: setup skipped"; }'
    ]


def _fnrec_artifact_paths(step: Step, setup_profile: SetupProfile) -> List[str]:
    """The globs that deliver this step's recording, or none if it is not armed."""
    return list(FNREC_ARTIFACT_PATHS) if _fnrec_applies(step, setup_profile) else []


def _fnrec_pack_command() -> str:
    """Fold this job's records into one tarball, as the last command.

    Packing, not delivery: artifact_paths ships the raw files either way. A
    final command rather than an EXIT trap, because a shell has one EXIT slot
    and vLLM's OTel prelude takes it. `|| true` so it cannot change the step's
    status.

    Braced because the AMD path joins commands with `&&`: a bare trailing
    `|| true` would bind to the whole chain and report success for a step
    whose tests failed.
    """
    return f"{{ {FNREC_TMP_DIR}/pack.sh || true; }}"


KERNREC_COLLECT_KEY = "kernrec-collect"
FNREC_COLLECT_KEY = "fnrec-collect"
COLLECT_GROUP = "Coverage"
# Old name, still imported elsewhere.
KERNREC_COLLECT_GROUP = COLLECT_GROUP


def kernrec_collect_group(groups: "List[BuildkiteGroupStep]") -> "BuildkiteGroupStep":
    """The recording build's last step: fold every job's kernel recordings
    into the per-step kernel table and publish it with the symbol map.

    Depends on the steps that record kernels and on what they wait for; see
    _collect_step. Runs whether they passed or failed: a failed job's
    recording is still evidence, and the row carries the exit status.
    """
    return BuildkiteGroupStep(
        group=COLLECT_GROUP,
        steps=[
            _collect_step(
                groups,
                "kernrec",
                KERNREC_COLLECT_KEY,
                ":satellite: Collect kernel coverage",
                count_armed=True,
            )
        ],
    )


def fnrec_collect_group(groups: "List[BuildkiteGroupStep]") -> "BuildkiteGroupStep":
    """The collect group for the Python function recordings."""
    return BuildkiteGroupStep(
        group=COLLECT_GROUP,
        steps=[
            _collect_step(
                groups,
                "fnrec",
                FNREC_COLLECT_KEY,
                ":satellite: Collect Python coverage",
                count_armed=True,
                large=True,
            )
        ],
    )


def _kernrec_backend(step: "BuildkiteCommandStep") -> str:
    """The backend the kernel recorder prelude exports on this rendered step."""
    text = " ".join(list(step.commands or []) + [str(v) for v in (step.env or {}).values()])
    return "rocm" if "KERNREC_BACKEND=rocm" in text else "cuda"


def _carries(step: "BuildkiteCommandStep", recorder: str) -> bool:
    """Whether this rendered step will load the recorder.

    Commands and env both, because an AMD mirror's only command is the runner
    script and its real commands ride in VLLM_TEST_COMMANDS. Reading the
    emitted step rather than re-deciding keeps the count and the dependencies
    from disagreeing with what was armed.
    """
    path = {"kernrec": KERNREC_SETUP_PATH, "fnrec": FNREC_SETUP_PATH}[recorder]
    if any(path in c for c in (step.commands or [])):
        return True
    return any(path in str(v) for v in (step.env or {}).values())


# A collect step folds what has been uploaded once every recording step has
# finished, or this long after the collect job started, whichever is first.
# A job still running then is left out of the table, which reads its shard as
# missing. Counted from the job's start, like the step timeout, so the fold
# keeps about the timeout's last 90 minutes (less up to one 300 s poll), and a
# retried job gets a fresh cap.
COLLECT_AFTER_MINUTES = 180

# The share of its armed jobs a recorder (a backend, for kernels) must hear
# from before it publishes; below it the previous table stays current. Passed
# to both collect scripts beside the expected counts.
COLLECT_MIN_DELIVERED_SHARE = 0.8

# Polls each recording step's state through the agent until all have finished
# or the cap passes. `$$`: Buildkite would interpolate a bare `$` at
# upload time, in the bootstrap's environment. An unreadable state (an older
# agent, a missing step, a failed API call) reads as unfinished, so the step
# waits to the cap rather than collecting early. `|| true` keeps a failed read
# from ending the step under the agent's `bash -e`.
COLLECT_WAIT = (
    f"deadline=$$(( $$(date +%s) + {COLLECT_AFTER_MINUTES * 60} )); "
    'while [ "$$(date +%s)" -lt "$$deadline" ]; do '
    'pending=""; '
    "for k in $$CI_SELECTOR_COLLECT_WAIT_FOR; do "
    's="$$(buildkite-agent step get state --step "$$k" 2>/dev/null || true)"; '
    'case "$$s" in finished|ignored) ;; *) pending="$$k"; break;; esac; '
    "done; "
    '[ -z "$$pending" ] && { echo "every recording step has finished"; break; }; '
    'echo "waiting on $$pending ($${s:-state unknown}); collecting at the latest at '
    '$$(date -u -d "@$$deadline" +%H:%MZ)"; '
    "sleep 300; "
    "done"
)


# The job starts after the shards end and runs in about half a minute; its
# worst case (three 60 s download tries, step reads, annotate) is ~7 min.
COVERAGE_TIMEOUT_MINUTES = 15


def _collect_step(
    groups: "List[BuildkiteGroupStep]",
    recorder: str,
    key: str,
    label: str,
    count_armed: bool = False,
    large: bool = False,
) -> "BuildkiteCommandStep":
    runnable = [s for g in groups for s in g.steps if not s.deferred]
    # Only the steps that record, and what they wait for: the image build
    # uploads the kernel symbol map. Waiting on every step held the kernel
    # collect of nightly vllm/ci #90897 behind 34 AMD jobs, none of which
    # records a kernel. Deferred steps are left out, because a
    # dependency that never starts would hold this step forever. A cancelled
    # one ends it waiting_failed, allow_dependency_failure or not, and it
    # cannot be retried; the collect scripts can fold the build from another.
    armed = [s for s in runnable if _carries(s, recorder)]
    runnable_keys = {s.key for s in runnable}
    # Waits on what the recording steps wait on (the image build, which
    # uploads the kernel symbol map), not on the recording steps themselves:
    # one of those cancelled or timed out ended the step waiting_failed, and
    # the full runs of 2026-10-16 to 18 published nothing because of it. The
    # command waits for them instead (COLLECT_WAIT), up to a cap.
    depends_on = []
    for dep in (d for s in armed for d in (s.depends_on or [])):
        if dep in runnable_keys and dep not in depends_on:
            depends_on.append(dep)
    env = {"CI_SELECTOR_COLLECT_WAIT_FOR": " ".join(s.key for s in armed)}
    if count_armed:
        # The fold needs a denominator: its job list holds only what uploaded,
        # so without one a build that lost its recordings looks complete.
        # Taken off the same list that decides what this step waits for, so it
        # can never count a job that never starts. A step with parallelism N is
        # one step and N jobs, and a lost shard is the case this exists for.
        if recorder == "fnrec":
            env["FNREC_EXPECTED_JOBS"] = str(sum(s.parallelism or 1 for s in armed))
        else:
            # Per backend, because the two publish independently: vllm/ci
            # #97886 published ROCm while every CUDA recording had been lost
            # since #685, and the step passed.
            for backend in ("cuda", "rocm"):
                env[f"KERNREC_EXPECTED_JOBS_{backend.upper()}"] = str(
                    sum(s.parallelism or 1 for s in armed if _kernrec_backend(s) == backend)
                )
        env["CI_SELECTOR_MIN_DELIVERED_SHARE"] = str(COLLECT_MIN_DELIVERED_SHARE)
    branch = os.getenv("VLLM_CI_BRANCH") or "main"
    url = (
        "https://raw.githubusercontent.com/vllm-project/ci-infra/"
        f"{branch}/buildkite/ci_selector/recorders/{recorder}/collect.sh"
    )
    # The Python fold holds every job's recordings at once. Nightly vllm/ci
    # #94688 folded 680 jobs, 51 more than the night before, and the build
    # died without a word on a 16 GB small-queue agent (r6in.large) in the
    # merge that had just finished on 629. Only postmerge agents can write the
    # bucket, and the small queue is the only smaller postmerge one.
    on_main = get_global_config()["branch"] == "main"
    if large:
        queue = AgentQueue.CPU_POSTMERGE if on_main else AgentQueue.CPU_PREMERGE
    else:
        queue = (
            AgentQueue.SMALL_CPU_POSTMERGE if on_main else AgentQueue.SMALL_CPU_PREMERGE
        )
    return BuildkiteCommandStep(
        label=label,
        key=key,
        env=env,
        agents={"queue": queue.value},
        commands=[
            COLLECT_WAIT,
            f'curl -sSfL --retry 3 --max-time 60 -o /tmp/{recorder}-collect.sh "{url}"'
            + f" && bash /tmp/{recorder}-collect.sh",
        ],
        depends_on=depends_on,
        allow_dependency_failure=True,
        soft_fail=True,
        # the wait, then downloading every job's recordings, which takes a while
        timeout_in_minutes=COLLECT_AFTER_MINUTES + 90,
        retry=ensure_infra_failure_retry(None),
    )


def shard_coverage_check_step(
    groups: "List[BuildkiteGroupStep]",
) -> "Optional[BuildkiteCommandStep]":
    """The job that checks no test dropped out of a build's shards, or None
    when nothing in this build is sharded.

    Fails when a test is missed or coverage cannot be proven, so a successful
    shard cannot hide a missing record. The comparison source is packed at
    generation, so the job runs the same revision as the plugin without a
    runtime download. It depends on the sharded steps, so no agent is held
    while they queue and run. A canceled or timed-out shard stops it from
    running (Buildkite's rule even with allow_dependency_failure); the build
    is red then, and retrying the shard releases it.
    """
    steps = {}
    for group in groups:
        for step in group.steps:
            packed = (step.env or {}).get(runtime_shard.PLAN_ENV)
            if not packed:
                continue
            plan = runtime_shard.unpack(packed)
            if plan.get("single_job") or plan.get("shards", 0) < 2:
                continue
            steps[step.key] = [
                {
                    "position": planned["position"],
                    "label": planned["label"],
                    # Shown in the annotation, so a reader knows which command.
                    "command": " ".join(["pytest"] + planned["args"]),
                    "fallback": planned["fallback"],
                    "owners": runtime_shard.owners(planned),
                    # Only a terminal failure on a soft-fail step relaxes gaps;
                    # a passed step still has to prove coverage.
                    "soft_fail": bool(step.soft_fail),
                }
                for planned in plan["commands"]
            ]
    if not steps:
        return None
    base_dir = os.path.dirname(__file__)
    with open(os.path.join(base_dir, "runtime_shard_coverage.py")) as f:
        coverage_source = f.read()
    with open(os.path.join(base_dir, "pytest_retry.py")) as f:
        retry_source = f.read()
    bundle = {
        "pytest_retry.py": retry_source,
        "runtime_shard_coverage.py": coverage_source,
    }
    on_main = get_global_config()["branch"] == "main"
    queue = AgentQueue.SMALL_CPU_POSTMERGE if on_main else AgentQueue.SMALL_CPU_PREMERGE
    retry = ensure_infra_failure_retry(None)
    return BuildkiteCommandStep(
        label=":mag: Check every test ran",
        key="runtime-shard-coverage-check",
        env={
            "RUNTIME_SHARD_COVERAGE_STEPS": json.dumps(steps),
            "RUNTIME_SHARD_COVERAGE_SCRIPT": runtime_shard.pack(bundle),
        },
        agents={"queue": queue.value},
        commands=[
            "python3 -I -c 'import base64,json,os,sys,tempfile,zlib;"
            'b=json.loads(zlib.decompress(base64.b64decode('
            'os.environ["RUNTIME_SHARD_COVERAGE_SCRIPT"])));'
            "_d=tempfile.TemporaryDirectory();"
            '[open(os.path.join(_d.name,k),"w").write(v) for k,v in b.items()];'
            "sys.path.insert(0,_d.name);"
            'exec(compile(b["runtime_shard_coverage.py"],"runtime_shard_coverage.py","exec"),globals())\'',
        ],
        depends_on=list(steps),
        allow_dependency_failure=True,
        soft_fail=False,
        timeout_in_minutes=COVERAGE_TIMEOUT_MINUTES,
        retry=retry,
    )


def _kernrec_finish_command() -> str:
    """Record the step's exit status in the recorder's sidecar, explicitly.

    `ci_setup.sh` installs an EXIT trap for this, but a trap is a single
    slot: vLLM's OTel prelude (`.buildkite/scripts/ci-otel/ci_otel.sh`)
    installs its own `trap ... 0` after ours and replaces it, so on every GPU
    step the sidecar kept `exit_status: null` and the whole nightly read as
    failed (build 90513: 215 of 225 rows unusable). The generator owns the
    end of the command list, so it calls the finish itself; the trap stays as
    a fallback for shells nothing else touches. `set -e` means a failed
    command in a non-CONTINUE_ON_FAILURE step never reaches this line, which
    leaves the sidecar null, which the table builder reads as not passed.
    That is the right answer for a step that died. Double quotes only,
    like the setup command.
    """
    return (
        "{ command -v kernrec_finish >/dev/null 2>&1 && "
        'kernrec_finish "$${CI_OVERALL_STATUS:-0}" || echo "kernrec: finish skipped"; }'
    )


def _get_setup_commands(step: Step, setup_profile: SetupProfile) -> List[str]:
    if step.label.startswith(":docker:") or step.no_plugin or setup_profile == "none":
        return []

    if setup_profile == "nvidia":
        commands = [
            "echo '--- :nvidia: GPU Info'",
            "(command nvidia-smi || true)",
        ]
        if _is_multi_gpu_step(step):
            # Dump the GPU/NVLink topology for multi-GPU jobs so infra flakes on
            # a node with a degraded fabric (unhealthy NVSwitch/fabric-manager,
            # missing P2P) are visible in the log and distinguishable from real
            # regressions. Cheap and never fails the step.
            commands += [
                "echo '--- :nvidia: GPU Topology'",
                "(command nvidia-smi topo -m || true)",
            ]
        commands += [
            "echo '--- :gear: CUDA Coredump Setup'",
            "export CUDA_ENABLE_COREDUMP_ON_EXCEPTION=1 && export CUDA_COREDUMP_SHOW_PROGRESS=1 && export CUDA_COREDUMP_GENERATION_FLAGS='skip_nonrelocated_elf_images,skip_global_memory,skip_shared_memory,skip_local_memory,skip_constbank_memory'",
        ]
        if _kernrec_applies(step):
            commands.append(_kernrec_setup_command())
        return commands

    if setup_profile == "amd":
        commands = get_amd_setup_commands()
        if _kernrec_applies(step, "amd"):
            commands.append(_kernrec_setup_command("rocm"))
        return commands

    raise ValueError(f"Unsupported setup profile: {setup_profile}")


def _prepare_commands(
    step: Step,
    variables_to_inject: Dict[str, str],
    setup_profile: SetupProfile = "nvidia",
) -> List[str]:
    """Prepare step commands with variables injected and default setup commands."""
    # Prepended, not folded into _get_setup_commands: that returns [] early
    # for plugin-less steps, the very ones the host installer exists for. AMD
    # needs the order too, since its setup commands are re-run after the wheel
    # install and the recorder must already be in that interpreter.
    fnrec_armed = _fnrec_applies(step, setup_profile)
    commands = (
        _fnrec_setup_commands(step, setup_profile) if fnrec_armed else []
    ) + _get_setup_commands(step, setup_profile)
    # Legacy AMD dind forwards no BUILDKITE_* into its container, so it cannot
    # mint the short-lived upload credential. Native AMD pods keep the job's
    # environment, which is all ci_otel.py needs to request it over HTTPS.
    trace_commands = step.otel_tracing_enabled() and (
        setup_profile != "amd" or not step.dind
    )
    if trace_commands:
        commands.append(_otel_setup_command())

    continue_on_failure = os.getenv("CONTINUE_ON_FAILURE") == "1"

    if continue_on_failure:
        commands.append("CI_OVERALL_STATUS=0")

    if step.commands:
        labels = runtime_shard.command_labels(step.commands)
        for i, cmd in enumerate(step.commands):
            # Quotes and $ removed, for use in echo; unique within the step.
            preview = labels[i]
            commands.append(
                f"echo '+++ :test_tube: Command ({i + 1}/{len(step.commands)}): {preview}'"
            )
            prepared_command = cmd
            if trace_commands:
                quoted_preview = shlex.quote(preview)
                if _is_simple_command(cmd):
                    prepared_command = f"ci_otel_run {i + 1} {quoted_preview} {cmd}"
                else:
                    prepared_command = (
                        f"ci_otel_start {i + 1} {quoted_preview} || :\n"
                        f"{cmd}\n"
                        "_CI_INFRA_OTEL_COMMAND_STATUS=$$?\n"
                        "ci_otel_finish $$_CI_INFRA_OTEL_COMMAND_STATUS || :\n"
                        "(exit $$_CI_INFRA_OTEL_COMMAND_STATUS)"
                    )
            if continue_on_failure:
                # Note: We don't use a subshell here to preserve environment changes between commands
                # (export, cd, etc).
                commands.append(f"{{ {prepared_command}\n}} || CI_OVERALL_STATUS=1")
            elif setup_profile == "amd":
                # AMD joins commands with &&. Keep comments, heredocs and trailing
                # newlines inside a shell group without losing exports or cd.
                commands.append(f"{{\n{prepared_command}\n}}")
            else:
                commands.append(prepared_command)

    if setup_profile != "none" and _kernrec_applies(step, setup_profile):
        # After the step's own commands and before the exit, so the sidecar
        # carries the status the step is about to exit with.
        commands.append(_kernrec_finish_command())

    if fnrec_armed:
        commands.append(_fnrec_pack_command())

    if continue_on_failure:
        commands.append("exit $$CI_OVERALL_STATUS")

    final_commands = []
    for command in commands:
        if not step.num_nodes:
            command = command.replace("'", '"')
        for variable, value in variables_to_inject.items():
            if not value:
                continue
            # Use regex to only replace whole variable matches (not substrings)
            # Escape variable (may have $ or special characters)
            pattern = re.escape(variable)
            command = re.sub(pattern + r"\b", value, command)
        final_commands.append(command)

    if step.working_dir and not (
        step.label.startswith(":docker:") or (step.num_nodes and step.num_nodes >= 2)
    ):
        final_commands.insert(0, f"cd {step.working_dir}")

    return final_commands


def _matches_source_dependency(source_file: str, diff_file: str) -> bool:
    normalized = source_file.rstrip("/")
    if not normalized:
        return False
    return diff_file == normalized or diff_file.startswith(f"{normalized}/")


def ensure_infra_failure_retry(
    retry: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Add one-time retries for agent-lost or timed-out (-1), agent-terminated
    (255), Git mirror lock (94) and the hooks' provider failures (201-205). A
    status the step already retries keeps the step's own rule."""
    retry_policy = deepcopy(retry or {})
    automatic = retry_policy.get("automatic")

    if automatic is True:
        return retry_policy

    if automatic is None or automatic is False:
        automatic_conditions = []
    elif isinstance(automatic, dict):
        automatic_conditions = [automatic]
    elif isinstance(automatic, list):
        automatic_conditions = automatic
    else:
        raise ValueError("retry.automatic must be a boolean, mapping, or list.")

    existing_statuses = set()
    for condition in automatic_conditions:
        if not isinstance(condition, dict):
            continue
        exit_status = condition.get("exit_status")
        if isinstance(exit_status, list):
            existing_statuses.update(exit_status)
        else:
            existing_statuses.add(exit_status)
    defaults = [
        EXIT_STATUS_NEGATIVE_ONE_RETRY,
        EXIT_STATUS_255_RETRY,
        EXIT_STATUS_94_RETRY,
        EXIT_STATUS_HOOK_RETRY,
    ]
    infra_conditions = []
    for condition in defaults:
        status = condition["exit_status"]
        if isinstance(status, list):
            remaining = [s for s in status if s not in existing_statuses]
            if remaining:
                infra_conditions.append({**condition, "exit_status": remaining})
        elif status not in existing_statuses:
            infra_conditions.append(dict(condition))
    retry_policy["automatic"] = [*infra_conditions, *automatic_conditions]
    return retry_policy


# "off" is the rollback switch: enrolled steps run as their normal single job.
RUNTIME_SHARD_ENV_VAR = "VLLM_CI_RUNTIME_SHARD"

# Under automatic_shard_default: step key -> why the planner gave it no shards
# in this build, for the one annotation that lists them (one_job_annotation).
ONE_JOB_REASONS: Dict[str, str] = {}


def _shard_by_default() -> bool:
    return bool(get_global_config().get("automatic_shard_default"))


def _automatic_shard_on(step: Step, amd: Optional[Dict[str, Any]] = None) -> bool:
    """Whether the step wants shards. For an AMD mirror, `step` is the
    mirror's effective step and `amd` its block.

    Under automatic_shard_default a step shards unless it says false, and a
    mirror follows its step unless it says otherwise. Elsewhere, on a branch
    that hasn't opted in, a step says true and so does its mirror.
    """
    if not _shard_by_default():
        return bool(step.automatic_shard) and (amd is None or bool(amd.get("automatic_shard")))
    on = True if step.automatic_shard is None else step.automatic_shard
    if amd is None:
        return on
    value = amd.get("automatic_shard", on)
    if not isinstance(value, bool):  # pydantic checks a step's; a mirror is a dict
        raise ValueError(
            f"{step.key}: automatic_shard must be true or false, not {value!r}"
        )
    return value


def one_job_annotation(groups: "List[BuildkiteGroupStep]") -> Optional[str]:
    """Under automatic_shard_default, one collapsed list of this build's test
    jobs the planner gave no shards, each with its reason; None when there are
    none. A job whose tests fit in one job is planned, so it is not listed."""
    if not _shard_by_default():
        return None
    rows = []
    for group in groups:
        for step in group.steps:
            reason = ONE_JOB_REASONS.get(step.key)
            # A fixed split that opted out still runs several jobs.
            if (
                reason
                and not step.deferred
                and not step.parallelism
                and not step.label.startswith(":docker:")
            ):
                # A planner error is free text: keep it inside its table cell.
                reason = reason.replace("|", "\\|").replace("\n", " ")
                rows.append(f"| {step.label} | {reason} |")
    if not rows:
        return None
    jobs = f"{len(rows)} job{'' if len(rows) == 1 else 's'}"
    return (
        f"<details><summary>{jobs} ran as one job without a shard plan</summary>\n\n"
        "| Job | Why |\n| --- | --- |\n" + "\n".join(rows) + "\n\n</details>"
    )


def _runtime_shard_mode(
    step: Step,
    step_key: str,
    list_file_diff: List[str],
    amd: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """How to run a step that wants shards: "on" (as shards), "shadow" (one
    job, plus an annotation of the plan), or None (as usual). For an AMD
    mirror, `step` is the mirror's effective step and `amd` its block."""
    by_default = _shard_by_default()
    on = _automatic_shard_on(step, amd)
    if not by_default and not on:
        return None
    if not _step_should_run(step, list_file_diff):
        return None
    if by_default and step.parallelism:
        # A fixed split, the step's own or the one its mirror inherits, runs
        # as it does without the default.
        return None
    if not on:
        ONE_JOB_REASONS[step_key] = "opted out (`automatic_shard: false`)"
        return None
    mode = os.getenv(RUNTIME_SHARD_ENV_VAR) or "on"
    if mode not in ("on", "shadow"):
        if mode != "off":
            print(
                f"automatic_shard ignored on {step_key}: {RUNTIME_SHARD_ENV_VAR}={mode} is not on, shadow or off"
            )
        ONE_JOB_REASONS[step_key] = f"{RUNTIME_SHARD_ENV_VAR}={mode}"
        return None
    # What pytest reads its extra options from: the step's, then its mirror's.
    env = dict(step.env or {})
    env.update((amd or {}).get("env") or {})
    reason = None
    if step.num_nodes and step.num_nodes >= 2:
        reason = "multi-node"
    elif step.no_plugin:
        reason = "no_plugin"
    elif is_amd_device(step.device) and step.dind:
        reason = "dind"
    elif runtime_shard.split_commands(step.commands or []) is None:
        reason = "commands aren't all plain pytest"
    elif runtime_shard.unshardable(str(env.get("PYTEST_ADDOPTS", ""))):
        reason = "`PYTEST_ADDOPTS` sets its own shards or pytest-xdist"
    if reason:
        if by_default:
            ONE_JOB_REASONS[step_key] = reason
        else:
            print(
                f"automatic_shard ignored on {step_key}: only single-node, non-dind "
                "steps whose test commands are all plain pytest can be sharded"
            )
        return None
    return mode


def _shard_at_generation(
    step: Step,
    step_key: str,
    queue: AgentQueue,
    commands: List[str],
    env: Optional[Dict[str, str]],
    mode: str,
    timeout_in_minutes: Optional[int] = None,
    setup_profile: SetupProfile = "nvidia",
) -> Optional[Tuple[int, List[str], Dict[str, str]]]:
    """Plan an enrolled step's shards from the checkout (runtime_shard.py)
    and, in "on" mode, turn its job's prepared commands and env into one
    parallel job per shard: the same commands, after installing the plugin
    that keeps each job's tests. Returns (shards, commands, env), or None to
    leave the job as it is: short of a plan of two or more shards, so
    sharding never blocks the step's tests. "shadow" only annotates the plan.
    The NVIDIA job and a native AMD mirror's both go through here.
    `timeout_in_minutes`, the job's own as its YAML sets it, sizes a
    fallback plan when main has no timings for the step.
    """
    result, text = runtime_shard.plan_step(
        step_key,
        step.commands or [],
        step.working_dir,
        os.getcwd(),
        queue,
        timeout_in_minutes,
    )
    print(text)
    if mode == "shadow":
        runtime_shard.annotate(step_key, f"(shadow) {text}", "info")
        return None
    enable_retry = runtime_shard.test_retry_enabled()
    fallback = bool(result and result.get("fallbackPlan"))
    if (result is None or (fallback and result["shards"] < 2)) and _shard_by_default():
        # One row in the one-job list, not an annotation per step.
        ONE_JOB_REASONS[step_key] = text
        if not enable_retry:
            return None
    elif (
        result is None
        or fallback
        or result["overBudget"]
        or runtime_shard.setup_too_long(result)
    ):
        runtime_shard.annotate(step_key, text, "warning")

    if result is not None and result["shards"] >= 2:
        plan = {
            "shards": result["shards"],
            "commands": result["commands"],
            "key": step_key,
        }
        shards = result["shards"]
    elif enable_retry:
        plan = runtime_shard.single_job_plan(
            step_key, step.commands or [], step.working_dir, os.getcwd()
        )
        if plan is None:
            return None
        shards = 1
    else:
        return None

    env = dict(env or {})
    # pytest-shard, installed in the image for fixed shards, would print its
    # own "Running N items in this shard" over this plan's selection.
    env["PYTEST_ADDOPTS"] = (
        f"{env.get('PYTEST_ADDOPTS', '')} -p no:pytest-shard"
        f" -p {runtime_shard.PLUGIN_MODULE}"
    ).strip()
    env[runtime_shard.PLAN_ENV] = runtime_shard.pack(plan)
    env[runtime_shard.PLUGIN_ENV] = runtime_shard.plugin_source()
    env[runtime_shard.RETRY_HELPER_ENV] = runtime_shard.retry_helper_source()
    commands = list(commands)
    count = len(step.commands or [])
    for planned in plan["commands"]:
        # The job's line for a step command follows its "Command (i/n)" header.
        header = f"+++ :test_tube: Command ({planned['position'] + 1}/{count}):"
        at = next(
            (
                i
                for i, c in enumerate(commands)
                if c.startswith("echo ") and header in c
            ),
            None,
        )
        if at is not None and at + 1 < len(commands):
            commands[at + 1] = runtime_shard.guard(
                commands[at + 1],
                planned,
                shards,
                step_key=step_key,
                enable_retry=enable_retry,
            )
    checkout = _fnrec_checkout_path(step, setup_profile)
    return (
        shards,
        runtime_shard.shard_job_setup(checkout, enable_retry=enable_retry) + commands,
        env,
    )


def convert_group_step_to_buildkite_step(
    group_steps: Dict[str, List[Step]],
) -> List[BuildkiteGroupStep]:
    buildkite_group_steps = []
    variables_to_inject = _get_variables_to_inject()
    print(variables_to_inject)
    global_config = get_global_config()
    list_file_diff = global_config["list_file_diff"]
    platform = global_config["platform"]

    amd_hardware_steps = []

    for group, steps in group_steps.items():
        group_steps_list = []
        for step in steps:
            step_key = step.key or _generate_step_key(step.label)
            # In a retry build a step may be present only because its AMD
            # mirror was requested; then emit the mirror but not the step.
            only_step_keys = global_config["only_step_keys"]
            # The A100 fleet is retired; retain declarations only for AMD mirrors.
            include_step = (
                step.device != DeviceType.A100
                and runs_on(platform, step.device)
                and (only_step_keys is None or step_key in only_step_keys)
            )
            if is_amd_gpu_device(step.device):
                if not runs_on(platform, step.device):
                    continue
                amd_commands = [f"export VLLM_TEST_GROUP_NAME={step_key}"]
                amd_commands.extend(
                    _prepare_commands(
                        step,
                        variables_to_inject,
                        setup_profile="amd",
                    )
                )
                amd_parallelism = step.parallelism
                amd_env = step.env
                amd_label = step.label
                amd_shard_mode = (
                    _runtime_shard_mode(step, step_key, list_file_diff)
                    if step.parallelism is None
                    else None
                )
                amd_sharded = (
                    _shard_at_generation(
                        step,
                        step_key,
                        get_amd_agent_queue(step.device),
                        amd_commands,
                        amd_env,
                        amd_shard_mode,
                        step.timeout_in_minutes,
                        "amd",
                    )
                    if amd_shard_mode
                    else None
                )
                if amd_sharded:
                    sharded_count, amd_commands, amd_env = amd_sharded
                    if sharded_count > 1:
                        amd_parallelism = sharded_count
                        amd_label = f"{amd_label} Shard %N/%t"
                amd_step = _create_amd_step(
                    label=amd_label,
                    key=step_key,
                    device=step.device,
                    num_devices=step.num_devices,
                    commands_str=" && ".join(amd_commands),
                    depends_on=step.depends_on,
                    extra_env=amd_env,
                    dind=step.dind,
                    no_plugin=step.no_plugin or False,
                    no_gpu=step.no_gpu or False,
                    num_nodes=step.num_nodes,
                    soft_fail=step.soft_fail,
                    parallelism=amd_parallelism,
                    concurrency=step.concurrency,
                    concurrency_group=step.concurrency_group,
                    timeout_in_minutes=step.timeout_in_minutes,
                    agent_tags=step.agent_tags,
                    extra_artifact_paths=_fnrec_artifact_paths(step, "amd")
                    + (
                        [KERNREC_ARTIFACT_PATH] if _kernrec_applies(step, "amd") else []
                    )
                    + ([runtime_shard.COVERAGE_ARTIFACT_PATH] if amd_sharded else []),
                    recorded_step=step,
                )
                amd_step.deferred = not _step_should_run(step, list_file_diff)
                amd_hardware_steps.append(amd_step)
                continue

            # command step
            setup_profile = _get_setup_profile(step)
            step_commands = _prepare_commands(
                step, variables_to_inject, setup_profile
            )

            buildkite_step = BuildkiteCommandStep(
                label=step.label,
                key=step_key,
                commands=step_commands,
                depends_on=step.depends_on,
                soft_fail=step.soft_fail,
                agents=_get_step_agents(step),
                priority=1000 if os.getenv("PRIORITY", "") == "HIGH" else 0,
                concurrency=step.concurrency,
                concurrency_group=step.concurrency_group,
            )

            if step.env:
                buildkite_step.env = step.env
            if (kernrec_enabled() and step_key == "image-build") or (
                kernrec_amd_enabled() and step_key == "image-build-amd"
            ):
                buildkite_step.env = {
                    **(buildkite_step.env or {}),
                    "VLLM_KERNEL_SYMBOL_MAP": "1",
                }
            # Each recorder writes under its own <checkout>/.<name>/<job-id>,
            # which the agent collects from the checkout.
            recorder_globs: List[str] = []
            if _kernrec_applies(step, setup_profile):
                recorder_globs.append(KERNREC_ARTIFACT_PATH)
            if _fnrec_applies(step, setup_profile):
                recorder_globs.extend(FNREC_ARTIFACT_PATHS)
            if recorder_globs:
                buildkite_step.artifact_paths = _merge_artifact_paths(
                    buildkite_step.artifact_paths, recorder_globs
                )
            if step.retry:
                buildkite_step.retry = step.retry
            buildkite_step.retry = ensure_infra_failure_retry(buildkite_step.retry)
            if step.parallelism:
                buildkite_step.parallelism = step.parallelism
            if is_amd_device(step.device):
                buildkite_step.retry = ensure_amd_stack_error_retry(
                    buildkite_step.retry
                )
                if rocm_build_layout():
                    repo = rocm_ci_repo()
                    buildkite_step.env = {
                        **(buildkite_step.env or {}),
                        "ROCM_CI_REPO": repo,
                    }
                    # Not in the uploader's environment, so resolve it here.
                    if step.concurrency_group:
                        buildkite_step.concurrency_group = (
                            step.concurrency_group.replace("$ROCM_CI_REPO", repo)
                        )
            if step.key == AMD_ROCM_BASE_REFRESH_STEP_KEY:
                refresh_env = dict(buildkite_step.env or {})
                refresh_env.update(get_rocm_base_refresh_env())
                buildkite_step.env = refresh_env
                buildkite_step.timeout_in_minutes = _get_timeout_in_minutes(
                    get_rocm_base_refresh_timeout()
                )
            elif is_amd_device(step.device):
                buildkite_step.timeout_in_minutes = _get_timeout_in_minutes(
                    _recording_timeout(
                        step, get_amd_timeout_in_minutes(step.timeout_in_minutes), "amd"
                    )
                )
            elif step.timeout_in_minutes:
                buildkite_step.timeout_in_minutes = _get_timeout_in_minutes(
                    _recording_timeout(
                        step, step.timeout_in_minutes, setup_profile
                    )
                )

            buildkite_step.deferred = not _step_should_run(step, list_file_diff)

            # add plugin
            if not step.no_plugin and not (
                step.label.startswith(":docker:")
                or (step.num_nodes and step.num_nodes >= 2)
            ):
                buildkite_step.plugins = [_get_step_plugin(step)]
                # L4-on-EKS steps get a retry policy that also covers pod-level
                # failures (agent stops), unless the step opted out explicitly.
                # The repo-wide infra retries (-1, 255, 94) still apply.
                if step.device == DeviceType.L4 and not step.retry:
                    buildkite_step.retry = ensure_infra_failure_retry(K8S_RETRY)

            shard_mode = (
                _runtime_shard_mode(step, step_key, list_file_diff)
                if include_step
                else None
            )
            sharded = (
                _shard_at_generation(
                    step,
                    step_key,
                    get_agent_queue(step),
                    buildkite_step.commands,
                    buildkite_step.env,
                    shard_mode,
                    step.timeout_in_minutes,
                )
                if shard_mode
                else None
            )
            if sharded:
                (
                    sharded_count,
                    buildkite_step.commands,
                    buildkite_step.env,
                ) = sharded
                if sharded_count > 1:
                    buildkite_step.parallelism = sharded_count
                    # Buildkite fills in %N (from 1) and %t (the shard count): "... Shard 2/4".
                    buildkite_step.label = f"{buildkite_step.label} Shard %N/%t"
                buildkite_step.artifact_paths = _merge_artifact_paths(
                    buildkite_step.artifact_paths,
                    [runtime_shard.COVERAGE_ARTIFACT_PATH],
                )
                if runtime_shard.test_retry_enabled() and buildkite_step.plugins:
                    for plugin_entry in buildkite_step.plugins:
                        if isinstance(plugin_entry, dict):
                            for plugin_name, plugin_cfg in plugin_entry.items():
                                if plugin_name.startswith("docker#") and isinstance(
                                    plugin_cfg, dict
                                ):
                                    plugin_cfg["mount_buildkite_agent"] = True
            if include_step:
                group_steps_list.append(buildkite_step)

            # Create AMD mirror step if specified/applicable
            if (
                step.mirror
                and step.mirror.get("amd")
                and runs_on(platform, step.mirror["amd"].get("device"))
                and (only_step_keys is None or f"amd-{step_key}" in only_step_keys)
            ):
                amd = step.mirror["amd"]
                amd_no_plugin = amd.get("no_plugin", False)
                amd_no_gpu = amd.get("no_gpu", step.no_gpu or False)
                amd_num_devices = _first_configured(
                    amd.get("num_devices"),
                    amd.get("num_gpus"),
                    step.num_devices,
                )
                custom_commands = amd.get("commands")
                if custom_commands:
                    amd_command_step = step.model_copy(
                        update={
                            "commands": custom_commands,
                            "working_dir": amd.get("working_dir", step.working_dir),
                            "no_plugin": amd_no_plugin,
                            "dind": amd.get("dind", True),
                            "num_nodes": amd.get("num_nodes", step.num_nodes),
                        }
                    )
                    amd_commands = _prepare_commands(
                        amd_command_step,
                        variables_to_inject,
                        setup_profile="amd",
                    )
                else:
                    amd_command_step = step.model_copy(
                        update={
                            "no_plugin": amd_no_plugin,
                            "dind": amd.get("dind", True),
                            "num_nodes": amd.get("num_nodes", step.num_nodes),
                        }
                    )
                    amd_commands = _prepare_commands(
                        amd_command_step,
                        variables_to_inject,
                        setup_profile="amd",
                    )

                extra_env = dict(step.env or {})
                extra_env.update(amd.get("env", {}))
                # A native mirror that opted in plans its own shards, from its
                # own commands and timings; an explicit parallelism wins.
                amd_parallelism = amd.get("parallelism", step.parallelism)
                amd_label = amd.get("label")
                amd_key = f"amd-{step_key}"
                amd_shard_mode = (
                    _runtime_shard_mode(
                        _get_amd_mirror_effective_step(amd_command_step, amd),
                        amd_key,
                        list_file_diff,
                        amd,
                    )
                    if "parallelism" not in amd
                    else None
                )
                amd_sharded = (
                    _shard_at_generation(
                        amd_command_step,
                        amd_key,
                        get_amd_agent_queue(amd["device"]),
                        amd_commands,
                        extra_env,
                        amd_shard_mode,
                        # The mirror's own; AMD's 3-hour default sizes nothing.
                        amd.get("timeout_in_minutes"),
                        "amd",
                    )
                    if amd_shard_mode
                    else None
                )
                if amd_sharded:
                    sharded_count, amd_commands, extra_env = amd_sharded
                    if sharded_count > 1:
                        amd_parallelism = sharded_count
                        # Buildkite fills in %N (from 1) and %t (the shard count).
                        amd_label = (
                            f"{amd_label or get_amd_label(step.label, amd['device'])}"
                            " Shard %N/%t"
                        )
                amd_step = _create_amd_step(
                    label=step.label,
                    key=f"amd-{step_key}",
                    device=amd["device"],
                    num_devices=amd_num_devices,
                    commands_str=" && ".join(amd_commands),
                    depends_on=amd.get("depends_on"),
                    extra_env=extra_env,
                    dind=amd.get("dind", True),
                    no_plugin=amd_no_plugin,
                    no_gpu=amd_no_gpu,
                    num_nodes=amd.get("num_nodes", step.num_nodes),
                    soft_fail=amd.get("soft_fail", step.soft_fail or False),
                    parallelism=amd_parallelism,
                    concurrency=amd.get("concurrency", step.concurrency),
                    concurrency_group=amd.get(
                        "concurrency_group", step.concurrency_group
                    ),
                    timeout_in_minutes=amd.get("timeout_in_minutes"),
                    agent_tags=amd.get("agent_tags"),
                    display_label=amd_label,
                    extra_artifact_paths=_fnrec_artifact_paths(amd_command_step, "amd")
                    + (
                        [KERNREC_ARTIFACT_PATH]
                        if _kernrec_applies(amd_command_step, "amd")
                        else []
                    )
                    + ([runtime_shard.COVERAGE_ARTIFACT_PATH] if amd_sharded else []),
                    recorded_step=amd_command_step,
                )
                amd_step.deferred = not _step_should_run(
                    _get_amd_mirror_effective_step(step, amd),
                    list_file_diff,
                )
                amd_hardware_steps.append(amd_step)

        if group_steps_list:
            buildkite_group_steps.append(
                BuildkiteGroupStep(group=group, steps=group_steps_list)
            )

    # If AMD hardware steps exist, make them a group step.
    if amd_hardware_steps:
        buildkite_group_steps.append(
            BuildkiteGroupStep(group=AMD_GROUP, steps=amd_hardware_steps)
        )

    return buildkite_group_steps


def _step_should_run(step: Step, list_file_diff: List[str]) -> bool:
    global_config = get_global_config()
    if amd_nightly(global_config):
        # Scheduled: nobody would unblock its steps, so NOAUTO does not apply.
        return step.key in global_config["only_step_keys"]
    if os.getenv("NOAUTO") == "1":
        return False
    if global_config["only_step_keys"] is not None:
        return step.key in global_config["only_step_keys"]
    # The test selector's choice (selector_gate.py), prerequisites included.
    # Unlike only_step_keys it removes nothing: the rest are deferred, so
    # "Run more jobs" still offers them.
    # AMD steps, native or mirrored, join when VLLM_CI_SELECTOR_AMD=on applies
    # (`selector_amd_applied`); otherwise they stay on the rules below.
    if global_config.get("selector_step_keys") is not None and (
        global_config.get("selector_amd_applied") or not is_amd_device(step.device)
    ):
        return step.key in global_config["selector_step_keys"]
    if step.key and (
        step.key.startswith("image-build") or step.key in AMD_ALWAYS_RUN_STEP_KEYS
    ):
        return True
    if global_config["nightly"] == "1":
        return True
    # Every AMD step runs in the ROCm stack image, so a change to what it is
    # built from runs them all, optional ones included.
    if is_amd_device(step.device) and any(
        path in list_file_diff for path in AMD_ROCM_STACK_FILES
    ):
        return True
    if step.optional:
        # As the selector gate does: an edited optional step runs on its PR.
        return is_amd_device(step.device) and amd_step_redefined(step, list_file_diff)
    if (
        is_amd_gpu_device(step.device)
        and not step.dind
        and _source_file_dependencies_match(
            AMD_NATIVE_RUNTIME_SOURCE_DEPENDENCIES, list_file_diff
        )
    ):
        return True
    if global_config["run_all"] and not (
        global_config.get("cuda_only_run_all") and is_amd_device(step.device)
    ):
        return True
    # AMD is not selected by ci-selector yet: a file that runs everything on
    # AMD may be narrowed on CUDA (csrc/, which ROCm compiles through HIPify).
    if global_config.get("amd_run_all") and is_amd_device(step.device):
        # A step's own excludes add to the pipeline's.
        excludes = step.amd_run_all_exclude_patterns
        if not excludes or _matches_run_all_patterns(
            list_file_diff,
            global_config.get("amd_run_all_patterns"),
            (global_config.get("amd_run_all_exclude_patterns") or []) + excludes,
        ):
            return True
    if is_amd_device(step.device):
        return _source_file_dependencies_match(
            amd_dependencies(step, list_file_diff), list_file_diff
        )
    return _source_file_dependencies_match(
        step.source_file_dependencies, list_file_diff
    )


def _get_amd_mirror_effective_step(step: Step, amd: Dict[str, Any]) -> Step:
    mirror_dependencies = amd.get("source_file_dependencies") or []
    source_file_dependencies = list(mirror_dependencies)
    for dependency in step.source_file_dependencies or []:
        if dependency not in source_file_dependencies:
            source_file_dependencies.append(dependency)
    if not source_file_dependencies:
        source_file_dependencies = None
    key = f"amd-{step.key or _generate_step_key(step.label)}"
    excludes = amd.get(
        "amd_run_all_exclude_patterns", step.amd_run_all_exclude_patterns
    )
    # mirror.amd is a plain dict, so not validated.
    if excludes is not None and not isinstance(excludes, list):
        raise ValueError(
            f"{key}: amd_run_all_exclude_patterns must be a list, not {excludes!r}"
        )

    return step.model_copy(
        update={
            "key": key,
            "device": amd["device"],
            "dind": amd.get("dind", True),
            "optional": amd.get("optional", step.optional),
            "amd_run_all_exclude_patterns": excludes,
            "source_file_dependencies": source_file_dependencies,
            "source_file_declared": step.source_file_declared
            or step.source_file in mirror_dependencies,
        }
    )


def amd_mirror_step(step: Step) -> Optional[Step]:
    """The step's AMD mirror as the generator decides whether to run it, or
    None without one. For run decisions and key classification only: it
    keeps the step's depends_on, not the mirror's, and its dind ignores
    rocm_build_layout()."""
    amd = (step.mirror or {}).get("amd")
    return _get_amd_mirror_effective_step(step, amd) if amd else None


def _source_file_dependencies_match(
    source_file_dependencies: Optional[List[str]], list_file_diff: List[str]
) -> bool:
    if not source_file_dependencies:
        return False
    # A "!"-prefixed entry is an exclusion: a changed file that matches an
    # exclusion does not count as a match, even if it also matches an include.
    # This lets a broad include like "vllm/" skip a self-contained subtree that
    # has its own dedicated CI, e.g. "!vllm/distributed/kv_transfer/".
    includes = [d for d in source_file_dependencies if not d.startswith("!")]
    excludes = [d[1:] for d in source_file_dependencies if d.startswith("!")]
    for diff_file in list_file_diff:
        if any(
            _matches_source_dependency(inc, diff_file) for inc in includes
        ) and not any(_matches_source_dependency(exc, diff_file) for exc in excludes):
            return True
    return False


def _generate_step_key(step_label: str) -> str:
    return (
        step_label.replace(" ", "-")
        .lower()
        .replace("(", "")
        .replace(")", "")
        .replace("%", "")
        .replace(",", "-")
        .replace("+", "-")
        .replace(":", "-")
        .replace(".", "-")
        .replace("/", "-")
    )


def _merge_artifact_paths(
    existing: Optional[List[str]], extra: List[str]
) -> Optional[List[str]]:
    """Append without clobbering.

    AMD steps already declare a GPU diagnostics glob, and that is where a ROCm
    hang investigation starts. Assigning over it trades one data loss for
    another.
    """
    merged = list(existing or [])
    merged.extend(glob for glob in extra if glob not in merged)
    return merged or None


def _create_amd_step(
    *,
    label: str,
    device: Optional[str],
    num_devices: Optional[int],
    commands_str: str,
    depends_on: Optional[List[str]],
    extra_env: Optional[Dict[str, str]],
    dind: bool,
    no_plugin: bool,
    no_gpu: bool,
    num_nodes: Optional[int],
    soft_fail: Optional[bool],
    parallelism: Optional[int],
    concurrency: Optional[int],
    concurrency_group: Optional[str],
    key: str,
    timeout_in_minutes: Optional[int] = None,
    agent_tags: Optional[Dict[str, str]] = None,
    display_label: Optional[str] = None,
    extra_artifact_paths: Optional[List[str]] = None,
    recorded_step: Optional[Step] = None,
) -> BuildkiteCommandStep:
    """Create a Buildkite command step that runs through the AMD CI wrapper.

    `recorded_step` is the step whose recorders decide the recording margin."""
    options = build_amd_step_options(
        label=label,
        device=device,
        num_devices=num_devices,
        commands=commands_str,
        depends_on=depends_on,
        extra_env=extra_env,
        dind=dind,
        no_plugin=no_plugin,
        no_gpu=no_gpu,
        num_nodes=num_nodes,
        agent_tags=agent_tags,
    )
    if display_label:
        options["label"] = display_label
    # AMD's own retries plus the repo-wide infra ones every other step gets.
    options["retry"] = ensure_infra_failure_retry(options.get("retry"))
    if extra_artifact_paths:
        options["artifact_paths"] = _merge_artifact_paths(
            options.get("artifact_paths"), extra_artifact_paths
        )
    return BuildkiteCommandStep(
        **options,
        key=key,
        soft_fail=soft_fail or False,
        parallelism=parallelism,
        concurrency=concurrency,
        concurrency_group=concurrency_group,
        timeout_in_minutes=_get_timeout_in_minutes(
            _recording_timeout(
                recorded_step, get_amd_timeout_in_minutes(timeout_in_minutes), "amd"
            )
            if recorded_step is not None
            else get_amd_timeout_in_minutes(timeout_in_minutes)
        ),
    )

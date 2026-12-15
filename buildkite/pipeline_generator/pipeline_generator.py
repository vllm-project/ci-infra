import copy
import json
import os
import shutil
import subprocess
import time
from typing import Any, Dict, FrozenSet, List, NoReturn, Optional, Tuple

import yaml

from amd import (
    AMD_ALWAYS_RUN_STEP_KEYS,
    AMD_NATIVE_RUNTIME_SOURCE_DEPENDENCIES,
    AMD_NIGHTLY_SCRIPTS,
    AMD_ROCM_STACK_FILES,
    amd_nightly,
    changed_step_keys_between,
    is_amd_device,
    is_amd_gpu_device,
    normalize_amd_depends_on,
    runs_in_aiter_nightly,
    runs_on,
)
from buildkite_step import (
    AMD_GROUP,
    COLLECT_GROUP,
    PRECOMMIT_GROUP,
    BuildkiteGroupStep,
    _generate_step_key,
    _get_amd_mirror_effective_step,
    _source_file_dependencies_match,
    _step_should_run,
    add_precommit_dependency,
    convert_group_step_to_buildkite_step,
    fnrec_collect_group,
    one_job_annotation,
    shard_coverage_check_step,
    kernrec_collect_group,
    kernrec_amd_enabled,
    kernrec_enabled,
    create_precommit_group_step,
    split_deferred_steps,
)
from constants import AgentQueue, Platform
from recorder_switches import fnrec_enabled
import reuse_gate
import runtime_shard
import selector_gate
from global_config import (
    PLATFORM_ENV_VAR,
    _matches_run_all_patterns,
    get_global_config,
    init_global_config,
)
import main_batch
from step import HamiMirrorStep, Step, group_steps, read_steps_from_job_dir
import unblock_jobs

# Set to "0" to upload the whole pipeline at once, as before.
EARLY_IMAGE_UPLOAD_ENV_VAR = "VLLM_CI_EARLY_IMAGE_UPLOAD"
EARLY_IMAGE_PIPELINE_FILE = "pipeline-images.yaml"
# The images that go up before the test selector answers: the CUDA image (the
# selector's floor, so every non-docs build needs it) with its smoke test, plus
# the AMD image and AMD base steps (AMD_ALWAYS_RUN_STEP_KEYS remain always-run
# under both today's rules and VLLM_CI_SELECTOR_AMD=on; image-build-amd goes up
# early too so selected AMD steps do not wait out the selector, though a build
# with VLLM_CI_SELECTOR_AMD=on that selects no AMD GPU steps still builds it).
# The other images (CPU, XPU, HPU, arm64, ...) go up with the pipeline, and
# only when a selected step depends on them.
EARLY_IMAGE_KEYS = (
    frozenset({"image-build", "image-build-smoke-test", "image-build-amd"})
    | AMD_ALWAYS_RUN_STEP_KEYS
)
# Set on the bootstrap step to the key of a step that runs
# `pipeline-generator --images_only` beside it. Buildkite holds the steps a job
# uploads until that job exits, so images uploaded by bootstrap wait out the
# test selector; a separate step that uploads them and exits lets them start
# minutes sooner.
IMAGES_STEP_ENV_VAR = "VLLM_CI_IMAGES_STEP"
# Build meta-data the images step sets, last, to the comma-separated keys it
# uploaded: empty when it uploaded none (docs-only change, upload failed or did
# not apply), so bootstrap keeps them in its own pipeline.
EARLY_IMAGES_META_KEY = "vllm-ci-early-images"
# How long bootstrap waits, after the selector, for the images step to decide.
# Past that, bootstrap uploads the images itself.
IMAGES_STEP_TIMEOUT_SECONDS = 600
IMAGES_STEP_POLL_SECONDS = 5


def _annotate_best_effort(message: str, style: Optional[str] = None) -> None:
    """Best-effort `buildkite-agent annotate`: never fail the build over it.

    check=False only covers a non-zero exit; it still lets FileNotFoundError
    propagate if the binary itself is missing (e.g. when generating locally).
    """
    command = ["buildkite-agent", "annotate", message]
    if style:
        command.extend(["--style", style])
    try:
        subprocess.run(command, check=False)
    except OSError:
        pass


def _fail_generation(message: str) -> NoReturn:
    """Fail the build with the reason on the build page, not only in the log."""
    _annotate_best_effort(message, style="error")
    raise ValueError(message)


class PipelineGenerator:
    def __init__(
        self,
        pipeline_config_path: str,
        output_file_path: str,
        docs_only_disable: bool = False,
    ):
        init_global_config(pipeline_config_path)
        self.output_file_path = output_file_path

    def generate_images_only(self):
        """The images step: upload EARLY_IMAGE_KEYS and exit, so they start
        while bootstrap is still running the test selector. Then record what
        went up in EARLY_IMAGES_META_KEY for bootstrap. Never fails the build:
        whatever it does not upload, bootstrap uploads with its pipeline."""
        keys: FrozenSet[str] = frozenset()
        try:
            global_config = get_global_config()
            if _skips_ci_as_empty_batch(global_config):
                print("Main batch has no new commits: no images to build.")
            elif _skips_ci_as_docs_only(global_config):
                print("All changes are doc-only: no images to build.")
            else:
                steps = []
                for job_dir in global_config["job_dirs"]:
                    steps.extend(read_steps_from_job_dir(job_dir))
                keys = upload_image_steps_early(
                    steps, os.path.dirname(self.output_file_path)
                )
        except Exception as error:  # noqa: BLE001 - bootstrap uploads them instead
            print(f"Images step failed, bootstrap will upload the images: {error}")
        finally:
            _set_meta_data(EARLY_IMAGES_META_KEY, ",".join(sorted(keys)))

    def generate(self):
        global_config = get_global_config()
        output_dir_path = os.path.dirname(self.output_file_path) or "."
        batch = global_config.get("main_batch")

        # Skip if an hourly main batch has no new commits since the last batch.
        if _skips_ci_as_empty_batch(global_config):
            print(
                f"Main batch has no new commits since {batch['base_commit'][:12]}, "
                "skipping CI."
            )
            main_batch.annotate_empty_batch(batch)
            with open(os.path.join(output_dir_path, ".docs_only"), "w") as f:
                f.write("true")
            return

        # Skip if changes are doc-only (unless RUN_ALL is set)
        if _skips_ci_as_docs_only(global_config):
            print("List file diff: ", global_config["list_file_diff"])
            print("All changes are doc-only, skipping CI.")
            if batch:
                attribution = main_batch.build_attribution(
                    batch,
                    pipeline=global_config["name"],
                    scheduled_keys=[],
                    selector_record=None,
                    per_commit_legacy={},
                    amd_keys=frozenset(),
                )
                main_batch.write_and_upload_attribution(attribution, output_dir_path)
                main_batch.annotate_batch(
                    attribution, github_repo=global_config["github_repo_name"]
                )
                if batch.get("should_advance_cursor") and os.getenv("BUILDKITE_JOB_ID"):
                    cursor_group = BuildkiteGroupStep(
                        group=main_batch.CURSOR_GROUP,
                        steps=[main_batch.cursor_update_step(batch)],
                    )
                    with open(self.output_file_path, "w") as f:
                        yaml.dump(
                            {"steps": [cursor_group.dict(exclude_none=True)]},
                            f,
                            sort_keys=False,
                            default_flow_style=False,
                        )
                    return
            else:
                subprocess.run(
                    [
                        "buildkite-agent",
                        "annotate",
                        ":memo: CI skipped — doc-only changes",
                    ],
                    check=True,
                )
            with open(os.path.join(output_dir_path, ".docs_only"), "w") as f:
                f.write("true")
            return

        platform = global_config["platform"]
        nightly_flag = amd_nightly(global_config)
        if nightly_flag and platform == Platform.CUDA:
            # TORCH_NIGHTLY also sets the platform to cuda (global_config.py).
            _fail_generation(
                f"{nightly_flag} runs only AMD jobs, so it cannot be combined with "
                f"{PLATFORM_ENV_VAR}=cuda or TORCH_NIGHTLY."
            )
        script = AMD_NIGHTLY_SCRIPTS.get(nightly_flag or "")
        if script and not os.path.exists(script):
            _fail_generation(
                f"{nightly_flag} needs vLLM's {script}; this checkout has none."
            )
        if platform:
            reason = (
                "torch nightly validates CUDA only"
                if global_config["torch_nightly"] == "1"
                else f"{PLATFORM_ENV_VAR}={platform.value}"
            )
            _annotate_best_effort(f"Only {platform.value} jobs run: {reason}.")

        steps = []
        for job_dir in global_config["job_dirs"]:
            steps.extend(read_steps_from_job_dir(job_dir))
        if nightly_flag:
            nightly_keys = aiter_nightly_step_keys(steps)
            # A rerun (VLLM_CI_ONLY_STEP_KEYS) runs only the jobs it names.
            run_keys = global_config["only_step_keys"] or nightly_keys
            try:
                check_runs_in_aiter_nightly(steps, run_keys, nightly_keys)
            except ValueError as error:
                _fail_generation(str(error))
            global_config["only_step_keys"] = run_keys
        all_steps = list(steps)
        images_step = _images_step_key()
        # With an images step, it uploads them; bootstrap only learns which,
        # once it needs to know, right before its own upload.
        early_keys = (
            frozenset()
            if images_step
            else upload_image_steps_early(steps, os.path.dirname(self.output_file_path))
        )
        record = _selector_decision(steps)
        scheduled = None
        try:
            if record is not None and record["applied"]:
                # Validate the selector's keys and add their prerequisites.
                # Every step stays in the pipeline; the rest are deferred
                # (_step_should_run), so "Run more jobs" still offers them.
                _, scheduled = select_steps_and_dependencies(
                    steps,
                    global_config["selector_step_keys"],
                    include_hami_mirrors=True,
                )
                global_config["selector_step_keys"] = scheduled
            steps, selected_step_keys = select_steps_and_dependencies(
                steps, global_config["only_step_keys"], platform=platform
            )
        except ValueError as error:
            if not (record and record["applied"]):
                # Surface the reason on the build page, not only in the bootstrap log.
                _annotate_best_effort(str(error), style="error")
                raise
            # The selector's keys, never the build's own: back to today's rules.
            record["applied"] = False
            record["amd_applied"] = False
            record["fallback"] = f"generator rejected the selector's keys: {error}"
            global_config["selector_step_keys"] = None
            global_config["selector_amd_applied"] = False
            scheduled = None
            steps, selected_step_keys = select_steps_and_dependencies(
                steps, global_config["only_step_keys"], platform=platform
            )
        global_config["only_step_keys"] = selected_step_keys
        if record is not None:
            if scheduled is not None:
                if record.get("amd_applied"):
                    record["scheduled_keys"] = sorted(scheduled)
                else:
                    # The selector's choice plus the AMD steps today's rules run.
                    amd = selector_gate.amd_keys(steps)
                    record["scheduled_keys"] = sorted(
                        set(scheduled) | (set(record["legacy_keys"]) & amd)
                    )
            else:
                record["scheduled_keys"] = record["legacy_keys"]
            selector_gate.write_and_upload(
                record, os.path.dirname(self.output_file_path)
            )
            selector_gate.annotate(record)
        grouped_steps = group_steps(steps)

        buildkite_group_steps = convert_group_step_to_buildkite_step(grouped_steps)
        buildkite_group_steps = sorted(buildkite_group_steps, key=lambda x: x.group)
        group_of_step = {
            step.key: group_step.group
            for group_step in buildkite_group_steps
            for step in group_step.steps
        }
        reuse = None
        if not batch and reuse_gate.mode():
            reuse = _reuse_passed_steps(all_steps, buildkite_group_steps)
        buildkite_group_steps, deferred_group_steps = split_deferred_steps(
            buildkite_group_steps
        )
        if reuse is not None:
            # Only what is still left out: a reused step that a running step
            # needs is back in the pipeline and runs.
            record, applied = reuse
            reuse_gate.publish(
                record,
                applied & _keys_of(deferred_group_steps),
                output_dir_path,
            )

        if batch:
            scheduled_step_keys = [
                step.key
                for group_step in buildkite_group_steps
                for step in group_step.steps
                if step.key
            ]
            per_commit_legacy = _per_commit_legacy_results(all_steps, global_config)
            attribution = main_batch.build_attribution(
                batch,
                pipeline=global_config["name"],
                scheduled_keys=scheduled_step_keys,
                selector_record=record,
                per_commit_legacy=per_commit_legacy,
                amd_keys=selector_gate.amd_keys(all_steps),
                dependencies_by_key=_dependencies_by_key(all_steps),
            )
            main_batch.write_and_upload_attribution(attribution, output_dir_path)
            main_batch.annotate_batch(
                attribution, github_repo=global_config["github_repo_name"]
            )
            if batch.get("should_advance_cursor"):
                buildkite_group_steps.append(
                    BuildkiteGroupStep(
                        group=main_batch.CURSOR_GROUP,
                        steps=[main_batch.cursor_update_step(batch)],
                    )
                )

        # A recording build ends by collecting every job's recordings.
        # Both recorders share one group, so they don't make two groups
        # with the same name.
        collect = []
        if kernrec_enabled() or kernrec_amd_enabled():
            collect += kernrec_collect_group(buildkite_group_steps).steps
        if fnrec_enabled():
            collect += fnrec_collect_group(buildkite_group_steps).steps
        one_job = one_job_annotation(buildkite_group_steps)
        if one_job:
            runtime_shard.annotate("one-job", one_job, "warning")
        coverage = shard_coverage_check_step(buildkite_group_steps)
        if coverage:
            collect.append(coverage)
        if collect:
            buildkite_group_steps.append(
                BuildkiteGroupStep(group=COLLECT_GROUP, steps=collect)
            )

        # Run pre-commit as a dedicated step in parallel with the image build.
        # Steps that depend on the image build also wait for pre-commit to pass.
        # Place it first so it shows up right after the bootstrap step.
        if global_config["pull_request"] and global_config["pull_request"] != "false":
            add_precommit_dependency(buildkite_group_steps)
            add_precommit_dependency(deferred_group_steps)
            buildkite_group_steps.insert(
                0,
                create_precommit_group_step(
                    global_config["github_repo_name"], global_config["commit"]
                ),
            )

        if images_step:
            early_keys = images_from_step(
                images_step, all_steps, os.path.dirname(self.output_file_path)
            )
        if early_keys:
            # Already in the build: a second upload of a key would fail it.
            buildkite_group_steps = _without_keys(buildkite_group_steps, early_keys)
            deferred_group_steps = _without_keys(deferred_group_steps, early_keys)

        buildkite_steps_dict = {"steps": []}
        for buildkite_group_step in buildkite_group_steps:
            buildkite_steps_dict["steps"].append(
                buildkite_group_step.dict(exclude_none=True)
            )
        if deferred_group_steps:
            # Right after pre-commit (if any), near the top of the build page.
            position = int(
                bool(buildkite_group_steps)
                and buildkite_group_steps[0].group == PRECOMMIT_GROUP
            )
            buildkite_steps_dict["steps"].insert(
                position,
                write_deferred_steps(
                    deferred_group_steps,
                    os.path.dirname(self.output_file_path),
                    group_of_step,
                ),
            )
        with open(self.output_file_path, "w") as f:
            yaml.dump(
                buildkite_steps_dict, f, sort_keys=False, default_flow_style=False
            )
        return


def _reuse_dependencies(steps: List[Step]) -> Dict[str, Optional[List[str]]]:
    """Step key -> the source_file_dependencies that decide whether it runs,
    for every key the generator emits (AMD mirrors and HAMi mirrors too)."""
    out: Dict[str, Optional[List[str]]] = {}
    for step in steps:
        key = step.key or _generate_step_key(step.label)
        out[key] = step.source_file_dependencies
        amd = (step.mirror or {}).get("amd")
        if amd:
            effective = _get_amd_mirror_effective_step(step, amd)
            out[effective.key] = effective.source_file_dependencies
    return out


def _keys_of(groups: List[BuildkiteGroupStep]) -> FrozenSet[str]:
    return frozenset(step.key for group in groups for step in group.steps if step.key)


def _reuse_passed_steps(
    all_steps: List[Step], groups: List[BuildkiteGroupStep]
) -> Tuple[dict, FrozenSet[str]]:
    """Incremental CI (reuse_gate.py): defer, when on, the steps that passed in
    the PR's previous build and that the PR's own changes since do not reach."""
    global_config = get_global_config()
    candidates = [
        step.key
        for group in groups
        for step in group.steps
        if step.key and not step.deferred
    ]
    record = reuse_gate.decide(
        global_config,
        global_config.get("pr_labels") or [],
        candidates,
        _reuse_dependencies(all_steps),
        _source_file_dependencies_match,
        _matches_run_all_patterns,
    )
    applied = (
        reuse_gate.apply(groups, record["reused"])
        if record["mode"] == "on"
        else frozenset()
    )
    return record, applied


def _skips_ci_as_empty_batch(global_config: dict) -> bool:
    """Whether an hourly main batch has no new commits since the last batch."""
    batch = global_config.get("main_batch")
    return bool(batch and batch.get("empty"))


def _skips_ci_as_docs_only(global_config: dict) -> bool:
    """Whether the build runs nothing: a doc-only change, unless RUN_ALL, a
    list of steps or an AMD nightly asks for them."""
    return (
        global_config["docs_only_disable"] == "0"
        and not global_config["run_all"]
        and global_config["only_step_keys"] is None
        and not amd_nightly(global_config)
        and is_docs_only_change(global_config["list_file_diff"])
    )


def _dependencies_by_key(steps: List[Step]) -> Dict[str, List[str]]:
    deps: Dict[str, List[str]] = {}
    for step in steps:
        key = step.key or _generate_step_key(step.label)
        deps[key] = (
            normalize_amd_depends_on(step.depends_on)
            if is_amd_gpu_device(step.device)
            else list(step.depends_on or [])
        )
        amd_mirror = (step.mirror or {}).get("amd")
        if amd_mirror:
            deps[f"amd-{key}"] = normalize_amd_depends_on(amd_mirror.get("depends_on"))
    return deps


def _commit_amd_deps(
    step: Step,
    step_key: str,
    deps: List[str],
    files: List[str],
    parent: Optional[str],
    sha: str,
) -> List[str]:
    if step.source_file_declared or step.source_file not in files:
        return deps
    redefined = changed_step_keys_between(step.source_file, parent, sha)
    if redefined is None or step_key in redefined:
        return deps
    return [d for d in deps if d != step.source_file]


def _per_commit_legacy_results(
    steps: List[Step], global_config: dict
) -> Dict[str, Dict[str, Any]]:
    """Evaluate legacy file-dependency and run-all rules per commit in a batch,
    so AMD steps and fallback/run-all builds still have per-PR attribution."""
    batch = global_config.get("main_batch")
    if not batch:
        return {}
    run_all_patterns = global_config.get("run_all_patterns")
    run_all_exclude = global_config.get("run_all_exclude_patterns")
    cuda_only_patterns = global_config.get("cuda_only_run_all_patterns")
    amd_run_all_patterns = global_config.get("amd_run_all_patterns")
    amd_run_all_exclude = global_config.get("amd_run_all_exclude_patterns")

    results: Dict[str, Dict[str, Any]] = {}
    for commit in batch.get("commits") or []:
        files = commit.get("changed_files") or []
        c_run_all = _matches_run_all_patterns(files, run_all_patterns, run_all_exclude)
        c_cuda_only = c_run_all and not _matches_run_all_patterns(
            files,
            run_all_patterns,
            (run_all_exclude or []) + (cuda_only_patterns or []),
        )
        c_amd_run_all = _matches_run_all_patterns(
            files, amd_run_all_patterns, amd_run_all_exclude
        )
        amd_reason: Optional[str] = None
        if any(path in files for path in AMD_ROCM_STACK_FILES):
            amd_reason = "ROCm stack file changed"
        elif _source_file_dependencies_match(
            AMD_NATIVE_RUNTIME_SOURCE_DEPENDENCIES, files
        ) or any(
            path.startswith(dep)
            for dep in AMD_NATIVE_RUNTIME_SOURCE_DEPENDENCIES
            for path in files
        ):
            amd_reason = "AMD native runtime script changed"
        elif c_amd_run_all:
            amd_reason = "amd_run_all_patterns matched"

        direct_keys: List[str] = []
        if files:
            parent = commit.get("parent")
            sha = commit["sha"]
            for step in steps:
                key = step.key or _generate_step_key(step.label)
                deps = step.source_file_dependencies or []
                if is_amd_device(step.device):
                    deps = _commit_amd_deps(step, key, deps, files, parent, sha)
                if not step.optional and _source_file_dependencies_match(deps, files):
                    direct_keys.append(key)
                amd = (step.mirror or {}).get("amd")
                if amd:
                    eff = _get_amd_mirror_effective_step(step, amd)
                    eff_deps = _commit_amd_deps(
                        eff,
                        f"amd-{key}",
                        eff.source_file_dependencies or [],
                        files,
                        parent,
                        sha,
                    )
                    if not eff.optional and _source_file_dependencies_match(
                        eff_deps, files
                    ):
                        direct_keys.append(f"amd-{key}")

        results[commit["sha"]] = {
            "run_all": c_run_all,
            "cuda_only_run_all": c_cuda_only,
            "amd_run_all_reason": amd_reason,
            "direct_keys": direct_keys,
        }
    return results


def _is_image_step(step: Step) -> bool:
    # The images nearly every build needs, whatever the test selector says.
    return bool(step.key) and step.key in EARLY_IMAGE_KEYS


def _images_step_key() -> Optional[str]:
    """The images step's key, when bootstrap runs beside one in a job."""
    if not os.getenv("BUILDKITE_JOB_ID"):
        return None
    return os.getenv(IMAGES_STEP_ENV_VAR) or None


def _set_meta_data(key: str, value: str) -> None:
    try:
        subprocess.run(
            ["buildkite-agent", "meta-data", "set", key, value],
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Could not set meta-data {key}: {error}")


def _get_meta_data(key: str) -> Optional[str]:
    """The build's meta-data value, or None when it is not set (or the agent
    cannot be asked)."""
    try:
        exists = subprocess.run(
            ["buildkite-agent", "meta-data", "exists", key], check=False, timeout=60
        )
        if exists.returncode != 0:
            return None
        result = subprocess.run(
            ["buildkite-agent", "meta-data", "get", key],
            check=False,
            timeout=60,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _step_outcome(step_key: str) -> str:
    """The step's outcome ("passed", "hard_failed", ...), or "" while it has
    none or when the agent cannot tell."""
    try:
        result = subprocess.run(
            ["buildkite-agent", "step", "get", "outcome", "--step", step_key],
            check=False,
            timeout=60,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _keys_from_meta_data(value: str) -> FrozenSet[str]:
    return frozenset(key for key in value.split(",") if key)


def images_from_step(
    step_key: str, steps: List[Step], output_dir: str
) -> FrozenSet[str]:
    """The image keys the images step uploaded, for bootstrap to leave out of
    its pipeline. Waits for the step to record them. If it finishes without
    recording, or has not by IMAGES_STEP_TIMEOUT_SECONDS, bootstrap uploads
    the images itself (a later upload of the same keys by the images step is
    then rejected, which fails only that step's upload); if that upload fails
    because the images step got there first, its record says so."""
    waited = 0.0
    while True:
        value = _get_meta_data(EARLY_IMAGES_META_KEY)
        if value is not None:
            keys = _keys_from_meta_data(value)
            print(
                f"The images step uploaded: {', '.join(sorted(keys))}"
                if keys
                else "The images step uploaded no images; they go up with the pipeline"
            )
            return keys
        if _step_outcome(step_key) or waited >= IMAGES_STEP_TIMEOUT_SECONDS:
            break
        time.sleep(IMAGES_STEP_POLL_SECONDS)
        waited += IMAGES_STEP_POLL_SECONDS
    print(f"No record from the images step {step_key}: uploading the images here")
    keys = upload_image_steps_early(steps, output_dir)
    if keys:
        return keys
    value = _get_meta_data(EARLY_IMAGES_META_KEY)
    return _keys_from_meta_data(value) if value is not None else frozenset()


def upload_image_steps_early(steps: List[Step], output_dir: str) -> FrozenSet[str]:
    """Upload the early image builds (EARLY_IMAGE_KEYS) before the rest of the
    pipeline is generated, and return their keys.

    The test selector takes minutes per build, and the image builds wait for
    the pipeline upload that follows it although they never depend on its
    answer. Uploaded here, they start that much sooner; `generate` leaves
    them out of the final pipeline. Returns no keys, so everything goes up
    together as before, when the upload fails or does not apply.
    """
    global_config = get_global_config()
    if (
        os.getenv(EARLY_IMAGE_UPLOAD_ENV_VAR) == "0"
        or not os.getenv("BUILDKITE_JOB_ID")
        or global_config["only_step_keys"] is not None
        # Its run keys leave out the CUDA image; the images step never learns them.
        or amd_nightly(global_config)
    ):
        return frozenset()
    early = [copy.deepcopy(step) for step in steps if _is_image_step(step)]
    # Only steps whose prerequisites go up with them.
    while True:
        keys = {step.key for step in early}
        kept = [s for s in early if all(d in keys for d in s.depends_on or [])]
        if len(kept) == len(early):
            break
        early = kept
    if not early:
        return frozenset()
    groups, _ = split_deferred_steps(
        convert_group_step_to_buildkite_step(group_steps(early))
    )
    keys = frozenset(step.key for group in groups for step in group.steps)
    if not keys:
        return frozenset()
    path = os.path.join(output_dir, EARLY_IMAGE_PIPELINE_FILE)
    with open(path, "w") as f:
        yaml.dump(
            {"steps": [group.dict(exclude_none=True) for group in groups]},
            f,
            sort_keys=False,
            default_flow_style=False,
        )
    try:
        result = subprocess.run(
            ["buildkite-agent", "pipeline", "upload", path], check=False, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Early image upload failed, uploading with the pipeline: {error}")
        return frozenset()
    if result.returncode != 0:
        print("Early image upload failed, uploading with the pipeline")
        return frozenset()
    print(f"Uploaded the image builds early: {', '.join(sorted(keys))}")
    return keys


def _without_keys(
    groups: List[BuildkiteGroupStep], keys: FrozenSet[str]
) -> List[BuildkiteGroupStep]:
    kept = []
    for group in groups:
        steps = [step for step in group.steps if step.key not in keys]
        if len(steps) == len(group.steps):
            kept.append(group)
        elif steps:
            kept.append(group.model_copy(update={"steps": steps}))
    return kept


def write_deferred_steps(
    deferred_group_steps: List[BuildkiteGroupStep],
    output_dir: str,
    group_of_step: Optional[Dict[str, str]] = None,
) -> dict:
    """Save the steps left out of the pipeline for the "Run more jobs" input
    step, and return its group.

    The input step shows one checkbox list per group. AMD steps all share one
    group of a few hundred, so each is listed under its NVIDIA step's group
    instead ("AMD - Kernels"), after the NVIDIA lists. `group_of_step` maps
    every generated step key to its group, to find that.

    They go up as artifacts of this job, with the script that uploads the
    picked ones, so that job runs exactly what was generated here.
    """
    artifact_dir = os.path.relpath(os.path.join(output_dir, unblock_jobs.DEFERRED_DIR))
    os.makedirs(artifact_dir, exist_ok=True)
    source_job = os.getenv("BUILDKITE_JOB_ID") or "bootstrap"
    queue = AgentQueue.SMALL_CPU_PREMERGE.value
    group_of_step = group_of_step or {}
    entries = []
    amd_entries = []
    for group_step in deferred_group_steps:
        for step in group_step.steps:
            entry = {"group": group_step.group, "step": step.dict(exclude_none=True)}
            if group_step.group == AMD_GROUP:
                parent = step.key[len("amd-") :] if step.key.startswith("amd-") else ""
                entry["list"] = f"AMD - {group_of_step.get(parent, 'Other')}"
                amd_entries.append(entry)
            else:
                entries.append(entry)
    entries += sorted(amd_entries, key=lambda entry: entry["list"])
    with open(os.path.join(artifact_dir, unblock_jobs.DEFERRED_FILE), "w") as f:
        json.dump({"source_job": source_job, "queue": queue, "steps": entries}, f)
    shutil.copyfile(
        unblock_jobs.__file__, os.path.join(artifact_dir, unblock_jobs.SCRIPT_FILE)
    )
    if os.getenv("BUILDKITE_JOB_ID"):
        # Without these the input step has nothing to upload, so fail loudly.
        subprocess.run(
            ["buildkite-agent", "artifact", "upload", f"{artifact_dir}/*"],
            check=True,
        )
    return unblock_jobs.more_jobs_group(entries, 1, artifact_dir, source_job, queue)


def _legacy_keys(steps: List[Step], diff: List[str]) -> List[str]:
    """The keys today's rules run, AMD mirrors included, decided the way
    convert_group_step_to_buildkite_step decides them."""
    keys = []
    for step in steps:
        if _step_should_run(step, diff):
            keys.append(step.key)
        amd = (step.mirror or {}).get("amd")
        if amd and _step_should_run(_get_amd_mirror_effective_step(step, amd), diff):
            keys.append(f"amd-{step.key}")
    return keys


# How selector_gate records the selector declining because it cannot narrow
# the diff at all ("run-all: fail-open: <file> is unclaimed ...").
RUN_ALL_DECLINE = "selector declined: run-all:"


def _amd_fail_open_reason(global_config: dict) -> Optional[str]:
    """Why AMD steps keep today's fail-open rules even when
    VLLM_CI_SELECTOR_AMD=on, while CUDA steps stay selected."""
    if global_config.get("platform") == Platform.CUDA:
        return "CUDA-only build"
    diff = global_config.get("list_file_diff") or []
    if any(path in diff for path in AMD_ROCM_STACK_FILES):
        return "ROCm stack file changed (runs every AMD step, optional included)"
    if _source_file_dependencies_match(
        AMD_NATIVE_RUNTIME_SOURCE_DEPENDENCIES, diff
    ) or any(
        path.startswith(dep)
        for dep in AMD_NATIVE_RUNTIME_SOURCE_DEPENDENCIES
        for path in diff
    ):
        return "AMD native runtime script changed (runs every native AMD GPU step)"
    if global_config.get("amd_run_all"):
        return "amd_run_all_patterns matched (runs every non-optional AMD step)"
    return None


def _selector_decision(steps: List[Step]) -> Optional[dict]:
    """Ask the test selector for this build's steps (selector_gate.py).

    In "on" mode a usable answer replaces the source_file_dependencies rules
    through `selector_step_keys`, which `generate` expands with each step's
    prerequisites. Unlike `only_step_keys` it removes no step from the
    pipeline: the ones it leaves out are deferred into "Run more jobs".
    AMD steps, native and mirrored, follow `VLLM_CI_SELECTOR_AMD`: in the
    default "shadow" mode (or "off", or when an AMD fail-open guardrail fires)
    they keep the source_file_dependencies rules; in "on" mode the selector
    chooses them too.
    Returns the decision record, or None when the gate is off. Never raises:
    a broken gate leaves today's rules in place.
    """
    gate = selector_gate.mode()
    if not gate:
        return None
    amd_gate = selector_gate.amd_mode()
    global_config = get_global_config()
    try:
        for step in steps:
            if not step.key:
                step.key = _generate_step_key(step.label)
        diff = global_config["list_file_diff"]
        legacy = _legacy_keys(steps, diff)
        record = selector_gate.decide(global_config, legacy)
        keys = record["selector_keys"]
        declined = record.get("fallback") or ""
        platform = global_config.get("platform")
        amd = selector_gate.amd_keys(steps)
        amd_fail_open = (
            _amd_fail_open_reason(global_config) if amd_gate == "on" else None
        )
        apply_amd = gate == "on" and amd_gate == "on" and amd_fail_open is None
        if amd_fail_open is not None:
            record["amd_fallback"] = amd_fail_open
        if not keys and declined.startswith(RUN_ALL_DECLINE) and gate == "on":
            # The selector's own fail-open: it cannot narrow this diff, so
            # every step runs, as a run_all_patterns match would. Falling back
            # to today's rules instead ran only what the hand-written lists
            # name: vllm/ci #96609 ran 145 of ~360 steps on an unclaimed file.
            # Optional steps stay optional; AMD joins when VLLM_CI_SELECTOR_AMD
            # is on (unless an AMD fail-open guardrail kept AMD on today's
            # rules, e.g. ROCm stack files which also run optional AMD steps).
            non_optional = selector_gate.known_keys(
                steps
            ) - selector_gate.optional_keys(steps)
            if apply_amd:
                keys = sorted(
                    non_optional & amd if platform == Platform.AMD else non_optional
                )
                record["selector_amd_keys"] = sorted(set(keys) & amd)
                record["selector_amd_left_to_todays_rules"] = []
                record["amd_applied"] = True
                global_config["selector_amd_applied"] = True
            elif platform == Platform.AMD:
                record["fallback"] = amd_fail_open or declined
                global_config["selector_amd_applied"] = False
                return record
            else:
                keys = sorted(non_optional - amd)
                global_config["selector_amd_applied"] = False
            record["selector_run_all"] = declined[len(RUN_ALL_DECLINE) :].strip()
            record["selector_keys"] = keys
            record["fallback"] = None
            global_config["selector_step_keys"] = frozenset(keys)
            record["applied"] = True
            return record
        if keys:
            # Steps whose own definition the diff changed or added run, even
            # optional ones: the change is to them, and otherwise it would go
            # untested until the nightly (vllm#61832 added automatic_shard to
            # three nightly-only steps).
            changed = set((record.get("selector") or {}).get("changed_keys") or ())
            changed &= selector_gate.known_keys(steps)
            record["selector_changed_steps"] = sorted(changed)
            # Every other optional (nightly / manual) step stays optional, as
            # on any PR build today.
            optional = selector_gate.optional_keys(steps) - changed
            record["selector_optional_dropped"] = sorted(set(keys) & optional)
            keys = sorted((set(keys) | changed) - optional)
            amd_selected = sorted(set(keys) & amd)
            record["selector_amd_keys"] = amd_selected
            unknown = sorted(set(keys) - selector_gate.known_keys(steps))
            if apply_amd:
                record["selector_amd_left_to_todays_rules"] = []
                if platform == Platform.AMD:
                    keys = amd_selected
            else:
                # AMD steps keep today's rules; the selector decides the rest.
                record["selector_amd_left_to_todays_rules"] = amd_selected
                keys = sorted(set(keys) - amd)
            record["selector_keys"] = keys
            if unknown:
                record["fallback"] = "selector named unknown step key(s): " + ", ".join(
                    unknown[:20]
                )
            elif platform == Platform.AMD and not apply_amd:
                record["fallback"] = amd_fail_open or "AMD selection is not on"
            elif gate == "on":
                global_config["selector_step_keys"] = frozenset(keys)
                global_config["selector_amd_applied"] = apply_amd
                record["applied"] = True
                record["amd_applied"] = apply_amd
        return record
    except Exception as error:  # noqa: BLE001 - the gate never breaks a build
        print(f"ci-selector gate failed, keeping today's rules: {error}")
        global_config["selector_step_keys"] = None
        global_config["selector_amd_applied"] = False
        record = selector_gate.base_record(global_config, gate)
        record["fallback"] = f"gate error: {type(error).__name__}: {error}"[:2000]
        return record


def select_steps_and_dependencies(
    steps: List[Step],
    requested_step_keys: Optional[FrozenSet[str]],
    platform: Optional[Platform] = None,
    *,
    include_hami_mirrors: bool = False,
) -> Tuple[List[Step], Optional[FrozenSet[str]]]:
    if requested_step_keys is None:
        return steps, None

    steps_by_key = {}
    dependencies_by_key = {}
    off_platform_keys = set()
    for step in steps:
        # Steps without an explicit key are uploaded with a label-derived key
        # (see convert_group_step_to_buildkite_step), so retry builds reference
        # them by that generated key.
        if not step.key:
            step.key = _generate_step_key(step.label)
        if step.key in steps_by_key:
            raise ValueError(f"Duplicate CI step key: {step.key}")
        steps_by_key[step.key] = step
        # Use the depends_on that gets uploaded, not the YAML's: for an AMD GPU
        # job, amd.py swaps image-build for image-build-amd, adding it if absent.
        dependencies_by_key[step.key] = (
            normalize_amd_depends_on(step.depends_on)
            if is_amd_gpu_device(step.device)
            else step.depends_on or []
        )
        if not runs_on(platform, step.device):
            off_platform_keys.add(step.key)

        # AMD mirrors are uploaded as generated `amd-<key>` steps, so retry
        # builds reference them by that key too.
        amd_mirror = (step.mirror or {}).get("amd")
        if amd_mirror:
            mirror_key = f"amd-{step.key}"
            if mirror_key in steps_by_key:
                raise ValueError(f"Duplicate CI step key: {mirror_key}")
            steps_by_key[mirror_key] = step
            dependencies_by_key[mirror_key] = normalize_amd_depends_on(
                amd_mirror.get("depends_on")
            )
            if not runs_on(platform, amd_mirror.get("device")):
                off_platform_keys.add(mirror_key)

    missing = requested_step_keys - steps_by_key.keys()
    if missing:
        raise ValueError("Unknown CI step key(s): " + ", ".join(sorted(missing)))

    requested_off_platform_keys = requested_step_keys & off_platform_keys
    if requested_off_platform_keys:
        raise ValueError(
            f"CI step key(s) requested, but this build runs only {platform.value} "
            "steps: " + ", ".join(sorted(requested_off_platform_keys))
        )

    selected_step_keys = set(requested_step_keys)
    pending = list(requested_step_keys)
    while pending:
        step_key = pending.pop()
        for dependency in dependencies_by_key[step_key]:
            if dependency not in steps_by_key:
                raise ValueError(
                    f"CI step {step_key} depends on unknown step {dependency}."
                )
            if dependency not in selected_step_keys:
                selected_step_keys.add(dependency)
                pending.append(dependency)

    # The selector knows the source keys. Mirrors have the same prerequisites.
    # Explicit retry builds must still be able to run either job on its own.
    if include_hami_mirrors:
        selected_step_keys.update(
            step.key
            for step in steps
            if isinstance(step, HamiMirrorStep)
            and step.source_key in selected_step_keys
        )

    selected = [
        step
        for step in steps
        if step.key in selected_step_keys or f"amd-{step.key}" in selected_step_keys
    ]
    return selected, frozenset(selected_step_keys)


def aiter_nightly_step_keys(steps: List[Step]) -> FrozenSet[str]:
    """The steps an AMD nightly runs: the AMD build steps and the AMD GPU jobs,
    in the AITER nightly only on gfx942/gfx950."""
    tot = get_global_config()["rocm_tot"] == "1"
    runs_in = is_amd_device if tot else runs_in_aiter_nightly
    nightly_keys = set()
    for step in steps:
        key = step.key or _generate_step_key(step.label)
        if runs_in(step.device):
            nightly_keys.add(key)
        # An AMD GPU job is not mirrored; mirrors come from other steps.
        amd_mirror = (step.mirror or {}).get("amd")
        if (
            amd_mirror
            and not is_amd_gpu_device(step.device)
            and runs_in(amd_mirror.get("device"))
        ):
            nightly_keys.add(f"amd-{key}")
    return frozenset(nightly_keys)


def check_runs_in_aiter_nightly(
    steps: List[Step], run_keys: FrozenSet[str], nightly_keys: FrozenSet[str]
) -> None:
    """Raises ValueError if `run_keys`, or their prerequisites, include a step
    outside `nightly_keys`."""
    _, needed_keys = select_steps_and_dependencies(steps, run_keys)
    non_nightly_keys = needed_keys - nightly_keys
    if non_nightly_keys:
        raise ValueError(
            "The AMD nightly runs only the AMD build steps and its AMD GPU jobs, "
            "but needs: " + ", ".join(sorted(non_nightly_keys))
        )


def is_docs_only_change(list_file_diff: List[str]) -> bool:
    if len(list_file_diff) == 0:
        return False
    for file_path in list_file_diff:
        if not file_path:
            continue
        # recipes/ holds model recipes: only a GitHub workflow reads them.
        if file_path.startswith(("docs/", "recipes/")):
            continue
        if file_path.endswith(".md"):
            continue
        if file_path == "mkdocs.yaml":
            continue
        return False
    return True

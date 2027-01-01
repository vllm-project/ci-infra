import json
import os
import re
from typing import Any, Dict, FrozenSet, List, Optional, TypedDict

import yaml

from constants import Platform
import main_batch
from utils_lib.git_utils import get_merge_base_commit, get_list_file_diff, get_pr_labels


ONLY_STEP_KEYS_ENV_VAR = "VLLM_CI_ONLY_STEP_KEYS"
PLATFORM_ENV_VAR = "VLLM_CI_PLATFORM"
STEP_KEY_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


# ROCm modules keep the AMD pipeline's own selection rules.
KERNEL_MODULE = re.compile(r"cmake/kernels/(?:common|cuda/[\w-]+)\.cmake$")


class GlobalConfig(TypedDict):
    name: str
    github_repo_name: str
    job_dirs: List[str]
    registries: str
    repositories: Dict[str, str]
    branch: str
    commit: str
    pull_request: Optional[str] = None
    run_all_patterns: Optional[List[str]] = None
    run_all_exclude_patterns: Optional[List[str]] = None
    cuda_only_run_all_patterns: Optional[List[str]] = None
    nightly: Optional[str] = "0"
    torch_nightly: Optional[str] = "0"
    # The PyTorch index the torch_nightly lane installs from: "nightly", or "test"
    # for the release candidates.
    torch_channel: Optional[str] = "nightly"
    aiter_nightly: Optional[str] = "0"
    rocm_tot: Optional[str] = "0"
    run_all: bool = False
    select_kernel_modules: bool = False
    # run_all comes only from cuda_only_run_all_patterns files: AMD steps skip it.
    cuda_only_run_all: bool = False
    # Like run_all, but runs only the AMD steps. For files that do not trigger
    # run_all but still need all of AMD, e.g. docker/Dockerfile.rocm_base.
    # Has its own excludes; run_all_exclude_patterns does not apply.
    amd_run_all_patterns: Optional[List[str]] = None
    amd_run_all_exclude_patterns: Optional[List[str]] = None
    amd_run_all: bool = False
    docs_only_disable: Optional[str] = "0"
    merge_base_commit: Optional[str] = None
    fail_fast: bool = False
    only_step_keys: Optional[FrozenSet[str]] = None
    platform: Optional[Platform] = None
    automatic_shard_default: bool = False
    main_batch: Optional[Dict[str, Any]] = None


config = None


def init_global_config(pipeline_config_path: str):
    global config
    if config:
        return
    pipeline_config = yaml.safe_load(open(pipeline_config_path, "r"))
    _validate_pipeline_config(pipeline_config)

    if "github_repo_name" not in pipeline_config:
        pipeline_config["github_repo_name"] = "vllm-project/vllm"

    branch = os.getenv("BUILDKITE_BRANCH")
    if branch:
        # Fork PRs arrive as "owner:branch" (e.g. "octocat:my-feature"), so the
        # colon must be allowed. It is not a shell metacharacter, so permitting
        # it does not reintroduce command-injection risk.
        if not re.match(r"^[a-zA-Z0-9._/:-]+$", branch):
            raise ValueError(
                f"Invalid branch name: {branch}. Contains disallowed characters."
            )
    pull_request = os.getenv("BUILDKITE_PULL_REQUEST")
    commit = os.getenv("BUILDKITE_COMMIT")
    nightly = os.getenv("NIGHTLY", "0")
    torch_nightly = os.getenv("TORCH_NIGHTLY", "0")
    torch_channel = _parse_torch_channel(os.getenv("TORCH_CHANNEL"))
    aiter_nightly = os.getenv("AITER_NIGHTLY", "0")
    rocm_tot = os.getenv("ROCM_TOT", "0")
    only_step_keys = _parse_only_step_keys(os.getenv(ONLY_STEP_KEYS_ENV_VAR))

    batch_info = None
    if main_batch.is_active(
        branch=branch,
        pull_request=pull_request,
        run_all_env=os.getenv("RUN_ALL") == "1",
        nightly=nightly,
        torch_nightly=torch_nightly,
        aiter_nightly=aiter_nightly,
        rocm_tot=rocm_tot,
        only_step_keys=only_step_keys,
    ):
        batch_info = main_batch.resolve_batch(commit)
        merge_base_commit = batch_info["base_commit"]
        list_file_diff = list(batch_info["changed_files"])
        if not commit:
            commit = batch_info["head_commit"]
    else:
        merge_base_commit = get_merge_base_commit()
        list_file_diff = get_list_file_diff(branch, merge_base_commit)
    pr_labels = get_pr_labels(pull_request, pipeline_config["github_repo_name"])

    run_all_patterns = pipeline_config.get("run_all_patterns", None)
    run_all_exclude_patterns = pipeline_config.get("run_all_exclude_patterns", None)
    cuda_only_run_all_patterns = pipeline_config.get("cuda_only_run_all_patterns", None)
    run_all = _should_run_all(
        pr_labels, list_file_diff, run_all_patterns, run_all_exclude_patterns
    ) or bool(batch_info and batch_info.get("overflow_run_all"))

    # Keep run_all intact for legacy scheduling, including selector failures.
    # Only an ordinary path match can be delegated, never a forced full run.
    select_kernel_modules = (
        run_all
        and pipeline_config["name"] == "vllm_ci"
        and not batch_info
        and not _should_run_all(
            pr_labels,
            list_file_diff,
            run_all_patterns,
            (run_all_exclude_patterns or []) + [KERNEL_MODULE.pattern],
        )
    )

    config = GlobalConfig(
        name=pipeline_config["name"],
        github_repo_name=pipeline_config["github_repo_name"],
        job_dirs=pipeline_config["job_dirs"],
        registries=pipeline_config["registries"],
        repositories=pipeline_config["repositories"],
        branch=branch,
        commit=commit,
        pull_request=pull_request,
        docs_only_disable=os.getenv("DOCS_ONLY_DISABLE", "0"),
        run_all_patterns=run_all_patterns,
        run_all_exclude_patterns=run_all_exclude_patterns,
        cuda_only_run_all_patterns=cuda_only_run_all_patterns,
        nightly=nightly,
        torch_nightly=torch_nightly,
        torch_channel=torch_channel,
        aiter_nightly=aiter_nightly,
        rocm_tot=rocm_tot,
        run_all=run_all,
        select_kernel_modules=select_kernel_modules,
        cuda_only_run_all=run_all
        and not bool(batch_info and batch_info.get("overflow_run_all"))
        and not _should_run_all(
            pr_labels,
            list_file_diff,
            run_all_patterns,
            (run_all_exclude_patterns or []) + (cuda_only_run_all_patterns or []),
        ),
        amd_run_all_patterns=pipeline_config.get("amd_run_all_patterns", None),
        amd_run_all_exclude_patterns=pipeline_config.get(
            "amd_run_all_exclude_patterns", None
        ),
        amd_run_all=_matches_run_all_patterns(
            list_file_diff,
            pipeline_config.get("amd_run_all_patterns", None),
            pipeline_config.get("amd_run_all_exclude_patterns", None),
        ),
        merge_base_commit=merge_base_commit,
        list_file_diff=list_file_diff,
        fail_fast=_should_fail_fast(pr_labels),
        only_step_keys=only_step_keys,
        platform=_parse_platform(os.getenv(PLATFORM_ENV_VAR), torch_nightly == "1"),
        # In the checkout's config, not a default here: release branches run
        # this generator on their own older steps, which never opted in.
        automatic_shard_default=bool(pipeline_config.get("automatic_shard_default")),
        main_batch=batch_info,
    )
    if "ready-run-all-tests" in pr_labels:
        config["run_all"] = True
        config["nightly"] = "1"
    print("Config:\n")
    for key, value in config.items():
        print(f"{key}: {value}\n")


def get_global_config():
    global config
    if not config:
        raise ValueError("Global config not initialized")
    return config


def _parse_only_step_keys(value: Optional[str]) -> Optional[FrozenSet[str]]:
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError(
            f"{ONLY_STEP_KEYS_ENV_VAR} must be a JSON array of step keys."
        ) from error
    if not isinstance(parsed, list) or not parsed:
        raise ValueError(f"{ONLY_STEP_KEYS_ENV_VAR} must be a non-empty JSON array.")
    if any(
        not isinstance(key, str) or not STEP_KEY_PATTERN.fullmatch(key)
        for key in parsed
    ):
        raise ValueError(f"{ONLY_STEP_KEYS_ENV_VAR} contains an invalid step key.")
    if len(set(parsed)) != len(parsed):
        raise ValueError(f"{ONLY_STEP_KEYS_ENV_VAR} contains duplicate step keys.")
    return frozenset(parsed)


TORCH_CHANNELS = ("nightly", "test")


def _parse_torch_channel(value: Optional[str]) -> str:
    channel = (value or "nightly").strip().lower()
    if channel not in TORCH_CHANNELS:
        raise ValueError(
            f"Invalid TORCH_CHANNEL: {value!r}. Expected one of {', '.join(TORCH_CHANNELS)}."
        )
    return channel


def _parse_platform(value: Optional[str], torch_nightly: bool) -> Optional[Platform]:
    platform = None
    if value and value.strip():
        try:
            platform = Platform(value.strip().lower())
        except ValueError as error:
            raise ValueError(
                f"{PLATFORM_ENV_VAR} must be one of: "
                + ", ".join(p.value for p in Platform)
            ) from error
    if torch_nightly:
        # Torch nightly validates the CUDA torch build. ROCm pins its own torch
        # and gains nothing from it.
        if platform not in (None, Platform.CUDA):
            raise ValueError(
                f"TORCH_NIGHTLY runs only CUDA jobs, so "
                f"{PLATFORM_ENV_VAR}={platform.value} cannot be combined with it."
            )
        return Platform.CUDA
    return platform


def _validate_pipeline_config(pipeline_config: Dict):
    if not pipeline_config["name"]:
        raise ValueError("Pipeline name is required")
    if not pipeline_config["job_dirs"]:
        raise ValueError("Job directories are required")
    if not pipeline_config["registries"]:
        raise ValueError("Registries are required")
    if not pipeline_config["repositories"]:
        raise ValueError("Repositories are required")
    if "github_repo_name" in pipeline_config:
        repo_name = pipeline_config["github_repo_name"]
        if not re.match(r"^vllm-project/[a-zA-Z0-9._-]+$", repo_name):
            raise ValueError(
                f"Invalid github_repo_name: {repo_name}. Must be in format vllm-project/repo_name"
            )
    for job_dir in pipeline_config["job_dirs"]:
        if not os.path.exists(job_dir):
            raise ValueError(f"Job directory not found: {job_dir}")


def _should_run_all(
    pr_labels: List[str],
    list_file_diff: List[str],
    run_all_patterns: List[str],
    run_all_exclude_patterns: List[str],
) -> bool:
    """Determine if the pipeline should run all tests."""
    if os.getenv("RUN_ALL") == "1":
        return True
    if os.getenv("TORCH_NIGHTLY") == "1":
        # A full torch-nightly run also runs the full suite on the pinned torch.
        return True
    if "ready-run-all-tests" in pr_labels:
        return True
    return _matches_run_all_patterns(
        list_file_diff, run_all_patterns, run_all_exclude_patterns
    )


def _matches_run_all_patterns(
    list_file_diff: List[str],
    run_all_patterns: Optional[List[str]],
    run_all_exclude_patterns: Optional[List[str]],
) -> bool:
    """Whether a changed file matches a pattern and none of the excludes."""
    run_all_patterns = run_all_patterns or []
    run_all_exclude_patterns = run_all_exclude_patterns or []
    for file in list_file_diff:
        pattern_matched = False
        for pattern in run_all_patterns:
            if re.match(pattern, file):
                pattern_matched = True
                break
        if pattern_matched:
            match_ignore = False
            for exclude_pattern in run_all_exclude_patterns:
                if re.match(exclude_pattern, file):
                    match_ignore = True
                    break
            if not match_ignore:
                return True
    return False


def _should_fail_fast(pr_labels: List[str]) -> bool:
    if "ci-no-fail-fast" in pr_labels:
        return False
    return True

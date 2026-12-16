"""Reuse a PR's passed steps from its previous build (incremental CI).

A follow-up `/ci run` on a pull request usually changes little of the PR
itself: most of what differs from the previous build is main, merged in. A
step that passed in the PR's previous build, and that none of the PR's own
changes since then can reach, is left out of this build and listed as reused
from that build. Everything else runs as usual. A reused step stays in "Run
more jobs", so anyone can still run it here.

  VLLM_CI_REUSE   "shadow" (default), "on", or "off"
    shadow  work out what would be reused, annotate and record it; run
            everything as before
    on      leave the reused steps out of the pipeline (deferred)
    off     do nothing

Which steps are reusable:
  - the step passed in the previous build: every job of it, none soft-failed,
    retries allowed (the last attempt counts); or that build reused it, in
    which case the source build carries over;
  - no file the PR itself changed since the previous build (files only main
    changed drop out) matches the step's source_file_dependencies;
  - none of those files is a run-all or infrastructure file (INFRA_PREFIXES,
    run_all_patterns, amd_run_all_patterns): then nothing is reused;
  - the step has dependency rules at all: a step without them is reused only
    when the PR changed nothing since the previous build.

Nothing is reused on non-PR, nightly, run-all, AMD/AITER nightly,
VLLM_CI_ONLY_STEP_KEYS builds, with the PR label `ci-no-reuse`, or when the
previous build, its commit or the Buildkite API cannot be read. Any failure
means no reuse: this gate never fails a build.

Each build that reuses records `vllm-ci-reused` build meta-data, a JSON map of
step key -> {"build": number, "url": job url}, so the next build can carry the
source over, and annotates the build with the list.
"""

import json
import os
import subprocess
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set

import requests
from amd import AMD_ROCM_STACK_FILES

REUSE_ENV_VAR = "VLLM_CI_REUSE"
TOKEN_ENV_VAR = "VLLM_CI_REUSE_BUILDKITE_TOKEN"
TOKEN_SECRET = "VLLM_CI_REUSE_BUILDKITE_TOKEN"
NO_REUSE_LABEL = "ci-no-reuse"
META_DATA_KEY = "vllm-ci-reused"
ANNOTATION_CONTEXT = "ci-reuse"
API = "https://api.buildkite.com/v2/organizations/{org}/pipelines/{pipeline}/builds"
API_TIMEOUT_SECONDS = 30
GIT_TIMEOUT_SECONDS = 300
# How many of the branch's latest builds to look through for the PR's previous one.
BUILDS_PER_PAGE = 20
# A change here can change any job: how it is built, run or what it installs.
# `.buildkite/` covers step definitions and CI scripts alike.
INFRA_PREFIXES = (
    ".buildkite/",
    "docker/",
    "requirements/",
    "setup.py",
    "pyproject.toml",
    "CMakeLists.txt",
    "cmake/",
    "csrc/",
    "rust/",
    "Cargo.toml",
    "Cargo.lock",
)
# Steps that are prerequisites, not tests: they always run.
NEVER_REUSED_PREFIXES = ("image-build", "bootstrap", "pre-commit")


def mode() -> str:
    """ "shadow" (the default), "on", or "" for off. An unknown value reads as
    shadow, so a typo can neither switch reuse on nor hide it."""
    value = (os.getenv(REUSE_ENV_VAR) or "shadow").strip().lower()
    if value == "off":
        return ""
    return "on" if value == "on" else "shadow"


def skip_reason(
    global_config: Dict[str, Any], pr_labels: Iterable[str]
) -> Optional[str]:
    """Why this build reuses nothing, before looking at any other build."""
    pull_request = global_config.get("pull_request")
    if not pull_request or pull_request == "false":
        return "not a pull request build"
    if NO_REUSE_LABEL in set(pr_labels):
        return f"PR label {NO_REUSE_LABEL}"
    for flag in ("nightly", "torch_nightly", "aiter_nightly", "rocm_tot"):
        if global_config.get(flag) == "1":
            return f"{flag} build"
    if global_config.get("run_all"):
        return "run-all build"
    if global_config.get("only_step_keys") is not None:
        return "steps named explicitly by VLLM_CI_ONLY_STEP_KEYS"
    return None


# ---------------------------------------------------------------- previous build


def previous_build(
    builds: List[Dict[str, Any]], pull_request: str, current_number: int
) -> Optional[Dict[str, Any]]:
    """The PR's newest build before this one, from a branch's build list."""
    earlier = [
        b
        for b in builds
        if str((b.get("pull_request") or {}).get("id")) == str(pull_request)
        and isinstance(b.get("number"), int)
        and b["number"] < current_number
        and b.get("commit")
    ]
    return max(earlier, key=lambda b: b["number"]) if earlier else None


def passed_steps(build: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Step key -> {"build", "url"} for each step that passed in `build`, plus
    the steps that build itself reused (their source carries over).

    A step passed when each of its jobs' last attempt passed and none soft
    failed, and every parallel job is there."""
    number = build.get("number")
    jobs: Dict[str, List[Dict[str, Any]]] = {}
    for job in build.get("jobs") or []:
        key = job.get("step_key")
        if job.get("type") != "script" or not key or job.get("retried"):
            continue
        jobs.setdefault(key, []).append(job)
    out: Dict[str, Dict[str, Any]] = {}
    for key, step_jobs in jobs.items():
        total = step_jobs[0].get("parallel_group_total") or 1
        if len(step_jobs) != total:
            continue
        if all(
            j.get("state") == "passed" and not j.get("soft_failed") for j in step_jobs
        ):
            out[key] = {"build": number, "url": step_jobs[0].get("web_url")}
    inherited = _inherited(build)
    for key, source in inherited.items():
        # Reused there means it did not run there.
        if key not in jobs:
            out[key] = source
    return out


def _inherited(build: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    raw = (build.get("meta_data") or {}).get(META_DATA_KEY)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        k: v
        for k, v in data.items()
        if isinstance(k, str)
        and isinstance(v, dict)
        and isinstance(v.get("build"), int)
    }


# ---------------------------------------------------------------- what changed


def pr_own_files(
    run_git: Callable[[List[str]], str], prev: str, cur: str, main_ref: str
) -> List[str]:
    """Files the PR itself changed between two of its heads. A file only main
    changed (merged in since) drops out; a file both changed stays."""
    if prev == cur:
        return []

    def names(a: str, b: str) -> Set[str]:
        out = run_git(["diff", "--name-only", "--no-renames", a, b])
        return {line for line in out.splitlines() if line.strip()}

    base_prev = run_git(["merge-base", main_ref, prev]).strip()
    base_cur = run_git(["merge-base", main_ref, cur]).strip()
    between = names(prev, cur)
    if base_prev == base_cur:
        return sorted(between)
    return sorted(between & (names(base_prev, prev) | names(base_cur, cur)))


def _git(args: List[str]) -> str:
    return subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
    ).stdout


def ensure_commit(sha: str, run_git: Callable[[List[str]], str] = _git) -> None:
    """Fetch the previous build's commit unless the checkout has it."""
    try:
        run_git(["cat-file", "-e", f"{sha}^{{commit}}"])
        return
    except subprocess.CalledProcessError:
        pass
    run_git(["fetch", "--no-tags", "origin", sha])


# ---------------------------------------------------------------- decision


def run_all_reason(
    files: List[str], global_config: Dict[str, Any], matches: Callable[..., bool]
) -> Optional[str]:
    """Why these PR-own files allow no reuse at all, or None."""
    # The ROCm stack files rebuild the image every AMD step runs in.
    infra = [
        f for f in files if f.startswith(INFRA_PREFIXES) or f in AMD_ROCM_STACK_FILES
    ]
    if infra:
        return f"infrastructure file changed: {infra[0]}"
    if matches(
        files,
        global_config.get("run_all_patterns"),
        global_config.get("run_all_exclude_patterns"),
    ):
        return "a run_all_patterns file changed"
    if matches(
        files,
        global_config.get("amd_run_all_patterns"),
        global_config.get("amd_run_all_exclude_patterns"),
    ):
        return "an amd_run_all_patterns file changed"
    return None


def reusable(
    candidates: Iterable[str],
    dependencies: Dict[str, Optional[List[str]]],
    passed: Dict[str, Dict[str, Any]],
    files: List[str],
    deps_match: Callable[[Optional[List[str]], List[str]], bool],
) -> Dict[str, Dict[str, Any]]:
    """The candidates to reuse, each with its source."""
    out = {}
    for key in candidates:
        if key.startswith(NEVER_REUSED_PREFIXES) or key not in passed:
            continue
        if key not in dependencies:
            continue
        deps = dependencies[key]
        if files and (not deps or deps_match(deps, files)):
            continue
        out[key] = passed[key]
    return out


# ---------------------------------------------------------------- Buildkite


def _token() -> Optional[str]:
    token = os.getenv(TOKEN_ENV_VAR)
    if token:
        return token.strip()
    try:
        result = subprocess.run(
            ["buildkite-agent", "secret", "get", TOKEN_SECRET],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def fetch_branch_builds(token: str, branch: str) -> List[Dict[str, Any]]:
    url = API.format(
        org=os.getenv("BUILDKITE_ORGANIZATION_SLUG", "vllm"),
        pipeline=os.getenv("BUILDKITE_PIPELINE_SLUG", "ci"),
    )
    response = requests.get(
        url,
        params={"branch": branch, "per_page": BUILDS_PER_PAGE},
        headers={"Authorization": f"Bearer {token}"},
        timeout=API_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, list):
        raise ValueError("Buildkite builds response is not a list")
    return data


def decide(
    global_config: Dict[str, Any],
    pr_labels: Iterable[str],
    candidates: Iterable[str],
    dependencies: Dict[str, Optional[List[str]]],
    deps_match: Callable[[Optional[List[str]], List[str]], bool],
    run_all_matches: Callable[..., bool],
    fetch_builds: Callable[[str, str], List[Dict[str, Any]]] = fetch_branch_builds,
    token_reader: Callable[[], Optional[str]] = _token,
    run_git: Callable[[List[str]], str] = _git,
) -> Dict[str, Any]:
    """The reuse record for this build: {"mode", "reason"|"previous", "files",
    "reused": {key: source}}. Never raises."""
    record: Dict[str, Any] = {"mode": mode(), "reused": {}}
    try:
        reason = skip_reason(global_config, pr_labels)
        if reason:
            record["reason"] = reason
            return record
        token = token_reader()
        if not token:
            record["reason"] = "no Buildkite API token"
            return record
        number = int(os.getenv("BUILDKITE_BUILD_NUMBER") or "0")
        builds = fetch_builds(token, global_config["branch"])
        prev = previous_build(builds, global_config["pull_request"], number)
        if prev is None:
            record["reason"] = "no previous build of this PR"
            return record
        record["previous"] = {"build": prev["number"], "commit": prev["commit"]}
        ensure_commit(prev["commit"], run_git)
        files = pr_own_files(
            run_git, prev["commit"], global_config["commit"], "origin/main"
        )
        record["files"] = files
        reason = run_all_reason(files, global_config, run_all_matches)
        if reason:
            record["reason"] = reason
            return record
        record["reused"] = reusable(
            candidates, dependencies, passed_steps(prev), files, deps_match
        )
    except Exception as error:  # noqa: BLE001 - reuse is best effort
        record["reason"] = f"error: {type(error).__name__}: {error}"
        record["reused"] = {}
    return record


def apply(groups: List[Any], reused: Dict[str, Dict[str, Any]]) -> FrozenSet[str]:
    """Defer the reused steps that would run; return their keys. A step that a
    running step needs still runs (split_deferred_steps)."""
    done = set()
    for group in groups:
        for step in group.steps:
            if step.key in reused and not step.deferred:
                step.deferred = True
                done.add(step.key)
    return frozenset(done)


def annotation(record: Dict[str, Any], applied: FrozenSet[str]) -> str:
    """Markdown for the build page."""
    reused = record.get("reused") or {}
    prev = record.get("previous") or {}
    if not reused:
        why = record.get("reason") or "no step qualified"
        return f"Incremental CI: nothing reused ({why})."
    head = (
        f"Incremental CI ({record['mode']}): {len(reused)} steps passed in build "
        f"#{prev.get('build')} (or earlier) and the PR's own changes since "
        f"({len(record.get('files') or [])} files) do not reach them."
    )
    if record["mode"] != "on":
        head += " Shadow mode: they run anyway."
    else:
        head += (
            f" {len(applied)} were left out of this build; run any of them"
            " from 'Run more jobs', or add the label `ci-no-reuse` and /ci run."
        )
    rows = [
        f"- `{key}`: [build #{src['build']}]({src.get('url') or ''})"
        for key, src in sorted(reused.items())
    ]
    return (
        head
        + "\n\n<details><summary>Reused steps</summary>\n\n"
        + "\n".join(rows)
        + "\n\n</details>"
    )


def publish(record: Dict[str, Any], applied: FrozenSet[str], output_dir: str) -> None:
    """Meta-data for the next build, the record as an artifact, an annotation.
    Best effort."""
    carried = {k: v for k, v in (record.get("reused") or {}).items() if k in applied}
    path = os.path.join(output_dir, "ci_reuse_decision.json")
    try:
        with open(path, "w") as f:
            json.dump(
                dict(record, applied=sorted(applied)), f, indent=1, sort_keys=True
            )
    except OSError as error:
        print(f"Could not write {path}: {error}")
    if not os.getenv("BUILDKITE_JOB_ID"):
        print(annotation(record, applied))
        return
    commands = [
        ["buildkite-agent", "artifact", "upload", path],
        [
            "buildkite-agent",
            "annotate",
            "--context",
            ANNOTATION_CONTEXT,
            "--style",
            "info",
            annotation(record, applied),
        ],
    ]
    if carried:
        commands.append(
            ["buildkite-agent", "meta-data", "set", META_DATA_KEY, json.dumps(carried)]
        )
    for command in commands:
        try:
            subprocess.run(command, check=False, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"{command[1]} failed: {error}")

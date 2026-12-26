"""Hourly batched post-merge CI on `main`.

When `VLLM_CI_MAIN_BATCH=1` is set on a non-PR, non-full/nightly `main` build
(e.g. an hourly Buildkite scheduled build on `vllm/ci`), this module:

  1. Resolves the commit range `base_commit..HEAD` since the last batched build
     (from `VLLM_CI_MAIN_BATCH_BASE`, the S3 cursor pointer in
     `vllm-ci-selector/<pipeline>/main-batch/latest.json`, or a time-window
     fallback on the first run).
  2. Enumerates every first-parent commit merged into `main` in that window,
     parsing PR numbers and per-commit changed files.
  3. Builds a structured per-step PR attribution record
     (`.buildkite/batch_attribution.json`) and Buildkite build annotation so
     failures in a batched build point directly to the PR(s) that selected the
     failing step.
  4. Emits a lightweight postmerge step (`record-main-batch-cursor`) that
     monotonically advances the S3 cursor once the batch pipeline is uploaded.

PR CI and twice-daily full/nightly CI (`RUN_ALL=1`, `NIGHTLY=1`,
`TORCH_NIGHTLY=1`, `AITER_NIGHTLY=1`, `ROCM_TOT=1`, `VLLM_CI_ONLY_STEP_KEYS`)
are left completely unchanged.

Python 3.9 compatible (runs on the small CPU queue's python3).
"""

import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
import zlib
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from constants import AgentQueue

MAIN_BATCH_ENV_VAR = "VLLM_CI_MAIN_BATCH"
MAIN_BATCH_BASE_ENV_VAR = "VLLM_CI_MAIN_BATCH_BASE"
MAIN_BATCH_BUCKET_ENV_VAR = "VLLM_CI_MAIN_BATCH_BUCKET"
MAIN_BATCH_URL_ENV_VAR = "VLLM_CI_MAIN_BATCH_URL"
MAIN_BATCH_WINDOW_MINUTES_ENV_VAR = "VLLM_CI_MAIN_BATCH_WINDOW_MINUTES"
MAIN_BATCH_MAX_COMMITS_ENV_VAR = "VLLM_CI_MAIN_BATCH_MAX_COMMITS"

DEFAULT_BUCKET = "vllm-ci-selector"
DEFAULT_WINDOW_MINUTES = 60
DEFAULT_MAX_COMMITS = 100
ATTRIBUTION_FILE = "batch_attribution.json"
ANNOTATION_CONTEXT = "main-batch"
CURSOR_STEP_KEY = "record-main-batch-cursor"
CURSOR_GROUP = "Main Batch Cursor"
CURSOR_CONCURRENCY_GROUP = "vllm/ci/main-batch-cursor"
MAX_ANNOTATION_STEPS = 200
BATCH_RECORD_VERSION = 1

_SQUASH_PR_RE = re.compile(r"\(#(\d+)\)\s*$")
_MERGE_PR_RE = re.compile(r"^Merge pull request #(\d+)\b")
_TRUSTED_REPO_RE = re.compile(r"[/:]vllm-project/vllm(?:\.git)?$")
_IMAGE_BUILD_PREFIX = "image-build"


def _is_always_run_floor(step_key: str) -> bool:
    from amd import AMD_ALWAYS_RUN_STEP_KEYS

    return (
        step_key.startswith(_IMAGE_BUILD_PREFIX) or step_key in AMD_ALWAYS_RUN_STEP_KEYS
    )


def is_requested() -> bool:
    return (os.getenv(MAIN_BATCH_ENV_VAR) or "").strip() == "1"


def is_active(
    *,
    branch: Optional[str],
    pull_request: Optional[str],
    run_all_env: bool = False,
    nightly: Optional[str] = "0",
    torch_nightly: Optional[str] = "0",
    aiter_nightly: Optional[str] = "0",
    rocm_tot: Optional[str] = "0",
    only_step_keys: Optional[FrozenSet[str]] = None,
) -> bool:
    """Whether this build should run as an hourly batched post-merge main run."""
    if not is_requested():
        return False
    if branch != "main":
        return False
    if pull_request and pull_request != "false":
        return False
    if run_all_env:
        return False
    if (
        nightly == "1"
        or torch_nightly == "1"
        or aiter_nightly == "1"
        or rocm_tot == "1"
    ):
        return False
    return only_step_keys is None


def parse_pr_number(subject: str) -> Optional[int]:
    """Extract the merged GitHub PR number from a main-branch commit subject."""
    if not subject:
        return None
    m = _SQUASH_PR_RE.search(subject)
    if m:
        return int(m.group(1))
    m = _MERGE_PR_RE.search(subject)
    if m:
        return int(m.group(1))
    return None


def _pipeline_slug() -> str:
    return (os.getenv("BUILDKITE_PIPELINE_SLUG") or "ci").strip() or "ci"


def _bucket() -> str:
    return (
        os.getenv(MAIN_BATCH_BUCKET_ENV_VAR) or DEFAULT_BUCKET
    ).strip() or DEFAULT_BUCKET


def pointer_url(pipeline_slug: Optional[str] = None) -> str:
    override = (os.getenv(MAIN_BATCH_URL_ENV_VAR) or "").strip()
    if override:
        return override
    slug = pipeline_slug or _pipeline_slug()
    return (
        f"https://{_bucket()}.s3.us-west-2.amazonaws.com/{slug}/main-batch/latest.json"
    )


def pointer_s3_prefix(pipeline_slug: Optional[str] = None) -> str:
    slug = pipeline_slug or _pipeline_slug()
    return f"s3://{_bucket()}/{slug}/main-batch"


def _env_positive_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}") from error
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value}")
    return value


def fetch_pointer(url: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch the S3 main-batch cursor pointer, or None on 404/unavailable."""
    target = url or pointer_url()
    try:
        with urllib.request.urlopen(target, timeout=30) as response:
            doc = json.loads(response.read())
    except urllib.error.HTTPError as error:
        if error.code in (403, 404):
            print(f"main-batch: no existing cursor at {target} (HTTP {error.code})")
            return None
        print(f"main-batch: could not read cursor at {target}: HTTP {error.code}")
        return None
    except (OSError, ValueError) as error:
        print(f"main-batch: could not read cursor at {target}: {error}")
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("commit"), str):
        print(f"main-batch: ignoring malformed cursor at {target}: {doc!r}")
        return None
    commit = doc["commit"].strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
        print(f"main-batch: ignoring cursor with invalid commit {commit!r}")
        return None
    doc["commit"] = commit
    return doc


def _git(
    args: List[str], check: bool = True, timeout: int = 60
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git"] + args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


def _is_shallow_repo() -> bool:
    result = _git(["rev-parse", "--is-shallow-repository"], check=False)
    return result.returncode == 0 and result.stdout.strip() == "true"


def ensure_commit_present(commit: str, max_deepen_steps: int = 4) -> bool:
    """Ensure `commit` is present in the local git object database, deepening
    a shallow checkout if necessary."""
    if _git(["cat-file", "-e", f"{commit}^{{commit}}"], check=False).returncode == 0:
        return True
    if not _is_shallow_repo():
        # Still try a targeted fetch in case the object is on origin only.
        _git(
            ["fetch", "--no-tags", "--depth=1", "origin", commit],
            check=False,
            timeout=120,
        )
        return (
            _git(["cat-file", "-e", f"{commit}^{{commit}}"], check=False).returncode
            == 0
        )
    for _ in range(max_deepen_steps):
        _git(["fetch", "--no-tags", "--deepen=100", "origin"], check=False, timeout=120)
        if (
            _git(["cat-file", "-e", f"{commit}^{{commit}}"], check=False).returncode
            == 0
        ):
            return True
    return False


def _is_ancestor(older: str, newer: str) -> bool:
    return (
        _git(["merge-base", "--is-ancestor", older, newer], check=False).returncode == 0
    )


def _rev_parse(ref: str) -> Optional[str]:
    result = _git(["rev-parse", f"{ref}^{{commit}}"], check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def _is_docs_only_files(files: List[str]) -> bool:
    if not files:
        return True
    for file_path in files:
        if not file_path:
            continue
        if file_path.startswith(("docs/", "recipes/")):
            continue
        if file_path.endswith(".md"):
            continue
        if file_path == "mkdocs.yaml":
            continue
        return False
    return True


def _find_window_base(
    head: str,
    window_minutes: int,
    max_commits: int,
    now_ts: Optional[float] = None,
) -> Tuple[Optional[str], str]:
    """Fallback base when no S3 pointer exists: pick commits merged within the
    last `window_minutes` (with a floor of `head^` so the first batch still
    tests `HEAD`)."""
    cutoff = int((now_ts if now_ts is not None else time.time()) - window_minutes * 60)
    # Deepen a shallow checkout if its oldest first-parent commit is still inside
    # the window (so we don't silently truncate the window on a --depth=1 clone).
    if _is_shallow_repo():
        for _ in range(3):
            out = _git(
                [
                    "log",
                    "--first-parent",
                    f"-n{max_commits + 2}",
                    "--format=%H %ct",
                    head,
                ],
                check=False,
            )
            rows = [line.split() for line in out.stdout.splitlines() if line.strip()]
            if not rows:
                break
            oldest_ts = int(rows[-1][1])
            if oldest_ts < cutoff or len(rows) >= max_commits + 2:
                break
            before_count = len(rows)
            _git(
                ["fetch", "--no-tags", "--deepen=100", "origin"],
                check=False,
                timeout=120,
            )
            after = _git(
                [
                    "log",
                    "--first-parent",
                    f"-n{max_commits + 2}",
                    "--format=%H %ct",
                    head,
                ],
                check=False,
            )
            after_rows = [line for line in after.stdout.splitlines() if line.strip()]
            if len(after_rows) <= before_count:
                break

    out = _git(
        [
            "log",
            "--first-parent",
            f"-n{max_commits + 2}",
            "--format=%H %ct",
            head,
        ],
        check=True,
    )
    rows = [line.split() for line in out.stdout.splitlines() if line.strip()]
    in_window = [sha for sha, ts in rows if int(ts) >= cutoff]
    if in_window:
        oldest_in_window = in_window[-1]
        parent = _rev_parse(f"{oldest_in_window}^1")
        if parent:
            return parent, "window_fallback"
    parent = _rev_parse(f"{head}^1")
    return parent, "parent_fallback"


def _trusted_main_for_cursor() -> bool:
    """Whether this build is allowed to advance the shared S3 main-batch cursor.

    Mirrors amd.rocm_ci_repo's trust rule: only non-PR builds of
    vllm-project/vllm `main`, not builds triggered from another build.
    """
    if os.getenv("BUILDKITE_PULL_REQUEST", "false") != "false":
        return False
    if os.getenv("BUILDKITE_BRANCH") != "main":
        return False
    repo = os.getenv("BUILDKITE_REPO") or ""
    if not _TRUSTED_REPO_RE.search(repo):
        return False
    if os.getenv("BUILDKITE_SOURCE") == "trigger_job":
        return False
    return not os.getenv("BUILDKITE_TRIGGERED_FROM_BUILD_ID")


def _commit_metadata(shas: List[str]) -> Dict[str, Dict[str, Any]]:
    """Fetch subject and author for a list of commits in one git invocation."""
    if not shas:
        return {}
    # Use ASCII record/unit separators so subjects with pipes/tabs stay intact.
    result = _git(
        ["show", "--no-patch", "--format=%H%x1f%an%x1f%s%x1e"] + shas,
        check=True,
    )
    meta: Dict[str, Dict[str, Any]] = {}
    for record in result.stdout.split("\x1e"):
        record = record.strip("\r\n")
        if not record:
            continue
        parts = record.split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, author, subject = parts
        meta[sha] = {
            "author": author.strip(),
            "subject": subject.strip(),
            "pr_number": parse_pr_number(subject.strip()),
        }
    return meta


def _commit_changed_files(parent: str, sha: str) -> List[str]:
    result = _git(
        ["diff", "--name-only", "--no-renames", "--diff-filter=AMD", parent, sha],
        check=True,
    )
    return sorted({line.strip() for line in result.stdout.splitlines() if line.strip()})


def resolve_batch(
    head_commit: Optional[str] = None,
    *,
    now_ts: Optional[float] = None,
    pointer_fetcher=None,
) -> Dict[str, Any]:
    """Resolve the hourly main batch: base commit, ordered commits, and file diff."""
    head = _rev_parse(head_commit or "HEAD")
    if not head:
        raise RuntimeError(f"Could not resolve HEAD commit: {head_commit or 'HEAD'}")

    window_minutes = _env_positive_int(
        MAIN_BATCH_WINDOW_MINUTES_ENV_VAR, DEFAULT_WINDOW_MINUTES
    )
    max_commits = _env_positive_int(MAIN_BATCH_MAX_COMMITS_ENV_VAR, DEFAULT_MAX_COMMITS)

    explicit_base = (os.getenv(MAIN_BATCH_BASE_ENV_VAR) or "").strip()
    previous_build_number: Optional[str] = None
    previous_build_url: Optional[str] = None
    already_covered = False

    if explicit_base:
        ensure_commit_present(explicit_base)
        base = _rev_parse(explicit_base)
        if not base:
            raise ValueError(
                f"{MAIN_BATCH_BASE_ENV_VAR}={explicit_base!r} could not be resolved"
            )
        if base != head and not _is_ancestor(base, head):
            raise ValueError(
                f"{MAIN_BATCH_BASE_ENV_VAR}={explicit_base!r} is not an ancestor "
                f"of HEAD ({head[:12]})"
            )
        base_source = "env"
    else:
        fetcher = pointer_fetcher or fetch_pointer
        pointer = fetcher()
        base = None
        base_source = ""
        if pointer is not None:
            ptr_commit = pointer["commit"]
            previous_build_number = (
                str(pointer["build_number"])
                if pointer.get("build_number") is not None
                else None
            )
            previous_build_url = pointer.get("build_url")
            if ptr_commit == head:
                base = head
                base_source = "s3_pointer"
            elif ensure_commit_present(ptr_commit) and _is_ancestor(ptr_commit, head):
                base = ptr_commit
                base_source = "s3_pointer"
            elif ensure_commit_present(ptr_commit) and _is_ancestor(head, ptr_commit):
                # Retrying an older commit already superseded by a newer batch.
                print(
                    f"main-batch: cursor {ptr_commit[:12]} is ahead of HEAD "
                    f"{head[:12]}; diffing against HEAD~1 without moving cursor"
                )
                base = _rev_parse(f"{head}^1")
                base_source = "already_covered_fallback"
                already_covered = True
            else:
                print(
                    f"main-batch: cursor commit {ptr_commit[:12]} is not an ancestor "
                    f"of {head[:12]}; falling back to {window_minutes}m window"
                )
        if base is None:
            base, base_source = _find_window_base(
                head, window_minutes, max_commits, now_ts=now_ts
            )

    if not base:
        raise RuntimeError(
            f"main-batch: could not determine a base commit for {head[:12]}"
        )

    commits: List[Dict[str, Any]] = []
    union_files: Set[str] = set()
    if base != head:
        rev_out = _git(
            ["rev-list", "--first-parent", "--reverse", f"{base}..{head}"],
            check=True,
        ).stdout
        shas = [line.strip() for line in rev_out.splitlines() if line.strip()]
        meta = _commit_metadata(shas)
        parent = base
        for sha in shas:
            files = _commit_changed_files(parent, sha)
            union_files.update(files)
            info = meta.get(sha, {})
            commits.append(
                {
                    "sha": sha,
                    "short_sha": sha[:12],
                    "parent": parent,
                    "pr_number": info.get("pr_number"),
                    "subject": info.get("subject", ""),
                    "author": info.get("author", ""),
                    "changed_files": files,
                    "docs_only": _is_docs_only_files(files),
                }
            )
            parent = sha

    overflow_run_all = len(commits) > max_commits
    should_advance_cursor = (
        not explicit_base
        and not already_covered
        and len(commits) > 0
        and _trusted_main_for_cursor()
    )

    return {
        "version": BATCH_RECORD_VERSION,
        "enabled": True,
        "empty": len(commits) == 0,
        "base_commit": base,
        "head_commit": head,
        "base_source": base_source,
        "previous_build_number": previous_build_number,
        "previous_build_url": previous_build_url,
        "commits": commits,
        "changed_files": sorted(union_files),
        "overflow_run_all": overflow_run_all,
        "max_commits": max_commits,
        "should_advance_cursor": should_advance_cursor,
    }


def build_attribution(
    batch: Dict[str, Any],
    *,
    pipeline: str,
    scheduled_keys: Iterable[str],
    selector_record: Optional[Dict[str, Any]],
    per_commit_legacy: Dict[str, Dict[str, Any]],
    amd_keys: FrozenSet[str],
    dependencies_by_key: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """Combine per-commit selector and legacy results into a PR-attribution map.

    For every scheduled step key, records:
      - `direct`: commits/PRs whose change directly selected this step
      - `run_all`: commits/PRs that triggered a global run-all
      - `amd_run_all`: commits/PRs that triggered an AMD-wide run-all
      - `prerequisite_for`: scheduled steps that depend on this step
    """
    scheduled_set = set(scheduled_keys)
    scheduled_sorted = sorted(scheduled_set)
    selector_applied = bool(selector_record and selector_record.get("applied"))
    amd_applied = bool(selector_record and selector_record.get("amd_applied"))

    selector_emission = (selector_record or {}).get("selector") or {}
    selector_commits_by_sha: Dict[str, Dict[str, Any]] = {}
    if isinstance(selector_emission, dict):
        for entry in selector_emission.get("commits") or []:
            if isinstance(entry, dict) and entry.get("sha"):
                selector_commits_by_sha[entry["sha"]] = entry

    def _commit_ref(commit: Dict[str, Any], source: str) -> Dict[str, Any]:
        return {
            "sha": commit["sha"],
            "short_sha": commit["short_sha"],
            "pr_number": commit.get("pr_number"),
            "subject": commit.get("subject", ""),
            "author": commit.get("author", ""),
            "source": source,
        }

    # Build reverse dependency map among scheduled steps for prerequisite_for.
    prereq_for: Dict[str, Set[str]] = {k: set() for k in scheduled_sorted}
    if dependencies_by_key:
        for step_key in scheduled_sorted:
            for dep in dependencies_by_key.get(step_key) or []:
                if dep in prereq_for:
                    prereq_for[dep].add(step_key)

    step_direct: Dict[str, List[Dict[str, Any]]] = {k: [] for k in scheduled_sorted}
    step_direct_seen: Dict[str, Set[str]] = {k: set() for k in scheduled_sorted}
    run_all_triggers: List[Dict[str, Any]] = []
    amd_run_all_triggers: List[Dict[str, Any]] = []

    if batch.get("overflow_run_all"):
        run_all_triggers.append(
            {
                "sha": batch["head_commit"],
                "short_sha": batch["head_commit"][:12],
                "pr_number": None,
                "subject": "",
                "author": "",
                "reason": (
                    f"batch size ({len(batch['commits'])}) exceeded "
                    f"VLLM_CI_MAIN_BATCH_MAX_COMMITS ({batch['max_commits']})"
                ),
            }
        )

    commit_summaries: List[Dict[str, Any]] = []
    for commit in batch["commits"]:
        sha = commit["sha"]
        legacy = per_commit_legacy.get(sha) or {}
        sel_entry = selector_commits_by_sha.get(sha)

        selected_for_commit: Set[str] = set()
        changed_step_keys: Set[str] = set()
        run_all_reason: Optional[str] = None
        amd_run_all_reason: Optional[str] = None

        # 1. Global run-all triggers from legacy patterns or selector fail-open.
        if legacy.get("run_all") and not legacy.get("cuda_only_run_all"):
            run_all_reason = "run_all_patterns matched"
            run_all_triggers.append(
                {
                    **_commit_ref(commit, "legacy"),
                    "reason": run_all_reason,
                }
            )
        elif legacy.get("run_all") and legacy.get("cuda_only_run_all"):
            run_all_reason = "cuda_only_run_all_patterns matched"
            run_all_triggers.append(
                {
                    **_commit_ref(commit, "legacy"),
                    "reason": run_all_reason,
                    "cuda_only": True,
                }
            )
        if sel_entry and sel_entry.get("omit"):
            reason = sel_entry.get("reason") or "selector declined"
            if reason.startswith("run-all:"):
                run_all_reason = run_all_reason or reason
                run_all_triggers.append(
                    {
                        **_commit_ref(commit, "ci-selector"),
                        "reason": reason,
                    }
                )

        if legacy.get("amd_run_all_reason"):
            amd_run_all_reason = legacy["amd_run_all_reason"]
            amd_run_all_triggers.append(
                {
                    **_commit_ref(commit, "legacy"),
                    "reason": amd_run_all_reason,
                }
            )

        # 2. Direct non-AMD step attribution.
        if selector_applied and sel_entry is not None and not sel_entry.get("omit"):
            sel_keys = set(sel_entry.get("keys") or ()) | set(
                sel_entry.get("changed_keys") or ()
            )
            changed_step_keys.update(sel_entry.get("changed_keys") or ())
            non_amd_keys = (sel_keys - amd_keys) & scheduled_set
            for key in sorted(non_amd_keys):
                if sha not in step_direct_seen[key]:
                    step_direct_seen[key].add(sha)
                    source = (
                        "changed-step" if key in changed_step_keys else "ci-selector"
                    )
                    step_direct[key].append(_commit_ref(commit, source))
                selected_for_commit.add(key)
        else:
            legacy_non_amd = (
                set(legacy.get("direct_keys") or ()) - amd_keys
            ) & scheduled_set
            for key in sorted(legacy_non_amd):
                if sha not in step_direct_seen[key]:
                    step_direct_seen[key].add(sha)
                    step_direct[key].append(_commit_ref(commit, "legacy"))
                selected_for_commit.add(key)

        # 3. Direct AMD step attribution.
        if amd_applied and sel_entry is not None and not sel_entry.get("omit"):
            sel_amd = (
                (
                    set(sel_entry.get("keys") or ())
                    | set(sel_entry.get("changed_keys") or ())
                )
                & amd_keys
                & scheduled_set
            )
            for key in sorted(sel_amd):
                if sha not in step_direct_seen[key]:
                    step_direct_seen[key].add(sha)
                    source = (
                        "changed-step" if key in changed_step_keys else "ci-selector"
                    )
                    step_direct[key].append(_commit_ref(commit, source))
                selected_for_commit.add(key)
        else:
            legacy_amd = set(legacy.get("direct_keys") or ()) & amd_keys & scheduled_set
            for key in sorted(legacy_amd):
                if sha not in step_direct_seen[key]:
                    step_direct_seen[key].add(sha)
                    step_direct[key].append(_commit_ref(commit, "legacy"))
                selected_for_commit.add(key)

        commit_summaries.append(
            {
                "sha": sha,
                "short_sha": commit["short_sha"],
                "parent": commit["parent"],
                "pr_number": commit.get("pr_number"),
                "subject": commit.get("subject", ""),
                "author": commit.get("author", ""),
                "docs_only": commit["docs_only"],
                "changed_files": commit["changed_files"],
                "selected_keys": sorted(selected_for_commit),
                "changed_step_keys": sorted(changed_step_keys),
                "run_all_reason": run_all_reason,
                "amd_run_all_reason": amd_run_all_reason,
            }
        )

    step_attribution: Dict[str, Dict[str, Any]] = {}
    for key in scheduled_sorted:
        is_amd = key in amd_keys
        step_run_all = [
            trig for trig in run_all_triggers if not (is_amd and trig.get("cuda_only"))
        ]
        step_amd_run_all = list(amd_run_all_triggers) if is_amd else []
        step_attribution[key] = {
            "direct": step_direct[key],
            "run_all": step_run_all,
            "amd_run_all": step_amd_run_all,
            "prerequisite_for": sorted(prereq_for.get(key, ())),
            "always_run": _is_always_run_floor(key),
        }

    return {
        "version": BATCH_RECORD_VERSION,
        "pipeline": pipeline,
        "build_number": os.getenv("BUILDKITE_BUILD_NUMBER"),
        "build_url": os.getenv("BUILDKITE_BUILD_URL"),
        "branch": "main",
        "base_commit": batch["base_commit"],
        "head_commit": batch["head_commit"],
        "base_source": batch["base_source"],
        "previous_build_number": batch.get("previous_build_number"),
        "previous_build_url": batch.get("previous_build_url"),
        "selection_mode": "ci-selector" if selector_applied else "legacy",
        "amd_selection_mode": "ci-selector" if amd_applied else "legacy",
        "commit_count": len(commit_summaries),
        "scheduled_count": len(scheduled_sorted),
        "run_all_triggers": run_all_triggers,
        "amd_run_all_triggers": amd_run_all_triggers,
        "commits": commit_summaries,
        "step_attribution": step_attribution,
        "scheduled_keys": scheduled_sorted,
    }


def write_and_upload_attribution(attribution: Dict[str, Any], output_dir: str) -> str:
    """Write `.buildkite/batch_attribution.json` and upload it as an artifact."""
    path = os.path.join(output_dir or ".", ATTRIBUTION_FILE)
    with open(path, "w") as f:
        json.dump(attribution, f, indent=1, sort_keys=True)
    print(f"main-batch attribution written to {path}")
    if os.getenv("BUILDKITE_JOB_ID"):
        try:
            subprocess.run(
                ["buildkite-agent", "artifact", "upload", path],
                check=False,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"main-batch: artifact upload skipped ({error})")
    return path


def _md_escape(text: str) -> str:
    return (text or "").replace("|", "\\|").replace("\n", " ").strip()


def _pr_link(pr_number: Optional[int], sha: str, github_repo: str) -> str:
    if pr_number is not None:
        return f"[#{pr_number}](https://github.com/{github_repo}/pull/{pr_number})"
    return f"[`{sha[:8]}`](https://github.com/{github_repo}/commit/{sha})"


def _commit_link(sha: str, github_repo: str) -> str:
    return f"[`{sha[:8]}`](https://github.com/{github_repo}/commit/{sha})"


def format_annotation(
    attribution: Dict[str, Any], github_repo: str = "vllm-project/vllm"
) -> str:
    """Render a compact Buildkite markdown annotation for a batched main build."""
    base_short = attribution["base_commit"][:8]
    head_short = attribution["head_commit"][:8]
    n_commits = attribution["commit_count"]
    n_steps = attribution["scheduled_count"]
    compare_url = (
        f"https://github.com/{github_repo}/compare/"
        f"{attribution['base_commit']}...{attribution['head_commit']}"
    )
    header = (
        f":package: **Main CI batch** — {n_commits} "
        f"commit{'s' if n_commits != 1 else ''} "
        f"([`{base_short}..{head_short}`]({compare_url})), "
        f"{n_steps} step{'s' if n_steps != 1 else ''} scheduled."
    )
    prev_num = attribution.get("previous_build_number")
    prev_url = attribution.get("previous_build_url")
    if prev_num and prev_url:
        header += f" Since build [#{prev_num}]({prev_url})."
    elif prev_num:
        header += f" Since build #{prev_num}."
    elif attribution.get("base_source") in ("window_fallback", "parent_fallback"):
        header += f" _(base via {attribution['base_source']})_"

    lines = [header, ""]

    if attribution.get("run_all_triggers"):
        triggers = ", ".join(
            f"{_pr_link(t.get('pr_number'), t['sha'], github_repo)} "
            f"(`{_md_escape(t.get('reason', 'run-all'))}`)"
            for t in attribution["run_all_triggers"]
        )
        lines.append(f":warning: **Run-all triggered by:** {triggers}")
        lines.append("")

    if attribution.get("amd_run_all_triggers"):
        triggers = ", ".join(
            f"{_pr_link(t.get('pr_number'), t['sha'], github_repo)} "
            f"(`{_md_escape(t.get('reason', 'amd-run-all'))}`)"
            for t in attribution["amd_run_all_triggers"]
        )
        lines.append(f":warning: **AMD run-all triggered by:** {triggers}")
        lines.append("")

    lines.append("| PR | Commit | Author | Subject | Selected steps |")
    lines.append("| --- | --- | --- | --- | --- |")
    for commit in attribution["commits"]:
        pr_cell = (
            _pr_link(commit.get("pr_number"), commit["sha"], github_repo)
            if commit.get("pr_number") is not None
            else "—"
        )
        commit_cell = _commit_link(commit["sha"], github_repo)
        author_cell = _md_escape(commit.get("author", ""))
        subject = _md_escape(commit.get("subject", ""))
        if len(subject) > 90:
            subject = subject[:89] + "…"
        if commit.get("docs_only"):
            steps_cell = "_docs-only_"
        elif commit.get("run_all_reason"):
            steps_cell = "**all** _(run-all)_"
        else:
            selected = [
                k
                for k in (commit.get("selected_keys") or [])
                if not _is_always_run_floor(k)
            ]
            steps_cell = str(len(selected))
        lines.append(
            f"| {pr_cell} | {commit_cell} | {author_cell} | {subject} | {steps_cell} |"
        )

    # Per-step attribution table (directly selected test steps; omit pure
    # always-run image floor keys so the table stays scannable).
    direct_rows = [
        (key, info)
        for key, info in attribution["step_attribution"].items()
        if info.get("direct") and not info.get("always_run")
    ]
    if direct_rows:
        lines.append("")
        shown = direct_rows[:MAX_ANNOTATION_STEPS]
        lines.append(
            f"<details><summary>Per-step PR attribution "
            f"({len(direct_rows)} directly selected step"
            f"{'s' if len(direct_rows) != 1 else ''})</summary>"
        )
        lines.append("")
        lines.append("| Step | Selected by PRs |")
        lines.append("| --- | --- |")
        for key, info in shown:
            prs = ", ".join(
                _pr_link(c.get("pr_number"), c["sha"], github_repo)
                for c in info["direct"]
            )
            lines.append(f"| `{key}` | {prs} |")
        if len(direct_rows) > MAX_ANNOTATION_STEPS:
            omitted = len(direct_rows) - MAX_ANNOTATION_STEPS
            lines.append(
                f"\n_…and {omitted} more step(s); see `{ATTRIBUTION_FILE}` artifact for the full map._"
            )
        lines.append("")
        lines.append("</details>")
    lines.append("")
    lines.append(
        f"_Full machine-readable attribution uploaded as `{ATTRIBUTION_FILE}`._"
    )
    return "\n".join(lines)


def _annotate(text: str, style: str = "info") -> None:
    try:
        subprocess.run(
            [
                "buildkite-agent",
                "annotate",
                text,
                "--context",
                ANNOTATION_CONTEXT,
                "--style",
                style,
            ],
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def annotate_batch(
    attribution: Dict[str, Any], github_repo: str = "vllm-project/vllm"
) -> None:
    _annotate(format_annotation(attribution, github_repo=github_repo), style="info")


def annotate_empty_batch(batch: Dict[str, Any]) -> None:
    short = batch["head_commit"][:8]
    prev_num = batch.get("previous_build_number")
    prev_url = batch.get("previous_build_url")
    suffix = ""
    if prev_num and prev_url:
        suffix = f" (already covered by build [#{prev_num}]({prev_url}))"
    elif prev_num:
        suffix = f" (already covered by build #{prev_num})"
    _annotate(
        f":white_check_mark: Main batch CI skipped — no new commits on `main` "
        f"since `{short}`{suffix}.",
        style="info",
    )


def _pack(value: Any) -> str:
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(zlib.compress(raw, level=9)).decode("ascii")


_CURSOR_UPDATER_PROGRAM = """\
import datetime, json, os, subprocess, sys, tempfile

cfg = json.loads(os.environ["MAIN_BATCH_CURSOR_CONFIG"])
head = cfg["commit"]
s3_prefix = cfg["s3_prefix"].rstrip("/")
latest_uri = s3_prefix + "/latest.json"
snapshot_uri = s3_prefix + "/commits/" + head + ".json"

def git(args, check=False):
    return subprocess.run(["git"] + args, capture_output=True, text=True, check=check)

def ensure_present(sha):
    if git(["cat-file", "-e", sha + "^{commit}"]).returncode == 0:
        return True
    for _ in range(4):
        git(["fetch", "--no-tags", "--deepen=100", "origin"])
        if git(["cat-file", "-e", sha + "^{commit}"]).returncode == 0:
            return True
    return False

cur = subprocess.run(
    ["aws", "s3", "cp", latest_uri, "-", "--only-show-errors"],
    capture_output=True,
    text=True,
    check=False,
)
if cur.returncode == 0 and cur.stdout.strip():
    try:
        existing = json.loads(cur.stdout)
        prev = (existing.get("commit") or "").strip()
    except ValueError:
        prev = ""
    if prev == head:
        print("main-batch cursor already at " + head[:12])
        raise SystemExit(0)
    if prev:
        if ensure_present(prev):
            if git(["merge-base", "--is-ancestor", prev, head]).returncode != 0:
                print(
                    "main-batch cursor at " + prev[:12]
                    + " is not an ancestor of " + head[:12]
                    + "; refusing to rewind"
                )
                raise SystemExit(0)
        else:
            print(
                "main-batch warning: previous cursor " + prev[:12]
                + " not in history; advancing to " + head[:12]
            )

payload = {
    "version": 1,
    "commit": head,
    "base_commit": cfg["base_commit"],
    "commit_count": cfg["commit_count"],
    "build_number": os.environ.get("BUILDKITE_BUILD_NUMBER"),
    "build_url": os.environ.get("BUILDKITE_BUILD_URL"),
    "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump(payload, f, indent=2, sort_keys=True)
    tmp_path = f.name

try:
    subprocess.run(
        [
            "aws", "s3", "cp", tmp_path, snapshot_uri,
            "--content-type", "application/json",
            "--only-show-errors",
        ],
        check=True,
    )
    subprocess.run(
        [
            "aws", "s3", "cp", tmp_path, latest_uri,
            "--content-type", "application/json",
            "--cache-control", "no-cache",
            "--only-show-errors",
        ],
        check=True,
    )
finally:
    try:
        os.unlink(tmp_path)
    except OSError:
        pass

print("Updated main-batch cursor " + latest_uri + " -> " + head[:12])
"""


def cursor_update_step(batch: Dict[str, Any]):
    """Lightweight postmerge step that monotonically advances the S3 cursor.

    Runs immediately (no test dependencies) on `small_cpu_queue_postmerge`
    (which has write access to `s3://vllm-ci-selector`) so the next hourly
    batch does not re-include commits already scheduled in this build.
    """
    from buildkite_step import BuildkiteCommandStep, ensure_infra_failure_retry

    cfg = {
        "commit": batch["head_commit"],
        "base_commit": batch["base_commit"],
        "commit_count": len(batch["commits"]),
        "s3_prefix": pointer_s3_prefix(),
    }
    return BuildkiteCommandStep(
        label=":bookmark: Record main batch cursor",
        key=CURSOR_STEP_KEY,
        env={
            "MAIN_BATCH_CURSOR_CONFIG": json.dumps(cfg, separators=(",", ":")),
            "MAIN_BATCH_CURSOR_SCRIPT": _pack(_CURSOR_UPDATER_PROGRAM),
        },
        agents={"queue": AgentQueue.SMALL_CPU_POSTMERGE.value},
        commands=[
            (
                "python3 -I -c 'import base64,json,os,zlib;"
                "exec(json.loads(zlib.decompress(base64.b64decode("
                'os.environ["MAIN_BATCH_CURSOR_SCRIPT"]))))\''
            ),
        ],
        concurrency=1,
        concurrency_group=CURSOR_CONCURRENCY_GROUP,
        soft_fail=True,
        timeout_in_minutes=10,
        retry=ensure_infra_failure_retry(None),
    )

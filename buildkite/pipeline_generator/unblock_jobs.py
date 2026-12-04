"""Run more jobs: one input step for every job CI did not pick on its own.

The generator leaves the jobs it did not select out of the uploaded pipeline
and writes them to DEFERRED_FILE instead, next to a copy of this script, both
uploaded as artifacts of the bootstrap job. The pipeline gets one input step
listing them as checkboxes under their group names, and a job behind it that runs this script: it uploads the jobs
picked in the input, with the deferred jobs they depend on, and a new input
step for whatever is left, so more can be picked later.

Runs on a plain CPU agent, so it uses the standard library only.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

DEFERRED_DIR = "deferred"
DEFERRED_FILE = "deferred_steps.json"
SCRIPT_FILE = "unblock_jobs.py"
RUNTIME_SHARD_FILE = "runtime_shard.py"
PLUGIN_SCRIPT_FILE = "runtime_shard_plugin.py"
COVERAGE_SCRIPT_FILE = "runtime_shard_coverage.py"
ARTIFACT_FILES = (
    DEFERRED_FILE,
    SCRIPT_FILE,
    RUNTIME_SHARD_FILE,
    PLUGIN_SCRIPT_FILE,
    COVERAGE_SCRIPT_FILE,
)
COVERAGE_KEY = "runtime-shard-coverage-check-more-jobs"
RUNTIME_SHARD_ENV_VAR = "VLLM_CI_RUNTIME_SHARD"


def _load_runtime_shard():
    """Load runtime_shard.py by explicit path so isolated mode (`python3 -I`)
    never needs the artifact directory or checkout on `sys.path`."""
    module = sys.modules.get("runtime_shard")
    if module is not None:
        return module
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), RUNTIME_SHARD_FILE)
    spec = importlib.util.spec_from_file_location("runtime_shard", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {RUNTIME_SHARD_FILE} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["runtime_shard"] = module
    spec.loader.exec_module(module)
    return module

INPUT_KEY = "run-more-jobs"
UPLOAD_KEY = "upload-more-jobs"
# The free-text field of the first round; later rounds add "-<round>". Each
# job's checkbox adds "-job-<step key>" to that.
FIELD_KEY = "more-jobs"
# Newline-separated keys of the deferred jobs uploaded so far, across rounds.
UPLOADED_META_KEY = "more-jobs-uploaded"
GROUP = ":heavy_plus_sign: Run more jobs"
# The label of every checkbox after the first in a list. Buildkite rejects a
# blank one ("can't be blank"), whitespace included, so a zero-width space.
NO_LABEL = "\u200b"


def _round_key(prefix: str, round_number: int) -> str:
    return prefix if round_number == 1 else f"{prefix}-{round_number}"


def _job_fields(
    entries: List[Dict[str, Any]], round_number: int
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """(field key, field label, entry) for each job, one checkbox each.

    Buildkite documents a multiple select as checkboxes, but shows one of six
    or more options as a dropdown, so every job is a select of its own. The
    first job of each list carries the list's name as its label, the rest
    NO_LABEL, so the dialog reads as a heading over its checkboxes. An entry
    is listed under its "list" if it has one, else its group.
    """
    by_list: Dict[str, List[Dict[str, Any]]] = {}
    for entry in entries:
        by_list.setdefault(entry.get("list", entry["group"]), []).append(entry)
    prefix = f"{_round_key(FIELD_KEY, round_number)}-job-"
    fields = []
    for name, list_entries in by_list.items():
        for i, entry in enumerate(list_entries):
            # Field keys allow letters, digits, "/", "-" and "_".
            key = prefix + re.sub(r"[^A-Za-z0-9/_-]", "_", entry["step"]["key"])
            fields.append((key, name if i == 0 else NO_LABEL, entry))
    return fields


def plain_label(label: str) -> str:
    """The step label as plain text: the input dialog shows emoji codes like
    `:nvidia:` and parallel job placeholders like `%N` as they are."""
    label = re.sub(r":[a-z0-9_+-]+:", "", label)
    # "... Shard %N" or "... %N": the step, not one of its parallel jobs.
    label = re.sub(r"(?:\b[Ss]hard\s+)?%N(?:\s*/\s*%t)?", "", label)
    return " ".join(label.split()) or label


def more_jobs_group(
    entries: List[Dict[str, Any]],
    round_number: int,
    artifact_dir: str,
    source_job: str,
    queue: str,
) -> Dict[str, Any]:
    """The input step listing `entries`, and the job that uploads the picks.

    Each entry is {"group": ..., "step": <Buildkite command step>}, and
    optionally "list", the heading to show it under.
    """
    input_key = _round_key(INPUT_KEY, round_number)
    fields: List[Dict[str, Any]] = [
        {
            "text": "Job keys",
            "key": _round_key(FIELD_KEY, round_number),
            "required": False,
            "hint": (
                "Optional: step keys to run, one per line, on top of anything "
                "ticked below."
            ),
        }
    ]
    for key, label, entry in _job_fields(entries, round_number):
        fields.append(
            {
                "select": label,
                "key": key,
                "multiple": True,
                "required": False,
                "options": [
                    {
                        "label": plain_label(entry["step"]["label"]),
                        "value": entry["step"]["key"],
                    }
                ],
            }
        )
    downloads = " && ".join(
        f"buildkite-agent artifact download '{artifact_dir}/{name}' \"$$_d/\" --step {source_job}"
        for name in ARTIFACT_FILES
    )
    run = (
        f'python3 -I "$$_d/{artifact_dir}/{SCRIPT_FILE}" '
        f'{round_number} "$$_d/{artifact_dir}"'
    )
    command = (
        f'_d=$$(mktemp -d) && trap \'rm -rf "$$_d"\' EXIT && {downloads} && {run}'
    )
    return {
        "group": GROUP,
        "steps": [
            {
                "input": "Run more jobs",
                "key": input_key,
                "depends_on": [],
                "prompt": (
                    "The jobs CI selected for this change already run. "
                    "Tick any others to run too; the jobs they depend on come "
                    "with them."
                ),
                "fields": fields,
            },
            {
                "label": ":rocket: Upload the picked jobs",
                "key": _round_key(UPLOAD_KEY, round_number),
                "depends_on": [input_key],
                "agents": {"queue": queue},
                "commands": [command],
            },
        ],
    }


def pick(
    entries: List[Dict[str, Any]], picked: Set[str]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split `entries` into the picked jobs, with every deferred job they
    depend on, and the rest. A dependency that is not in `entries` is already
    in the build and is left alone.
    """
    by_key = {entry["step"]["key"]: entry for entry in entries}
    unknown = picked - by_key.keys()
    if unknown:
        raise SystemExit(
            "Unknown or already uploaded jobs: " + ", ".join(sorted(unknown))
        )
    chosen = set(picked)
    pending = list(picked)
    while pending:
        for dependency in by_key[pending.pop()]["step"].get("depends_on") or []:
            if dependency in by_key and dependency not in chosen:
                chosen.add(dependency)
                pending.append(dependency)
    selected = [e for e in entries if e["step"]["key"] in chosen]
    remaining = [e for e in entries if e["step"]["key"] not in chosen]
    return selected, remaining


def shard_entry(
    entry: Dict[str, Any], root: str
) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    """Plan and apply runtime shards for one picked deferred step.

    Mutates `entry["step"]` in place when the step splits into 2+ shards, and
    returns `(step_key, coverage_commands)` for the round's coverage check.
    Returns None when the step is not eligible, stays one job, or runs in
    shadow/off mode.
    """
    spec = entry.get("shard")
    if not spec:
        return None
    step = entry["step"]
    step_key = step["key"]
    override = os.getenv(RUNTIME_SHARD_ENV_VAR)
    mode = override if override else spec["mode"]
    if mode not in ("on", "shadow"):
        if mode != "off":
            print(
                f"automatic_shard ignored on {step_key}: "
                f"{RUNTIME_SHARD_ENV_VAR}={mode} is not on, shadow or off"
            )
        return None
    runtime_shard = _load_runtime_shard()
    result, text = runtime_shard.plan_step(
        step_key,
        spec["commands"],
        spec.get("working_dir"),
        root,
        spec["queue"],
        spec.get("timeout_in_minutes"),
    )
    print(text)
    if mode == "shadow":
        runtime_shard.annotate(step_key, f"(shadow) {text}", "info")
        return None
    fallback = bool(result and result.get("fallbackPlan"))
    if (
        result is None
        or fallback
        or result["overBudget"]
        or runtime_shard.setup_too_long(result)
    ):
        runtime_shard.annotate(step_key, text, "warning")
    if result is None or result["shards"] < 2:
        return None
    is_amd = "amd_commands" in spec
    base_commands = spec["amd_commands"] if is_amd else step["commands"]
    shards, sharded_commands, env = runtime_shard.apply_plan(
        step_key,
        result,
        len(spec["commands"]),
        base_commands,
        step.get("env"),
        spec["checkout"],
    )
    step["parallelism"] = shards
    step["label"] = f"{step['label']} Shard %N/%t"
    if is_amd:
        env["VLLM_TEST_COMMANDS"] = " && ".join(sharded_commands)
    else:
        step["commands"] = sharded_commands
    step["env"] = env
    artifact_paths = list(step.get("artifact_paths") or [])
    if runtime_shard.COVERAGE_ARTIFACT_PATH not in artifact_paths:
        artifact_paths.append(runtime_shard.COVERAGE_ARTIFACT_PATH)
    step["artifact_paths"] = artifact_paths
    plan = runtime_shard.unpack(env[runtime_shard.PLAN_ENV])
    return step_key, runtime_shard.coverage_commands(plan, bool(step.get("soft_fail")))


def coverage_check_step(
    coverage_steps: Dict[str, List[Dict[str, Any]]],
    round_number: int,
    artifact_dir: str,
    queue: str,
    retry: Optional[Dict[str, Any]] = None,
    timeout_in_minutes: int = 15,
) -> Dict[str, Any]:
    """The coverage check step for sharded steps uploaded in this round."""
    source_path = os.path.join(artifact_dir, COVERAGE_SCRIPT_FILE)
    if not os.path.exists(source_path):
        source_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), COVERAGE_SCRIPT_FILE
        )
    with open(source_path) as f:
        coverage_source = f.read()
    runtime_shard = _load_runtime_shard()
    step: Dict[str, Any] = {
        "label": f":mag: Check every test ran (more jobs #{round_number})",
        "key": f"{COVERAGE_KEY}-{round_number}",
        "env": {
            "RUNTIME_SHARD_COVERAGE_STEPS": json.dumps(coverage_steps),
            "RUNTIME_SHARD_COVERAGE_SCRIPT": runtime_shard.pack(coverage_source),
        },
        "agents": {"queue": queue},
        "commands": [
            "python3 -I -c 'import base64,json,os,zlib;"
            "exec(json.loads(zlib.decompress(base64.b64decode("
            'os.environ["RUNTIME_SHARD_COVERAGE_SCRIPT"]))))\''
        ],
        "depends_on": list(coverage_steps),
        "allow_dependency_failure": True,
        "soft_fail": False,
        "timeout_in_minutes": timeout_in_minutes,
    }
    if retry:
        step["retry"] = retry
    return step


def _grouped(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for entry in entries:
        groups.setdefault(entry["group"], []).append(entry["step"])
    return [{"group": group, "steps": steps} for group, steps in groups.items()]


def _meta_data_keys() -> Set[str]:
    return set(
        subprocess.run(
            ["buildkite-agent", "meta-data", "keys"],
            check=True,
            stdout=subprocess.PIPE,
            universal_newlines=True,
        ).stdout.split()
    )


def _meta_data_get(key: str) -> str:
    # `exists` exits 100 for a key that was never set.
    exists = subprocess.run(["buildkite-agent", "meta-data", "exists", key])
    if exists.returncode == 100:
        return ""
    exists.check_returncode()
    return subprocess.run(
        ["buildkite-agent", "meta-data", "get", key],
        check=True,
        stdout=subprocess.PIPE,
        universal_newlines=True,
    ).stdout


def main(argv: List[str]) -> None:
    round_number = int(argv[1])
    artifact_dir = argv[2]
    with open(os.path.join(artifact_dir, DEFERRED_FILE)) as f:
        deferred = json.load(f)

    uploaded = set(_meta_data_get(UPLOADED_META_KEY).split())
    entries = [e for e in deferred["steps"] if e["step"]["key"] not in uploaded]
    # A multiple select stores its values newline-separated; the text field
    # takes keys one per line, or separated by spaces or commas.
    picked = set(
        _meta_data_get(_round_key(FIELD_KEY, round_number)).replace(",", " ").split()
    )
    # One lookup per ticked box, not per job: an unticked one sets no key.
    ticked = _meta_data_keys()
    for key, _, _ in _job_fields(entries, round_number):
        if key in ticked:
            picked.update(_meta_data_get(key).split())
    selected, remaining = pick(entries, picked)

    coverage_steps: Dict[str, List[Dict[str, Any]]] = {}
    for entry in selected:
        sharded = shard_entry(entry, os.getcwd())
        if sharded is not None:
            step_key, commands = sharded
            coverage_steps[step_key] = commands

    groups = _grouped(selected)
    if coverage_steps:
        groups.append(
            {
                "group": deferred.get("coverage_group", "Coverage"),
                "steps": [
                    coverage_check_step(
                        coverage_steps,
                        round_number,
                        artifact_dir,
                        deferred["queue"],
                        deferred.get("coverage_retry"),
                        deferred.get("coverage_timeout_in_minutes", 15),
                    )
                ],
            }
        )
    if remaining:
        groups.append(
            more_jobs_group(
                remaining,
                round_number + 1,
                deferred.get("artifact_dir", artifact_dir),
                deferred["source_job"],
                deferred["queue"],
            )
        )
    pipeline_path = os.path.join(artifact_dir, f"more-jobs-{round_number}.json")
    with open(pipeline_path, "w") as f:
        json.dump({"steps": groups}, f)
    # Nothing picked still uploads a fresh input step, so the list stays open.
    print("Uploading: " + (", ".join(e["step"]["key"] for e in selected) or "nothing"))
    subprocess.run(["buildkite-agent", "pipeline", "upload", pipeline_path], check=True)
    if not selected:
        return
    # Recorded only once the upload went through, so a retry of a failed
    # upload starts from the same list.
    subprocess.run(
        [
            "buildkite-agent",
            "meta-data",
            "set",
            UPLOADED_META_KEY,
            "\n".join(sorted(uploaded | {e["step"]["key"] for e in selected})),
        ],
        check=True,
    )


if __name__ == "__main__":
    main(sys.argv)

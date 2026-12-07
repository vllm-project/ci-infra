"""Runtime sharding for steps enrolled with `automatic_shard: true`, or by
the pipeline config's `automatic_shard_default`.

The pipeline generator plans an enrolled step's shards while it generates the
pipeline, from the vLLM checkout it runs in:

  discover  every test file each of the step's pytest commands names: its
            path arguments walked with pytest's file patterns, less its
            --ignore options.
  timings   main's median time per file for the step (ci.vllm.ai), with
            per-test medians for a file over one shard's budget, and its
            median setup per job.
  plan      whole files into the fewest shards that keep each job, setup and
            tests, within the budget, largest file first (at most 10). A file
            over the budget is split by test function, using its per-test
            medians. When one test alone is over it, only as many shards as
            finish no later.

The step is then emitted as its own job with `parallelism: N`. Every parallel
job runs the step's commands unchanged; runtime_shard_plugin.py, loaded into
their pytest, keeps only the job's tests and opens a log group per file. The
plan and the plugin ride in the job's environment, so a shard fetches nothing.

Without timings (the endpoint fails or answers 4xx, or main never timed
the step's files), a step whose timeout_in_minutes is over one shard's budget
gets a fallback plan instead: shards sized from that timeout, its files
split by size (fallback_plan()). Running it as one job would take the whole
step past a timeout set for one shard, every time, and a retry can't help: the
plan is fixed at upload. A shorter timeout runs the step as one job.

Sharding never blocks the step: if discovery or planning fail, the step is
emitted as its normal single job, with a warning. Python 3.9: the
generator runs on the small CPU queue's python3.
"""

import base64
import fnmatch
import json
import math
import os
import re
import shlex
import statistics
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import Counter
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from constants import AgentQueue

TIMINGS_URL = "https://ci.vllm.ai/api/timings/latest"
# A first read can take over 15 s when the endpoint's cache is cold; the retry
# waits longer.
TIMINGS_TIMEOUTS_SECONDS = (15, 30)
# Steps in a row whose timings read failed, retry included; at the limit the
# endpoint is treated as down for the rest of the run.
MAX_TIMINGS_FAILURES = 3
_timings_failures = 0
# Why the last fetch_timings() returned None, for the plan's summary.
_timings_error = ""
# One shard's job: its setup (main's setupMs) and its tests. Planned below the
# 20-minute limit so run-to-run noise rarely pushes a real shard over it.
MAX_SHARD_SECONDS = 1140
# Setup is charged up to this much; a step whose setup takes longer is flagged
# for review rather than given more shards, each paying that setup again.
MAX_SETUP_SECONDS = 180
# A step that needs more gets the best balance of this many shards it finds,
# over the budget and flagged, rather than more jobs.
MAX_NUMBER_OF_SHARDS = 10
# Per-case timings are requested for files longer than this (5 min), so medium
# straggler files can be cracked without fetching per-case lists for tiny files.
TESTS_OVER_SECONDS = 300
# Under budget at the minimum shard count, cracking a file or function must
# cut the penalized slowest shard by at least this much to justify extra file
# imports and shared fixture setup.
BALANCE_MIN_GAIN_SECONDS = 60.0
# Dropping a shard from an already under-budget step requires at least this
# much headroom below the shard budget so variance does not push it over 20 min.
SHARD_REDUCE_HEADROOM_SECONDS = 60.0
# Virtual cost per additional shard a split file spans, used both as an
# affinity margin while packing and to guard under-budget cracks against
# repeating module setup for small gains.
SPLIT_EXTRA_SHARD_PENALTY_SECONDS = 25.0
# Compressed byte cap for the serialized commands of a shard plan, leaving
# headroom below Linux's 128 KiB per-environment-variable limit.
MAX_PACKED_PLAN_BYTES = 96 * 1024
# Upper bound on iterative bottleneck cracks per step to keep planning fast.
MAX_CRACK_STEPS = 32
# A fallback plan (no timings) sizes shards to two thirds of the budget: its
# split by file size is a guess, and its heaviest shard can run well over the
# average. A step whose timeout fits in MAX_SHARD_SECONDS runs as one job.
FALLBACK_SHARD_SECONDS = MAX_SHARD_SECONDS * 2 // 3
# A file main has no timing for (new in the PR, say) counts as the step's
# median file, and at least this. Under a command that picks tests by a
# marker or keyword (`-m hybrid_model` over a directory of other models), it
# counts as this alone: main timed every file the filter picks tests in, so
# one it never timed most likely has none. A filter that excludes ("not
# slow_test") still runs most files, so a new file there counts as usual.
MIN_UNKNOWN_FILE_SECONDS = 5
_FILTER_OPTIONS = ("-m", "-k")
# Where the image keeps the checkout; a step's working_dir lives under it.
CONTAINER_WORKSPACE = "/vllm-workspace"
PLAN_ENV = "RUNTIME_SHARD_PLAN"
# The position of the step command a job is running, for the plugin to tell
# apart commands whose pytest args differ only in env vars.
COMMAND_ENV = "RUNTIME_SHARD_COMMAND"
# The file the plugin writes once it has applied the plan, which the guard
# checks after the command.
APPLIED_ENV = "RUNTIME_SHARD_APPLIED"
PLUGIN_ENV = "RUNTIME_SHARD_PLUGIN"
PLUGIN_DIR = "/tmp/runtime-shard"
PLUGIN_MODULE = "runtime_shard_plugin"
COVERAGE_DIR_ENV = "RUNTIME_SHARD_COVERAGE_DIR"
# Where a shard's coverage records go, relative to the checkout.
COVERAGE_DIR = ".runtime-shard-coverage"
COVERAGE_ARTIFACT_PATH = f"{COVERAGE_DIR}/*/*.json"
# pytest-shard would select a subset a second time on top of the plan.
# -n: pytest-xdist workers don't get the plan, so each shard would run it all.
_UNSHARDABLE_ARGS = ("--num-shards", "--shard-id", "-n", "--numprocesses")
_ATTACHED_XDIST = re.compile(r"-n(\d+|auto|logical)")
_SHELL_SYNTAX = ("&&", "||", ";", "|", ">", "<", "`", "$", "\n")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# pytest options that take their value as the next argument, so that value is
# not a path.
_VALUE_OPTIONS = {
    "-c",
    "-k",
    "-m",
    "-n",
    "-o",
    "-p",
    "-r",
    "-W",
    "--basetemp",
    "--capture",
    "--color",
    "--confcutdir",
    "--deselect",
    "--dist",
    "--durations",
    "--ignore",
    "--ignore-glob",
    "--import-mode",
    "--junit-xml",
    "--junitxml",
    "--log-level",
    "--maxfail",
    "--override-ini",
    "--rootdir",
    "--tb",
    "--timeout",
    "--timeout-method",
}
# pytest's defaults; vLLM sets neither.
_PYTHON_FILES = ("test_*.py", "*_test.py")
_NORECURSE = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv")


def _legacy_preview(command: str) -> str:
    """The label main's spans carried before full labels: 80 characters."""
    return command[:80].replace("'", "").replace('"', "").replace("$", "")


def command_preview(command: str) -> str:
    """A command's timing label, as the generator echoes it before running it
    (see _prepare_commands): the whole command, quotes and `$` removed and line
    breaks as spaces. One of 80 characters or fewer keeps its old label."""
    label = command.replace("'", "").replace('"', "").replace("$", "")
    return label.replace("\r", " ").replace("\n", " ")


def command_labels(commands: List[str]) -> List[str]:
    """Commands' labels, numbered from the second identical one (` #2`)."""
    labels: List[str] = []
    for command in commands:
        label = preview = command_preview(command)
        number = 1
        while label in labels:
            number += 1
            label = f"{preview} #{number}"
        labels.append(label)
    return labels


def env_and_words(command: str) -> Tuple[Dict[str, str], List[str]]:
    """Split a command into its leading NAME=value assignments and the rest:
    `TP_SIZE=1 pytest -v x.py` is ({"TP_SIZE": "1"}, ["pytest", "-v", "x.py"]).

    Raises:
        ValueError: The command doesn't parse as shell words.

    """
    words = shlex.split(command, comments=True)
    env = {}
    while words and _ASSIGNMENT.match(words[0]):
        name, value = words.pop(0).split("=", 1)
        env[name] = value
    return env, words


def _program(command: str) -> Optional[str]:
    """The program a command runs, after its NAME=value assignments."""
    try:
        _, words = env_and_words(command)
    except ValueError:  # e.g. a multi-line script
        return None
    return words[0] if words else None


def split_commands(commands: List[str]) -> Optional[Tuple[List[str], List[str]]]:
    """Separate a step's setup commands from its pytest commands.

    Returns:
        (setup commands, pytest commands), or None if the step can't be
        sharded: it needs at least one pytest command, only plain pytest
        commands (no shell syntax, no pytest-shard flags) after the first,
        and no torchrun before it.

    """
    first = None
    for position, command in enumerate(commands):
        if _program(command) == "pytest":
            first = position
            break
    if first is None:
        return None
    # Setup runs in full in every shard.
    if any(_program(c) == "torchrun" for c in commands[:first]):
        return None
    tests = commands[first:]
    for command in tests:
        if _program(command) != "pytest" or any(s in command for s in _SHELL_SYNTAX):
            return None
        if unshardable(command):
            return None
    return commands[:first], tests


def unshardable(arguments: str) -> bool:
    """Whether a pytest command, or a PYTEST_ADDOPTS value, can't run under a
    shard plan: it sets its own shards or pytest-xdist, it replaces the
    PYTEST_ADDOPTS that loads the shard plugin, or it doesn't parse."""
    try:
        words = shlex.split(arguments, comments=True)
    except ValueError:
        return True
    return any(
        a.split("=")[0] in _UNSHARDABLE_ARGS + ("PYTEST_ADDOPTS",)
        or _ATTACHED_XDIST.fullmatch(a)
        for a in words
    )


def _picks_tests(command: str) -> bool:
    """Whether a pytest command keeps only the tests a -m or -k expression
    names, rather than dropping the ones it excludes."""
    args = shlex.split(command, comments=True)
    for position, arg in enumerate(args):
        if arg in _FILTER_OPTIONS and position + 1 < len(args):
            expression = args[position + 1]
        elif arg[:2] in _FILTER_OPTIONS and len(arg) > 2:
            expression = arg[2:].lstrip("=")
        else:
            continue
        if not re.search(r"\bnot\b", expression):
            return True
    return False


def pack(value) -> str:
    return base64.b64encode(zlib.compress(json.dumps(value).encode())).decode()


def unpack(text: str):
    return json.loads(zlib.decompress(base64.b64decode(text)))


def discover(command: str, cwd: str, root: str) -> Dict:
    """The test files a pytest command names, from the checkout.

    Args:
        command: The pytest command, as the step's YAML writes it.
        cwd: Where it runs, in the checkout.
        root: The checkout, which is pytest's rootdir in the image.

    Returns:
        {"files": its test files, relative to root as pytest's node IDs name
        them; "selected": the files it names by test ID, which need matching
        command timings before their selected tests can be split}.

    Raises:
        ValueError: A path argument isn't in the checkout, or the command
            names none (pytest would fall back to its testpaths).

    """
    _, words = env_and_words(command)
    args = words[1:]
    paths, ignore, ignore_glob = [], [], []
    position = 0
    while position < len(args):
        arg = args[position]
        name, has_value, value = arg.partition("=")
        if arg.startswith("-"):
            if not has_value and name in _VALUE_OPTIONS:
                position += 1
                value = args[position] if position < len(args) else ""
            if name == "--ignore":
                ignore.append(os.path.normpath(os.path.join(cwd, value)))
            elif name == "--ignore-glob":
                ignore_glob.append(os.path.join(cwd, value))
        else:
            paths.append(arg)
        position += 1
    if not paths:
        raise ValueError(f"no test path in `{command}`")

    def ignored(path: str) -> bool:
        return any(path == i or path.startswith(i + os.sep) for i in ignore) or any(
            fnmatch.fnmatch(path, g) for g in ignore_glob
        )

    files: List[str] = []
    selected: List[str] = []
    for arg in paths:
        target = os.path.normpath(os.path.join(cwd, arg.split("::")[0]))
        if not os.path.exists(target):
            raise ValueError(f"`{arg}` of `{command}` is not in the checkout")
        found = []
        if os.path.isdir(target):
            for directory, dirs, names in os.walk(target):
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if not any(fnmatch.fnmatch(d, p) for p in _NORECURSE)
                    and not ignored(os.path.join(directory, d))
                )
                for name in sorted(names):
                    path = os.path.join(directory, name)
                    if any(
                        fnmatch.fnmatch(name, p) for p in _PYTHON_FILES
                    ) and not ignored(path):
                        found.append(path)
        elif not ignored(target):
            found.append(target)
        for path in found:
            relative = os.path.relpath(path, root).replace(os.sep, "/")
            if relative not in files:
                files.append(relative)
            if "::" in arg and relative not in selected:
                selected.append(relative)
    return {"files": files, "selected": selected}


def fetch_timings(step_key: str, queue: AgentQueue) -> Optional[Dict]:
    """Main's per-file medians for the step on `queue`, with per-test medians
    for the files over one shard's budget; None if the endpoint has none or is
    down.

    A read that times out or fails gets one longer retry, and so does a 4xx
    other than 404 (a 422 is the server failing to assemble the step's data,
    which has passed on a second read). A 404 means main has no passing build
    for the step: no retry. After MAX_TIMINGS_FAILURES steps in a row fail,
    the rest of the run skips the endpoint, so an outage costs a few reads
    instead of two per step; any answer under 500 shows the endpoint is up.
    Why it returned None is left in _timings_error.
    """
    global _timings_failures, _timings_error
    _timings_error = ""
    if _timings_failures >= MAX_TIMINGS_FAILURES:
        _timings_error = f"endpoint skipped after {_timings_failures} failed steps"
        print(
            f"runtime-shard: no timings for {step_key} ({_timings_error})",
            file=sys.stderr,
        )
        return None
    query = {
        "stepKey": step_key,
        "queue": queue.value,
        "testsOverMs": TESTS_OVER_SECONDS * 1000,
    }
    url = TIMINGS_URL + "?" + urllib.parse.urlencode(query)
    for timeout_seconds in TIMINGS_TIMEOUTS_SECONDS:
        try:
            with urllib.request.urlopen(url, timeout=timeout_seconds) as response:
                timings = json.load(response)
            _timings_failures = 0
            return timings
        except urllib.error.HTTPError as error:
            last_error = error
            if error.code < 500:
                answered = True
                if error.code == 404:  # no passing main build: final
                    break
                continue
            answered = False
        except Exception as error:  # timeout, connection refused
            last_error = error
            answered = False
    if answered:
        _timings_failures = 0  # the endpoint is up
    else:
        _timings_failures += 1
    _timings_error = str(last_error)
    print(f"runtime-shard: no timings for {step_key} ({last_error})", file=sys.stderr)
    return None


class _Unit(NamedTuple):
    command_index: int
    file: str
    kind: str  # "file", "function", or "case"
    name: str  # file path, function nodeid, or full case nodeid
    seconds: float
    whole_name: Optional[str]


class _Candidate(NamedTuple):
    units: List[_Unit]
    count: int
    shard_of: List[int]
    loads: List[float]
    known_max_load: float
    long_test: Optional[Dict]
    planned: List[Dict]
    oversized: List[str]
    extra_file_shards: int
    packed_bytes: int


def _least_loaded(sizes: List[float], count: int) -> Tuple[List[int], List[float]]:
    """Largest first, each to the least-loaded of `count` shards: the shard
    of each size, and each shard's load."""
    loads = [0.0] * count
    shard_of = [0] * len(sizes)
    for index in sorted(range(len(sizes)), key=lambda i: -sizes[i]):
        shard = min(range(count), key=lambda s: loads[s])
        shard_of[index] = shard
        loads[shard] += sizes[index]
    return shard_of, loads


def _pack_units(
    units: List[_Unit],
    count: int,
    max_shard_seconds: float,
    fan_out_caps: Dict[Tuple[int, str], int],
) -> Tuple[List[int], List[float]]:
    """Pack shard units globally into `count` shards, largest first.

    Units from a split file respect that file's fan-out cap and prefer shards
    that already hold a sibling unit while those shards stay within the even
    share, keeping extra file imports and fixture setup bounded without
    pushing the slowest shard above the even share.
    """
    loads = [0.0] * count
    shard_of = [0] * len(units)
    file_shards: Dict[Tuple[int, str], Set[int]] = {}
    even_share = sum(u.seconds for u in units) / max(count, 1)
    order = sorted(
        range(len(units)),
        key=lambda i: (
            -units[i].seconds,
            units[i].command_index,
            units[i].file,
            units[i].name,
        ),
    )
    for index in order:
        unit = units[index]
        if unit.kind == "file":
            shard = min(range(count), key=lambda s: loads[s])
        else:
            fkey = (unit.command_index, unit.file)
            used = file_shards.get(fkey)
            cap = fan_out_caps.get(fkey, count)
            if used and len(used) >= cap:
                fits_used = any(
                    loads[s] + unit.seconds <= max_shard_seconds for s in used
                )
                fits_any = fits_used or any(
                    loads[s] + unit.seconds <= max_shard_seconds for s in range(count)
                )
                # Keep sub-budget split files within their fan-out cap while
                # a shard they already use fits within the shard budget.
                candidates = (
                    sorted(used) if (fits_used or not fits_any) else range(count)
                )
            else:
                candidates = range(count)

            def choice_key(s: int) -> Tuple[int, float, float, int]:
                projected = loads[s] + unit.seconds
                fits = projected <= max_shard_seconds
                # Only give sibling affinity when staying on an existing shard
                # does not push it past the even share.
                affinity_applies = (
                    used
                    and s not in used
                    and any(loads[u_s] + unit.seconds <= even_share for u_s in used)
                )
                extra = SPLIT_EXTRA_SHARD_PENALTY_SECONDS if affinity_applies else 0.0
                return (0 if fits else 1, loads[s] + extra, loads[s], s)

            shard = min(candidates, key=choice_key)
            file_shards.setdefault(fkey, set()).add(shard)
        shard_of[index] = shard
        loads[shard] += unit.seconds
    return shard_of, loads


def _repair_over_budget_pack(
    units: List[_Unit],
    count: int,
    max_shard_seconds: float,
    shard_of: List[int],
    loads: List[float],
) -> Tuple[List[int], List[float]]:
    """Repair an over-budget packing at the shard cap using Best-Fit Decreasing
    followed by bounded 1-for-1 swaps from the slowest shard."""
    # Try Best-Fit Decreasing: largest unit first into the fullest shard that
    # still stays within max_shard_seconds, falling back to least-loaded.
    bfd_loads = [0.0] * count
    bfd_shard_of = [0] * len(units)
    order = sorted(
        range(len(units)),
        key=lambda i: (
            -units[i].seconds,
            units[i].command_index,
            units[i].file,
            units[i].name,
        ),
    )
    for index in order:
        sec = units[index].seconds
        fitting = [s for s in range(count) if bfd_loads[s] + sec <= max_shard_seconds]
        if fitting:
            shard = max(fitting, key=lambda s: (bfd_loads[s], -s))
        else:
            shard = min(range(count), key=lambda s: (bfd_loads[s], s))
        bfd_shard_of[index] = shard
        bfd_loads[shard] += sec

    if max(bfd_loads) < max(loads):
        shard_of, loads = bfd_shard_of, bfd_loads
    else:
        shard_of, loads = list(shard_of), list(loads)

    # If still over budget, try bounded 1-for-1 swaps from the slowest shard.
    if max(loads) > max_shard_seconds:
        for _ in range(len(units)):
            slowest = max(range(count), key=lambda s: loads[s])
            slow_load = loads[slowest]
            if slow_load <= max_shard_seconds:
                break
            best_swap = None
            best_pair_max = slow_load - 1e-6
            slow_indices = [i for i, s in enumerate(shard_of) if s == slowest]
            other_indices = [i for i, s in enumerate(shard_of) if s != slowest]
            for i in slow_indices:
                si = units[i].seconds
                for j in other_indices:
                    other = shard_of[j]
                    sj = units[j].seconds
                    if si <= sj:
                        continue
                    new_slow = slow_load - si + sj
                    new_other = loads[other] - sj + si
                    pair_max = max(new_slow, new_other)
                    if pair_max < best_pair_max:
                        best_pair_max = pair_max
                        best_swap = (i, j, other, new_slow, new_other)
            if best_swap is None:
                break
            i, j, other, new_slow, new_other = best_swap
            shard_of[i], shard_of[j] = other, slowest
            loads[slowest], loads[other] = new_slow, new_other
    return shard_of, loads


def _mixed_within(
    units: List[_Unit], shard_of: List[int], loads: List[float], budget: float
) -> bool:
    """Whether every shard that runs more than one command keeps to `budget`."""
    commands_of: List[Set[int]] = [set() for _ in loads]
    for unit, shard in zip(units, shard_of):
        commands_of[shard].add(unit.command_index)
    return all(len(c) == 1 or load <= budget for c, load in zip(commands_of, loads))


def _serialize_commands(
    units: List[_Unit], shard_of: List[int], num_commands: int
) -> Tuple[List[Dict], List[str], int]:
    """Build compact per-command assignments from packed units.

    Any cracked file whose units all landed on one shard collapses back to a
    whole-file entry; any cracked function whose cases all landed on one shard
    collapses back to an intact function entry.
    """
    by_file: Dict[Tuple[int, str], List[int]] = {}
    for index, unit in enumerate(units):
        by_file.setdefault((unit.command_index, unit.file), []).append(index)

    planned: List[Dict] = [{"files": {}, "split": {}} for _ in range(num_commands)]
    oversized: List[str] = []
    extra_file_shards = 0
    for (cmd_index, file), indices in by_file.items():
        shards_used = sorted({shard_of[i] for i in indices})
        if len(shards_used) == 1:
            planned[cmd_index]["files"][file] = shards_used[0]
            continue
        oversized.append(file)
        extra_file_shards += len(shards_used) - 1
        functions: Dict[str, int] = {}
        cases_by_fn: Dict[str, List[Tuple[str, int]]] = {}
        for i in indices:
            unit = units[i]
            shard = shard_of[i]
            if unit.kind == "function":
                functions[unit.name] = shard
            else:
                fn = unit.name.split("[")[0]
                cases_by_fn.setdefault(fn, []).append((unit.name, shard))
        cases: Dict[str, int] = {}
        for fn, fn_cases in cases_by_fn.items():
            fn_shards = {shard for _, shard in fn_cases}
            if len(fn_shards) == 1:
                functions[fn] = next(iter(fn_shards))
            else:
                for nodeid, shard in fn_cases:
                    cases[nodeid] = shard
        entry: Dict = {"shards": shards_used}
        if functions:
            entry["functions"] = functions
        if cases:
            entry["cases"] = cases
        planned[cmd_index]["split"][file] = entry
    return planned, oversized, extra_file_shards


def plan(
    commands: List[Dict],
    timings: Optional[Dict],
    max_shard_seconds: float = MAX_SHARD_SECONDS,
    max_number_of_shards: int = MAX_NUMBER_OF_SHARDS,
    step_key: str = "",
    prefix: str = "",
    setup_count: int = 0,
    total_commands: Optional[int] = None,
) -> Optional[Dict]:
    """Assign one step's test files to shards.

    Args:
        commands: Per pytest command of the step: {"command", "files",
            "selected"}, as from discover(), and optionally "span_label",
            the command's label on main's spans (command_labels()).
        timings: The timing endpoint's response for the step, or None.
        max_shard_seconds: Budget for one shard's job, setup and tests.
        max_number_of_shards: Upper bound on the number of shards.

    Returns:
        None when main has no timing for any of the step's files: a split
        would be a guess. Otherwise "shards", the number of shards (1 if the
        step fits in one job), "estimates" per shard in seconds, and per
        command the shard of each of its "files" and, for each split file,
        "split": its sorted "shards", intact "functions" -> shard, and
        cracked "cases" -> shard. "setupSeconds" is main's setup per job;
        "estimates" leave it out. The rest are counts and flagged files.

    """
    setup_seconds = (timings or {}).get("setupMs", 0) / 1000
    # From here on, the budget is the shard's test time.
    max_shard_seconds -= min(setup_seconds, MAX_SETUP_SECONDS)
    file_seconds = {}  # (preview, file) -> seconds on main
    file_tests = {}  # (preview, file) -> {nodeid: seconds on main}
    previews: Dict[str, List[str]] = {}  # file -> previews main ran it under
    for timing in (timings or {}).get("files", []):
        key = (timing["command"], timing["file"])
        file_seconds[key] = timing["observedMs"] / 1000
        previews.setdefault(timing["file"], []).append(timing["command"])
        if timing.get("tests"):
            file_tests[key] = {
                t["nodeid"]: t["observedMs"] / 1000 for t in timing["tests"]
            }

    commands_per_file = Counter(file for entry in commands for file in entry["files"])
    legacy_previews = Counter(_legacy_preview(entry["command"]) for entry in commands)

    def timing_key(entry: Dict, file: str) -> Optional[Tuple[str, str]]:
        """The command's own label; then its old 80-character one, if no other
        current command shares it and main hasn't timed it in full since;
        then, if this command alone runs the file, the one label main timed
        the file under (a PR that edits the command keeps main's timings)."""
        key = (entry.get("span_label") or command_preview(entry["command"]), file)
        if key in file_seconds:
            return key
        historical = previews.get(file, [])
        legacy = _legacy_preview(entry["command"])
        # While main's runs carry both, a command's old 80-character label is
        # a prefix of its full one, which is the newer timing. The old label
        # kept line breaks that the full one turns into spaces.
        superseded = any(
            h != legacy and h.startswith(command_preview(legacy)) for h in historical
        )
        if (
            legacy_previews[legacy] == 1
            and (legacy, file) in file_seconds
            and not superseded
        ):
            return (legacy, file)
        historical = [
            label
            for label in historical
            if not any(
                other != label and other.startswith(command_preview(label))
                for other in historical
            )
        ]
        if commands_per_file[file] == 1 and len(historical) == 1:
            return (historical[0], file)
        return None

    keys = {
        (index, file): timing_key(entry, file)
        for index, entry in enumerate(commands)
        for file in entry["files"]
    }
    known = [file_seconds[k] for k in keys.values() if k is not None]
    if not known:
        return None
    unknown_seconds = max(MIN_UNKNOWN_FILE_SECONDS, statistics.median(known))

    unknown_files, filtered_unknown_files = [], []
    filtered = [_picks_tests(entry["command"]) for entry in commands]
    seconds_of = {}
    for (index, file), key in keys.items():
        if key is not None:
            seconds_of[(index, file)] = file_seconds[key]
        elif filtered[index]:
            seconds_of[(index, file)] = MIN_UNKNOWN_FILE_SECONDS
            filtered_unknown_files.append(file)
        else:
            seconds_of[(index, file)] = unknown_seconds
            unknown_files.append(file)

    # Only main's timing under this command's own label can justify trimming
    # shards (below); a file-only match, or a label two of the step's commands
    # share, is still an estimate.
    labels = [command_preview(entry["command"]) for entry in commands]
    exact = {
        (index, file): len(set(labels)) == len(labels)
        and key == (labels[index], file)
        for (index, file), key in keys.items()
    }

    # Pre-group per-file tests by function so bottleneck cracking is O(cases).
    file_functions: Dict[Tuple[int, str], Dict[str, List[Tuple[str, float]]]] = {}
    for (index, file), key in keys.items():
        tests = file_tests.get(key) if key is not None else None
        selected = file in commands[index]["selected"]
        if not tests or (selected and not exact[(index, file)]):
            continue
        by_fn: Dict[str, List[Tuple[str, float]]] = {}
        for nodeid, test_seconds in tests.items():
            fn = nodeid.split("[")[0]
            by_fn.setdefault(fn, []).append((nodeid, test_seconds))
        file_functions[(index, file)] = by_fn

    def can_crack(unit: _Unit, blocked: Set[Tuple[int, str, str, str]]) -> bool:
        if (unit.command_index, unit.file, unit.kind, unit.name) in blocked:
            return False
        by_fn = file_functions.get((unit.command_index, unit.file))
        if not by_fn:
            return False
        if unit.kind == "file":
            return sum(len(cases) for cases in by_fn.values()) > 1
        if unit.kind == "function":
            return len(by_fn.get(unit.name, [])) > 1
        return False

    def crack_children(unit: _Unit) -> List[_Unit]:
        fkey = (unit.command_index, unit.file)
        by_fn = file_functions[fkey]
        is_exact = exact[fkey]
        if unit.kind == "file":
            if len(by_fn) > 1:
                children: List[_Unit] = []
                for fn in sorted(by_fn):
                    fn_cases = by_fn[fn]
                    fn_seconds = sum(s for _, s in fn_cases)
                    whole_name = fn if (is_exact and len(fn_cases) == 1) else None
                    children.append(
                        _Unit(
                            unit.command_index,
                            unit.file,
                            "function",
                            fn,
                            fn_seconds,
                            whole_name,
                        )
                    )
                return children
            # Only one function in the file: drop straight to its cases.
            only_fn = next(iter(by_fn))
            fn_cases = by_fn[only_fn]
        else:
            fn_cases = by_fn[unit.name]
        return [
            _Unit(
                unit.command_index,
                unit.file,
                "case",
                nodeid,
                case_seconds,
                nodeid if is_exact else None,
            )
            for nodeid, case_seconds in sorted(fn_cases)
        ]

    def fan_out_caps_for(units: List[_Unit], count: int) -> Dict[Tuple[int, str], int]:
        total = sum(u.seconds for u in units)
        even_share = max(total / max(count, 1), 1.0)
        file_totals: Dict[Tuple[int, str], float] = {}
        for u in units:
            if u.kind != "file":
                fkey = (u.command_index, u.file)
                file_totals[fkey] = file_totals.get(fkey, 0.0) + u.seconds
        # Cap fan-out for sub-budget files so they cannot scatter across every
        # shard of a large step; oversized files already span many shards and
        # should balance across all available shards without leaving holes.
        caps: Dict[Tuple[int, str], int] = {}
        for fkey, f_sec in file_totals.items():
            if max_shard_seconds > 0 and f_sec <= max_shard_seconds:
                caps[fkey] = min(count, max(2, math.ceil(f_sec / even_share) + 1))
            else:
                caps[fkey] = count
        return caps

    # Pre-parse command args for measuring the complete serialized env payload.
    command_args: List[List[str]] = []
    for entry in commands:
        try:
            _, words = env_and_words(entry["command"])
            command_args.append(words[1:])
        except ValueError:  # unit tests may pass synthetic non-shell labels
            command_args.append([])
    total_cmd_count = (
        len(commands) + setup_count if total_commands is None else total_commands
    )

    def packed_plan_size(
        planned_cmds: List[Dict], shard_count: int, shard_loads: List[float]
    ) -> int:
        """Exact compressed byte size of RUNTIME_SHARD_PLAN, including args,
        metadata, fallback owner, and outer plan envelope."""
        envelope_cmds = []
        for idx, planned_cmd in enumerate(planned_cmds):
            runs = owners(planned_cmd)
            fallback = (
                min(runs, key=shard_loads.__getitem__)
                if runs and shard_loads
                else 0
            )
            position = setup_count + idx
            envelope_cmds.append(
                {
                    **planned_cmd,
                    "args": command_args[idx],
                    "prefix": prefix,
                    "label": f"Command ({position + 1}/{total_cmd_count})",
                    "position": position,
                    "fallback": fallback,
                }
            )
        return len(
            pack({"shards": shard_count, "commands": envelope_cmds, "key": step_key})
        )

    # Start with whole files (file-first fast path). Keep a lookup back to each
    # whole-file unit so evaluate() can restore a file's original duration
    # whenever a cracked split collapses back onto a single shard.
    initial_units: List[_Unit] = []
    for (index, file), key in keys.items():
        seconds = seconds_of[(index, file)]
        by_fn = file_functions.get((index, file))
        total_cases = sum(len(cases) for cases in by_fn.values()) if by_fn else 0
        if exact[(index, file)] and total_cases == 1:
            only_fn = next(iter(by_fn))
            whole_name = by_fn[only_fn][0][0]
        elif exact[(index, file)] and total_cases == 0:
            whole_name = file
        else:
            whole_name = None
        initial_units.append(_Unit(index, file, "file", file, seconds, whole_name))
    file_unit_of: Dict[Tuple[int, str], _Unit] = {
        (u.command_index, u.file): u for u in initial_units
    }

    def _pack_and_trim(
        cur_units: List[_Unit],
    ) -> Tuple[int, List[int], List[float], Optional[Dict]]:
        total = sum(u.seconds for u in cur_units)
        most = min(max_number_of_shards, len(cur_units))
        if max_shard_seconds <= 0:
            count = most
        else:
            count = min(max(1, math.ceil(total / max_shard_seconds)), most)

        shard_of, loads = _pack_units(
            cur_units, count, max_shard_seconds, fan_out_caps_for(cur_units, count)
        )
        # Keep adding shards while over budget; when every file is timed, stop
        # once no over-budget shard holds multiple units (adding shards cannot
        # split a single lone unit and would otherwise create empty shards).
        while count < most and max(loads) > max_shard_seconds:
            if not unknown_files and not filtered_unknown_files:
                per_shard_units = Counter(shard_of)
                if not any(
                    load > max_shard_seconds and per_shard_units[s] > 1
                    for s, load in enumerate(loads)
                ):
                    break
            count += 1
            shard_of, loads = _pack_units(
                cur_units, count, max_shard_seconds, fan_out_caps_for(cur_units, count)
            )
        # Only repair at the shard cap so below-cap whole-file packing never
        # silently drops shards without meeting SHARD_REDUCE_HEADROOM_SECONDS.
        if (
            count == most
            and count > 1
            and max_shard_seconds > 0
            and max(loads) > max_shard_seconds
        ):
            shard_of, loads = _repair_over_budget_pack(
                cur_units, count, max_shard_seconds, shard_of, loads
            )

        # One timed test over the budget sets the step's time whatever the
        # count: the fewest shards that are no slower save the jobs the rest
        # would cost. A shard of several commands keeps to the budget, as
        # packing does: it pays pytest's startup per command, which main's
        # timings leave out.
        longest = max(range(len(cur_units)), key=lambda u: cur_units[u].seconds)
        long_test = None
        # A guessed file could outgrow the space left by tighter packing.
        if (
            cur_units[longest].whole_name
            and cur_units[longest].seconds > max_shard_seconds
            and not unknown_files
            and not filtered_unknown_files
        ):
            long_test = {
                "name": cur_units[longest].whole_name,
                "seconds": cur_units[longest].seconds,
            }
            slowest = max(loads)
            for fewer in range(1, count):
                fewer_shard_of, fewer_loads = _pack_units(
                    cur_units,
                    fewer,
                    max_shard_seconds,
                    fan_out_caps_for(cur_units, fewer),
                )
                mixed = _mixed_within(
                    cur_units, fewer_shard_of, fewer_loads, max_shard_seconds
                )
                if max(fewer_loads) <= slowest and mixed:
                    count, shard_of, loads = fewer, fewer_shard_of, fewer_loads
                    break
        return count, shard_of, loads, long_test

    def evaluate(units: List[_Unit]) -> _Candidate:
        cur_units = list(units)
        while True:
            count, shard_of, loads, long_test = _pack_and_trim(cur_units)
            # If every child of a cracked file landed on one shard, the file
            # still runs whole. Restore its whole-file estimate and repack so a
            # collapsed split can never win using an understated per-test sum.
            split_shards: Dict[Tuple[int, str], Set[int]] = {}
            for unit, shard in zip(cur_units, shard_of):
                if unit.kind != "file":
                    split_shards.setdefault(
                        (unit.command_index, unit.file), set()
                    ).add(shard)
            collapsed = {
                fkey
                for fkey, shards_used in split_shards.items()
                if len(shards_used) == 1
            }
            if not collapsed:
                break
            restored: List[_Unit] = []
            seen_collapsed: Set[Tuple[int, str]] = set()
            for unit in cur_units:
                fkey = (unit.command_index, unit.file)
                if unit.kind != "file" and fkey in collapsed:
                    if fkey not in seen_collapsed:
                        restored.append(file_unit_of[fkey])
                        seen_collapsed.add(fkey)
                else:
                    restored.append(unit)
            cur_units = restored

        unknown_shards = {
            shard
            for unit, shard in zip(cur_units, shard_of)
            if keys[(unit.command_index, unit.file)] is None
        }
        known_loads = [
            load for shard, load in enumerate(loads) if shard not in unknown_shards
        ]
        # Track the slowest shard composed solely of timed units, so a guessed
        # unknown file never masks a timed oversized file that still needs cracking.
        known_max_load = max(known_loads) if known_loads else max(loads)
        planned, oversized, extra_file_shards = _serialize_commands(
            cur_units, shard_of, len(commands)
        )
        packed_bytes = packed_plan_size(planned, count, loads)
        return _Candidate(
            units=cur_units,
            count=count,
            shard_of=shard_of,
            loads=loads,
            known_max_load=known_max_load,
            long_test=long_test,
            planned=planned,
            oversized=oversized,
            extra_file_shards=extra_file_shards,
            packed_bytes=packed_bytes,
        )

    def is_better(cand: _Candidate, current: _Candidate) -> bool:
        cand_known_over = cand.known_max_load > max_shard_seconds
        curr_known_over = current.known_max_load > max_shard_seconds
        if cand_known_over != curr_known_over:
            return not cand_known_over
        cand_over = max(cand.loads) > max_shard_seconds
        curr_over = max(current.loads) > max_shard_seconds
        if cand_over != curr_over:
            return not cand_over
        if not cand_over:
            if cand.count != current.count:
                if cand.count < current.count:
                    # Only drop a shard from an already under-budget step when
                    # the tighter pack still leaves headroom below the budget.
                    return (
                        max(cand.loads)
                        <= max_shard_seconds - SHARD_REDUCE_HEADROOM_SECONDS
                    )
                return False
            if cand.count == 1:
                return False
            cand_score = (
                max(cand.loads)
                + SPLIT_EXTRA_SHARD_PENALTY_SECONDS * cand.extra_file_shards
            )
            curr_score = (
                max(current.loads)
                + SPLIT_EXTRA_SHARD_PENALTY_SECONDS * current.extra_file_shards
            )
            return cand_score <= curr_score - BALANCE_MIN_GAIN_SECONDS
        # Both plans are over budget: strictly lower slowest shard wins (preferring
        # timed shards when an unknown file pins overall max), or fewer shards at
        # the same slowest shard.
        if cand.known_max_load < current.known_max_load - 1.0:
            return True
        if max(cand.loads) < max(current.loads) - 1.0:
            return True
        if abs(max(cand.loads) - max(current.loads)) <= 1.0:
            return cand.count < current.count
        return False

    def pick_target(
        state: _Candidate,
        trying_fewer: bool,
        blocked: Set[Tuple[int, str, str, str]],
        allow_early_stop: bool = True,
    ) -> Optional[int]:
        units = state.units
        shard_of = state.shard_of
        loads = state.loads
        if trying_fewer and state.count > 1:
            target_shards = state.count - 1
            shard_of, loads = _pack_units(
                units,
                target_shards,
                max_shard_seconds,
                fan_out_caps_for(units, target_shards),
            )
        slowest_shard = max(range(len(loads)), key=lambda s: loads[s])
        on_slowest = [i for i, s in enumerate(shard_of) if s == slowest_shard]
        splittable_on_slowest = [i for i in on_slowest if can_crack(units[i], blocked)]
        if splittable_on_slowest:
            return max(
                splittable_on_slowest,
                key=lambda i: (units[i].seconds, units[i].file, units[i].name),
            )
        # A single timed indivisible unit alone on the slowest shard pins the
        # step unless we are trying to pack into fewer shards. Never stop early
        # for an untimed (guessed) file: known oversized work must still crack.
        if allow_early_stop and not trying_fewer and len(on_slowest) == 1:
            sole = units[on_slowest[0]]
            if keys[(sole.command_index, sole.file)] is not None:
                return None
        splittable_any = [i for i, u in enumerate(units) if can_crack(u, blocked)]
        if not splittable_any:
            return None
        return max(
            splittable_any,
            key=lambda i: (units[i].seconds, units[i].file, units[i].name),
        )

    best = evaluate(initial_units)
    working = best
    blocked: Set[Tuple[int, str, str, str]] = set()

    # Single-shard steps that already fit stay untouched on the file-first path.
    if not (best.count == 1 and max(best.loads) <= max_shard_seconds):
        reduce_budget = max_shard_seconds - SHARD_REDUCE_HEADROOM_SECONDS
        for _ in range(MAX_CRACK_STEPS):
            total = sum(u.seconds for u in working.units)
            min_possible = (
                1
                if reduce_budget <= 0
                else max(1, math.ceil(total / reduce_budget))
            )
            over_budget = max(working.loads) > max_shard_seconds
            best_over_budget = max(best.loads) > max_shard_seconds
            if over_budget:
                # When an indivisible test pins the finish time, cracking
                # other files can still pack into fewer shards at the same wall.
                trying_fewer = (
                    working.long_test is not None
                    and max(working.loads) > 0
                    and working.count > math.ceil(total / max(working.loads))
                )
            else:
                trying_fewer = working.count > min_possible
            even_share = total / max(working.count, 1)
            if (
                not over_budget
                and not best_over_budget
                and not trying_fewer
                and max(working.loads) - even_share < BALANCE_MIN_GAIN_SECONDS
            ):
                break
            target_index = pick_target(
                working,
                trying_fewer,
                blocked,
                allow_early_stop=not best_over_budget,
            )
            if target_index is None:
                break
            target = working.units[target_index]
            children = crack_children(target)
            next_units = (
                working.units[:target_index]
                + children
                + working.units[target_index + 1 :]
            )
            candidate = evaluate(next_units)
            if candidate.packed_bytes > MAX_PACKED_PLAN_BYTES:
                blocked.add(
                    (target.command_index, target.file, target.kind, target.name)
                )
                continue
            if is_better(candidate, best):
                best = candidate
            # Keep exploring from the raw cracked units so another file's
            # temporary collapse never reverts already-cracked work; `best`
            # always comes from collapse-restored `candidate`.
            if candidate.units == next_units:
                working = candidate
            else:
                raw_count, raw_shard_of, raw_loads, raw_long_test = _pack_and_trim(
                    next_units
                )
                working = _Candidate(
                    units=next_units,
                    count=raw_count,
                    shard_of=raw_shard_of,
                    loads=raw_loads,
                    known_max_load=max(raw_loads),
                    long_test=raw_long_test,
                    planned=[],
                    oversized=[],
                    extra_file_shards=0,
                    packed_bytes=0,
                )

    units = best.units
    count = best.count
    shard_of = best.shard_of
    loads = best.loads
    long_test = best.long_test
    planned = best.planned
    oversized = best.oversized

    return {
        "shards": count,
        "estimates": [round(load, 1) for load in loads],
        "commands": planned,
        "files": len(keys),
        "unknownFiles": unknown_files,
        "unknownFileSeconds": round(unknown_seconds, 1),
        "filteredUnknownFiles": filtered_unknown_files,
        "oversizedFiles": oversized,
        "overBudget": max(loads) > max_shard_seconds,
        "setupSeconds": round(setup_seconds, 1),
        "longTest": long_test,
        # Fewer shards would be slower or mix commands past the budget.
        "fewest": _mixed_within(units, shard_of, loads, max_shard_seconds),
        "timingSource": {
            k: (timings or {}).get(k) for k in ("buildNumber", "buildNumbers")
        },
    }


def fallback_shards(timeout_in_minutes: int) -> int:
    """The shards a step gets without timings, from its timeout: one if the
    timeout fits one shard's budget, else enough shards of
    FALLBACK_SHARD_SECONDS to cover it (at least two, at most
    MAX_NUMBER_OF_SHARDS). The timeout is the only size of the step the
    generator has: main's runs fit in it, sharded or not."""
    seconds = timeout_in_minutes * 60
    if seconds <= MAX_SHARD_SECONDS:
        return 1
    return min(
        MAX_NUMBER_OF_SHARDS, max(2, math.ceil(seconds / FALLBACK_SHARD_SECONDS))
    )


def fallback_plan(
    commands: List[Dict],
    timeout_in_minutes: int,
    reason: str,
    file_size,
) -> Dict:
    """Assign one step's test files to shards without timings.

    Args:
        commands: Per pytest command, as for plan().
        timeout_in_minutes: The step's timeout, which sets the shard count
            (fallback_shards()).
        reason: Why there are no timings, for the summary.
        file_size: Bytes of a repo-relative test file, the stand-in for its
            time: largest first, each to the shard with the fewest bytes.

    Returns:
        A plan in plan()'s shape, with "fallbackPlan" set to the reason and the
        timeout. No file is split by test, and "estimates" are empty.
    """
    units = [
        (index, file) for index, entry in enumerate(commands) for file in entry["files"]
    ]
    count = max(1, min(fallback_shards(timeout_in_minutes), len(units)))
    sizes = [float(file_size(file)) for _, file in units]
    shard_of, _ = _least_loaded(sizes, count)
    planned: List[Dict] = [{"files": {}, "split": {}} for _ in commands]
    for (index, file), shard in zip(units, shard_of):
        planned[index]["files"][file] = shard
    return {
        "shards": count,
        "estimates": [],
        "commands": planned,
        "files": len(units),
        "unknownFiles": [],
        "unknownFileSeconds": 0,
        "filteredUnknownFiles": [],
        "oversizedFiles": [],
        "overBudget": False,
        "setupSeconds": 0,
        "longTest": None,
        "fewest": False,
        "timingSource": {},
        "fallbackPlan": {"reason": reason, "timeoutMinutes": timeout_in_minutes},
    }


def _fallback_summary(step_key: str, result: Dict) -> str:
    fallback = result["fallbackPlan"]
    timeout = fallback["timeoutMinutes"]
    files = f"{result['files']} file{'s' if result['files'] != 1 else ''}"
    head = f"**Runtime sharding for `{step_key}`:** no timings ({fallback['reason']}); "
    if result["shards"] == 1:
        return head + (
            f"fallback: one job for {files}, as its {timeout}-min timeout fits "
            f"one shard's {MAX_SHARD_SECONDS / 60:.0f} min. The step runs as one "
            "job, as it would without sharding."
        )
    return head + (
        f"fallback: {result['shards']} shards by file size for {files}, from its "
        f"{timeout}-min timeout ({FALLBACK_SHARD_SECONDS / 60:.1f} min per shard). "
        "Without timings the split is a guess: shards may be unbalanced, and "
        "large files are not split by test."
    )


def summary(step_key: str, result: Optional[Dict], reason: str = "") -> str:
    """One paragraph on a plan, for the generator's log and annotations."""
    if result is None:
        return (
            f"**Runtime sharding for `{step_key}`:** no plan ({reason}). "
            "The step runs as one job, as it would without sharding."
        )
    if result.get("fallbackPlan"):
        return _fallback_summary(step_key, result)
    setup = result.get("setupSeconds", 0)
    if result["shards"] == 1 and not result["overBudget"]:
        return (
            f"**Runtime sharding for `{step_key}`:** its {result['files']} files "
            f"fit in one job ({result['estimates'][0] / 60:.1f} min of tests, "
            f"{setup / 60:.1f} min of setup)." + _setup_warning(setup)
        )
    estimates = ", ".join(f"{s / 60:.1f}" for s in result["estimates"])
    source = result["timingSource"]
    builds = len(source.get("buildNumbers") or [source.get("buildNumber")])
    allocation = (
        "one job" if result["shards"] == 1 else f"{result['shards']} shards"
    )
    text = (
        f"**Runtime sharding for `{step_key}`:** {allocation} for "
        f"{result['files']} file{'s' if result['files'] != 1 else ''}; "
        "estimated test time per shard (min): "
        f"{estimates}, after {setup / 60:.1f} min of setup in each. Timings: "
        f"median of {builds} main build"
        f"{'s' if builds != 1 else ''}, the newest {source.get('buildNumber')}."
    )
    if result["unknownFiles"]:
        text += (
            f" No timing, counted as {result['unknownFileSeconds']:.0f} s each: "
            + ", ".join(f"`{f}`" for f in result["unknownFiles"])
            + "."
        )
    if result.get("filteredUnknownFiles"):
        text += (
            f" No timing under a -m/-k filter, counted as "
            f"{MIN_UNKNOWN_FILE_SECONDS} s each: "
            + ", ".join(f"`{f}`" for f in result["filteredUnknownFiles"])
            + "."
        )
    if result["oversizedFiles"]:
        files = ", ".join(f"`{f}`" for f in result["oversizedFiles"])
        text += f" Split by test: {files}."
    long_test = result.get("longTest")
    if result["overBudget"] and long_test:
        minutes = f"{long_test['seconds'] / 60:.1f} min"
        budget = (MAX_SHARD_SECONDS - min(setup, MAX_SETUP_SECONDS)) / 60
        text += (
            f" :warning: `{long_test['name']}` takes {minutes} on its own, over "
            f"the {budget:.1f} min a shard has for tests. The planner cannot "
            f"split it further, so its shard needs at least {minutes} "
            "whatever the shard count."
        )
        if result["fewest"]:
            shards = f"{result['shards']} shard{'s' if result['shards'] != 1 else ''}"
            text += (
                f" {shards} is the fewest the planner finds that keep every shard within "
                f"{max(result['estimates']) / 60:.1f} min"
            )
            if len(result["commands"]) > 1:
                text += (
                    " and any shard running several commands within "
                    f"{budget:.1f} min"
                )
            text += "."
    elif result["overBudget"]:
        text += (
            f" :warning: At least one job is still over "
            f"{MAX_SHARD_SECONDS / 60:.0f} min with its setup."
        )
    return text + _setup_warning(setup)


def setup_too_long(result: Optional[Dict]) -> bool:
    return bool(result) and result.get("setupSeconds", 0) > MAX_SETUP_SECONDS


def _setup_warning(setup: float) -> str:
    if setup <= MAX_SETUP_SECONDS:
        return ""
    return (
        f" :warning: Setup takes {setup / 60:.1f} min per job on main, over the "
        f"{MAX_SETUP_SECONDS / 60:.0f}-min limit: worth checking why. The plan "
        f"charges {MAX_SETUP_SECONDS / 60:.0f} min of it."
    )


def plan_step(
    step_key: str,
    commands: List[str],
    working_dir: Optional[str],
    root: str,
    queue: AgentQueue,
    timeout_in_minutes: Optional[int] = None,
) -> Tuple[Optional[Dict], str]:
    """Plan an enrolled step from the checkout at `root`.

    Args:
        step_key: The step's key, for its timings.
        commands: The step's commands, as its YAML writes them.
        working_dir: The step's working_dir in the image.
        root: The vLLM checkout the generator runs in.
        queue: The queue the step runs on, to pick its timings.
        timeout_in_minutes: The step's own timeout, which sizes a fallback
            plan when main has no timings for it; None for no fallback.

    Returns:
        (the plan for runtime_shard_plugin.py, or None to run the step as one
        job; a summary of either for the log and annotations).

    """
    global _timings_error
    reason = ""
    result = None
    try:
        setup, tests = split_commands(commands)
        cwd = root
        if working_dir:
            workspace = CONTAINER_WORKSPACE.rstrip("/")
            if not (working_dir.rstrip("/") + "/").startswith(workspace + "/"):
                raise ValueError(f"working_dir {working_dir} is outside the checkout")
            cwd = os.path.join(root, os.path.relpath(working_dir, workspace))
        labels = command_labels(commands)
        discovered = [
            {
                "command": c,
                "span_label": labels[len(setup) + index],
                **discover(c, cwd, root),
            }
            for index, c in enumerate(tests)
        ]
        if not any(entry["files"] for entry in discovered):
            raise ValueError("no test files found")
        _timings_error = ""  # a stubbed fetch_timings leaves it alone
        timings = fetch_timings(step_key, queue)
        prefix = os.path.relpath(cwd, root).replace(os.sep, "/")
        prefix = "" if prefix == "." else prefix + "/"
        result = plan(
            discovered,
            timings,
            step_key=step_key,
            prefix=prefix,
            setup_count=len(setup),
            total_commands=len(commands),
        )
        if result is None:
            reason = (
                _timings_error
                if timings is None and _timings_error
                else "main has no timing for the step's files"
            )
            if timeout_in_minutes:
                result = fallback_plan(
                    discovered,
                    timeout_in_minutes,
                    reason,
                    lambda file: os.path.getsize(os.path.join(root, file)),
                )
            else:
                reason += "; no timeout_in_minutes to size a fallback plan"
        if result is not None:
            for index, (entry, planned) in enumerate(
                zip(discovered, result["commands"])
            ):
                _, words = env_and_words(entry["command"])
                position = len(setup) + index
                planned["args"] = words[1:]
                planned["prefix"] = prefix
                planned["label"] = f"Command ({position + 1}/{len(commands)})"
                planned["position"] = position
                # A test the plan doesn't name runs in the least-loaded shard
                # that runs the command at all; that shard also collects the
                # command's full inventory, a cost shard 0 shouldn't always pay.
                # A fallback plan has no estimates: its first owner.
                runs = owners(planned)
                estimates = result["estimates"]
                planned["fallback"] = (
                    min(runs, key=estimates.__getitem__) if estimates else runs[0]
                )
            if result["shards"] >= 2:
                env_bytes = len(
                    pack(
                        {
                            "shards": result["shards"],
                            "commands": result["commands"],
                            "key": step_key,
                        }
                    )
                )
                if env_bytes > MAX_PACKED_PLAN_BYTES:
                    raise ValueError(
                        f"packed shard plan is {env_bytes} bytes, over the "
                        f"{MAX_PACKED_PLAN_BYTES}-byte limit"
                    )
    except Exception as error:  # never block the step on its sharding
        result, reason = None, str(error)
    return result, summary(step_key, result, reason)


def owners(planned: Dict) -> List[int]:
    """The shards that run any of a planned command's tests."""
    shards = set(planned["files"].values())
    for split in planned["split"].values():
        split_shards = split["shards"]
        shards.update(
            split_shards.values() if isinstance(split_shards, dict) else split_shards
        )
    return sorted(shards)


def guard(command: str, planned: Dict, shards: int) -> str:
    """A job's command, run only by the shards that have its tests. The others
    say where they run instead of starting pytest to deselect everything.

    The command fails if it passed without the plugin applying the plan: a
    pytest that didn't load the plugin, or whose args didn't match the planned
    command's, would have run all of the command's tests in every shard, or
    none of them, and passed."""
    position = planned["position"]
    applied = f"{PLUGIN_DIR}/applied-{position}"
    # Each step exits on failure itself: a job runs its lines under `set -e`,
    # which ignores a failure inside a `&&` chain and goes on to the next line.
    # The command sits on its own line, so a trailing comment ends there. The
    # outer braces keep it one command in AMD's `&&`-joined list.
    command = (
        f"{{ export {COMMAND_ENV}={position} {APPLIED_ENV}={applied};"
        f" rm -f {applied} || exit $$?; {{\n{command}\n}} || exit $$?;"
        f' [ -f {applied} ] || {{ echo "runtime-shard: pytest ran without'
        " applying the shard plan (the plugin didn't load, or didn't match the"
        ' command); failing rather than run the wrong tests" >&2; exit 1; }; }'
    )
    runs = owners(planned)
    if len(runs) == shards:
        return command
    where = ", ".join(str(shard + 1) for shard in runs)
    return (
        f'case "$${{BUILDKITE_PARALLEL_JOB:-0}}" in\n'
        f"{'|'.join(str(shard) for shard in runs)})\n"
        f"{command}\n"
        ";;\n"
        f'*) echo "runtime-shard: this shard has no tests of this command;'
        f' they run in shard {where}" ;;\n'
        "esac"
    )


def plugin_source() -> str:
    """runtime_shard_plugin.py, packed for a shard job's environment."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), PLUGIN_MODULE)
    with open(path + ".py") as f:
        return base64.b64encode(zlib.compress(f.read().encode())).decode()


def shard_job_setup(checkout: str) -> List[str]:
    """Commands that install the plugin in a shard job, before its own. $$ is
    a literal $ in the uploaded pipeline.

    Args:
        checkout: Where this job can see the Buildkite checkout, the only
            place artifact_paths can upload the coverage records from.

    Returns:
        The commands.
    """
    unpack_plugin = (
        "import base64, os, sys, zlib; sys.stdout.write(zlib.decompress("
        f"base64.b64decode(os.environ['{PLUGIN_ENV}'])).decode())"
    )
    return [
        f'mkdir -p {PLUGIN_DIR} && python3 -c "{unpack_plugin}"'
        f" > {PLUGIN_DIR}/{PLUGIN_MODULE}.py",
        # On the path of whichever python runs pytest (a venv's included).
        f'export PYTHONPATH="{PLUGIN_DIR}$${{PYTHONPATH:+:$$PYTHONPATH}}"',
        # And in the site-packages of python3 and of pytest's python, which a
        # command that sets its own PYTHONPATH (PYTHONPATH=/vllm-workspace
        # pytest ...) doesn't replace. It exits 0: a failed copy only warns.
        f"python3 {PLUGIN_DIR}/{PLUGIN_MODULE}.py",
        f'export {COVERAGE_DIR_ENV}="{checkout}/{COVERAGE_DIR}"',
    ]


def annotate(step_key: str, text: str, style: str) -> None:
    """Best effort: outside Buildkite there is no agent to annotate with."""
    if not os.getenv("BUILDKITE"):
        return
    subprocess.run(
        [
            "buildkite-agent",
            "annotate",
            "--context",
            f"runtime-shard-{step_key}",
            "--style",
            style,
            text,
        ],
        check=False,
    )

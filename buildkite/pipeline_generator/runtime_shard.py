"""Runtime sharding for steps enrolled with `automatic_shard: true`, or by
the pipeline config's `automatic_shard_default`.

The pipeline generator plans an enrolled step's shards while it generates the
pipeline, from the vLLM checkout it runs in:

  discover  every test file each of the step's pytest commands names: its
            path arguments walked with pytest's file patterns, less its
            --ignore options.
  timings   main's median time per file for the step (ci.vllm.ai), with
            per-test medians for files over TESTS_OVER_SECONDS, and its
            median setup per job.
  plan      whole files into the fewest shards that keep each job, setup and
            tests, within the budget, largest file first (at most 10), then
            tries finer splits of slow files by function or test case when
            that reduces over-budget runtime, shard count, or imbalance. When
            one test alone is over it, only as many shards as finish no later.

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
from typing import Dict, List, NamedTuple, Optional, Tuple

from constants import AgentQueue

TIMINGS_URL = "https://ci.vllm.ai/api/timings/latest"
# When a step moves to the dedicated HAMi queue, main has no passing builds on
# the new queue yet. Fall back to the unshared queue on HTTP 404 so day-1 runs
# keep their shard plan; once main passes on the HAMi queue, the primary read
# returns 200 and plans from shared-run timings automatically.
TIMINGS_FALLBACK_QUEUE: Dict[AgentQueue, AgentQueue] = {
    AgentQueue.B200_K8S_HAMI: AgentQueue.B200_K8S,
}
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
# A balance-splitting candidate must cut the slowest shard by at least this
# many seconds before we split a file further (which re-runs shared setup).
_BALANCE_MIN_GAIN_SECONDS = 1.0
# A step that needs more gets the best balance of this many shards it finds,
# over the budget and flagged, rather than more jobs.
MAX_NUMBER_OF_SHARDS = 10
# Per-case timings are requested for files longer than this (5 min), so medium
# straggler files can be split without fetching per-case lists for tiny files.
TESTS_OVER_SECONDS = 300
# For the same job count, a finer split must
# cut the penalized slowest shard by at least this much to justify extra file
# imports and shared fixture setup.
FINE_MIN_GAIN_SECONDS = 30.0
# Dropping a shard from an already under-budget step requires at least this
# much headroom below the shard budget so variance does not push it over 20 min.
SHARD_REDUCE_HEADROOM_SECONDS = 60.0
# Bound the total delay from saving workers, even across successive splits.
MAX_REDUCTION_DELAY_SECONDS = 90.0
# Virtual cost per additional shard a split file spans, used to guard against
# repeating module setup for small gains.
SPLIT_EXTRA_SHARD_PENALTY_SECONDS = 55.0
# Compressed byte cap for the serialized commands of a shard plan, leaving
# headroom below Linux's 128 KiB per-environment-variable limit.
MAX_PACKED_PLAN_BYTES = 96 * 1024
# Limit how many files we try individually in a large suite.
MAX_SPLIT_FILES = 4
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
    for files over TESTS_OVER_SECONDS; None if the endpoint has none or is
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
        if (
            isinstance(last_error, urllib.error.HTTPError)
            and last_error.code == 404
            and queue in TIMINGS_FALLBACK_QUEUE
        ):
            return fetch_timings(step_key, TIMINGS_FALLBACK_QUEUE[queue])
    else:
        _timings_failures += 1
    _timings_error = str(last_error)
    print(f"runtime-shard: no timings for {step_key} ({last_error})", file=sys.stderr)
    return None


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


def _mixed_within(
    units: List[Tuple], shard_of: List[int], loads: List[float], budget: float
) -> bool:
    """Whether every shard that runs more than one command keeps to `budget`."""
    commands_of: List[set] = [set() for _ in loads]
    for unit, shard in zip(units, shard_of):
        commands_of[shard].add(unit[0])
    return all(len(c) == 1 or load <= budget for c, load in zip(commands_of, loads))


def _command_envelope(
    planned_cmd: Dict,
    args: List[str],
    prefix: str,
    position: int,
    total_commands: int,
    loads: List[float],
) -> Dict:
    """Attach the runtime metadata runtime_shard_plugin.py expects on a
    planned command, including its least-loaded owner as fallback shard."""
    runs = owners(planned_cmd)
    # A test the plan doesn't name runs in the least-loaded shard that runs the
    # command at all; that shard also collects the command's full inventory, a
    # cost shard 0 shouldn't always pay. A fallback plan has no estimates: its
    # first owner.
    if runs and loads:
        fallback = min(runs, key=lambda shard: round(loads[shard], 1))
    else:
        fallback = runs[0] if runs else 0
    return {
        **planned_cmd,
        "args": args,
        "prefix": prefix,
        "label": f"Command ({position + 1}/{total_commands})",
        "position": position,
        "fallback": fallback,
    }


def _packed_env_bytes(
    shard_count: int, envelope_commands: List[Dict], step_key: str
) -> int:
    """Compressed byte size of the RUNTIME_SHARD_PLAN environment variable."""
    return len(
        pack({"shards": shard_count, "commands": envelope_commands, "key": step_key})
    )


class _Plan(NamedTuple):
    units: List[Tuple]
    assigns: Dict
    shard_of: List[int]
    loads: List[float]
    long_test: Optional[Dict] = None

    def parts(self):
        """Map each split file's parts to their actual destination shards."""
        parts = {}
        for (index, file, part, _), shard in zip(self.units, self.shard_of):
            if part is not None:
                parts.setdefault((index, file), {})[part] = shard
        return parts

    def extra_imports(self):
        return sum(len(set(p.values())) - 1 for p in self.parts().values())

    @property
    def count(self):
        return len(self.loads)

    @property
    def slowest(self):
        return max(self.loads)


def _place(
    units, assigns, whole, max_number_of_shards, max_shard_seconds, all_timed
) -> _Plan:
    """Add jobs until the work fits, then trim around an indivisible long test."""
    sizes = [unit[3] for unit in units]
    most = min(max_number_of_shards, len(units))
    count = min(max(1, math.ceil(sum(sizes) / max_shard_seconds)), most)
    shard_of, loads = _least_loaded(sizes, count)
    while max(loads) > max_shard_seconds and count < most:
        if all_timed:
            counts = Counter(shard_of)
            if all(
                load <= max_shard_seconds or counts[i] == 1
                for i, load in enumerate(loads)
            ):
                break
        count += 1
        shard_of, loads = _least_loaded(sizes, count)

    result = _Plan(units, assigns, shard_of, loads)
    # An indivisible timed test can pin the finish time. Use fewer jobs
    # only if they finish no later and mixed commands still fit.
    longest = max(range(len(sizes)), key=sizes.__getitem__)
    if whole[longest] and sizes[longest] > max_shard_seconds and all_timed:
        result = result._replace(
            long_test={"name": whole[longest], "seconds": sizes[longest]}
        )
        for fewer in range(1, count):
            placement, trial = _least_loaded(sizes, fewer)
            if max(trial) <= max(loads) and _mixed_within(
                units, placement, trial, max_shard_seconds
            ):
                return result._replace(shard_of=placement, loads=trial)
    return result


def _prefer_finer(candidate: _Plan, best: _Plan, budget: float) -> bool:
    """Allow fewer jobs with headroom or a faster finish after repeated setup."""
    added = max(0, candidate.extra_imports() - best.extra_imports())
    penalty = added * SPLIT_EXTRA_SHARD_PENALTY_SECONDS
    gain = best.slowest - candidate.slowest
    if best.slowest > budget:
        if gain == 0:
            return candidate.count < best.count and not added
        return gain >= FINE_MIN_GAIN_SECONDS + penalty
    if candidate.count != best.count:
        # The first repeated import fits inside the usual setup reserve.
        reserve = max(SHARD_REDUCE_HEADROOM_SECONDS, penalty)
        return candidate.count < best.count and candidate.slowest <= budget - reserve
    return gain >= FINE_MIN_GAIN_SECONDS + penalty


def _compact_split(assign, owners):
    """Represent intact functions once, reserving case IDs for split functions."""
    by_function = {}
    for nodeid, part in assign.items():
        function = nodeid.split("[", 1)[0]
        by_function.setdefault(function, {})[nodeid] = owners[part]
    functions, cases = {}, {}
    for function, targets in by_function.items():
        shards = set(targets.values())
        if len(shards) == 1:
            functions[function] = shards.pop()
        else:
            cases.update(targets)
    split = {"shards": sorted(set(owners.values()))}
    if functions:
        split["functions"] = functions
    if cases:
        split["cases"] = cases
    return split


def _commands_for(plan: _Plan, count: int):
    planned = [{"files": {}, "split": {}} for _ in range(count)]
    for (index, file, part, _), shard in zip(plan.units, plan.shard_of):
        if part is None:
            planned[index]["files"][file] = shard
    for key, owners in plan.parts().items():
        index, file = key
        destinations = set(owners.values())
        if len(destinations) == 1:
            planned[index]["files"][file] = destinations.pop()
        else:
            planned[index]["split"][file] = _compact_split(plan.assigns[key], owners)
    return planned


def plan(
    commands: List[Dict],
    timings: Optional[Dict],
    max_shard_seconds: float = MAX_SHARD_SECONDS,
    max_number_of_shards: int = MAX_NUMBER_OF_SHARDS,
    step_key: str = "",
    prefix: str = "",
    setup_count: int = 0,
) -> Optional[Dict]:
    """Assign one step's test files to shards.

    Args:
        commands: Per pytest command of the step: {"command", "files",
            "selected"}, as from discover(), and optionally "span_label",
            the command's label on main's spans (command_labels()).
        timings: The timing endpoint's response for the step, or None.
        max_shard_seconds: Budget for one shard's job, setup and tests.
        max_number_of_shards: Upper bound on the number of shards.
        step_key: Step key included in the RUNTIME_SHARD_PLAN size check.
        prefix: Relative working_dir prefix included in the size check.
        setup_count: Number of leading setup commands, used to compute each
            pytest command's position and label for the size check.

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
    # A new reduction must leave room for the entire observed setup, even
    # when the existing placement policy caps its charge for slow setup.
    reduction_limit = max_shard_seconds - setup_seconds - SHARD_REDUCE_HEADROOM_SECONDS
    # From here on, the budget is the shard's test time.
    max_shard_seconds -= min(setup_seconds, MAX_SETUP_SECONDS)
    file_seconds = {}  # (preview, file) -> seconds on main
    scaled = set()  # adjusted case times cannot prove a single test runs long
    file_tests = {}  # (preview, file) -> {nodeid: seconds on main}
    previews: Dict[str, List[str]] = {}  # file -> previews main ran it under
    for timing in (timings or {}).get("files", []):
        key = (timing["command"], timing["file"])
        file_seconds[key] = timing["observedMs"] / 1000
        previews.setdefault(timing["file"], []).append(timing["command"])
        if timing.get("tests"):
            tests = {
                t["nodeid"]: t["observedMs"] / 1000 for t in timing["tests"]
            }

            # Missing case timings must not make a split look cheaper.
            # Preserve the file's observed duration as a lower bound.
            total = sum(tests.values())
            if total:
                if total < file_seconds[key]:
                    scaled.add(key)
                    for nodeid in tests:
                        tests[nodeid] *= file_seconds[key] / total
                file_tests[key] = tests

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
    filtered: Dict[int, bool] = {}
    seconds_of = {}
    for (index, file), key in keys.items():
        if key is not None:
            seconds_of[(index, file)] = file_seconds[key]
        else:
            if index not in filtered:
                filtered[index] = _picks_tests(commands[index]["command"])
            if filtered[index]:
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
        (index, file): len(set(labels)) == len(labels) and key == (labels[index], file)
        for (index, file), key in keys.items()
    }

    def pack(
        part_seconds: float,
        fit: bool = False,
        split_over: Optional[float] = None,
        fine_files: Tuple = (),
        by_case: bool = False,
    ) -> _Plan:
        """Cut each file over the threshold into parts of about `part_seconds`,
        each within it if `fit`, then pack the units into the fewest shards
        within the budget."""
        # One unit per file, or per part of a file over the split threshold.
        threshold = max_shard_seconds if split_over is None else split_over
        units = []  # (command index, file, part or None, seconds)
        whole = []  # per unit: its name if main timed it exactly and it can't be cut
        assigns: Dict[Tuple[int, str], Dict[str, int]] = {}

        for (index, file), key in keys.items():
            seconds = seconds_of[(index, file)]
            tests = file_tests.get(key) if key is not None else None
            selected = file in commands[index]["selected"]
            fine = (index, file) in fine_files
            if (
                (not fine and seconds <= threshold)
                or not tests
                or (selected and not exact[(index, file)])
            ):
                units.append((index, file, None, seconds))
                whole.append(file if exact[(index, file)] else None)
                continue
            # By test function, its parametrized cases together: they share
            # setup (a model, compiled kernels) that main paid once, in the
            # first case. Try smaller case splits only in the final pass.
            functions: Dict[str, float] = {}
            for nodeid, test_seconds in tests.items():
                function = nodeid.split("[")[0]
                functions[function] = functions.get(function, 0.0) + test_seconds
            groups: Dict[str, float] = {}  # a function, or one case of a big one
            group_of = {}
            for nodeid, test_seconds in tests.items():
                function = nodeid.split("[")[0]
                cut = functions[function] > max_shard_seconds or (fine and by_case)
                group = nodeid if cut else function
                group_of[nodeid] = group
                groups[group] = groups.get(group, 0.0) + test_seconds
            names = sorted(groups)
            # Fine splits enter the global packing individually. Otherwise keep
            # the original per-file groups as a conservative starting plan.
            parts = len(names) if fine else math.ceil(seconds / part_seconds)
            if fit:
                # Long groups can't share a part even when their total divides
                # evenly: groups over half a part need one each.
                halves = sum(1 for n in names if groups[n] > part_seconds / 2)
                parts = max(parts, halves)
            parts = min(len(names), parts)
            measured = exact[(index, file)] and key not in scaled
            if parts == 1:
                units.append((index, file, None, seconds))
                name = next(iter(tests)) if len(tests) == 1 else None
                whole.append(name if measured else None)
                continue
            if fine:
                part_of = list(range(parts))
                part_loads = [groups[n] for n in names]
            else:
                part_of, part_loads = _least_loaded([groups[n] for n in names], parts)
            # A part over the budget fits no shard: cut finer while one holds
            # several groups. A group over the budget alone can't be cut.
            while fit:
                groups_in = Counter(part_of)
                if not any(
                    load > part_seconds and groups_in[part] > 1
                    for part, load in enumerate(part_loads)
                ):
                    break
                parts += 1
                part_of, part_loads = _least_loaded([groups[n] for n in names], parts)
            part_of_group = dict(zip(names, part_of))
            assigns[(index, file)] = {
                nodeid: part_of_group[group_of[nodeid]] for nodeid in tests
            }
            alone = {}
            for name, part in zip(names, part_of):
                alone[part] = name if part not in alone else None
            for part, load in enumerate(part_loads):
                units.append((index, file, part, load))
                name = alone.get(part)
                whole.append(name if measured else None)

        return _place(
            units,
            assigns,
            whole,
            max_number_of_shards,
            max_shard_seconds,
            not unknown_files and not filtered_unknown_files,
        )

    def fits(candidate):
        even_share = max(1, sum(candidate.loads) / candidate.count)
        for key, parts in candidate.parts().items():
            shards = set(parts.values())
            seconds = seconds_of[key]
            if (
                seconds <= max_shard_seconds
                and len(shards) > math.ceil(seconds / even_share) + 1
            ):
                return False
        if not candidate.assigns:
            return True
        planned = _commands_for(candidate, len(commands))
        envelopes = [
            _command_envelope(
                cmd,
                args[i],
                prefix,
                setup_count + i,
                setup_count + len(commands),
                candidate.loads,
            )
            for i, cmd in enumerate(planned)
        ]
        return (
            _packed_env_bytes(candidate.count, envelopes, step_key)
            <= MAX_PACKED_PLAN_BYTES
        )

    args = [env_and_words(entry["command"])[1][1:] for entry in commands]

    # Try the original per-file cuts first. If the fastest cannot be
    # represented safely, keep the next valid cut before falling back.
    cuts = [pack(max_shard_seconds, fit=True), pack(max_shard_seconds)]
    share = sum(seconds_of.values()) / max_number_of_shards
    if share > max_shard_seconds:
        cuts.append(pack(share))
    for best in sorted(cuts, key=lambda cut: cut.slowest):
        if fits(best):
            break
    else:
        best = pack(max_shard_seconds, split_over=math.inf)

    # Keep the original balance policy for files above the old timing cutoff.
    # Smaller files must justify their extra imports in the fine pass below.
    old_cutoff = MAX_SHARD_SECONDS - MAX_SETUP_SECONDS
    if best.count > 1 and file_tests and math.isfinite(_BALANCE_MIN_GAIN_SECONDS):
        even_share = sum(seconds_of.values()) / best.count
        for target in (even_share, even_share / 2, even_share / 3):
            if target <= 0 or target >= max_shard_seconds:
                continue
            candidate = pack(target, split_over=max(even_share, old_cutoff))
            if (
                candidate.count <= best.count
                and candidate.slowest < best.slowest - _BALANCE_MIN_GAIN_SECONDS
                and fits(candidate)
            ):
                best = candidate

    # Try the largest files separately, then the oversized ones together.
    # Every candidate competes with a plan we can already run.
    if (best.count > 1 or best.slowest > max_shard_seconds) and file_tests:
        eligible = sorted(
            (
                k
                for k, timing in keys.items()
                if timing in file_tests and len(file_tests[timing]) > 1
            ),
            key=seconds_of.__getitem__,
            reverse=True,
        )[:MAX_SPLIT_FILES]
        large = [key for key in eligible if seconds_of[key] > max_shard_seconds]
        trials = [[key] for key in eligible]
        if len(large) > 1:
            trials.append(large)
        for group in trials:
            for by_case in (False, True):
                candidate = pack(
                    max_shard_seconds, fine_files=tuple(group), by_case=by_case
                )
                # Never accumulate the delay allowance across several cuts.
                reduction_limit = min(
                    reduction_limit, best.slowest + MAX_REDUCTION_DELAY_SECONDS
                )
                if (
                    best.slowest <= max_shard_seconds
                    and candidate.count < best.count
                    and candidate.slowest > reduction_limit
                ):
                    # The finer split may still finish earlier on the same workers.
                    sizes = [unit[3] for unit in candidate.units]
                    placement, loads = _least_loaded(sizes, best.count)
                    if not all(loads):  # No work for one of the retained jobs.
                        continue
                    candidate = candidate._replace(shard_of=placement, loads=loads)
                if _prefer_finer(candidate, best, max_shard_seconds) and fits(
                    candidate
                ):
                    best = candidate

    planned = _commands_for(best, len(commands))
    oversized = [file for cmd in planned for file in cmd["split"]]
    count, loads, long_test = best.count, best.loads, best.long_test
    units, shard_of = best.units, best.shard_of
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
            result["commands"] = [
                _command_envelope(
                    planned,
                    env_and_words(entry["command"])[1][1:],
                    prefix,
                    len(setup) + index,
                    len(commands),
                    result["estimates"],
                )
                for index, (entry, planned) in enumerate(
                    zip(discovered, result["commands"])
                )
            ]
            if result["shards"] >= 2:
                env_bytes = _packed_env_bytes(
                    result["shards"], result["commands"], step_key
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
        shards.update(split["shards"])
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

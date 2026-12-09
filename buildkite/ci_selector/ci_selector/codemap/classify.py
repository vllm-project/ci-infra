# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""The rules: a changed path -> the Claim that says which steps it needs.

Reads `state.py` for what is in the tree; `selection.py` writes the answer.
Every claim carries its rule name, pinned in claim.RULES, because narrowing
downstream needs to know which rule selected a step.

THE ONE HOME OF RULE ORDER. A docs-only diff short-circuits first, then table
claims, then per file the first matching claim wins:

  image-input -> world -> buildkite chain -> no-hardware -> graph -> no-code -> status-A
  (graph answers as colocated-tests inside the import cycle, and outside it for
  a closure that has gone hub-like)
  added-file family -> renamed-or-copied -> rust -> requirements-file ->
  release-ci -> exclusive-family scoped fail-open -> target-coverage ->
  package-data -> native-tests -> docker image-union deferral ->
  build-map-scoped fail-open -> inert floor -> terminal fail-open run-all.

Then `unions.py` adds what every path owes, then preflight escalations.

State is built at the diff BASE. At head the added files are already in the
graph, so the status-A rules would never fire.
"""

from __future__ import annotations

import ast
import dataclasses
import posixpath
import re
import subprocess
import tomllib
from pathlib import Path

import yaml
from step_vendors import EXACT_MIRROR, expand_document

from ..gitdiff import diff_files
from ..handwritten import (
    BUILD_ENV_MODULE,
    BUILD_ENV_READER,
    INERT_CI_PREFIXES,
    LEGACY_CI_FILES,
    PACKAGE_ROOTS,
    PR_PIPELINE,
    RELEASE_PIPELINE_FILES,
    REQUIREMENTS_BUILD_VALIDATED,
    RUST_GATE_ENV_VARS,
    RUST_PYO3_BRIDGE_FILE,
    RUST_TOOLCHAIN_FILES,
)
from . import (
    build_map,
    cmake_sources,
    colocation,
    hardware,
    native_ops,
    registry_diff,
    test_helpers,
)
from .claim import (
    EXTRA_WORLD_FILES,
    LINT_ONLY_PYPROJECT_TABLES,
    Claim,
    classify_world,
    docs_only,
    is_no_code,
    matches_source_dependency,
)
from .externals import DOCKER_DIR
from .graph.model_registry import resolve_module_name
from .pipeline.buildkite import CI_DIR
from .pipeline.step import PipelineConfig
from .pipeline.targets import working_dir_to_repo_rel
from .registered_names import config_list_names
from .repo import is_test_basename, is_test_file
from .selection import (
    Selection,
    _add_always_run,
    _apply_claim_to_pipeline,
    _apply_preflight,
    _apply_run_all,
    _directly_collects,
    _targets_cover,
)
from .state import (
    DiffContext,
    RepoState,
    _graph_known,
    run_files,
)
from .step_refs import (
    _direct_step_refs,
    _hardware_family_steps,
    hardware_steps_held,
)
from .unions import (
    _apply_image_input_union,
    _build_map_allowed,
)
from .worktree import full_graph_for

PRECOMMIT_CONFIG = ".pre-commit-config.yaml"


def select(
    state: RepoState,
    paths: list[str],
    *,
    base: str | None = None,
    head: str | None = None,
) -> Selection:
    # Read once and discarded, so a typo in any CI_SELECTOR_* switch kills the
    # run instead of changing behaviour on whichever diff first hits a rule.
    colocation.mode()
    build_map.mode()
    native_ops.mode()
    sel = Selection()
    sel.docs_affected, sel.docs_reasons = state.docs_deps.docs_affected(paths)
    if docs_only(paths):
        sel.docs_only = True
        sel.notes.append("docs-only diff: generator emits no steps at all")
        return sel
    ctx = _diff_context(state, base, head)
    # Table files go first: their claims can take over the routing of files the
    # same diff ADDED, so a new model file rides on its new registry entry
    # instead of failing open.
    table_claims: dict[str, Claim] = {}
    covered_added: dict[str, str] = {}  # added path -> table path covering it
    if ctx is not None:
        for path in dict.fromkeys(paths):
            if path in registry_diff.TABLE_FILES:
                claim, added, gave_up = _classify_table(state, path, ctx)
                if claim is not None:
                    table_claims[path] = claim
                    for a in added:
                        covered_added[a] = path
                else:
                    sel.notes.append(
                        f"{path}: no entry-level diff, {gave_up}. Routed by the "
                        "ordinary file rules instead, which reach more steps, "
                        "and any file this diff added that the table would have "
                        "carried falls back to its own rule."
                    )
    for path in dict.fromkeys(paths):
        if path in table_claims:
            claim = table_claims[path]
        elif path in covered_added:
            claim = Claim(
                "table-diff",
                f"{path} is a newly registered module; coverage carried by "
                f"{covered_added[path]}'s table claim",
            )
        else:
            claim = _classify(state, path, ctx)
        sel.claims.append(claim)
        sel.changed_step_keys |= claim.changed_step_keys
        for pipeline in claim.run_all:
            if pipeline not in sel.run_all:
                sel.run_all[pipeline] = f"{claim.rule}: {claim.detail}"
                sel.run_all_paths[pipeline] = path
        # A table claim covers the files it carries as much as the table.
        # evidence_paths replaces the path rather than joining it: the path
        # itself is never recorded, so keeping it would keep every step.
        carried = {a for a, t in covered_added.items() if t == path}
        weighed = set(claim.evidence_paths) or ({path} | carried)
        for pdata in state.pipelines:
            _apply_claim_to_pipeline(state, sel, claim, pdata, path, weighed)
    for path in dict.fromkeys(paths):
        if path in state.exclusive_disabled:
            sel.notes.append(
                f"{path}: cross-family module-level importer exists; "
                "hardware exclusion disabled (fail-open)"
            )
    _apply_preflight(state, sel)
    _apply_run_all(state, sel)
    _add_always_run(state, sel)
    return sel


def _diff_context(
    state: RepoState, base: str | None, head: str | None
) -> DiffContext | None:
    if not base or not head:
        return None
    try:
        files = diff_files(state.repo, base, head)
    except Exception:
        return None
    status = {f.path: f.status for f in files}
    renames = {f.path: f.old_path for f in files if f.old_path}
    for f in files:
        # Only a rename source vanishes. A copy source still exists at head, so
        # marking it deleted would be a quiet lie.
        if f.old_path and f.status == "R":
            status.setdefault(f.old_path, "D")
    return DiffContext(base=base, head=head, status=status, renames=renames)


# The frontend gate set to 0, as a shell assignment or as step env (which the
# key index renders as KEY=value).
_PYTHON_FRONTEND_PIN = re.compile(r"VLLM_USE_RUST_FRONTEND=([\"']?)0\1(?!\w)")


def _classify_rust(state: RepoState, path: str) -> Claim:
    """rust/ routes by which shipped artifact the file's crate feeds.

    Three legs replace the docker-image widening, which this rule opts out of
    because that widening borrows whole-context images and balloons the answer.
    The legs are steps opting into the binary via the gate env vars, where
    VLLM_USE_RUST_FRONTEND=0 pins the Python frontend and does not count; steps
    naming a workspace path in their own commands or scripts; steps on images
    that COPY the file in by name; and, for files reaching the PyO3 cdylib,
    the bridge file's whole claim, since that parser is imported with no env
    gate. Never droppable: a coverage row names Python functions and a .rs
    change is invisible to it.
    """
    ws = state.rust_workspace
    bucket = ws.bucket_of(path) or "root"
    # What the step runs and sets, never a test's literals: vllm#58885 sent a
    # rust change to an env-var listing test and a Dockerfile metadata test.
    needles = {*RUST_GATE_ENV_VARS, "rust/", *RUST_TOOLCHAIN_FILES}
    gate_steps = state.keys.steps_running(needles) & state.auto_step_ids
    # The Python frontend's e2e steps name the gate only to pin it off.
    gate_steps = {
        sid
        for sid in gate_steps
        if any(
            n in _PYTHON_FRONTEND_PIN.sub("", state.keys.commands[sid]) for n in needles
        )
    }
    image_steps: set[str] = set()
    for df in state.artifacts.explicit_images_of(path):
        if hardware.family_of_path(df):
            image_steps |= state.artifacts.self_builders.get(df, set())
            image_steps |= state.artifacts.producers_of.get(df, set())
    image_steps -= {s for s in image_steps if s.startswith(f"{PR_PIPELINE}:")}
    image_steps &= state.auto_step_ids
    claim = Claim(
        "rust",
        f"{path}: {bucket} crate bucket; {len(gate_steps)} gate-env steps + "
        f"{len(image_steps)} hardware-image steps",
        step_ids=gate_steps | image_steps,
    )
    # vllm#59744 removed the bridge; classifying a file that no longer exists
    # finds no claim and fails open, which ran every step on each root or
    # cdylib change. With no bridge there is no Python consumer to borrow from.
    if bucket in ("cdylib", "root") and (state.repo / RUST_PYO3_BRIDGE_FILE).is_file():
        bridge = _classify(state, RUST_PYO3_BRIDGE_FILE, None)
        claim.step_ids |= bridge.step_ids
        claim.test_files |= bridge.test_files
        claim.run_all |= bridge.run_all
        claim.step_detail.update(
            {
                sid: f"via {RUST_PYO3_BRIDGE_FILE}: {d}"
                for sid, d in bridge.step_detail.items()
            }
        )
        claim.step_rule.update(bridge.step_rule)
        claim.detail += f"; + the PyO3 bridge claim ({RUST_PYO3_BRIDGE_FILE})"
    return claim


def _classify_requirements(state: RepoState, path: str) -> Claim | None:
    """A requirements file: route to the steps that install it by name plus its
    device family's jobs, since the filename names the device. A shared file
    gets its breadth from the docker-image widening instead, because every
    platform's image installs it. No such step and no family falls through to
    the fail-open.

    A build-validated file (lint, dev) exists for tooling no test imports, so
    its honest reach is the steps naming it plus the always-run builds and its
    claim opts out of that widening. The manual-only fall-through applies there
    too.
    """
    if path in REQUIREMENTS_BUILD_VALIDATED:
        # Tooling no test imports: the always-run builds validate it.
        # Steps that install it by name, from their own commands or scripts.
        users = _direct_step_refs(state, path) | state.keys.steps_running({path})
        return Claim(
            "requirements",
            f"{path}: build-validated; the always-run builds install it, plus "
            f"{len(users)} steps naming it",
            step_ids=users,
            image_union_exempt=True,
        )
    family = hardware.requirements_family_of_path(path)
    fam_steps = state.family_steps(family) if family else set()
    # Steps installing the file by name, then its device family: derived from
    # what the steps run, not from what they declare.
    step_ids = (
        _direct_step_refs(state, path) | state.keys.steps_running({path}) | fam_steps
    )
    if step_ids & state.auto_step_ids:
        return Claim(
            "requirements",
            f"{path}: declaring steps + {family or 'no'} device family",
            step_ids=step_ids,
        )
    if step_ids:
        # Manual-only coverage would select nothing at all, so fall through.
        return None
    if family:
        return Claim(
            "requirements",
            f"{path} maps to {family}; that device runs only on an "
            "external/unmodeled pipeline; nothing to run",
        )
    return None


# Directories too shallow and too shared for "sits beside a test target" to
# mean anything. `.buildkite/` joins the package roots because scripts live
# directly in it next to every pipeline yaml, and co-location there would make
# a yaml a dependency of whatever step runs one. Its SUBdirectories are fine
# and are where the real ownership is.
_ROOT_PREFIXES = tuple(f"{root}/" for root in PACKAGE_ROOTS) + (CI_DIR + "/",)


def _classify_native_tests(state: RepoState, path: str) -> Claim | None:
    """A kernel file routed by its own ops instead of by a declaration: the
    steps running the tests that name its ops, plus direct references, plus
    its device family. Declines without derived evidence, so a file with no
    ops keeps the fall-through below.

    This reaches everything the declared lists reached, except where the build
    map proves the file cannot compile into that step's family."""
    # The switch means "the op parse is not to be trusted"; routing must stand
    # down with it, same as the drop pass, or selection rides disarmed
    # evidence with no declared fallback behind it.
    if not state.native_ops.owns(path) or native_ops.mode() != "on":
        return None
    tests = state.native_ops.test_files_for(path)
    core: set[str] = set(_direct_step_refs(state, path))
    for tf in tests:
        core |= _steps_targeting(state, tf)
    if not core & state.auto_step_ids:
        return None
    step_ids = set(core)
    detail = (
        f"{path}: routed by its op joints ({len(tests)} op-referencing test "
        f"files -> {len(core)} steps)"
    )
    family = hardware.family_of_path(path)
    if family:
        step_ids |= state.family_steps(family)
        detail += f" + {family} device family ({len(step_ids - core)} more steps)"
    return Claim("native-tests", detail, step_ids=step_ids)


def _workdir_affinity_steps(state: RepoState, path: str) -> set[str]:
    """Steps whose declared working_dir covers `path`, meaning the whole tree
    is that job's. The Examples step spells its commands relative to the
    examples tree, so an example it does not invoke is still its business.
    Package roots and the default tests workdir are excluded."""
    out: set[str] = set()
    for p in state.pipelines:
        for s in p.steps:
            cwd = working_dir_to_repo_rel(s.working_dir)
            if not cwd or cwd + "/" in _ROOT_PREFIXES:
                continue
            if path.startswith(cwd + "/"):
                out.add(s.step_id)
    return out


def _steps_targeting(state: RepoState, path: str, *, siblings: bool = True) -> set[str]:
    """Steps whose targets cover a tests-side file, five ways: a directory
    target holding it, a .py target sitting beside it, a direct data or script
    reference, workdir affinity, and for a conftest or __init__ any target
    under its directory, since those affect everything below them.

    siblings=False drops the beside-a-.py-target leg, which is a guess at
    relatedness, not a reference; the inert veto needs an actual reference."""
    covering: set[str] = set()
    base = path.rsplit("/", 1)[-1]
    subtree = base in ("conftest.py", "__init__.py")
    file_dir = path.rsplit("/", 1)[0]
    dir_prefix = file_dir + "/"
    for p in state.pipelines:
        for sid, st in p.targets.items():
            if path in st.data_files or path in st.scripts_seen:
                covering.add(sid)
                continue
            for t in st.targets:
                if subtree and t.path.startswith(dir_prefix):
                    covering.add(sid)
                    break
                if t.path == path:
                    # A step invoking the file itself.
                    covering.add(sid)
                    break
                if not t.path.endswith(".py"):
                    if path.startswith(t.path.rstrip("/") + "/"):
                        covering.add(sid)
                        break
                elif siblings and "/" in t.path:
                    # The file must sit in the test's own directory or one
                    # level up. A deep descendant of a shallow parent is not a
                    # dependency of a test that merely lives there.
                    parent = t.path.rsplit("/", 1)[0]
                    if parent + "/" not in _ROOT_PREFIXES and parent in (
                        file_dir,
                        file_dir.rsplit("/", 1)[0],
                    ):
                        covering.add(sid)
                        break
    return covering | _workdir_affinity_steps(state, path)


_CMAKE_ROOT_REF = re.compile(
    r"\$\{CMAKE_(?:SOURCE_DIR|CURRENT_LIST_DIR|CURRENT_SOURCE_DIR)\}/([\w./-]+)"
)
_CMAKE_REFS: dict[str, frozenset[str]] = {}


def _cmake_named_files(state: RepoState) -> frozenset[str]:
    """Repo files the native build names by path from its CMake sources:
    CMakeLists.txt and cmake/**/*.cmake, as ${CMAKE_SOURCE_DIR}/<path> and
    its kin. cmake/hipify.py runs as a build command and the stable-ABI patch
    is applied during the build; nothing compiles either, so the build map
    does not know them. Paths are read against the repo root, which holds for
    the top-level CMakeLists.txt and for cmake/utils.cmake's SOURCE_DIR refs;
    a CURRENT_LIST_DIR ref in a nested file resolves wrong and simply matches
    nothing, so it can only miss a file, never invent one."""
    key = str(state.repo)
    if key not in _CMAKE_REFS:
        root = Path(state.repo)
        sources = [root / "CMakeLists.txt", *sorted((root / "cmake").rglob("*.cmake"))]
        found: set[str] = set()
        for src in sources:
            try:
                text = src.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            for ref in _CMAKE_ROOT_REF.findall(text):
                if (root / ref).is_file():
                    found.add(ref)
        _CMAKE_REFS[key] = frozenset(found)
    return _CMAKE_REFS[key]


def _reached_by_nothing(state: RepoState, path: str) -> bool:
    """True when no derived surface reaches the file: no step targets it, no
    key routes it, no image COPYs it, no native build compiles it, and its path
    or module name is in no step's command text. No job can then execute it.

    The command-text needle is the path or dotted module name, not a bare
    basename, which carries no identity."""
    if _steps_targeting(state, path, siblings=False):
        return False
    if state.keys.for_file(path):
        return False
    if path in state.docker_inputs:
        return False
    # A file the native build compiles or includes is reached by every job
    # that builds, whatever the knob scoping it says. Declarations used to be
    # what caught cmake/cpu_extension.cmake here.
    if path in state.build_map.families:
        return False
    # A file the build runs or applies by path, like cmake/hipify.py, reaches
    # every job that builds even though nothing compiles it.
    if path in _cmake_named_files(state):
        return False
    needles = {path}
    if path.endswith(".py"):
        needles.add(path[: -len(".py")].replace("/", "."))
    return not any(
        n in text for text in state.keys.searchable.values() for n in needles
    )


def _named_in_invoked_tests(state: RepoState, path: str) -> bool:
    """Whether an auto-run test names the file in a string literal. The
    searchable text excludes directory-target test literals, so a by-name
    loader in such a test is only visible here."""
    stem = path.rsplit("/", 1)[-1].removesuffix(".py")
    dotted = path.removesuffix(".py").replace("/", ".")
    lits = state.full.graph.string_literals
    return any(
        (found := lits.get(tf)) and (stem in found or dotted in found)
        for tf in state.invoked
    )


def _list_entries(state: RepoState, path: str, ref: str | None) -> set[str]:
    """The entries of a config list at `ref`, or on the base checkout when
    None: one relative path per line, blanks and comments skipped as the
    harness does. A yaml list maps `common` and each platform to its entries;
    any platform may run them, so all are entries. Empty when it cannot be
    read."""
    if ref is None:
        try:
            text = (Path(state.repo) / path).read_text()
        except (OSError, UnicodeDecodeError):
            return set()
    else:
        proc = subprocess.run(
            ["git", "-C", str(state.repo), "show", f"{ref}:{path}"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return set()
        text = proc.stdout
    return set(config_list_names(path, text))


# What a config-list harness lists: its configs and the lists themselves.
_CONFIG_SUFFIXES = (".yaml", ".yml", ".json", ".txt")
# The harness's own default, for a step that passes no list: gsm8k's conftest
# adds the option with default="configs/models-small.txt".
_LIST_DEFAULT = re.compile(
    r"""["']--config-list-file["'].*?default\s*=\s*["']([^"']+)["']""", re.S
)


def _default_list(state: RepoState, config_dir: str) -> str | None:
    """The default config list of the nearest conftest at or above
    `config_dir` that declares one, resolved against its directory."""
    d = config_dir
    while d.startswith("tests"):
        try:
            text = (Path(state.repo) / d / "conftest.py").read_text()
        except (OSError, UnicodeDecodeError):
            text = ""
        m = _LIST_DEFAULT.search(text)
        if m:
            return posixpath.normpath(posixpath.join(d, m.group(1)))
        if "/" not in d:
            break
        d = d.rsplit("/", 1)[0]
    return None


def _config_list_readers(
    state: RepoState, path: str, covering: set[str], ctx: DiffContext | None
) -> set[str]:
    """Of the steps covering a tests-side file, the ones that can read it.

    A config-list harness (tests/evals/gsm8k and its kind) parametrizes over
    the files a step's --config-list-file names, relative to the list's own
    directory. Every step running the harness test sits beside every config,
    so the directory legs of _steps_targeting hand each config to all of them.
    vllm#56740 added one Blackwell config and its line in one list, and every
    gsm8k step came along: turboquant, kv-offload, watermarking.

    Config-like files only (yaml, json, txt). A step reading a
    --config-list-file from the file's directory keeps the file only when it
    is that list or one of its entries, at base or head. A step naming the
    file directly (a data file, a script, a target) keeps it. A step passing no list reads the harness
    default when there is one: the KV-offload steps run a test beside the
    configs that reads none of them. With no list and no default in that
    directory (a templated name the parser could not resolve, another harness)
    the step is kept: it could read anything."""
    if not path.endswith(_CONFIG_SUFFIXES):
        return covering
    config_dir, _, name = path.rpartition("/")
    refs: list[str | None] = [None] if ctx is None else [ctx.base, ctx.head]
    default = _default_list(state, config_dir)
    if default is not None and default.rpartition("/")[0] != config_dir:
        default = None
    entries: dict[str, set[str]] = {}
    kept: set[str] = set()
    for p in state.pipelines:
        for sid, st in p.targets.items():
            if sid not in covering:
                continue
            if (
                path in st.data_files
                or path in st.scripts_seen
                or any(t.path == path for t in st.targets)
            ):
                kept.add(sid)
                continue
            lists = [
                d
                for d in getattr(st, "config_lists", ())
                if d.rpartition("/")[0] == config_dir
            ]
            if not lists and default is not None:
                lists = [default]
            if not lists:
                kept.add(sid)
                continue
            for lst in lists:
                if lst not in entries:
                    entries[lst] = set().union(
                        *(_list_entries(state, lst, ref) for ref in refs)
                    )
                if name in entries[lst]:
                    kept.add(sid)
                    break
    # Steps the loop never saw (ride-along, workdir affinity) stay as they were.
    seen = {sid for p in state.pipelines for sid in p.targets}
    return kept | (covering - seen)


def _classify_testside(
    state: RepoState,
    path: str,
    ride_along: frozenset[str] | set[str] = frozenset(),
    ctx: DiffContext | None = None,
) -> Claim | None:
    """A leaf-side file the import graph cannot see: an unimported script,
    yaml or data file, or an added __init__. Routed by step-target coverage. An
    added test file is exempt, keeping the added-test rule's direction.

    `examples/` is included but does NOT stop here, and that asymmetry is the
    point. For tests and benchmarks, no covering step IS the answer: those
    trees exist to be run by a step. The Examples step names each example as a
    file target with no directory target, so the directory leg can never fire
    for them. The step's working_dir covers that tree instead, and a path even
    that cannot reach falls through to the rules below rather than zeroing.
    """
    if not path.startswith(("tests/", "benchmarks/", "examples/")):
        return None
    if path.endswith(".py") and is_test_basename(path):
        return None
    covering = _steps_targeting(state, path) | set(ride_along)
    covering = _config_list_readers(state, path, covering, ctx)
    if covering & state.auto_step_ids:
        step_ids = set(covering)
        detail = (
            f"{path} is a tests-side file outside the import graph; "
            f"{len(covering)} steps' targets cover its directory"
        )
        if path.startswith("examples/"):
            # A device-named example keeps its family, as the declared route
            # gave it.
            family = hardware.family_of_path(path)
            if family:
                step_ids |= state.family_steps(family)
                detail += f" + {family} device family"
        return Claim("target-coverage", detail, step_ids=step_ids)
    if covering:
        return Claim(
            "target-coverage",
            f"{path} is a tests-side file outside the import graph; covered "
            "only by manual-only steps; nothing to auto-run",
            step_ids=covering,
        )
    if path.startswith("examples/"):
        return None  # non-terminal: let the rules below route it
    return Claim(
        "target-coverage",
        f"{path} is a tests-side file with no importer, no covering step "
        "target, and no step script/data reference; nothing to run",
    )


def _is_trivial_init(text: str) -> bool:
    """Empty or docstring-only after parsing (SPDX headers are comments)."""
    try:
        body = ast.parse(text).body
    except SyntaxError:
        return False
    if not body:
        return True
    return (
        len(body) == 1
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    )


def _auto_run_hits(state: RepoState, test_files: set[str], script_files: set[str]):
    """(invoked tests, auto-run scripts): the direction signal the graph rule
    and the added/package rules share."""
    invoked = test_files & state.invoked
    auto_scripts = {
        f
        for f in script_files
        if f in state.auto_run_files
        or (state.auto_prefixes and f.startswith(state.auto_prefixes))
    }
    return invoked, auto_scripts


def _classify_added_init(state: RepoState, path: str, ctx: DiffContext) -> Claim | None:
    """An added empty __init__.py under vllm/. It only affects whether its
    package subtree imports, so the consumers are that subtree's reverse
    closure. Anything non-trivial, unreadable at head, or in a brand-new
    package falls through to the fail-open."""
    text = registry_diff.git_show(state.repo, ctx.head, path)
    if text is None or not _is_trivial_init(text):
        return None
    pkg = path[: -len("__init__.py")]
    graph = state.full.graph
    base_files = [
        f for f in state.full.index.file_to_module if f.startswith(pkg) and f != path
    ]
    if not base_files:
        return None
    closure = graph.reverse_closure(set(base_files))
    test_files = {f for f in closure if is_test_file(f)}
    script_files = run_files(state, closure)
    invoked, auto_scripts = _auto_run_hits(state, test_files, script_files)
    if not invoked and not auto_scripts:
        return None
    return Claim(
        "added-trivial-init",
        f"{path} is a new trivial __init__ (empty/docstring-only at head); it "
        f"affects only its package subtree; routed to the subtree's reverse "
        f"closure ({len(base_files)} base files)",
        test_files=test_files | script_files,
    )


def _cycle_colocated_tests(state: RepoState, module: str) -> set[str] | None:
    """The co-located tests standing in for one cycle member's reverse closure.

    Inside the import cycle reach is not a routing signal: every member reaches
    every other, so a closure cannot discriminate between them. These are the
    answer the `.py` cycle arm already gives for that.

    None means "no answer here" and the caller keeps the closure, which is
    every way of not knowing: rule off, module outside the cycle, no co-located
    tests, or tests no auto-run step collects. That last one is the closure's
    own question, so it is left to the closure.
    """
    if colocation.mode() == "off":
        return None
    if module not in state.full.import_cycle().reach_blind:
        return None
    implicated, _ = colocation.implicated_tests(state, module)
    if not implicated & state.invoked:
        return None
    return set(implicated)


def _classify_package_data(state: RepoState, path: str) -> Claim | None:
    """A non-Python asset under vllm/ the graph cannot reach. Routed to the
    reverse closure of its owning package, meaning the nearest parent directory
    with Python in it, where the loader lives, plus a device-family floor read
    off the filename. Stops before the bare vllm root, which would be a
    run-all in disguise. An owning module inside the import cycle routes by
    its co-located tests instead, since reach cannot discriminate in there."""
    if not path.startswith("vllm/") or path.endswith(".py"):
        return None
    index = state.full.index
    graph = state.full.graph
    d = path.rsplit("/", 1)[0]
    owning: list[str] = []
    while "/" in d:
        owning = [f for f in index.file_to_module if f.rsplit("/", 1)[0] == d]
        if owning:
            break
        d = d.rsplit("/", 1)[0]
    if not owning:
        return None
    test_files: set[str] = set()
    swapped = 0
    for f in owning:
        colocated = _cycle_colocated_tests(state, f)
        if colocated is None:
            test_files |= _boot_gated_tests(state, f, graph.reverse_closure({f}))
            continue
        test_files |= colocated
        swapped += 1
    # Scripts come off the package's whole reach either way: a member reaches
    # the same ones whether its tests come from reach or co-location, and the
    # closure of the union is the union of the closures.
    script_files = run_files(state, graph.reverse_closure(set(owning)))
    filename = path.rsplit("/", 1)[-1]
    family = hardware.family_of_filename(filename, path)
    device_scope = hardware.device_name_of_filename(filename, path)
    # A tuning file for one device matters only to that device's jobs, so
    # scope the family floor to the device the filename names.
    fam_steps = (
        {
            s.step_id
            for p in state.pipelines
            for s in p.steps
            if hardware.step_in_family(s, family)
            and not (
                device_scope
                and hardware.device_scoped_out(s, device_scope, state.gpu_name_aliases)
            )
        }
        if family
        else set()
    )
    invoked, auto_scripts = _auto_run_hits(state, test_files, script_files)
    if not invoked and not auto_scripts and not (fam_steps & state.auto_step_ids):
        return None
    detail = (
        f"{path}: non-Python asset owned by {d}/; routed to the owning "
        "modules' reverse-closure tests"
    )
    if swapped:
        detail += (
            f"; {swapped} of {len(owning)} owning modules are inside the "
            "import cycle and routed by co-located tests instead"
        )
        if swapped < len(owning):
            detail += (
                f"; the other {len(owning) - swapped} keep their closures, "
                "which bound the answer"
            )
    if family:
        detail += f"; {family} device family from filename adds {len(fam_steps)} steps"
    if device_scope:
        detail += f"; scoped to device {device_scope}"
    return Claim(
        "package-data",
        detail,
        test_files=test_files | script_files,
        step_ids=fam_steps,
        device_scope=device_scope,
    )


def _head_graph(state: RepoState, ctx: DiffContext):
    """The FullGraph at the diff head, or None on any failure, which sends the
    caller to the fail-open chain."""
    try:
        return full_graph_for(state.repo, ctx.head)
    except Exception:
        return None


def _covers_auto_step(state: RepoState, path: str, test_files: set[str]) -> bool:
    """True when some auto-run, non-excluded base step's targets cover a
    member. Mirrors _apply_claim_to_pipeline, so a head-closure claim mapping
    to no live step falls through instead of selecting nothing."""
    for p in state.pipelines:
        for step in p.steps:
            if step.step_id not in state.auto_step_ids:
                continue
            st = p.targets.get(step.step_id)
            if hardware.device_excluded_for_path(
                path, step.device, step
            ) and not _directly_collects(st, path):
                continue
            if st is not None and _targets_cover(st, test_files):
                return True
    return False


def _classify_added_head_closure(
    state: RepoState, path: str, ctx: DiffContext
) -> Claim | None:
    """An added vllm/ file the base graph cannot see. Consult a graph built at
    HEAD, where its importers and same-diff tests exist, and map the resulting
    tests onto base steps. An empty closure falls through to the fail-open: a
    file nothing reaches at head may be loaded dynamically, and "nothing to
    run" is the one answer we cannot risk."""
    head_full = _head_graph(state, ctx)
    if head_full is None:
        return None
    closure = head_full.graph.reverse_closure({path})
    cover = {f for f in closure if is_test_file(f)} | run_files(state, closure)
    if not cover or not _covers_auto_step(state, path, cover):
        return None
    # A new file is reached only through its importers. When every non-test
    # one changed in this same diff, what can reach it is those changes, and
    # the record can weigh them: a step whose row never calls the changed
    # importer code never reaches the new file. vllm#58686 added a module one
    # changed function of hf.py calls, and its closure (nearly every step
    # through hf.py) was held undroppable. Any importer the diff did not touch
    # keeps the old non-droppable routing.
    reverse = getattr(head_full.graph, "reverse", None) or {}
    importers = {
        f
        for f in reverse.get(path, set())
        if not is_test_file(f) and not f.startswith(("examples/", "benchmarks/"))
    }
    changed = importers and all(ctx.status.get(f) in ("M", "A", "R") for f in importers)
    detail = (
        f"{path} is new; routed via its HEAD reverse closure "
        f"({len(cover)} test/script dependents mapped onto base steps)"
    )
    if not changed:
        return Claim("added-head-closure", detail, test_files=cover)
    return Claim(
        "added-head-closure",
        detail + f"; weighed by its changed importers {sorted(importers)[:3]}",
        test_files=cover,
        droppable_test_files=True,
        evidence_paths=frozenset({path} | importers),
    )


_HUNK_RANGE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _op_named(text: str, ops: frozenset[str]) -> set[str]:
    """Ops a line names as a callable or a registration: `op(`, `"op(` or
    `"op"`, or a helper spelled `op_<suffix>(` such as `op_caller(`."""
    return {op for op in ops if re.search(rf'\b{re.escape(op)}(?:_\w+)?\s*[("]', text)}


_SCOPE_OPENER = re.compile(r'\b(namespace\b|extern\s+"C")')


def _function_headers(lines: list[str]) -> list[int | None]:
    """Per line, the index of the line opening the top-level body it belongs
    to (the line holding that body's `{`), or None. A namespace or extern "C"
    block is not a body: functions inside it are top-level. A signature line
    before its `{` belongs to the body it opens. Braces in strings and
    comments are rare enough here to ignore; a miss only makes a line
    unattributable, which keeps the whole file."""
    out: list[int | None] = [None] * len(lines)
    stack: list[bool] = []  # per open brace: is it a function body level
    body_depth = 0
    opener = None
    pending: list[int] = []  # depth-0 lines since the last boundary
    for i, text in enumerate(lines):
        code = text.split("//", 1)[0]
        started_in_body = body_depth > 0
        for ch in code:
            if ch == "{":
                scope = body_depth == 0 and bool(_SCOPE_OPENER.search(code))
                if body_depth == 0 and not scope:
                    opener = i
                stack.append(not scope)
                if not scope:
                    body_depth += 1
            elif ch == "}" and stack:
                if stack.pop():
                    body_depth -= 1
        if started_in_body or body_depth > 0:
            out[i] = opener
            for j in pending:
                out[j] = opener
            pending = []
        else:
            stripped = code.strip()
            if not stripped or stripped.endswith((";", "}")):
                pending = []
            else:
                pending.append(i)
    return out


def _statement_op(lines: list[str], idx: int, ops: frozenset[str]) -> str | None:
    """Walk back to the statement's first line, where a prototype, a call or
    a registration names its op. A boundary first: no single op."""
    for i in range(idx, max(-1, idx - 40), -1):
        stripped = lines[i].strip()
        if i != idx and (not stripped or stripped.endswith((";", "{", "}"))):
            return None  # the previous statement ended: no op named this one
        found = _op_named(lines[i], ops)
        if len(found) == 1:
            return found.pop()
        if found:
            return None
    return None


_CALLABLE = re.compile(r"([A-Za-z_]\w*)\s*(?:<[^()]*>)?\s*\(")


def _header_name(lines: list[str], opener: int) -> str | None:
    """The function a body belongs to: the identifier before the first paren
    of its header, which runs back from the `{` line to a boundary."""
    parts: list[str] = []
    for i in range(opener, max(-1, opener - 20), -1):
        stripped = lines[i].strip()
        if i != opener and (not stripped or stripped.endswith((";", "}"))):
            break
        parts.insert(0, lines[i].split("{", 1)[0] if i == opener else lines[i])
    m = _CALLABLE.search(" ".join(parts))
    return m.group(1) if m else None


def _enclosing_ops(
    lines: list[str], lineno: int, ops: frozenset[str], headers: list[int | None]
) -> frozenset[str] | None:
    """The ops a line serves (1-based `lineno`), or None when unknown. The
    statement first: a prototype, a registration inside a macro body, or a
    call spanning lines names one op. Then the function around it: named for
    an op, or called within this file only by functions that serve ops."""
    idx = lineno - 1
    if not 0 <= idx < len(lines):
        return None
    op = _statement_op(lines, idx, ops)
    if op is not None:
        return frozenset({op})
    if headers[idx] is None:
        return None
    name = _header_name(lines, headers[idx])
    if name is None:
        return None
    return _function_ops(lines, name, ops, headers, frozenset())


def _function_ops(
    lines: list[str],
    name: str,
    ops: frozenset[str],
    headers: list[int | None],
    seen: frozenset[str],
) -> frozenset[str] | None:
    """The ops a function serves: the one it is named for, or else the ops
    of every same-file function calling it, five levels deep at most (a
    device helper, its kernel, the launcher, the caller, the op). None when
    any path ends somewhere unknown."""
    named = _op_named(f"{name}(", ops)
    if len(named) == 1:
        return frozenset(named)
    if named or name in seen or len(seen) >= 5:
        return None
    seen = seen | {name}
    callers: set[str] = set()
    call = re.compile(rf"\b{re.escape(name)}\s*(?:<[^;]*?>+)?\s*(?:\(|<<<)")
    for i, text in enumerate(lines):
        if headers[i] is None or not call.search(text):
            continue
        caller = _header_name(lines, headers[i])
        if caller == name:
            continue  # its own signature, or recursion
        if caller is None:
            return None
        callers.add(caller)
    if not callers:
        return None
    out: set[str] = set()
    for caller in callers:
        served = _function_ops(lines, caller, ops, headers, seen)
        if served is None:
            return None
        out |= served
    return frozenset(out)


def _narrowed_native_state(
    state: RepoState, path: str, ctx: DiffContext | None
) -> RepoState | None:
    """A state whose `path` owns only the ops the diff touched, or None.

    A header or registration file owns every op it declares (ops.h and
    torch_bindings.cpp own ~140), so any edit to it routed through all of
    their tests plus every image step, droppable on nothing. vllm#58828 added
    one parameter to get_cutlass_moe_mm_data in both and selected 465 steps
    for each. When every changed line sits inside one op's declaration or
    registration, the file is routed as if it owned just those ops, the way
    the .cu implementing them is. Anything else keeps the whole file."""
    if ctx is None or ctx.status.get(path) != "M":
        return None
    ops = state.native_ops.file_ops.get(path)
    if not ops or len(ops) < 2 or native_ops.mode() != "on":
        return None
    repo = Path(state.repo)
    diff = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "diff",
            "-U0",
            "--no-color",
            ctx.base,
            ctx.head,
            "--",
            path,
        ],
        capture_output=True,
        text=True,
    )
    sides = {}
    for ref in (ctx.base, ctx.head):
        shown = subprocess.run(
            ["git", "-C", str(repo), "show", f"{ref}:{path}"],
            capture_output=True,
            text=True,
        )
        if shown.returncode != 0:
            return None
        sides[ref] = shown.stdout.splitlines()
    headers = {ref: _function_headers(text) for ref, text in sides.items()}
    if diff.returncode != 0:
        return None
    touched: set[str] = set()
    for line in diff.stdout.splitlines():
        m = _HUNK_RANGE.match(line)
        if not m:
            continue
        b0, bn = int(m.group(1)), int(m.group(2) or 1)
        h0, hn = int(m.group(3)), int(m.group(4) or 1)
        for ref, start, count in ((ctx.base, b0, bn), (ctx.head, h0, hn)):
            for n in range(start, start + count):
                text = sides[ref][n - 1].strip() if 0 < n <= len(sides[ref]) else ""
                if not text or text.startswith(("//", "/*", "*")):
                    continue  # blank or comment: changes no op
                served = _enclosing_ops(sides[ref], n, ops, headers[ref])
                if served is None:
                    return None
                touched |= served
    if not touched or touched == ops:
        return None
    narrowed = dataclasses.replace(
        state.native_ops,
        file_ops={**state.native_ops.file_ops, path: frozenset(touched)},
    )
    return dataclasses.replace(state, native_ops=narrowed)


def _env_entries_touched(text: str, lines: set[int]) -> set[str] | None:
    """The env var names whose `environment_variables` entry or TYPE_CHECKING
    annotation holds a changed line, or None when a changed line is anywhere
    else in the module."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    spans: list[tuple[range, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    spans.append(
                        (range(k.lineno, (v.end_lineno or k.lineno) + 1), k.value)
                    )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            spans.append(
                (
                    range(node.lineno, (node.end_lineno or node.lineno) + 1),
                    node.target.id,
                )
            )
    out: set[str] = set()
    source = text.splitlines()
    for n in lines:
        line = source[n - 1].strip() if 0 < n <= len(source) else ""
        if not line or line.startswith("#"):
            continue
        hits = {name for span, name in spans if n in span}
        if not hits:
            return None
        out |= hits
    return out


def _env_change_misses_build(
    state: RepoState, path: str, ctx: DiffContext | None
) -> bool:
    """Whether a change to the build's env-var module touches only variables
    the build never reads. vllm#58919 added VLLM_MOONCAKE_CONNECTOR_TIMEOUT
    and every image step (210) came along, since setup.py loads the module."""
    if path != BUILD_ENV_MODULE or ctx is None or ctx.status.get(path) != "M":
        return False
    repo = Path(state.repo)

    def show(ref, p):
        r = subprocess.run(
            ["git", "-C", str(repo), "show", f"{ref}:{p}"],
            capture_output=True,
            text=True,
        )
        return r.stdout if r.returncode == 0 else None

    diff = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "diff",
            "-U0",
            "--no-color",
            ctx.base,
            ctx.head,
            "--",
            path,
        ],
        capture_output=True,
        text=True,
    )
    reader = show(ctx.base, BUILD_ENV_READER)
    if diff.returncode != 0 or reader is None:
        return False
    base_lines: set[int] = set()
    head_lines: set[int] = set()
    for line in diff.stdout.splitlines():
        m = _HUNK_RANGE.match(line)
        if m:
            b0, bn = int(m.group(1)), int(m.group(2) or 1)
            h0, hn = int(m.group(3)), int(m.group(4) or 1)
            base_lines.update(range(b0, b0 + bn))
            head_lines.update(range(h0, h0 + hn))
    touched: set[str] = set()
    for ref, lines in ((ctx.base, base_lines), (ctx.head, head_lines)):
        text = show(ref, path)
        names = _env_entries_touched(text or "", lines) if text is not None else None
        if names is None:
            return False
        touched |= names
    read = set(re.findall(r"\benvs\.([A-Z_][A-Z0-9_]*)", reader))
    return not (touched & read)


def _git_out(repo: Path, *args: str) -> str | None:
    r = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    return r.stdout if r.returncode == 0 else None


def _same_python_ast(repo: Path, base: str, head: str, path: str) -> bool:
    """True when a modified .py file parses to the same AST at both ends, so
    only comments, blank lines or formatting changed. Docstrings are in the
    AST, so a docstring edit is still a change."""
    before = _git_out(repo, "show", f"{base}:{path}")
    after = _git_out(repo, "show", f"{head}:{path}")
    if before is None or after is None:
        return False
    try:
        return ast.dump(ast.parse(before)) == ast.dump(ast.parse(after))
    except (SyntaxError, ValueError):
        return False


def _git_grep(repo: Path, *args: str) -> str | None:
    """git grep output; "" for no match (exit 1); None if git failed."""
    r = subprocess.run(
        ["git", "-C", str(repo), "grep", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode == 0:
        return r.stdout
    return "" if r.returncode == 1 else None


def _names_module(grep_line: str, head: str, dotted: str, path: str) -> bool:
    """Whether one `git grep -n` hit at head is a real use of the module.
    Not a use: docs and links (they name old trees), a `!path` exclusion in a
    step's dependencies, and the dotted name as a prefix of a longer one
    (`vllm.scripts.autotune` is a logger name; a plain module has no
    submodules). Anything else, an import, an entry point, a quoted loader
    string or a path in a command, is a use."""
    rest = grep_line.removeprefix(f"{head}:")
    file, _, text = rest.partition(":")
    _, _, text = text.partition(":")  # drop the line number
    if file.startswith("docs/") or "://" in text:
        return False
    if path in text.replace(f"!{path}", ""):
        return True
    return any(
        not text[m.end() :].startswith(".")
        for m in re.finditer(rf"(?<![\w.]){re.escape(dotted)}\b", text)
    )


def _deleted_and_unreferenced(repo: Path, head: str, path: str) -> bool:
    """True when a deleted .py module is imported or named by nothing at head:
    no dotted-name or path mention anywhere in the tree, and no relative import
    from its own package. A `!path` exclusion in a step's dependency list is
    not a use. Package __init__ files keep the normal rules, and so does
    anything git could not answer."""
    if path.endswith("__init__.py"):
        return False
    dotted = path.removesuffix(".py").replace("/", ".")
    out = _git_grep(repo, "-n", "-w", "-F", "-e", dotted, "-e", path, head, "--")
    if out is None or any(
        _names_module(line, head, dotted, path) for line in out.splitlines()
    ):
        return False
    pkg, stem = posixpath.split(path.removesuffix(".py"))
    name = re.escape(stem)
    # Word edges as POSIX classes: `\b` is a GNU extension that macOS git's
    # regex library reads as a plain `b`, so nothing ever matched there.
    edge = "([^[:alnum:]_]|$)"
    rel = _git_grep(
        repo,
        "-n",
        "-E",
        rf"from \.+{name}{edge}|from \.+ import (.*[^[:alnum:]_])?{name}{edge}",
        head,
        "--",
        f"{pkg}/" if pkg else ".",
    )
    return rel == ""


def _quiet_python_change(
    state: RepoState, path: str, ctx: DiffContext | None
) -> Claim | None:
    """A Python change no test can observe selects nothing: a deleted module
    nothing at head imports or names, or an edit that leaves the AST as it
    was. Without both ends of a real diff, the normal rules apply."""
    if ctx is None or not path.endswith(".py"):
        return None
    status = ctx.status.get(path)
    if status == "D" and _deleted_and_unreferenced(state.repo, ctx.head, path):
        return Claim(
            "inert",
            f"{path} is deleted and nothing at head imports or names it; "
            "nothing can run it",
        )
    if status == "M" and _same_python_ast(state.repo, ctx.base, ctx.head, path):
        return Claim(
            "inert",
            f"{path} changes only comments or formatting (same AST at both "
            "ends); nothing runs differently",
        )
    return None


def _classify(state: RepoState, path: str, ctx: DiffContext | None) -> Claim:
    quiet = _quiet_python_change(state, path, ctx)
    if quiet is not None:
        return quiet
    narrowed = _narrowed_native_state(state, path, ctx)
    if narrowed is not None:
        state = narrowed
    claim = _classify_inner(state, path, ctx)
    if _env_change_misses_build(state, path, ctx):
        claim.image_union_exempt = True
    claim = _apply_image_input_union(state, path, claim)
    return _apply_csrc_droppability(state, path, claim)


def csrc_held_steps(state: RepoState, path: str) -> set[str]:
    """Steps a csrc file keeps whatever the kernel record says about it.

    The floor under kernel evidence: steps that build an image, since the
    file compiles into it.
    """
    held: set[str] = set()
    held |= {s for ss in state.artifacts.producers_of.values() for s in ss}
    held |= {s for ss in state.artifacts.self_builders.values() for s in ss}
    return held


def _apply_csrc_droppability(state: RepoState, path: str, claim: Claim) -> Claim:
    """Let the record drop a csrc file's steps on wrapper evidence.

    Selection is untouched. Runs after the image union, so the narrowed step set
    is what may become droppable. The bet is that a kernel is only reached
    through its Python wrappers, so anything unresolved keeps: no ops, an op
    with no wrapper, or a path this diff added all grant nothing.

    Kept regardless: steps that build an image, and steps whose tests name one
    of its ops, since a test may call the op from a frame the recorder cannot
    see.
    """
    if claim.run_all or not state.native_ops.owns(path) or native_ops.mode() != "on":
        return claim
    proxies = state.native_ops.proxies_for(path)
    if not proxies:
        return claim
    held: set[str] = {s for ss in state.artifacts.producers_of.values() for s in ss}
    held |= {s for ss in state.artifacts.self_builders.values() for s in ss}
    for test_file in state.native_ops.test_files_for(path):
        held |= _steps_targeting(state, test_file)
    droppable = (claim.step_ids & state.auto_step_ids) - held
    if not droppable:
        return claim
    claim.droppable_step_ids |= droppable
    claim.evidence_paths = frozenset(proxies)
    claim.detail += (
        f"; {len(droppable)} steps droppable on op-wrapper evidence "
        f"({len(proxies)} wrapper files)"
    )
    return claim


def _classify_image_input(state: RepoState, path: str) -> Claim | None:
    """An image-definition file: route to the steps that run on that image.

    Derived end to end. A step is a producer because another step's
    `depends_on` names it, the Dockerfile comes out of the producer's own build
    command, and the consumers are everything downstream. Runs before the world
    rule, so a Dockerfile becomes the steps that consume it instead of an
    undifferentiated run-all.

    Never droppable: a coverage row says nothing about which image a step runs
    on. Returns None for most of the repo, because the COPY graph cannot tell
    "changes the build" from "is in the image" (see pipeline/images.py), so
    only image DEFINITION files route here.
    """
    steps = state.artifacts.steps_for(path)
    if not steps:
        return None
    if not steps & state.auto_step_ids:
        return None  # manual-only coverage would silently select nothing
    producers = sorted(state.artifacts.producers_of[path])
    return Claim(
        "image-input",
        f"{path} defines the image built by {producers}; routed to that "
        f"image's {len(steps)} dependent steps",
        step_ids=steps,
    )


_NATIVE_SOURCE_SUFFIXES = (".cu", ".cuh", ".cpp", ".cc", ".c", ".h", ".hpp", ".hip")
_NATIVE_HEADER_SUFFIXES = (".h", ".hpp", ".cuh")
_CMAKE_SOURCE_LINE = re.compile(
    r'^\s*"?([A-Za-z0-9_./+-]+\.(?:cu|cuh|cpp|cc|c|h|hpp|hip))"?\s*$'
)
_IDENT = re.compile(r"[A-Za-z_]\w*")
_REGISTRATION = re.compile(r"^\w+\.(?:def|impl)\s*\(")


def _added_hunks(repo: Path, base: str, head: str, path: str) -> list[list[str]] | None:
    """The added lines of each hunk, or None when git fails or any line was
    removed: a removal edits what exists, which these rules never judge."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff", "-U0", "--no-color", base, head, "--", path],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    hunks: list[list[str]] = []
    for line in proc.stdout.splitlines():
        if line.startswith("@@"):
            hunks.append([])
        elif not hunks or line.startswith(("+++", "---")):
            continue
        elif line.startswith("-"):
            return None
        elif line.startswith("+"):
            hunks[-1].append(line[1:])
    return hunks


def _classify_native_addition(
    state: RepoState, path: str, ctx: DiffContext | None
) -> Claim | None:
    """A change that only brings new native code into being, routed by the PR's
    other files rather than failing open.

    vllm#58664 added one fused kernel: a new .cu, its line in CMakeLists.txt,
    a prototype in ops.h and a def/impl pair in torch_bindings.cpp. Each fell
    open to "run everything" or to every op in the file, though nothing
    unchanged can call code that did not exist. What can reach it is the PR's
    other changed files: the Python wrapper, the tests calling it, and the
    always-run image builds that compile it. So these claim no steps and skip
    the image widening; the other files carry the selection.

    Three shapes, each declining on anything else:
      a new file under csrc/;
      a CMakeLists.txt whose only change adds quoted paths of new sources;
      a header or registration file whose only change adds declarations or
        def/impl statements for names absent at base, and names no op that
        existed. A header hunk with a body ({ or }) or a macro declines, since
        a hunk does not show the function it lands in.
    """
    if ctx is None:
        return None
    status = ctx.status.get(path)
    if (
        status == "A"
        and path.startswith("csrc/")
        and path.endswith(_NATIVE_SOURCE_SUFFIXES)
    ):
        return Claim(
            "added-native-source",
            f"{path} is a new native source: nothing unchanged can call into "
            "it, so the PR's other files (op registration, wrappers, tests) "
            "carry it, and the always-run image builds compile it",
            image_union_exempt=True,
        )
    if status != "M":
        return None
    name = path.rsplit("/", 1)[-1]
    is_cmake = name == "CMakeLists.txt"
    if not is_cmake and not (
        path.startswith("csrc/") and path.endswith(_NATIVE_SOURCE_SUFFIXES)
    ):
        return None
    hunks = _added_hunks(state.repo, ctx.base, ctx.head, path)
    if not hunks:
        return None

    if is_cmake:
        listed: list[str] = []
        for added in hunks:
            for line in added:
                if not line.strip():
                    continue
                m = _CMAKE_SOURCE_LINE.match(line)
                if not m:
                    return None
                listed.append(m.group(1))
        if not listed or any(ctx.status.get(p) != "A" for p in listed):
            return None
        return Claim(
            "added-native-source",
            f"{path} only adds new sources to the build ({', '.join(listed)}); "
            "they route as new sources",
            image_union_exempt=True,
            evidence_paths=frozenset(listed),
        )

    no = state.native_ops
    base_text = registry_diff.git_show(state.repo, ctx.base, path)
    if no is None or no.error or base_text is None:
        return None
    is_header = path.endswith(_NATIVE_HEADER_SUFFIXES)
    is_registry = "TORCH_LIBRARY" in base_text
    if not (is_header or is_registry):
        return None
    base_ids = set(_IDENT.findall(base_text))
    base_ops = set().union(*no.file_ops.values()) if no.file_ops else set()
    fresh_all: set[str] = set()
    for added in hunks:
        text = "\n".join(line for line in added if not line.strip().startswith("//"))
        if not text.strip():
            continue
        ids = set(_IDENT.findall(text))
        fresh = ids - base_ids
        if not fresh or ids & base_ops:
            return None
        if is_header:
            if "{" in text or "}" in text or "#" in text:
                return None
        else:
            statements = [s.strip() for s in text.split(";") if s.strip()]
            if not all(_REGISTRATION.match(s) for s in statements):
                return None
        fresh_all |= fresh
    if not fresh_all:
        return None
    return Claim(
        "added-native-source",
        f"{path} only declares or registers new names "
        f"({', '.join(sorted(fresh_all)[:4])}); nothing unchanged can call them",
        image_union_exempt=True,
    )


def _classify_cmake_edit(
    state: RepoState, path: str, ctx: DiffContext | None
) -> Claim | None:
    """An edit to CMakeLists.txt, routed as the csrc sources it reaches.

    The file is copied into the image, so it otherwise runs everything. Its
    own dataflow names the sources an edit reaches (`cmake_sources.py`), and
    each routes as if it had changed: the map's claim for that source, and the
    kernel record weighing its kernels, since the edit can change only how
    they compile. An edit inside another family's build block (a HIP-only
    arch filter) runs that family's steps. Anything the walk cannot follow
    declines, and the file fails open as before.
    """
    if path != cmake_sources.CMAKELISTS or ctx is None or ctx.status.get(path) != "M":
        return None
    reach = cmake_sources.reach(state.repo, ctx.base, ctx.head)
    if reach.inert:
        return Claim(
            "inert",
            f"{path} changes only comments, blank lines or message(); "
            "nothing compiles differently",
        )
    if reach.why_not:
        return None
    step_ids: set[str] = set()
    test_files: set[str] = set()
    droppable: set[str] = set()
    held: set[str] = set()
    droppable_tests = True
    # The walk followed CUDA-guarded statements to every source, so a source
    # the map leaves unclaimed (a header the build map cannot place) runs the
    # CUDA build's steps, as the build-map-scoped fail-open does, not
    # everything: the kernel record can still clear those.
    cuda_steps = _build_map_allowed(state, frozenset({build_map.CUDA}))
    for source in sorted(reach.sources):
        sub = _classify(state, source, None)
        if sub.run_all:
            step_ids |= cuda_steps
            held |= cuda_steps
            continue
        step_ids |= sub.step_ids
        test_files |= sub.test_files
        droppable |= sub.droppable_step_ids
        held |= sub.step_ids - sub.droppable_step_ids
        droppable_tests = droppable_tests and (
            sub.droppable_test_files or not sub.test_files
        )
    if reach.other_families:
        family_steps = _build_map_allowed(state, reach.other_families)
        step_ids |= family_steps
        held |= family_steps
    names = sorted(reach.sources)
    shown = ", ".join(names[:4]) + (
        f" and {len(names) - 4} more" if len(names) > 4 else ""
    )
    detail = f"{path} edits only the build of {shown or 'no CUDA source'}"
    if reach.other_families:
        detail += (
            f"; and {sorted(reach.other_families)}-only blocks, running that family"
        )
    # The record weighs the sources in place of the file only when the edit
    # just drops arches: then a step that launched none of their kernels
    # cannot have been running them. Any other edit can make a source compile
    # where it did not (an added arch, a moved guard), for steps the record
    # never saw launch it; and a family-only block is something no kernel
    # silence can speak to. Either way the file itself stays among the
    # evidence and holds every step it reached.
    clearable = reach.only_removes_arches and not reach.other_families
    if not clearable:
        held |= step_ids
        detail += "; the kernel record cannot clear it (it may compile more)"
    evidence = set(reach.sources) | ({path} if not clearable else set())
    return Claim(
        "cmake-sources",
        detail,
        step_ids=step_ids,
        test_files=test_files,
        droppable_step_ids=(droppable & step_ids) - held,
        droppable_test_files=droppable_tests,
        image_union_exempt=True,
        evidence_paths=frozenset(evidence),
    )


def _classify_inner(state: RepoState, path: str, ctx: DiffContext | None) -> Claim:
    configs = [p.config for p in state.pipelines]
    image = _classify_image_input(state, path)
    if image is not None:
        return image
    lint = _classify_pyproject_lint(state, path, ctx)
    if lint is not None:
        return lint
    claim = classify_world(path, configs)
    if claim:
        # The world claim escalates every pipeline on its own, so this adds
        # nothing today. Kept because the rule is an ordering device: a member
        # a narrower rule would claim must still carry its hardware family.
        family = hardware.family_of_path(path)
        if family:
            claim.step_ids |= state.family_steps(family)
        return claim
    native = _classify_native_addition(state, path, ctx)
    if native is not None:
        return native
    cmake = _classify_cmake_edit(state, path, ctx)
    if cmake is not None:
        return cmake
    if path.startswith(".buildkite/"):
        return _classify_buildkite(state, path, configs, ctx)
    # A file exclusive to a family with no live steps has nothing to run. The
    # link is re-derived every build, so that family appearing in any job yaml
    # switches selection back on. A device the taxonomy cannot map turns the
    # rule off entirely, since family_steps() would be quietly incomplete.
    family = hardware.exclusive_family_of_path(path)
    if (
        family
        and path not in state.exclusive_disabled
        and not state.preflight.unmapped_devices
        and not state.family_steps(family)
    ):
        return Claim(
            "no-hardware",
            f"{path} executes only on {family} hardware; no live CI step "
            f"runs on {family}; nothing to run",
        )
    claim = _classify_test_helper(state, path, ctx) or _classify_graph(state, path)
    if claim:
        return claim
    if is_no_code(path):
        return Claim("no-code", f"{path} routes to no Buildkite jobs")
    lint = _classify_lint_only(state, path)
    if lint is not None:
        return lint
    # An added plain test file under an existing directory target runs in
    # exactly those steps. Test files only: a conftest or __init__ affects the
    # directories BELOW it, which a containment check points away from, so
    # those go through _steps_targeting's subtree leg further down.
    if ctx is not None and ctx.status.get(path) == "A" and path.endswith(".py"):
        # A conftest changes the fixtures of the tests beneath it, so it only
        # keeps the fail-open when such tests already exist.
        if path.rsplit("/", 1)[-1] == "conftest.py" and path.startswith("tests/"):
            dir_prefix = path.rsplit("/", 1)[0] + "/"
            if not any(f.startswith(dir_prefix) for f in state.catalog):
                return Claim(
                    "added-conftest",
                    f"{path} is a new conftest in a directory with no "
                    "pre-existing tests; coverage carried by the diff's own "
                    "added files",
                )
        # Nothing that already existed can import an added file, and the
        # package routes by its registered names, so the new file inherits it.
        if path.startswith("vllm/"):
            keys = state.keys.for_file(path)
            if keys:
                graph = state.full.graph
                test_files = {
                    tf
                    for tf, lits in graph.string_literals.items()
                    if is_test_basename(tf) and not keys.isdisjoint(lits)
                }
                return Claim(
                    "added-in-claimed-package",
                    f"{path} is new inside a registered package; routed by "
                    f"its keys {sorted(keys)[:3]}",
                    test_files=test_files,
                    step_ids=state.keys.steps_naming(keys),
                )
            if path.rsplit("/", 1)[-1] == "__init__.py":
                init_claim = _classify_added_init(state, path, ctx)
                if init_claim is not None:
                    return init_claim
        is_test = is_test_file(path)
        is_benchmark = path.startswith("benchmarks/")
        if is_test or is_benchmark:
            owning = _steps_targeting(state, path)
            if owning:
                return Claim(
                    "added-test",
                    f"{path} is new and falls under existing steps' targets",
                    step_ids=owning,
                )
            if is_benchmark:
                # Nothing can import a file that did not exist at base, so a
                # new benchmark no step invokes has nothing to run.
                return Claim(
                    "added-benchmark",
                    f"{path} is a new standalone benchmark no CI job invokes",
                )
            # No step's command sweeps its directory, so no job can run it. An
            # added step yaml escalates its pipeline through the job_dirs guard.
            return Claim(
                "added-test",
                f"{path} is a new test in a directory no step sweeps; "
                "no job can run it yet",
            )
        # An added vllm/ file with no keys and no head closure reaching live
        # coverage has unknown reach and fails open. Inheriting the package
        # directory's closure was tried and over-selects (its files sit in the
        # import cycle); diff-side import parsing is the queued sound route.
        if path.startswith("vllm/"):
            head_claim = _classify_added_head_closure(state, path, ctx)
            if head_claim is not None:
                return head_claim
    # A renamed or copied path is unknown to the base graph, but its content is
    # the old path's, since git only pairs similar files and a heavier rewrite
    # arrives as an add plus a delete. So classify the OLD path, which exists at
    # base, with no ctx: no added or rename rule can fire again, which rules out
    # recursion even on a rename cycle.
    if ctx is not None and ctx.status.get(path) in ("R", "C"):
        old = ctx.renames.get(path)
        if old:
            sub = _classify(state, old, None)
            verb = "renamed" if ctx.status[path] == "R" else "copied"
            claim = Claim(
                "renamed",
                f"{path} {verb} from {old}; routed via its base closure "
                f"({sub.rule}: {sub.detail})",
                run_all=set(sub.run_all),
                step_ids=set(sub.step_ids),
                test_files=set(sub.test_files),
                device_scope=sub.device_scope,
                droppable_step_ids=set(sub.droppable_step_ids),
                droppable_test_files=sub.droppable_test_files,
                image_union_exempt=sub.image_union_exempt,
                step_detail={
                    sid: f"via {old}: {d}" for sid, d in sub.step_detail.items()
                },
                step_rule=dict(sub.step_rule),
            )
            family = hardware.family_of_path(path)
            if family:
                # Hardware tagging is not function-attributable, so these stay
                # out of `droppable_step_ids`.
                claim.step_ids |= state.family_steps(family)
            return claim
    if state.rust_workspace.owns(path):
        return _classify_rust(state, path)
    if path.startswith("requirements/"):
        req = _classify_requirements(state, path)
        if req is not None:
            return req
    # A release-pipeline script outside .buildkite has to be zeroed before the
    # scoped fail-open, which would otherwise read its name as a device family.
    if path in state.release_refs and not (
        # A live step running the file, or a test naming its path, says it is
        # still tested.
        (
            _direct_step_refs(state, path)
            # A test may build the path from parts, leaving the basename.
            | state.keys.steps_naming_raw({path, path.rsplit("/", 1)[-1]})
        )
        & state.auto_step_ids
    ):
        # The generator may still escalate on it (a run_all pattern): carry
        # that, or the claim proposes less than CI will run.
        return Claim(
            "release-ci",
            f"{path} is referenced only by the release pipeline; no live "
            "test-pipeline jobs; nothing to run",
            run_all=_run_all_escalation(path, configs),
        )
    family = hardware.exclusive_family_of_path(path)
    if family and path not in state.exclusive_disabled:
        # Unclaimed file in a hardware-exclusive namespace: fail open to its
        # own device family, since no other device can run it.
        step_ids = {
            s.step_id
            for p in state.pipelines
            for s in p.steps
            if not hardware.device_excluded_for_path(path, s.device, s)
            or _directly_collects(p.targets.get(s.step_id), path)
        }
        detail = f"{path} is unclaimed; running its device family (scoped fail-open)"
        # The complement keeps every GPU suite carrying no device name, but a
        # source cannot break a suite whose build never compiles it. Steps that
        # invoke the file directly are kept either way.
        fams = state.build_map.families.get(path)
        if fams and build_map.mode() == "on":
            direct = {
                sid
                for p in state.pipelines
                for sid, st in p.targets.items()
                if _directly_collects(st, path)
            }
            step_ids = (step_ids & _build_map_allowed(state, fams)) | direct
            detail += f"; build-map scoped to {sorted(fams)}"
        return Claim("fail-open", detail, step_ids=step_ids)
    testside = _classify_testside(state, path, ctx=ctx)
    if testside is not None:
        return testside
    pkg_data = _classify_package_data(state, path)
    if pkg_data is not None:
        return pkg_data
    native = _classify_native_tests(state, path)
    if native is not None:
        return native
    # Last chance to ask the build graph before escalating: the image union
    # bails on a run_all claim, so escalating here would pre-empt an answer it
    # had. Scoped to `docker/` because almost every other path reaching this
    # line has an empty union anyway.
    if path.startswith(DOCKER_DIR + "/") and (
        state.artifacts.steps_for_input(path) & state.auto_step_ids
    ):
        return Claim(
            "fail-open",
            f"{path} is unclaimed by any rule, but the build DAG knows which "
            "images it is copied into; deferring to the image-input union",
        )
    # An unclaimed file the build map has families for cannot break a family
    # it never compiles into, so the complement is scoped the way the
    # exclusive-family branch scopes it. This drops the no-device steps
    # (torch-stable-abi-audit included) for cpu/amd-only files — the lane-2
    # containment measurement endorsed exactly that class. A step_ids claim
    # here also lets the coverage stage work on the rest of the diff, where
    # the old run_all vetoed every drop PR-wide.
    fams = state.build_map.families.get(path)
    if fams and build_map.mode() == "on":
        direct = {
            sid
            for p in state.pipelines
            for sid, st in p.targets.items()
            if _directly_collects(st, path)
        }
        step_ids = (
            {s.step_id for p in state.pipelines for s in p.steps}
            & _build_map_allowed(state, fams)
        ) | direct
        if step_ids:
            return Claim(
                "fail-open",
                f"{path} is unclaimed by any rule; running the device "
                f"families that compile it (build-map scoped to {sorted(fams)})",
                step_ids=step_ids,
            )
    # A file no derived surface reaches: only the always-run image builds
    # touch it, so nothing beyond the floor can run it. Package roots are
    # excluded because an added or ctx-less vllm/tests path lands here too and
    # must keep the fail-open.
    if not path.startswith(_ROOT_PREFIXES) and _reached_by_nothing(state, path):
        return Claim(
            "inert",
            f"{path} is reached by no derived surface (step targets, keys, "
            "docker inputs, command text); nothing beyond the "
            "floor can execute it",
        )
    src = state.docker_inputs.get(path)
    detail = (
        f"{path} is a docker-image build input ({src} COPY); the CI image is "
        "rebuilt from it; running everything"
        if src
        else f"{path} is unclaimed by any rule; running everything"
    )
    return Claim("fail-open", detail, run_all={c.name for c in configs})


def _run_all_escalation(path: str, configs: list[PipelineConfig]) -> set[str]:
    """Pipelines whose generator escalates to a full run on `path`.

    The one sanctioned read of the hand-maintained list, and read only to
    escalate, never to route or drop. Any leg that claims the file more
    narrowly has to carry this too, or it proposes less than CI will run.
    """
    return {
        config.name
        for config in configs
        if any(matches_source_dependency(p, path) for p in config.run_all_patterns)
        and not any(
            matches_source_dependency(p, path) for p in config.run_all_exclude_patterns
        )
    }


def _yaml_at(state: RepoState, path: str, ref: str):
    proc = subprocess.run(
        ["git", "-C", str(state.repo), "show", f"{ref}:{path}"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return yaml.safe_load(proc.stdout)
    except yaml.YAMLError:
        return None


def _step_entries(doc) -> dict[str, dict] | None:
    """name -> entry for a plain list of uniquely named steps, else None."""
    if not isinstance(doc, dict) or not isinstance(doc.get("steps"), list):
        return None
    out: dict[str, dict] = {}
    for step in doc["steps"]:
        name = (
            (step.get("key") or step.get("label")) if isinstance(step, dict) else None
        )
        if not isinstance(name, str) or name in out:
            return None
        out[name] = step
    return out


def changed_step_entries(before, after):
    """(entries changed in place, entries added, entries changed only in
    their `mirror` block), each name -> head entry; or None when anything
    outside the step list changed (a shared default, a group setting), or a
    side is not a plain list of uniquely named steps: then every step the file
    defines may run differently. Anchors and aliases resolve in the parse, so
    editing a shared anchor changes exactly the steps that use it. Removed
    entries have nothing left to run."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    rest = lambda d: {k: v for k, v in d.items() if k != "steps"}  # noqa: E731
    if rest(before) != rest(after):
        return None
    old, new = _step_entries(before), _step_entries(after)
    if old is None or new is None:
        return None
    changed, added, mirror_only = {}, {}, {}
    for name, step in new.items():
        if name not in old:
            added[name] = step
        elif old[name] != step:
            strip = lambda s: {k: v for k, v in s.items() if k != "mirror"}  # noqa: E731
            (changed if strip(old[name]) != strip(step) else mirror_only)[name] = step
    return changed, added, mirror_only


def _head_keys(entry: dict, name: str, own: bool, mirror: bool) -> set[str]:
    """The keys an entry is uploaded under: its own, and `amd-<key>` for its
    AMD mirror, which inherits the step's own definition."""
    from .pipeline.step import derive_step_key

    key = entry.get("key") or derive_step_key(entry.get("label") or name)
    out = {key} if own else set()
    if mirror and isinstance(entry.get("mirror"), dict) and entry["mirror"].get("amd"):
        out.add(f"amd-{key}")
    return out


def _mirror_changed(before, after: dict) -> bool:
    """Whether a changed entry's AMD mirror runs differently too. A legacy
    mirror inherits whatever its step does not set, so it changes with the
    step. An exact one (`_exact`, a `devices:` step's AMD job) inherits
    nothing: it changed only when its own block did, as the generator's
    amd.changed_step_keys has it."""

    def amd_block(entry):
        mirror = entry.get("mirror") if isinstance(entry, dict) else None
        return mirror.get("amd") if isinstance(mirror, dict) else None

    amd = amd_block(after)
    if not isinstance(amd, dict) or not amd.get(EXACT_MIRROR):
        return True
    return amd_block(before) != amd


def _changed_steps(state: RepoState, path: str, ctx, defining: set[str]):
    """(base step ids whose definition changed, head keys of those plus the
    added ones), or None to keep every step the file defines."""
    if ctx is None or ctx.status.get(path) != "M":
        return None
    # `devices:` steps compiled into the step and `mirror.amd` entries the
    # generator reads, so an edit lands on the jobs it changes.
    try:
        base = expand_document(_yaml_at(state, path, ctx.base))
        head = expand_document(_yaml_at(state, path, ctx.head))
    except ValueError:  # a `devices:` step that does not compile
        return None
    parsed = changed_step_entries(base, head)
    if parsed is None:
        return None
    changed, added, mirror_only = parsed
    old = _step_entries(base) or {}
    steps = [s for p in state.pipelines for s in p.steps if s.step_id in defining]
    ids: set[str] = set()
    keys: set[str] = set()
    for name, entry in changed.items():
        parents = {
            s.step_id for s in steps if not s.mirror_hw and (s.key or s.label) == name
        }
        if not parents:
            return None  # an entry we cannot place: keep the whole file
        mirror = _mirror_changed(old.get(name), entry)
        ids |= parents
        if mirror:
            ids |= {s.step_id for s in steps if s.mirror_of in parents}
        keys |= _head_keys(entry, name, own=True, mirror=mirror)
    for name, entry in mirror_only.items():
        parents = {
            s.step_id for s in steps if not s.mirror_hw and (s.key or s.label) == name
        }
        if not parents:
            return None
        ids |= {s.step_id for s in steps if s.mirror_of in parents}
        keys |= _head_keys(entry, name, own=False, mirror=True)
    for name, entry in added.items():
        keys |= _head_keys(entry, name, own=True, mirror=True)
    return ids, keys


def _classify_buildkite(
    state: RepoState, path: str, configs: list[PipelineConfig], ctx=None
) -> Claim:
    """Ordered: live consumers first, then the legacy and inert zero-claims, so
    a retired file that ever rejoins the live pipelines is claimed by its steps
    instead of being silenced. Then no-code, then the catch-all run-all.

    A modified step yaml claims the steps whose own definition changed, not
    every step the file defines: vllm#61832 added `automatic_shard` to four
    steps in four files and selected all 74 they define. Steps the diff adds
    are named by their head keys (`changed_step_keys`), since no base step
    exists to select."""
    for config in configs:
        if path == config.config_file:
            return Claim(
                "buildkite",
                f"{path} is {config.name}'s generator config",
                run_all={config.name},
            )
    defining = {
        s.step_id for p in state.pipelines for s in p.steps if s.source_file == path
    }
    if defining:
        # The generator reads a step yaml on the agent before any container
        # starts, so no job in an image it is copied into can execute it. The
        # targeting leg below is unreachable once this returns, so union it in.
        targeted = _steps_targeting(state, path) - defining
        # This leg returns before the escalation branch far below can run, so
        # a yaml on its own pipeline's run_all list would silently propose
        # only the steps it defines, all of which may be always-run.
        escalates = _run_all_escalation(path, configs)
        narrowed = _changed_steps(state, path, ctx, defining)
        changed_keys: set[str] = set()
        if narrowed is not None:
            n_defined = len(defining)
            defining, changed_keys = narrowed
            detail = (
                f"{path} changes the definition of {len(changed_keys)} of its "
                f"steps ({n_defined} defined)"
            )
        else:
            detail = f"{path} defines these steps"
        if escalates:
            detail += f"; the generator also escalates {sorted(escalates)} on it"
        return Claim(
            "buildkite",
            detail,
            step_ids=defining | targeted,
            run_all=escalates,
            image_union_exempt=True,
            step_detail={
                sid: f"{path} is used by this step's command" for sid in targeted
            },
            changed_step_keys=changed_keys,
        )
    # `_steps_targeting`, not a scripts_seen/data_files check: this leg used to
    # miss a file that is a step's pytest TARGET, reached through its
    # `working_dir`, and everything it missed fell to the terminal run-all. The
    # same helper covers the config yamls beside such a target.
    referencing = _steps_targeting(state, path)
    if referencing:
        return Claim(
            "buildkite",
            f"{path} is used by these steps' commands",
            step_ids=referencing,
        )
    if path in LEGACY_CI_FILES:
        return Claim(
            "legacy-ci",
            f"{path} feeds only the retired external AMD pipeline; "
            "no live-pipeline jobs",
        )
    if path.startswith(INERT_CI_PREFIXES):
        return Claim(
            "inert-ci",
            f"{path} is in a CI tree no live pipeline consumes "
            "(external nightly/deprecated stub); nothing to run",
        )
    # A release script a live test reads by name is still tested: the Docker
    # metadata test builds .buildkite/scripts/docker-build-metadata-args.sh
    # from parts, so its basename is what the test's literals hold.
    named = state.keys.steps_naming_raw({path, path.rsplit("/", 1)[-1]})
    named &= state.auto_step_ids
    if path in state.release_refs and named:
        return Claim(
            "buildkite",
            f"{path} is referenced by the release pipeline and read by "
            f"{len(named)} live steps' tests",
            step_ids=named,
        )
    if path in RELEASE_PIPELINE_FILES or path in state.release_refs:
        detail = (
            f"{path} drives only the release/nightly publish pipeline"
            if path in RELEASE_PIPELINE_FILES
            else f"{path} is referenced only by the release pipeline"
        )
        return Claim("release-ci", f"{detail}; no live test-pipeline jobs")
    if is_no_code(path):
        return Claim("no-code", f"{path} routes to no Buildkite jobs")
    # An added step yaml (loaded ones matched source_file above) escalates
    # every pipeline whose job_dirs include it -- one dir can feed two.
    job_dir_configs = {
        config.name
        for config in configs
        if any(path.startswith(d.rstrip("/") + "/") for d in config.job_dirs)
    }
    if job_dir_configs:
        return Claim(
            "buildkite",
            f"{path} is under the job_dirs of {sorted(job_dir_configs)}; a "
            "step file the base did not load escalates the pipelines it joins",
            run_all=job_dir_configs,
        )
    # Before the docker floor: if the generator runs everything on this file,
    # the always-run builds are not its whole test.
    pattern_configs = _run_all_escalation(path, configs)
    if pattern_configs:
        return Claim(
            "buildkite",
            f"{path} matches the run_all_patterns of {sorted(pattern_configs)}; "
            "the generator escalates those pipelines on it",
            run_all=pattern_configs,
        )
    if state.docker_inputs.get(path):
        return Claim(
            "inert",
            f"{path} is executed at image build "
            f"({state.docker_inputs[path]} COPY); the always-run builds "
            "are its test",
        )
    # A file directly under .buildkite may be generator input; only a
    # subdirectory file can rest at the floor.
    if "/" in path.removeprefix(CI_DIR + "/") and _reached_by_nothing(state, path):
        return Claim(
            "inert",
            f"{path} is reached by no derived surface and no generator "
            "pattern; nothing beyond the floor can execute it",
        )
    return Claim(
        "buildkite",
        f"{path} is unrecognized CI infra; running everything",
        run_all={c.name for c in configs},
    )


def colocation_routes(state: RepoState, path: str) -> bool:
    """Whether selection answers `path` with a colocated-tests claim.

    The one home of that question for callers outside the rule, so their floor
    and this rule cannot drift apart.
    """
    claim = _classify_graph(state, path)
    return claim is not None and claim.rule == "colocated-tests"


def _classify_graph(
    state: RepoState, path: str, *, inherit: bool = True
) -> Claim | None:
    """The graph rule: four separate lookups so each stays checkable. Direct
    step references, the test closure, registered-key routing, and hardware
    tagging by name. `inherit=False` blocks a second hop when
    _inherit_table_coverage recurses in."""
    if path in state.preflight.parse_error_paths:
        return Claim(
            "fail-open",
            f"{path} failed to parse; its edges are unknowable, running everything",
            run_all={p.config.name for p in state.pipelines},
        )
    # The only protection left for an unmodeled dynamic import, and it covers
    # one case: the site file itself changed. Files the site loads in secret
    # get ordinary selection and may under-run until it is classified, which
    # the check and the preflight warning both say loudly.
    #
    # Measured, so nobody rebuilds it: adding "every step that reaches the site
    # file" looks like the honest bound and is useless, because reverse
    # reachability inside vllm/ has collapsed. Nearly every file reaches nearly
    # every other, so that union is most of the pipeline for every site, worse
    # than the catch-all declarers it replaced. Narrowing needs knowing what
    # the site loads, which is a parser's job and not a graph walk's.
    #
    # Under tests/ that bound has not collapsed, so a site there skips this
    # guard and routes by its reverse closure below. The unknown edges point
    # out of the site; who runs it is known. vllm#58967 edited a ROCm PD helper
    # that loads its connector's test by f-string: failing open ran 187 steps
    # for the 2 that import it.
    if path in state.preflight.unclassified_sites and not path.startswith("tests/"):
        return Claim(
            "fail-open",
            f"{path} holds an unmodeled dynamic import; what it loads is "
            "unknowable, running everything",
            run_all={p.config.name for p in state.pipelines},
        )
    # After the two guards above, never before: both say the graph is known to
    # be incomplete here, and co-location would be trusting it anyway.
    colocated = colocation._classify_colocated_tests(state, path)
    if colocated is not None:
        return colocated
    direct_steps = _direct_step_refs(state, path)
    graph = state.full.graph
    known = _graph_known(state, path)
    if not known and not direct_steps:
        return None

    closure = graph.reverse_closure({path})
    test_files = _boot_gated_tests(state, path, closure)
    # Steps run scripts as test bodies too, so a closure member there counts
    # as coverage.
    script_files = run_files(state, closure)
    keys, key_steps = _key_routed_steps(state, path, closure)

    # Only coverage an auto-run step actually executes counts. A file whose
    # tests are all orphaned, or reachable only through optional steps, must
    # not quietly under-run.
    invoked_tests = test_files & state.invoked
    auto_scripts = {
        f
        for f in script_files
        if f in state.auto_run_files
        or (state.auto_prefixes and f.startswith(state.auto_prefixes))
    }
    if (
        not invoked_tests
        and not auto_scripts
        and not (direct_steps & state.auto_step_ids)
        and not (key_steps & state.auto_step_ids)
    ):
        if inherit:
            claim = _inherit_table_coverage(state, path, direct_steps | key_steps)
            if claim is not None:
                return claim
        claim = _nothing_auto_runs(state, path, test_files, direct_steps | key_steps)
        if claim is not None:
            return claim

    detail = f"{path} reaches {len(invoked_tests)} invoked test files"
    if key_steps:
        detail += (
            f"; registered key(s) {sorted(keys)[:3]} name it in {len(key_steps)} steps"
        )
    family, hw_steps = _hardware_family_steps(state, path)
    # Pinned before the hw union below, which is not droppable.
    inferred_steps = direct_steps | key_steps
    if family:
        key_steps = key_steps | hw_steps
        detail += f"; {family} hardware-convention tagging adds {len(hw_steps)} steps"
    # An examples script no step invokes still belongs to its tree's job.
    # Not droppable, like the step it replaces.
    affinity = _workdir_affinity_steps(state, path)
    claim = Claim(
        "graph",
        detail,
        test_files=test_files | script_files,
        step_ids=direct_steps | key_steps | affinity,
        # hw_steps is subtracted, not just left out: it stands for compiled
        # reach nothing records, so a step it holds stays held.
        droppable_step_ids=(inferred_steps | hw_steps)
        - hardware_steps_held(path, hw_steps)
        - affinity,
        droppable_test_files=True,
    )
    # Here and not earlier, so _nothing_auto_runs claims (rule "graph" but
    # grep-built, not closure-built) can never reach the hub gate.
    return colocation._colocated_hub(state, path, claim) or claim


def _classify_test_helper(
    state: RepoState, path: str, ctx: DiffContext | None
) -> Claim | None:
    """A modified helper under tests/, routed by the names it changed; see
    test_helpers. Behind the graph rule's own guards, and never where
    co-location answers, so it only ever replaces a file-level closure."""
    if (
        not (test_helpers.is_helper(path) or test_helpers.is_conftest(path))
        or path in state.preflight.parse_error_paths
        # Every site, tests/ included: a module-level `m = import_module(...)`
        # runs on every import, but route reads it as a name only its users
        # reach. The file-level closure is the right answer there.
        or path in state.preflight.unclassified_sites
        or colocation._classify_colocated_tests(state, path) is not None
    ):
        return None
    routed = test_helpers.route(state, path, ctx)
    if routed is None:
        return None
    tests, scripts, detail = routed
    invoked = tests & state.invoked
    auto_scripts = {
        f
        for f in scripts
        if f in state.auto_run_files
        or (state.auto_prefixes and f.startswith(state.auto_prefixes))
    }
    direct = _direct_step_refs(state, path)
    if (tests or scripts) and not invoked and not auto_scripts:
        # Users only optional steps run: the graph rule's fallbacks decide.
        return None
    return Claim(
        "test-helper-symbols",
        detail,
        test_files=tests | scripts,
        step_ids=direct,
        droppable_step_ids=direct,
        droppable_test_files=True,
    )


def _inherit_table_coverage(
    state: RepoState, path: str, manual_steps: set[str]
) -> Claim | None:
    """A registry-named file with no coverage of its own inherits the coverage
    of the table that names it.

    The registry parsers add edges only from tests to targets, so a member no
    test names by key has no in-edges and would run everything. What can load
    it is exactly the registry's own consumers, which the table's claim already
    carries. One hop: any table whose own coverage is empty or run-all
    disqualifies the inheritance, falling back to _nothing_auto_runs.
    """
    tables = state.full.table_of().get(path)
    if not tables:
        return None
    test_files: set[str] = set()
    step_ids: set[str] = set(manual_steps)
    droppable: set[str] = set()
    # A step one table holds non-droppably must stay held even if another
    # table's leg marks it droppable, or its hardware coverage could be dropped.
    held: set[str] = set(manual_steps)
    inherited: list[str] = []
    for table in sorted(tables):
        if table == path:
            continue
        sub = _classify_graph(state, table, inherit=False)
        if sub is None or sub.run_all:
            return None
        if not (sub.test_files & state.invoked) and not (
            sub.step_ids & state.auto_step_ids
        ):
            return None
        test_files |= sub.test_files
        step_ids |= sub.step_ids
        droppable |= sub.droppable_step_ids
        held |= sub.step_ids - sub.droppable_step_ids
        inherited.append(table)
    if not inherited:
        return None
    return Claim(
        "graph",
        f"{path} reaches zero auto-run coverage of its own; inheriting the "
        f"coverage of registry {', '.join(inherited)} that names it",
        test_files=test_files,
        step_ids=step_ids,
        droppable_step_ids=(droppable & step_ids) - held,
        droppable_test_files=True,
    )


def _nothing_auto_runs(
    state: RepoState,
    path: str,
    test_files: set[str],
    manual_steps: set[str],
) -> Claim | None:
    """For a file the graph knows but whose coverage never auto-runs. None
    falls through to the ordinary empty graph claim. manual_steps ride along on
    every zero-claim so the manual_hits rendering still works."""
    run_all = {p.config.name for p in state.pipelines}
    root = state.full.index.installable_roots.get(path)
    if root:
        # Loaded through an entry point, so no import reaches it, but the
        # steps that pip-install it name its directory in their commands.
        needles = {root, root.removeprefix("tests/"), root.rsplit("/", 1)[-1]}
        steps = {
            sid
            for sid, text in state.keys.searchable.items()
            if any(n in text for n in needles)
        }
        if steps & state.auto_step_ids:
            return Claim(
                "graph",
                f"{path} is in installable package {root}; routed to steps "
                "whose commands reference it",
                step_ids=steps | manual_steps,
            )
        return Claim(
            "fail-open",
            f"{path} is in installable package {root} but no auto-run step "
            "references it; running everything",
            run_all=run_all,
        )
    if path.startswith("vllm/"):
        # Floor only when nothing at all names it, including invoked-test
        # literals. Any name-hit keeps the fail-open for the loader shapes the
        # graph cannot see.
        if _reached_by_nothing(state, path) and not _named_in_invoked_tests(
            state, path
        ):
            return Claim(
                "graph",
                f"{path} reaches zero auto-run coverage and nothing names it "
                "(steps, keys, invoked-test literals); nothing "
                "can run it",
                test_files=test_files,
                step_ids=manual_steps,
            )
        return Claim(
            "fail-open",
            f"{path} is in the graph but reaches zero auto-run coverage "
            "(empty-closure direction); running everything",
            run_all=run_all,
        )
    if path.startswith("tests/"):
        # Legacy coverage ONLY. A subset and not an intersection: mixed
        # coverage means live tests exist and the helper must fail open.
        if test_files and test_files <= state.legacy_invoked:
            return Claim(
                "graph",
                f"{path}'s only coverage is legacy test-amd.yaml suites; "
                "no live-pipeline jobs",
                test_files=test_files,
                step_ids=manual_steps,
            )
        if is_test_basename(path):
            return Claim(
                "graph",
                f"{path} is invoked by no live step (orphan); nothing to run",
                test_files=test_files,
                step_ids=manual_steps,
            )
        # A non-Python helper reaching a test only through asset edges: route
        # by step-target coverage. One with a test closure carries it below.
        if not path.endswith(".py") and not test_files:
            claim = _classify_testside(state, path, ride_along=manual_steps)
            if claim is not None:
                return claim
        # No live job loads this helper; its optional coverage rides along as
        # manual hits and nothing auto-runs.
        return Claim(
            "graph",
            f"{path} is a tests/ helper with zero auto-run coverage; its "
            "coverage rides along as manual hits, nothing auto-runs it",
            test_files=test_files,
            step_ids=manual_steps,
        )
    return None


def _classify_table(
    state: RepoState, path: str, ctx: DiffContext
) -> tuple[Claim | None, set[str], str]:
    """Diff a parsed table between base and head and scope the claim to the
    changed entries.

    On failure the claim is None and the caller falls back to ordinary
    file-level classification, which is broader. The third element says what
    went wrong so the caller can report that, because a skipped table diff and
    a table with no changes otherwise read exactly the same.
    """
    base_text = registry_diff.git_show(state.repo, ctx.base, path)
    head_text = registry_diff.git_show(state.repo, ctx.head, path)
    if base_text is None or head_text is None:
        ref = ctx.base if base_text is None else ctx.head
        return None, set(), f"could not read it at {ref} (git show failed or timed out)"
    diff = registry_diff.diff_table(path, base_text, head_text)
    if diff is None:
        return None, set(), "the table did not parse"

    graph = state.full.graph
    claim = Claim("table-diff", "")
    # Any table change at all affects the tests that walk or import the whole
    # registry, reshuffles included.
    if diff.texts_differ:
        for reg_file in registry_diff.TABLE_FILES:
            claim.test_files |= {
                f for f in graph.reverse.get(reg_file, ()) if is_test_basename(f)
            }

    covered_added: set[str] = set()
    added_paths = {p for p, s in ctx.status.items() if s == "A"}
    held: set[str] = set()
    for change in diff.changes:
        keys = {change.key}
        for parse in (diff.base, diff.head):
            keys |= parse.ids.get(change.key, set())
        keys |= state.full.registry.hf_ids.get(change.key, set())
        # Base-side tests naming the arch or any of its ids.
        for test_file, literals in graph.string_literals.items():
            if is_test_basename(test_file) and not keys.isdisjoint(literals):
                claim.test_files.add(test_file)
        named = state.keys.steps_naming(keys) | state.keys.steps_naming_raw(keys)
        claim.step_ids |= named
        held |= named
        if change.kind != "models":
            continue
        if change.change in ("removed", "modified"):
            mod = diff.base.modules.get(change.key)
            module_file = (
                state.full.index.resolve(resolve_module_name(mod)) if mod else None
            )
            if module_file:
                sub = _classify_graph(state, module_file)
                if sub is not None:
                    claim.test_files |= sub.test_files
                    claim.step_ids |= sub.step_ids
                    claim.droppable_step_ids |= sub.droppable_step_ids
                    held |= sub.step_ids - sub.droppable_step_ids
                    claim.run_all |= sub.run_all  # empty-closure propagates
        if change.change in ("added", "modified"):
            mod = diff.head.modules.get(change.key)
            if mod:
                covered_added |= _added_module_paths(mod, added_paths)

    # A step another leg kept without droppability must not become droppable
    # through a sibling arch's closure.
    claim.droppable_step_ids -= held

    summary = (
        ", ".join(f"{c.change} {c.key}" for c in diff.changes[:4])
        or "entries reshuffled"
    )
    claim.detail = (
        f"{path} table diff ({len(diff.changes)} entry changes: {summary}); "
        f"scoped to changed entries, all-arch tests always included"
    )
    return claim, covered_added, ""


def _added_module_paths(mod: str, added_paths: set[str]) -> set[str]:
    """Files the diff added that a head-side table entry claims. Added only,
    since a rename goes through the rename rule. For a new model package the
    files under it are claimed too, because nothing that already existed can
    import a package that did not exist at base."""
    qualname = resolve_module_name(mod)
    base_path = qualname.replace(".", "/")
    candidates = {
        p for p in (f"{base_path}.py", f"{base_path}/__init__.py") if p in added_paths
    }
    if mod.startswith("vllm."):
        candidates |= {p for p in added_paths if p.startswith(base_path + "/")}
    return candidates


_LINT_ONLY: dict[Path, frozenset[str]] = {}


def _lint_only_files(state: RepoState) -> frozenset[str]:
    """Repo files pre-commit runs, read out of its own config, so a new hook
    script is covered the day it lands. Empty on anything unexpected, which
    leaves the caller's fail-open in place."""
    if state.repo in _LINT_ONLY:
        return _LINT_ONLY[state.repo]
    found: set[str] = set()
    try:
        raw = (state.repo / PRECOMMIT_CONFIG).read_text()
        config = yaml.safe_load(raw) or {}
        for repo_block in config.get("repos") or []:
            for hook in repo_block.get("hooks") or []:
                entry = hook.get("entry")
                if not isinstance(entry, str):
                    continue
                for token in entry.split():
                    if (state.repo / token).is_file():
                        found.add(token)
    except Exception:
        # Do NOT memoize a failure. The key is the repo path, and a cached
        # worktree reuses its path for a different commit after eviction, so one
        # unreadable config would pin "no lint-only files" for every later tree
        # there.
        return frozenset()
    _LINT_ONLY[state.repo] = frozenset(found)
    return _LINT_ONLY[state.repo]


def _classify_pyproject_lint(
    state: RepoState, path: str, ctx: DiffContext | None
) -> Claim | None:
    """A world file whose diff touches only lint configuration.

    The world rule runs everything on any change to pyproject.toml, since its
    build, dependency, packaging and pytest tables reach every test. Its lint
    tables reach none while no step runs those tools. vllm#59459 added one
    docs path to `[tool.typos.files]` and ran 190 steps; today's rules ran 0.

    Both sides are parsed and compared as trees, so reformatting or a comment
    is no change at all. Anything else is left to the world rule: a change
    outside LINT_ONLY_PYPROJECT_TABLES, a side that does not parse, an added
    or deleted file, or a step whose commands run one of the tools.
    """
    if path not in EXTRA_WORLD_FILES or not path.endswith(".toml"):
        return None
    if ctx is None or ctx.status.get(path) != "M":
        return None
    old, new = _toml_at(state, path, ctx.base), _toml_at(state, path, ctx.head)
    if old is None or new is None:
        return None
    changed = _toml_changes(old, new)
    if any(key[:2] not in LINT_ONLY_PYPROJECT_TABLES for key in changed):
        return None
    tools = sorted({key[1] for key in changed})
    commands = "\n".join(
        c for p in state.pipelines for s in p.steps for c in s.commands or ()
    )
    if any(re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", commands) for t in tools):
        return None
    what = (
        f"only {', '.join(f'[tool.{t}]' for t in tools)}, lint configuration no "
        "Buildkite step runs"
        if tools
        else "nothing once parsed"
    )
    return Claim("no-code", f"{path} changes {what}; nothing to run")


def _toml_at(state: RepoState, path: str, ref: str) -> dict | None:
    proc = subprocess.run(
        ["git", "-C", str(state.repo), "show", f"{ref}:{path}"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return tomllib.loads(proc.stdout)
    except tomllib.TOMLDecodeError:
        return None


def _toml_changes(old, new, key: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    """Keys whose value differs, down to the first non-table on either side."""
    if isinstance(old, dict) and isinstance(new, dict):
        out: set[tuple[str, ...]] = set()
        for k in old.keys() | new.keys():
            if k in old and k in new:
                out |= _toml_changes(old[k], new[k], (*key, k))
            else:
                out.add((*key, k))
        return out
    return set() if old == new else {key}


def _classify_lint_only(state: RepoState, path: str) -> Claim | None:
    """The pre-commit config and the scripts it runs, when CI runs neither.

    pre-commit is a lint gate, not a test job. Where no step invokes it,
    editing a hook script cannot change what any test does, and the fail-open
    would otherwise run the whole pipeline on a lint tweak.

    Narrow on purpose: only files pre-commit's own config names, and only when
    nothing in CI references them. Living under `tools/` earns nothing here.
    """
    lint_files = _lint_only_files(state)
    if not lint_files:
        return None
    if path != PRECOMMIT_CONFIG and path not in lint_files:
        return None
    if _direct_step_refs(state, path) or path in state.docker_inputs:
        return None
    # If a step runs pre-commit itself, the config and its hooks belong to
    # that step and not to nothing.
    runners = {
        sid
        for p in state.pipelines
        for sid, st in p.targets.items()
        if PRECOMMIT_CONFIG in st.data_files or PRECOMMIT_CONFIG in st.scripts_seen
    }
    if runners:
        return Claim(
            "no-code",
            f"{path} is pre-commit configuration; running the steps that invoke it",
            step_ids=runners,
        )
    return Claim(
        "no-code",
        f"{path} is pre-commit configuration and no Buildkite step runs "
        "pre-commit; nothing to run",
    )


def _boot_gated_tests(state: RepoState, path: str, closure: set[str]) -> set[str]:
    """Test files in the closure with the boot-edge gate applied: a test
    reached only by crossing a gated platform edge depends on the file only if
    it boots an engine."""

    def _tests(files: set[str]) -> set[str]:
        return {f for f in files if is_test_file(f)}

    graph = state.full.graph
    test_files = _tests(closure)
    if not graph.boot_edges or not state.preflight.boot_gate_ok:
        return test_files
    base_closure = graph.reverse_closure({path}, include_boot=False)
    boot_only = test_files - _tests(base_closure)
    if not boot_only:
        return test_files
    return _tests(base_closure) | (boot_only & state.full.engine_starting_tests())


def _key_routed_steps(
    state: RepoState, path: str, closure: set[str]
) -> tuple[set[str], set[str]]:
    """If this file or anything in its closure is registered under a string
    key, the steps naming that key depend on it. Some e2e jobs pick their
    backend by name and never import it."""
    keys: set[str] = set()
    for member in {path} | closure:
        keys |= state.keys.for_file(member)
    return keys, state.keys.steps_naming(keys)

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""End-to-end selection cases on the real checkout + generator-replica units."""

from pathlib import Path

import pytest
import regex as re
import yaml
from ci_selector.codemap.claim import matches_source_dependency
from ci_selector.codemap.classify import select
from ci_selector.gitdiff import DiffFile, changed_paths
from ci_selector.validate.generator_replica import today_select
from helpers import (
    HW,
    always_run_ids,
    declaring_steps,
    drift_message,
    steps_by_id,
    with_unmapped_device,
)


def _selected(sel, pipeline="vllm_ci"):
    return {s for s in sel.selected if s.startswith(f"{pipeline}:")}


def _non_always(sel, state, pipeline="vllm_ci"):
    """Selected steps minus the always-run floor (image-build/AMD-base steps
    select() injects), for 'selects nothing but the floor' cases."""
    always = always_run_ids(state)
    return {s for s in _selected(sel, pipeline) if s not in always}


def test_docs_only_short_circuit(state):
    sel = select(state, ["docs/serving/index.md", "README.md"])
    assert sel.docs_only and not sel.selected


def test_shared_build_inputs_reach_every_platform(state):
    """The guard for the two pipelines nothing else watches.

    The shared build inputs reach the AMD and Intel steps only through the
    image DAG, and that DAG is thin there: one Dockerfile copies its whole
    context, and the CPU suites depend on nothing because they build their own
    image in-step. With either mechanism missing, `csrc/` collapsed to a
    handful of steps on each.

    The crosscheck scores `vllm_ci` only, so no amount of PR replay catches
    that. This test is the floor.

    Since the build map shipped: an unmapped shared input must still reach
    every platform, while a mapped cuda+amd source keeps its own families wide
    and loses the intel pipeline down to its own op-test steps. The mapped
    fixture is asserted to exist and be mapped, because the file this test
    used before had been deleted and so pinned nothing.
    """
    names = {p.config.name for p in state.pipelines}
    auto_per = {
        n: len(
            [
                s
                for p in state.pipelines
                if p.config.name == n
                for s in p.steps
                if s.step_id in state.auto_step_ids
            ]
        )
        for n in names
    }
    # Control: an input only one platform's image copies must stay narrow, so
    # a trivially-everything selector cannot pass the assertion above it.
    narrow = select(state, ["requirements/test/rocm.txt"])

    for path in ("requirements/common.txt",):
        assert path not in state.build_map.families
        sel = select(state, [path])
        assert not sel.run_all, f"{path} escalated instead of routing"
        for name in names:
            got = len([s for s in sel.selected if s.startswith(f"{name}:")])
            # Half is a collapse detector, not a tuned figure: the failure
            # being caught takes these pipelines to single digits.
            assert got >= auto_per[name] // 2, (
                f"{path} reaches {got} of {auto_per[name]} {name} steps; the "
                "image DAG stopped covering a platform that builds it"
            )
        for name in ("vllm_intel_ci", "vllm_rocm_ci"):
            wide = len([s for s in sel.selected if s.startswith(f"{name}:")])
            thin = len([s for s in narrow.selected if s.startswith(f"{name}:")])
            assert wide > thin, (
                f"{path} is a shared build input but reaches no more of "
                f"{name} than a rocm-only requirements file does"
            )

    from ci_selector.codemap import classify

    shared_tu = "csrc/libtorch_stable/cache_kernels.cu"
    assert (state.repo / shared_tu).is_file(), "the mapped fixture went ghost"
    assert state.build_map.families.get(shared_tu) == frozenset({"cuda", "amd"})
    sel = select(state, [shared_tu])
    assert not sel.run_all
    per, _union, nonfamily = state.family_partition()
    picked = set(sel.selected)
    # Its own families stay wide.
    assert len(picked & nonfamily) >= len(nonfamily) // 2
    assert len(picked & per["amd"]) >= len(per["amd"]) // 2
    # And the narrowing is live. Without this the test cannot tell if the
    # wider answer came back.
    native = classify._classify_native_tests(state, shared_tu)
    derived_core = native.step_ids if native else set()
    assert picked & per["xpu"] <= derived_core, (
        f"{shared_tu} reaches intel steps beyond its own op-test joints; the "
        "family scoping stopped applying"
    )


def test_csrc_cpu_routes_to_the_cpu_family(state):
    """csrc/cpu/ is cpu-exclusive and unclaimed: route to the cpu family, not
    the bare complement (GPU jobs can't run it)."""
    sel = select(state, ["csrc/cpu/cpu_attn.cpp"])
    assert "vllm_ci" not in sel.run_all
    assert "vllm_ci:cpu-kernel-tests" in sel.selected
    # device-less GPU suites and rust cargo steps the bare complement kept are gone
    assert "vllm_ci:rust-frontend-cargo-tests" not in sel.selected
    assert "vllm_ci:distributed-comm-ops" not in sel.selected
    devices = {
        s.device
        for p in state.pipelines
        for s in p.steps
        if s.step_id in sel.selected and s.device
    }
    assert not any(d.startswith(("h100", "h200", "b200", "mi")) for d in devices), (
        devices
    )


def test_decorator_registered_member_routes_broad(state):
    """mm_preprocess feeds minimax's module-level @register_processor, so it
    really does reach the multimodal tests: route by coverage, not run-all.

    Either reachability rule may answer it. What matters is that the multimodal
    steps survive whichever one does."""
    sel = select(state, ["vllm/models/minimax_m3/common/mm_preprocess.py"])
    assert "vllm_ci" not in sel.run_all
    assert any(c.rule in ("graph", "colocated-tests") for c in sel.claims)
    labels = {
        s.label for p in state.pipelines for s in p.steps if s.step_id in sel.selected
    }
    assert any("Multi-Modal" in lbl for lbl in labels)


def test_package_data_device_scoping_trims_cross_device(state, vllm_repo, monkeypatch):
    """A device-named tuning config is unreadable on other devices, so its routing
    and family floor are device-scoped; disabling scope selects strictly more."""
    import ci_selector.codemap.hardware as hw

    cfgs = sorted(
        (vllm_repo / "vllm/model_executor/layers/fused_moe/configs").glob(
            "*device_name=NVIDIA_H*.json"
        )
    )
    assert cfgs, "no H-series tuning config at HEAD to exercise scoping"
    j = str(cfgs[0].relative_to(vllm_repo))
    scoped = select(state, [j])
    assert any(c.device_scope for c in scoped.claims)
    monkeypatch.setattr(hw, "device_scoped_out", lambda step, device, aliases: False)
    unscoped = select(state, [j])
    assert len(scoped.selected) < len(unscoped.selected)


def test_hardware_named_test_not_family_tagged(state):
    """A leaf-consumer file (a rocm-named test) has no invisible kernel reach,
    so it must NOT pull the whole AMD family, only its real coverage."""
    sel = select(state, ["tests/v1/attention/test_rocm_aiter_mla_mtp_split.py"])
    assert "vllm_ci" not in sel.run_all
    amd_steps = sum(
        1
        for p in state.pipelines
        for s in p.steps
        if s.step_id in sel.selected and s.mirror_hw == "amd"
    )
    assert amd_steps < 10, amd_steps  # the whole AMD family (~45) is not pulled


def test_no_vllm_file_imports_tests(state):
    """Soundness basis for tests-side scoping: nothing under vllm/ imports tests/,
    so a tests-side file's executing steps are exactly its own target coverage."""
    imports = state.full.graph.imports
    leaks = [
        (s, d)
        for s, dsts in imports.items()
        if s.startswith("vllm/")
        for d in dsts
        if d.startswith("tests/")
    ]
    assert not leaks, leaks[:5]


def test_engine_gate_on_worker_file_routes(state):
    """#49364: the engine-starting gate trims non-engine tests reached through a
    boot edge, and the file still routes rather than running everything.

    This file alone does not select the catching job (V1 Sample + Logits):
    only its declaration reached it. A derived route is queued in todo."""
    sel = select(state, ["vllm/v1/worker/gpu/cudagraph_utils.py"])
    assert "vllm_ci" not in sel.run_all


def test_var_prefixed_python_driver_in_script(state):
    """nixl scripts launch toy_proxy_server.py via a `python3 ${GIT_ROOT}/...` path,
    so a change must select a disaggregated step, not zero jobs."""
    sel = select(state, ["tests/v1/kv_connector/nixl_integration/toy_proxy_server.py"])
    assert any(
        "nixl" in s.lower() or "disagg" in s.lower()
        for s in (*sel.selected, *sel.manual_hits)
    ), sorted(sel.selected)[:8]


def test_csrc_rocm_selects_amd_mirrors(state):
    """csrc/rocm is AMD-exclusive and routes through its declarers plus the
    amd family; it must also select vllm_ci's AMD mirror jobs, which run on
    the image built from it."""
    sel = select(state, ["csrc/rocm/attention.cu"])
    amd_mirrors = [
        s.step_id
        for p in state.pipelines
        for s in p.steps
        if s.step_id in sel.selected and s.mirror_hw == "amd"
    ]
    assert len(amd_mirrors) > 20, len(amd_mirrors)


def test_renderer_table_parsed(state):
    """_VLLM_RENDERERS/_VLLM_TOKENIZERS are parsed, matching the dynamic-import audit
    that classifies them as table-handled."""
    parsed = state.full.factories.parser_entries
    assert any(t.startswith("vllm/renderers/") for t in parsed.values()), (
        "renderer registry entries missing from the lazy-table parser"
    )


def test_lora_worked_example(state):
    sel = select(state, ["vllm/lora/punica_wrapper/punica_gpu.py"])
    assert "vllm_ci:lora" in sel.selected
    assert "vllm_ci:lora-amd:amd" in sel.selected  # mirror comes along
    assert "vllm_ci" not in sel.run_all


def test_single_model_file_scoped(state):
    sel = select(state, ["vllm/model_executor/models/mllama4.py"])
    assert "vllm_ci" not in sel.run_all, "single-model change must not run-all"
    picked = _selected(sel)
    assert any("models" in s for s in picked)
    # scoped: well under half the pipeline
    non_build = {s for s in picked if "image-build" not in s}
    total = sum(
        1
        for p in state.pipelines
        if p.config.name == "vllm_ci"
        for s in p.steps
        if not s.manual_only
    )
    assert len(non_build) < total / 2


def test_core_config_near_run_all_is_honest(state):
    sel = select(state, ["vllm/config/__init__.py"])
    assert "vllm_ci" not in sel.run_all  # via graph, not via world
    assert len(_selected(sel)) > 50  # the honest wide closure


def test_determinism_helper_selects_its_step(state):
    sel = select(state, ["tests/v1/determinism/utils.py"])
    labels = {
        s.label for p in state.pipelines for s in p.steps if s.step_id in sel.selected
    }
    assert any("nvariance" in lbl or "eterminism" in lbl for lbl in labels), labels


def test_evals_config_txt_selects_lm_eval_step(state):
    sel = select(state, ["tests/evals/gsm8k/configs/models-small.txt"])
    assert any("lm_eval" in s or "lm-eval" in s for s in sel.selected), sorted(
        sel.selected
    )


def test_job_yaml_selects_its_steps(state):
    sel = select(state, [".buildkite/test_areas/lora.yaml"])
    assert "vllm_ci:lora" in sel.selected
    assert "vllm_ci" not in sel.run_all


def test_brand_new_file_fails_open(state):
    sel = select(state, ["vllm/some_totally_new_subsystem.py"])
    assert "vllm_ci" in sel.run_all


def test_changed_test_file_selects_owning_job(state):
    sel = select(state, ["tests/lora/test_llama_tp.py"])
    assert any("lora" in s for s in sel.selected)


def test_nixl_connector_key_routing(state):
    """PR #50326: nixl connector sources must select the PD/accuracy e2e jobs naming
    "NixlConnector" in commands, scripts (incl. var-assigned nested), or test files."""
    sel = select(
        state, ["vllm/distributed/kv_transfer/kv_connector/v1/nixl/base_scheduler.py"]
    )
    assert "vllm_ci" not in sel.run_all
    picked = _selected(sel)
    assert any("nixlconnector-pd-accuracy" in s for s in picked), sorted(picked)
    assert any(s.endswith(":amd") for s in picked), "AMD mirrors must come along"


def test_hardware_convention_tagging(state):
    """PR #46952: a rocm_* attention backend must select AMD-family jobs (hardware
    dispatch picks it by platform, invisible to imports/keys)."""
    sel = select(state, ["vllm/v1/attention/backends/mla/rocm_aiter_mla.py"])
    assert "vllm_ci" not in sel.run_all
    picked = _selected(sel)
    assert any(":amd" in s or "amd" in s for s in picked), sorted(picked)[:8]
    amd_sample = [
        s for s in picked if "v1-sample" in s.lower() or "sample" in s.lower()
    ]
    assert any(s.endswith(":amd") or "-amd" in s for s in amd_sample), (
        "the amd v1-sample mirror (the #46952 failing job) must be selected"
    )

    sel_cpu = select(state, ["vllm/v1/worker/cpu_worker.py"])
    cpu_labels = {
        s.label
        for p in state.pipelines
        for s in p.steps
        if s.step_id in sel_cpu.selected and s.device in ("intel_cpu", "arm_cpu")
    }
    assert any("Distributed" in lbl for lbl in cpu_labels), cpu_labels


def test_model_named_in_step_env_var(state):
    """misc.yaml pins VLLM_TEST_MODEL=deepseek-ai/... in a step's command env, so the
    model module must select that step even though no test file names it."""
    sel = select(state, ["vllm/model_executor/models/deepseek_v2.py"])
    labels = {
        s.label for p in state.pipelines for s in p.steps if s.step_id in sel.selected
    }
    assert any("Invariance" in lbl for lbl in labels), sorted(labels)[:10]


def test_base_model_change_skips_lm_eval_small_models(state):
    """A base-model change must not select the small-models lm-eval job."""
    model = set(select(state, ["vllm/model_executor/models/llama.py"]).selected)
    assert "vllm_ci:lm-eval-small-models" not in model


def _modelled_dep(dep: str) -> bool:
    """A repo-relative path or directory prefix, with at most one leading `!`.

    A whitelist, not a blacklist of known-bad shapes: anything else silently
    never matches matches_source_dependency, and the whole point is to catch
    the syntax nobody has thought of yet."""
    body = dep.removeprefix("!")
    if not body or body.startswith("/"):
        return False
    segments = body.rstrip("/").split("/")
    return all(re.fullmatch(r"[\w.-]+", s) and s not in (".", "..") for s in segments)


def test_every_declared_dep_uses_a_syntax_we_model(state):
    """The dep model understands a plain path, a directory prefix and a `!`
    negation. Anything else never matches, quietly, which is how a batch of
    kv_transfer exclusions sat unmodelled.

    `!!x` matters as much as a glob and cuts the other way: we strip every `!`
    and read a full negation, skipping the step, while a generator stripping
    one gets a dep that matches nothing and runs it."""
    deps = {
        dep
        for p in state.pipelines
        for s in p.steps
        for dep in s.source_file_dependencies or []
    }
    assert len(deps) > 100, f"only {len(deps)} deps parsed; the assert below is thin"
    unmodelled = sorted(d for d in deps if not _modelled_dep(d))
    assert not unmodelled, unmodelled


def test_negated_dep_carves_out_of_a_broader_positive(state):
    """A `!` entry is per-step, not per-entry: testing entries individually
    reads it as a dep that simply never matches, so the step fires anyway."""
    from ci_selector.codemap.claim import step_declares

    deps = ["vllm/", "!vllm/distributed/kv_transfer/"]
    assert step_declares(deps, "vllm/config/model.py")
    assert not step_declares(deps, "vllm/distributed/kv_transfer/connector.py")
    assert not step_declares(["!vllm/"], "vllm/config/model.py")

    live = [
        s
        for p in state.pipelines
        for s in p.steps
        if any(d.startswith("!") for d in s.source_file_dependencies or [])
    ]
    assert live, "no negated deps in the live config any more: specimen drifted"


def test_graph_known_leaf_routes_by_the_graph(state):
    """On a graph-known leaf the graph is authoritative: it routes, not run-all,
    and a step declaring only bare `vllm/` is not picked up for it."""
    from ci_selector.codemap.claim import step_declares
    from ci_selector.codemap.state import _graph_known

    leaf = "vllm/model_executor/layers/quantization/experts_int8.py"
    assert _graph_known(state, leaf), "specimen drifted (no longer graph-known)"
    full = declaring_steps(state, leaf)
    specific = {
        s.step_id
        for p in state.pipelines
        for s in p.steps
        if step_declares(s.source_file_dependencies, leaf, True)
    }
    assert specific < full, "specimen has no catch-all declarers to omit"
    sel = select(state, [leaf])
    assert "vllm_ci" not in sel.run_all
    assert (full - specific) - set(sel.selected), (
        "narrowing dropped nothing -- every catch-all declarer also rides the graph"
    )


@pytest.mark.quiet_preflight
def test_legacy_test_amd_yaml_selects_nothing(state):
    """test-amd.yaml is in no ci_config job_dirs (retired external AMD
    pipeline); an edit to it must not trigger a conservative run-all."""
    sel = select(state, [".buildkite/test-amd.yaml"])
    assert not sel.run_all, sel.run_all
    non_always = {
        s.step_id
        for p in state.pipelines
        for s in p.steps
        if s.step_id in sel.selected and not s.always_runs
    }
    assert not non_always, sorted(non_always)[:5]


def test_added_conftest_in_new_dir_scoped_but_existing_dir_fails_open(state):
    """The added-conftest rule protects PRE-EXISTING descendant tests: a conftest in a
    brand-new dir has none, so it must not run-all (an existing tree target-covers)."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    ctx = DiffContext(
        base="x",
        head="y",
        status={
            "tests/brand_new_area/conftest.py": "A",
            "tests/models/language/conftest.py": "A",
        },
    )
    new_dir = _classify(state, "tests/brand_new_area/conftest.py", ctx)
    assert new_dir.rule == "added-conftest", new_dir.rule
    # existing-tree conftest routes by subtree target-coverage, not fail-open
    existing = _classify(state, "tests/models/language/conftest.py", ctx)
    assert existing.rule == "target-coverage", existing.rule
    assert not existing.run_all and existing.step_ids


def test_added_conftest_routes_where_steps_name_only_py_targets(state):
    """The subtree leg has to run BEFORE the target-kind split. Nested under
    the directory-target branch it never fired for a directory whose steps name
    .py files, and an added conftest there got a zero-job claim rather than a
    fail-open."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    under_evals = {
        t.path
        for p in state.pipelines
        for st in p.targets.values()
        for t in st.targets
        if t.path.startswith("tests/evals/")
    }
    assert under_evals and all(t.endswith(".py") for t in under_evals), (
        "tests/evals gained a directory target, so it no longer proves the leg "
        f"runs before the split: {sorted(under_evals)[:3]}"
    )

    path = "tests/evals/conftest.py"
    ctx = DiffContext(base="x", head="y", status={path: "A"})
    claim = _classify(state, path, ctx)
    assert claim.rule == "target-coverage", claim.rule
    assert claim.step_ids & state.auto_step_ids, claim.detail


def test_added_file_in_claimed_package_routed_by_keys(state):
    """An added file inside a registered model package must inherit the package's
    string-key routing, not fail open."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    ctx = DiffContext(
        base="x",
        head="y",
        status={"vllm/models/minimax_m3/common/new_kernel_helper.py": "A"},
    )
    claim = _classify(state, "vllm/models/minimax_m3/common/new_kernel_helper.py", ctx)
    assert claim.rule == "added-in-claimed-package", claim.rule
    assert not claim.run_all
    # Coverage may legitimately be empty (nothing at HEAD names the keys);
    # the contract is: routed by keys, never fail-open.
    assert "MiniMaxM3" in claim.detail


def test_added_benchmark_file_selects_nothing(state):
    """A brand-new standalone benchmark no step invokes has nothing to run, so it
    must not fail open the whole pipeline."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    ctx = DiffContext(
        base="x",
        head="y",
        status={"benchmarks/kernels/bench_totally_new.py": "A"},
    )
    claim = _classify(state, "benchmarks/kernels/bench_totally_new.py", ctx)
    assert claim.rule == "added-benchmark", claim.rule
    assert not claim.run_all and not claim.step_ids


def test_world_policy_members_are_load_bearing_or_provably_not(state):
    """The world rule is analyzer policy with no CI floor under it, so every
    member has to earn its breadth. Today the one member would get the same
    breadth from the terminal fail-open anyway. That is checked rather than
    assumed, because the day it stops being true the entry starts costing a
    run-all nothing else asked for."""
    from ci_selector.codemap.claim import EXTRA_WORLD_FILES, classify_world

    assert EXTRA_WORLD_FILES, "no world-policy members left; the mechanism is dead"
    names = {p.config.name for p in state.pipelines}
    for path in EXTRA_WORLD_FILES:
        sel = select(state, [path])
        assert set(sel.run_all) == names
        claim = next(c for c in sel.claims if c.rule == "world")
        assert claim.run_all == names, "policy world is all-or-nothing"

    with_rule = {p: set(select(state, [p]).selected) for p in EXTRA_WORLD_FILES}
    monkeyed = classify_world.__globals__
    saved = monkeyed["EXTRA_WORLD_FILES"]
    monkeyed["EXTRA_WORLD_FILES"] = ()
    try:
        without = {p: set(select(state, [p]).selected) for p in EXTRA_WORLD_FILES}
    finally:
        monkeyed["EXTRA_WORLD_FILES"] = saved
    redundant = [p for p in EXTRA_WORLD_FILES if with_rule[p] == without[p]]
    assert set(redundant) == set(EXTRA_WORLD_FILES), (
        "a world-policy member now selects more than the rules below it would: "
        f"{sorted(set(EXTRA_WORLD_FILES) - set(redundant))}. Justify the "
        "breadth or drop the entry."
    )


# Files the graph rule routes by import closure, where no earlier rule may
# narrow the answer. Entries must pass `_closure_hub_guards` and sit below the
# hub gate, since a mirror-holding file above it is colocation's to narrow.
# Kept out on purpose: `vllm/__init__.py`, a docker image input whose steps
# arrive whatever claim wins; and `tests/vllm_test_utils/setup.py`, which
# reaches `rule="graph"` through _nothing_auto_runs's command-text grep.
CLOSURE_HUBS = ("vllm/v1/attention/ops/paged_attn.py", "vllm/cute_utils/cvt.py")

# Files where `colocated-tests` answers narrower than the closure ON PURPOSE:
# cycle members and, since the hub arm landed, non-cycle files past the size
# gate. They cannot carry the invariant above, so they are pinned separately
# with the rule switched off on both ends.
COLOCATED_HUBS = (
    "vllm/envs.py",
    "vllm/lora/layers/base.py",
    "vllm/compilation/decorators.py",
    "vllm/model_executor/layers/mla.py",
)


def _closure_hub_guards(state, path):
    """Why no earlier rule can narrow `path`, asserted rather than trusted.

    Each guard rules out one narrowing rule, so a fixture that stops qualifying
    fails here with the reason instead of quietly weakening the test.
    """
    from ci_selector.codemap import hardware
    from ci_selector.codemap.classify import _classify_graph

    assert path not in state.full.import_cycle().reach_blind, (
        f"{path} joined the import cycle, so `colocated-tests` now answers it "
        "and narrowing is deliberate. Move it to COLOCATED_HUBS."
    )
    assert hardware.exclusive_family_of_path(path) is None, (
        f"{path} became hardware-exclusive, so `no-hardware` may legitimately "
        "answer it with nothing. Drop it; see test_tpu_platform_no_hardware_rule."
    )
    claim = _classify_graph(state, path)
    assert claim is not None and claim.rule == "graph", (
        f"{path}: expected the graph rule, got {claim.rule if claim else None!r}. "
        "If it is 'colocated-tests' the file crossed the hub gate; move it to "
        "COLOCATED_HUBS."
    )
    # The closure branch specifically. _nothing_auto_runs also returns
    # rule="graph" from a command-text grep, which would make the assertion
    # below a lie about closures.
    assert claim.test_files & state.invoked, (
        f"{path} no longer routes through the test closure; its claim came "
        "from _nothing_auto_runs. Pick another hub."
    )
    return claim


def test_no_rule_above_graph_swallows_a_closure_routed_hub(state):
    """A file the graph rule routes by closure must never be answered more
    narrowly by a rule that runs earlier in the chain.

    What the hand list got wrong and why it went. No rule above graph fires on
    these fixtures today, so this is a canary against a future one.

    The floor is a residual, not a magnitude. The test went partly vacuous when
    `colocated-tests` shipped and began answering a fixture narrowly, and the
    old `assert checked` could not see it because it counted claims rather than
    what they proved.
    """
    always_run = always_run_ids(state)
    for path in CLOSURE_HUBS:
        claim = _closure_hub_guards(state, path)
        sel = select(state, [path])
        assert not sel.run_all, f"{path} escalated instead of routing"
        want = claim.step_ids & state.auto_step_ids
        # Steps selected regardless of which claim won, so containing them
        # proves nothing about rule ordering.
        free = (
            state.artifacts.steps_for_input(path) | always_run
        ) & state.auto_step_ids
        residual = want - free
        assert residual, (
            f"{path} proves nothing about rule ordering: all {len(want)} of its "
            "closure steps are supplied by the image union or the always-run "
            "floor. Replace the fixture."
        )
        missing = residual - set(sel.selected)
        assert not missing, (
            f"{path}: {len(missing)} steps the import closure reaches are not "
            f"selected, e.g. {sorted(missing)[:3]}"
        )


def test_colocation_narrows_a_cycle_member_and_only_colocation_does(state):
    """The other half of the invariant above, for files it cannot cover.

    A cycle member is narrowed on purpose, so it gets two weaker pins:
    colocation is what narrows it, and with the rule off the closure invariant
    holds again. If colocation stops firing on one, the first assertion says so
    rather than the path quietly dropping out of every check.
    """
    from ci_selector.codemap.classify import _classify_graph

    for path in COLOCATED_HUBS:
        claim = _classify_graph(state, path)
        assert claim is not None and claim.rule == "colocated-tests", (
            f"{path} is no longer answered by colocation (got "
            f"{claim.rule if claim else None!r}). Move it to CLOSURE_HUBS."
        )
        with_reach = _select_without_colocation(state, path)
        assert not with_reach.run_all, f"{path} escalated with colocation off"
        reach_claim = _classify_graph_without_colocation(state, path)
        want = reach_claim.step_ids & state.auto_step_ids
        missing = want - set(with_reach.selected)
        assert not missing, (
            f"{path}: with colocation off, {len(missing)} closure steps are "
            f"unselected, e.g. {sorted(missing)[:3]}"
        )


def test_only_the_oracle_may_read_run_all_patterns():
    """The deletion, pinned structurally as well as behaviourally.

    `run_all_patterns` is vLLM's hand-maintained "run everything" list, and the
    point of the analyzer is to derive that rather than inherit it. Only the
    field, the parser that fills it, `validate/`, and one sanctioned read may
    touch it: the escalation branch in `_classify_buildkite`, which uses the
    pattern only to escalate a `.buildkite` file to its pipeline's run-all,
    never to route or drop. Any other read makes the comparison measure
    nothing.

    Scanned as attribute access through the AST and not as text, so the
    docstrings explaining the deletion do not trip it.
    """
    import ast

    root = Path(__file__).resolve().parents[1] / "ci_selector"
    banned = {"run_all_patterns", "run_all_exclude_patterns"}
    allowed = {"codemap/pipeline/step.py", "codemap/pipeline/buildkite.py"}
    offenders = []
    classify_reads = 0
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel in allowed or rel.startswith("validate/"):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            name = (
                getattr(node, "attr", None)
                or getattr(node, "id", None)
                # keyword= and def f(arg=...) spellings too: a re-introduction
                # written either way would otherwise slip past a guard whose
                # docstring promises the deletion is pinned structurally.
                or getattr(node, "arg", None)
            )
            if name in banned:
                if rel == "codemap/classify.py":
                    classify_reads += 1
                    continue
                offenders.append(f"{rel}:{node.lineno}")
    assert classify_reads == 2, (
        "classify.py's sanctioned pattern read is exactly the escalation "
        f"branch's pair (run_all + exclude); found {classify_reads} reads. "
        "A new read is routing off the hand list -- the one thing this "
        "guard exists to prevent."
    )
    assert not offenders, (
        "the selector is reading the hand-maintained run-all list again: "
        f"{offenders}. Removing it measured BETTER (32 missed failures across "
        "296 PRs against 37 with it); re-run the crosscheck before trusting "
        "the intuition that put it back."
    )
    # Detection floor: the oracle must still read it, or this test is scanning
    # for something nothing in the tree could contain.
    oracle = ast.parse((root / "validate/generator_replica.py").read_text())
    assert any(getattr(n, "attr", None) in banned for n in ast.walk(oracle)), (
        "the baseline oracle stopped reading it; the comparison is now circular"
    )


def test_world_ignores_the_run_all_patterns_in_the_config():
    """The deletion, pinned behaviourally.

    Built off synthetic configs so an upstream edit cannot rot it: `beta`
    lists the path in its `run_all_patterns` and `gamma` does not, and the two
    must be treated identically. A reader who re-introduces the read to "fix"
    a missed escalation fails here, which is the moment to re-run the
    measurement rather than trust the intuition.
    """
    from ci_selector.codemap.claim import EXTRA_WORLD_FILES, classify_world
    from ci_selector.codemap.pipeline.step import PipelineConfig

    assert EXTRA_WORLD_FILES, "no world-policy members left; the mechanism is dead"
    path = EXTRA_WORLD_FILES[0]
    beta = PipelineConfig("beta", "beta.yaml", [], [path], [])
    gamma = PipelineConfig("gamma", "gamma.yaml", [], [], [])

    assert classify_world(path, [beta, gamma]).run_all == {"beta", "gamma"}
    assert classify_world(path, [gamma]).run_all == {"gamma"}

    unlisted = "vllm/config/__init__.py"
    matching = PipelineConfig("delta", "delta.yaml", [], [unlisted], [])
    assert classify_world(unlisted, [matching]) is None, (
        "a run_all_patterns entry made a file world again"
    )


def _pyproject_claim(state, monkeypatch, old, new, status="M"):
    from ci_selector.codemap import classify
    from ci_selector.codemap.state import DiffContext

    trees = {"b": old, "h": new}
    monkeypatch.setattr(classify, "_toml_at", lambda st, p, ref: trees[ref])
    ctx = DiffContext("b", "h", {"pyproject.toml": status})
    return classify._classify_pyproject_lint(state, "pyproject.toml", ctx)


def test_a_pyproject_change_to_lint_tables_runs_nothing(state, monkeypatch):
    """vllm#59459 added a docs path to the spell checker's excludes and ran
    every step, on a diff today's rules gave zero."""
    base = {
        "project": {"dependencies": ["torch"]},
        "tool": {"typos": {"files": {"extend-exclude": ["a.md"]}}},
    }
    head = {
        "project": {"dependencies": ["torch"]},
        "tool": {"typos": {"files": {"extend-exclude": ["a.md", "b.md"]}}},
    }
    claim = _pyproject_claim(state, monkeypatch, base, head)
    assert claim.rule == "no-code" and not claim.step_ids and not claim.run_all
    assert "[tool.typos]" in claim.detail
    # reformatting alone parses to the same tree
    assert _pyproject_claim(state, monkeypatch, base, base).rule == "no-code"


def test_any_other_pyproject_change_still_runs_everything(state, monkeypatch):
    lint = {"tool": {"ruff": {"line-length": 88}}}
    for head in (
        {"tool": {"ruff": {"line-length": 88}}, "project": {"dependencies": ["x"]}},
        {"tool": {"ruff": {"line-length": 88}, "pytest": {"ini_options": {}}}},
        {"tool": {"ruff": {"line-length": 88}, "coverage": {"run": {}}}},
        {"tool": "not a table"},
    ):
        assert _pyproject_claim(state, monkeypatch, lint, head) is None, head
    # an unparsable side, or a file added rather than modified
    assert _pyproject_claim(state, monkeypatch, lint, None) is None
    assert _pyproject_claim(state, monkeypatch, None, lint, status="A") is None


def test_lint_only_pyproject_tables_are_real_and_unrun(state, vllm_repo):
    """Each listed table exists in the pinned pyproject, so the entry is not
    dead, and no step runs its tool, so its config cannot reach a job."""
    import tomllib

    from ci_selector.codemap.claim import LINT_ONLY_PYPROJECT_TABLES

    tree = tomllib.loads((vllm_repo / "pyproject.toml").read_text())
    missing = [t for t in LINT_ONLY_PYPROJECT_TABLES if t[1] not in tree["tool"]]
    assert not missing, drift_message(
        f"pyproject.toml no longer has {sorted(missing)}",
        "nothing; the entry is dead",
        "drop it from LINT_ONLY_PYPROJECT_TABLES in codemap/claim.py",
    )
    commands = "\n".join(
        c for p in state.pipelines for s in p.steps for c in s.commands or ()
    )
    run = [
        t[1]
        for t in LINT_ONLY_PYPROJECT_TABLES
        if re.search(rf"(?<![\w-]){re.escape(t[1])}(?![\w-])", commands)
    ]
    assert not run, drift_message(
        f"a CI step now runs {run}",
        "a change to that tool's pyproject table falls back to running everything",
        "route those tables to the steps that run the tool, or drop them from "
        "LINT_ONLY_PYPROJECT_TABLES",
    )


def test_rename_contributes_both_sides():
    files = [DiffFile("R", "vllm/new_name.py", old_path="vllm/old_name.py")]
    assert changed_paths(files) == ["vllm/new_name.py", "vllm/old_name.py"]


def test_optional_steps_never_auto_selected(state):
    sel = select(state, ["vllm/config/__init__.py"])
    optional_ids = {
        s.step_id for p in state.pipelines for s in p.steps if s.manual_only
    }
    assert not optional_ids & set(sel.selected)


# --- requirements-file routing (the #50522 fix) ---


def test_requirements_tpu_is_scoped_not_run_all(state):
    """#50522: requirements/tpu.txt failed open to run-all. Real TPU jobs are an
    external, unmodeled pipeline and no step installs the file by name, so it
    runs nothing here."""
    sel = select(state, ["requirements/tpu.txt"])
    assert not sel.run_all
    assert any(c.rule == "requirements" for c in sel.claims)


def test_requirements_cpu_unions_device_family(state):
    """A device-specific requirements file unions the declaring step(s) with its device
    family's jobs; the declaring step alone drops the CPU suites (under-selection)."""
    sel = select(state, ["requirements/cpu.txt"])
    assert not sel.run_all
    cpu_family = state.family_steps("cpu")
    assert cpu_family and cpu_family <= set(sel.selected)


def test_requirements_test_xpu_unions_xpu_family(state):
    """The cpu case above with manual-only steps in the family, which land in
    manual_hits rather than selected."""
    sel = select(state, ["requirements/test/xpu.txt"])
    assert not sel.run_all
    xpu_family = state.family_steps("xpu")
    # some XPU steps are manual_only -> manual_hits, not selected
    assert xpu_family and xpu_family <= set(sel.selected) | set(sel.manual_hits)


def test_requirements_nightly_torch_hits_declaring_step(state):
    """test/nightly-torch.txt is installed by the script a step runs, a file the
    import graph can't reach."""
    sel = select(state, ["requirements/test/nightly-torch.txt"])
    assert not sel.run_all
    assert any("nightly-dependency" in s for s in sel.selected)


def test_requirements_common_is_broad_without_escalating(state):
    """The broad requirements files used to be intercepted by the run_all
    match before the requirements rule ever saw them. Now they route: broad
    because every image installs them, but as named steps rather than a
    pipeline sweep, so the record can still speak about each one."""
    sel = select(state, ["requirements/common.txt"])
    assert not sel.run_all
    narrow = select(state, ["requirements/test/rocm.txt"])
    assert len(sel.selected) > len(narrow.selected)


def test_ray_compat_blanket_still_declares_requirements(state):
    """The narrow-requirements no-run-all property rides on SOME auto-run step declaring
    a requirements/ blanket (ray_compat today); fail loudly if that disappears."""
    from ci_selector.codemap.claim import deps_match

    declarers = [
        s.step_id
        for p in state.pipelines
        for s in p.steps
        if not s.manual_only
        and deps_match(s.source_file_dependencies, ["requirements/_probe.txt"])
    ]
    assert declarers, (
        "no auto-run step declares a requirements/ dep; narrow "
        "requirements files would fail open to run-all"
    )


# --- generator-replica units (semantics mirror the ci-infra generator) ---


def test_dep_matching_is_directory_boundary():
    assert matches_source_dependency("vllm/lora", "vllm/lora/x.py")
    assert matches_source_dependency("vllm/lora/", "vllm/lora")
    assert not matches_source_dependency("vllm/lora", "vllm/lora_extra/x.py")
    assert matches_source_dependency("setup.py", "setup.py")
    assert not matches_source_dependency("setup.py", "setup.py.bak/x")


def test_today_yaml_self_dep_triggers_steps(state):
    pipelines = [(p.config, p.steps) for p in state.pipelines]
    sel = today_select(pipelines, [".buildkite/test_areas/lora.yaml"])
    assert "vllm_ci:lora" in sel.selected["vllm_ci"]


def test_today_optional_blocked_even_under_run_all(state):
    pipelines = [(p.config, p.steps) for p in state.pipelines]
    sel = today_select(pipelines, ["setup.py"])
    assert sel.run_all["vllm_ci"]
    optional_ids = {
        s.step_id
        for p in state.pipelines
        for s in p.steps
        if s.optional and not s.always_runs
    }
    assert not optional_ids & sel.selected["vllm_ci"]


def test_today_docs_only(state):
    pipelines = [(p.config, p.steps) for p in state.pipelines]
    sel = today_select(pipelines, ["docs/index.md", "mkdocs.yaml"])
    assert sel.docs_only and not sel.selected


def test_llm_entrypoint_selects_cudagraph_job(state):
    """MODULE_ATTRS colon fix: `from vllm import LLM` edges make an LLM
    entrypoint diff reach the cudagraph suites that boot LLM()."""
    sel = select(state, ["vllm/entrypoints/llm.py"])
    assert "vllm_ci" not in sel.run_all
    assert any("cudagraph" in s for s in _selected(sel))


def test_plugin_package_file_selects_plugin_step(state, vllm_repo):
    """Entry-point-loaded plugin packages route to the steps that
    pip-install them instead of silently selecting nothing."""
    yaml_text = (vllm_repo / ".buildkite/test_areas/plugins.yaml").read_text()
    assert "plugins/vllm_add_dummy_model" in yaml_text, (
        "plugins.yaml no longer references the package: update specimen"
    )
    sel = select(
        state,
        ["tests/plugins/vllm_add_dummy_model/vllm_add_dummy_model/my_llava.py"],
    )
    assert not sel.run_all
    assert any("plugin" in s for s in _selected(sel))


@pytest.mark.quiet_preflight
def test_orphan_test_file_selects_nothing(state):
    """An orphan test file runs nowhere: zero jobs with a claim, not run-all.
    Specimen derived from HEAD."""
    orphans = sorted(set(state.catalog) - state.invoked - state.legacy_invoked)
    assert orphans, "no orphan test files at HEAD to exercise the rule"
    path = orphans[0]
    sel = select(state, [path])
    assert not sel.run_all
    assert "orphan" in sel.claims[0].detail
    always = always_run_ids(state)
    assert set(sel.selected) <= always


def test_joined_fixture_path_routes_to_consumers(state):
    """os.path.join-built fixture paths (example_prompts = join(_TEST_DIR, "prompts",
    "example.txt")) carry no slash-bearing literal, so the asset parser missed them;
    join-literal synthesis restores the edge to consuming tests."""
    fixture = "tests/prompts/example.txt"
    assert fixture in state.full.graph.reverse, "fixture drift: no asset edge"
    sel = select(state, [fixture])
    assert not sel.run_all
    assert "vllm_ci:basic-correctness" in sel.selected


def test_uncovered_member_inherits_its_registry(state):
    """A registered member whose own closure auto-runs nothing inherits its
    registry's coverage instead of running everything, and the steps that name
    it only by key ride along: optional ones included, since an optional step
    is an ordinary one to the selector."""
    specimen = "vllm/model_executor/layers/quantization/fbgemm_fp8.py"
    closure = state.full.graph.reverse_closure({specimen})
    assert not [f for f in closure if f in state.invoked], (
        "the specimen grew auto-run coverage: pick a new one"
    )
    tables = state.full.table_of().get(specimen)
    assert tables, "specimen no longer registry-named: pick a new one"
    sel = select(state, [specimen])
    assert not sel.run_all
    assert "inheriting the coverage of registry" in sel.claims[0].detail
    assert any("kernels-fp8-moe" in s for s in sel.selected)


def test_package_init_routes_to_package_steps(state):
    """Ancestor __init__.py auto-load edges: a test-package __init__ edit
    runs the package's own suites, neither run-all nor nothing."""
    sel = select(state, ["tests/basic_correctness/__init__.py"])
    assert not sel.run_all
    assert any("basic-correctness" in s for s in _selected(sel))


def test_boot_edge_file_routes(state):
    """A boot-edge diff routes rather than running everything.

    It does not reach the suites whose engine boot happens in a conftest server
    fixture (metrics-tracing): only a declaration reached them. A derived route
    is queued in todo."""
    sel = select(state, ["vllm/v1/worker/gpu_model_runner.py"])
    assert "vllm_ci" not in sel.run_all


@pytest.mark.quiet_preflight
def test_tpu_platform_no_hardware_rule(state):
    """tpu has zero live CI steps and tpu.py is import-isolated: nothing to run."""
    sel = select(state, ["vllm/platforms/tpu.py"])
    assert sel.claims[0].rule == "no-hardware"
    assert not sel.run_all
    always = always_run_ids(state)
    assert set(sel.selected) <= always


def test_no_hardware_rule_yields_to_live_family_steps(state):
    """Fallback: the moment a tpu-family device exists, the rule stops
    firing and family routing selects the new step."""
    import dataclasses

    p0 = state.pipelines[0]
    synth = dataclasses.replace(
        p0.steps[0],
        key="synthetic-tpu",
        label="TPU synth",
        device="tpu_v6",
        optional=False,
        mirror_hw=None,
    )
    from ci_selector.codemap.state import PipelineData

    p0b = PipelineData(p0.config, p0.steps + [synth], p0.targets)
    st2 = dataclasses.replace(state, pipelines=[p0b] + state.pipelines[1:])
    sel = select(st2, ["vllm/platforms/tpu.py"])
    assert sel.claims[0].rule != "no-hardware"
    assert synth.step_id in sel.selected


def test_xpu_scoping_floor_and_ceiling(state):
    """xpu exclusion: no cuda-device step may run (ceiling); the xpu steps covering its
    closure must run (floor, the bamba lesson)."""
    sel = select(state, ["vllm/platforms/xpu.py"])
    assert not sel.run_all
    devices = {
        s.device
        for p in state.pipelines
        for s in p.steps
        if s.step_id in sel.selected and s.device
    }
    assert not any(
        d.startswith(("h100", "h200", "b200", "a100", "gh200")) for d in devices
    ), devices
    assert "intel_gpu" in devices, devices


def test_exclusivity_violation_disables_scoping(state):
    """Fallback: a cross-family importer disables the exclusion and cuda
    steps come back (fail-open in production, not just in pytest)."""
    import dataclasses

    st2 = dataclasses.replace(
        state,
        exclusive_disabled=state.exclusive_disabled | {"vllm/platforms/xpu.py"},
    )
    sel = select(st2, ["vllm/platforms/xpu.py"])
    devices = {
        s.device
        for p in state.pipelines
        for s in p.steps
        if s.step_id in sel.selected and s.device
    }
    assert any(d.startswith(("h100", "b200")) for d in devices), devices


def test_live_violation_member_reaches_cuda_jobs(state):
    """platforms/cpu.py has real cuda-run module-level importers
    (test_attention_selector et al.); its exclusion must be disabled."""
    assert "vllm/platforms/cpu.py" in state.exclusive_disabled
    sel = select(state, ["vllm/platforms/cpu.py"])
    devices = {
        s.device
        for p in state.pipelines
        for s in p.steps
        if s.step_id in sel.selected and s.device
    }
    assert any(d.startswith("h100") for d in devices), devices


def test_inert_ci_trees_select_nothing(state):
    """Trees no live pipeline consumes (external nightly perf, deprecated
    stub, native SLURM) select zero jobs with a note instead of run-all x3."""
    for path in (
        ".buildkite/performance-benchmarks/tests/serving-tests.json",
        ".buildkite/test-pipeline.yaml",
        ".buildkite/amd-disagg/pipeline-disagg.yaml",
    ):
        sel = select(state, [path])
        assert sel.claims[0].rule == "inert-ci", path
        assert not sel.run_all


def test_inert_readme_does_not_escalate_mixed_diff(state):
    sel = select(
        state,
        [".buildkite/performance-benchmarks/README.md", "vllm/logger.py"],
    )
    assert not sel.run_all


def test_inert_prefixes_untouched_by_live_steps(state):
    """Soundness premise for the inert route: no live step's source, scripts, or data
    files reach the trees. A hit means: drop that INERT_CI_PREFIXES entry."""
    from ci_selector.handwritten import INERT_CI_PREFIXES

    touched = set()
    for p in state.pipelines:
        for s in p.steps:
            if s.source_file.startswith(INERT_CI_PREFIXES):
                touched.add(s.source_file)
        for st in p.targets.values():
            for ref in (*st.scripts_seen, *st.data_files):
                if ref.startswith(INERT_CI_PREFIXES):
                    touched.add(ref)
    assert not touched, touched


def test_legacy_file_that_rejoins_claims_its_steps(state):
    """Fallback: if test-amd.yaml ever rejoins job_dirs, its steps load and
    the live source_file rule claims it BEFORE the legacy zero-claim."""
    import dataclasses

    from ci_selector.codemap.classify import _classify_buildkite
    from ci_selector.codemap.state import PipelineData

    p0 = state.pipelines[0]
    synth = dataclasses.replace(
        p0.steps[0],
        key="legacy-back",
        label="Legacy back",
        source_file=".buildkite/test-amd.yaml",
        mirror_hw=None,
    )
    p0b = PipelineData(p0.config, p0.steps + [synth], p0.targets)
    st2 = dataclasses.replace(state, pipelines=[p0b] + state.pipelines[1:])
    claim = _classify_buildkite(
        st2, ".buildkite/test-amd.yaml", [p.config for p in st2.pipelines]
    )
    assert claim.rule == "buildkite"
    assert synth.step_id in claim.step_ids


def test_inert_tree_referenced_by_live_step_claims_steps(state):
    """Fallback: a live step reaching into an inert tree wins over the inert zero-claim
    (rule order), independent of the soundness-premise test."""
    import dataclasses

    from ci_selector.codemap.classify import _classify_buildkite
    from ci_selector.codemap.pipeline.targets import StepTargets
    from ci_selector.codemap.state import PipelineData

    p0 = state.pipelines[0]
    sid = p0.steps[0].step_id
    st = StepTargets(step_id=sid)
    st.scripts_seen.append(".buildkite/performance-benchmarks/run.sh")
    targets2 = dict(p0.targets)
    targets2[sid] = st
    p0b = PipelineData(p0.config, p0.steps, targets2)
    st2 = dataclasses.replace(state, pipelines=[p0b] + state.pipelines[1:])
    claim = _classify_buildkite(
        st2,
        ".buildkite/performance-benchmarks/run.sh",
        [p.config for p in st2.pipelines],
    )
    assert claim.rule == "buildkite"
    assert sid in claim.step_ids


@pytest.mark.quiet_preflight
def test_a_step_yaml_selects_only_the_steps_it_defines(state):
    """A step yaml selects the steps it defines and nothing else: the generator
    reads it on the agent before any container starts, so no job in an image it
    is copied into can execute it."""
    path = ".buildkite/test_areas/lora.yaml"
    defined = {
        s.step_id for p in state.pipelines for s in p.steps if s.source_file == path
    }
    assert defined, "no step names lora.yaml as its source_file"
    sel = select(state, [path])
    # Every pipeline, not `_non_always`, which sees vllm_ci only: the image
    # union added rocm and intel steps too, so a vllm_ci-shaped assertion
    # would go blind on two thirds of what this removes.
    always = always_run_ids(state)
    # Not "no CPU steps": vllm_ci:image-build-cpu always runs and stays.
    assert set(sel.selected) - always == defined


def test_a_step_yaml_on_its_run_all_list_still_escalates(state, vllm_repo):
    """A step yaml can also be a generator escalation trigger. This leg returns
    long before the escalation branch, so it has to carry it: amd.yaml defines
    6 steps and all 6 are always-run, which would leave an edit to it proposing
    nothing at all while real CI runs the whole ROCm pipeline."""
    from ci_selector.codemap.classify import _classify

    path = ".buildkite/hardware_tests/amd.yaml"
    listed = [p for p in state.pipelines if path in (p.config.run_all_patterns or ())]
    assert listed, f"{path} left the run_all_patterns lists; re-point this test"
    claim = _classify(state, path, None)
    assert claim.run_all == {p.config.name for p in listed}
    # The sibling on the adjacent config line, which reaches the escalation
    # branch the ordinary way. Both are the same trigger, so both must agree.
    sibling = _classify(state, ".buildkite/scripts/hardware_ci/run-amd-test.sh", None)
    assert claim.run_all == sibling.run_all


def test_a_step_yaml_named_by_another_step_s_command_keeps_both_legs(state):
    """Both legs fire for a yaml that defines steps and is also named by another
    step's command. No file in the tree is both, so this builds a fixture."""
    import dataclasses

    from ci_selector.codemap.classify import _classify_buildkite
    from ci_selector.codemap.pipeline.targets import StepTargets
    from ci_selector.codemap.state import PipelineData

    path = ".buildkite/test_areas/zzz_synthetic.yaml"
    p0 = state.pipelines[0]
    definer = dataclasses.replace(
        p0.steps[0],
        key="zzz-definer",
        label="Definer",
        source_file=path,
        mirror_hw=None,
    )
    caller = p0.steps[1]
    st = StepTargets(step_id=caller.step_id)
    st.scripts_seen.append(path)
    targets = dict(p0.targets)
    targets[caller.step_id] = st
    p0b = PipelineData(p0.config, p0.steps + [definer], targets)
    st2 = dataclasses.replace(state, pipelines=[p0b] + state.pipelines[1:])

    claim = _classify_buildkite(st2, path, [p.config for p in st2.pipelines])
    assert claim.image_union_exempt
    assert definer.step_id in claim.step_ids
    assert caller.step_id in claim.step_ids, "the targeting leg was not unioned in"
    assert claim.step_detail[caller.step_id] == f"{path} is used by this step's command"


def test_class_table_module_inherits_the_table_coverage(state):
    """medusa.py is claimed by the class-table parser but its consumers are HF
    checkpoints, so no test names MedusaConfig and its own closure is empty.
    It inherits the coverage of configs/__init__.py, whose consumers are what
    can load it."""
    assert "MedusaConfig" in state.full.factories.class_table_entries
    specimen = "vllm/transformers_utils/configs/medusa.py"
    table = "vllm/transformers_utils/configs/__init__.py"
    assert state.full.table_of().get(specimen) == frozenset({table})
    sel = select(state, [specimen])
    assert not sel.run_all
    assert sel.claims[0].rule == "graph"
    assert table in sel.claims[0].detail
    table_sel = select(state, [table])
    always = always_run_ids(state)
    assert set(sel.selected) <= set(table_sel.selected) | always | set(sel.manual_hits)


@pytest.mark.drift
def test_the_registry_table_map_holds_its_anchors(state):
    """table_of is the one hop from a registered member back to its table.
    Anchors pin one entry per parser family; the size floor catches the map
    silently emptying, which would re-open the run-all hole it closed."""
    tof = state.full.table_of()
    anchors = {
        "vllm/transformers_utils/configs/afmoe.py": (
            "vllm/transformers_utils/configs/__init__.py"
        ),
        "vllm/v1/attention/backends/mla/cpu_mla.py": (
            "vllm/v1/attention/backends/registry.py"
        ),
        "vllm/model_executor/layers/quantization/fbgemm_fp8.py": (
            "vllm/model_executor/layers/quantization/__init__.py"
        ),
    }
    missing = [
        f"{target} -> {table}"
        for target, table in anchors.items()
        if table not in tof.get(target, frozenset())
    ]
    assert not missing, drift_message(
        f"registry table map lost anchors: {missing}",
        "their empty-closure members fall back to run-everything",
        "the parser sites populating table_of in codemap/graph/factories.py",
        "FullGraph.table_of() in codemap/graph/build.py",
    )
    assert len(tof) >= 300, drift_message(
        f"registry table map collapsed to {len(tof)} entries",
        "empty-closure registered members fall back to run-everything",
        "the parser sites populating table_of in codemap/graph/factories.py",
    )


def test_zero_closure_specimen_fails_open(state):
    """Empty-closure direction: a vllm/ file whose coverage auto-runs nowhere must
    run-all, not silently select zero. Derived from HEAD (import-free source)."""
    rev = state.full.graph.reverse
    for file in state.full.index.file_to_module:
        if not (file.startswith("vllm/") and file.endswith(".py")):
            continue
        if rev.get(file):
            continue
        sel = select(state, [file])
        if "empty-closure direction" in sel.run_all.get("vllm_ci", ""):
            return
    raise AssertionError("no import-free empty-closure specimen at HEAD")


def test_config_file_edit_scopes_to_one_pipeline(state):
    sel = select(state, [".buildkite/ci_config_intel.yaml"])
    assert set(sel.run_all) == {"vllm_intel_ci"}


def test_referenced_ci_script_selects_its_steps(state):
    sel = select(state, [".buildkite/scripts/hardware_ci/run-cpu-test.sh"])
    assert not sel.run_all
    always = always_run_ids(state)
    assert set(sel.selected) - always


def test_lm_eval_harness_routes_to_its_steps_not_run_all(state, vllm_repo):
    """lm-eval-harness files are not unrecognized CI infra:
    `test_lm_eval_correctness.py` is a pytest TARGET of the lm_eval steps,
    reached through their `working_dir`, and the config yamls sit beside it.
    The referencing leg read only `scripts_seen` and `data_files`, so all of it
    fell to the terminal run-all.
    """
    files = sorted(
        p.relative_to(vllm_repo).as_posix()
        for p in (vllm_repo / ".buildkite/lm-eval-harness").rglob("*")
        if p.is_file()
    )
    assert len(files) > 20, "fixture drift: lm-eval-harness shrank"
    for path in files:
        sel = select(state, [path])
        assert not sel.run_all, f"{path} still escalates"
        assert len(sel.selected) < 60, f"{path} selects {len(sel.selected)}"


@pytest.mark.quiet_preflight
def test_a_buildkite_script_beside_the_pipeline_yaml_is_not_owned_by_it(state):
    """The floor for the leg above, and why `.buildkite/` is in
    `_ROOT_PREFIXES`. Scripts live directly in `.buildkite/`, so without that
    entry co-location would make every pipeline yaml a dependency of whatever
    step runs one, and the legacy and inert zero-claims below would never be
    reached."""
    for path in (".buildkite/test-amd.yaml", ".buildkite/test-pipeline.yaml"):
        sel = select(state, [path])
        non_always = {
            s.step_id
            for p in state.pipelines
            for s in p.steps
            if s.step_id in sel.selected and not s.always_runs
        }
        assert not non_always, f"{path}: {sorted(non_always)[:5]}"


def test_a_docker_file_the_build_dag_knows_does_not_run_everything(state):
    """The terminal fail-open used to set run_all, and the widening rules bail
    on run_all, so it preempted an image-input answer that existed."""
    for path in (
        "docker/versions.json",
        "docker/Dockerfile.ppc64le",
        "docker/Dockerfile.s390x",
        "docker/Dockerfile.tpu",
        "docker/entrypoints/vllm-nonroot-entrypoint.sh",
    ):
        sel = select(state, [path])
        assert not sel.run_all, f"{path} still escalates"
        assert sel.selected, f"{path} now selects nothing, which is the unsafe way"


def test_an_unclaimed_unreferenced_file_is_inert(state):
    """A file no derived surface reaches -- no step target, key, docker COPY,
    or command text names it -- selects nothing beyond the floor, because no
    job can execute it. Files under package roots keep the
    fail-open (see test_brand_new_file_fails_open)."""
    from ci_selector.codemap.classify import _classify

    path = "some_unclaimed_top_level_thing.conf"
    claim = _classify(state, path, None)
    assert claim.rule == "inert"
    assert not claim.run_all and not claim.step_ids and not claim.test_files


def test_unrecognized_ci_file_runs_all_pipelines(state):
    """Root-level only: a file beside the generator configs may be generator
    input the way .pipeline_gen_v2 is, so the catch-all stands there. Subdir
    files rest at the floor (see the inert tests)."""
    sel = select(state, [".buildkite/some_new_infra_thing.xyz"])
    assert set(sel.run_all) == {p.config.name for p in state.pipelines}


def test_an_added_step_yaml_escalates_its_own_pipeline(state):
    """A step file the base did not load escalates the pipeline that will load
    it, so a new-suite PR still runs its new steps."""
    sel = select(state, [".buildkite/test_areas/some_brand_new_area.yaml"])
    assert set(sel.run_all) == {"vllm_ci"}


def test_an_added_step_yaml_escalates_every_pipeline_sharing_its_dir(state):
    """hardware_tests/ is a job_dir of two pipelines, so an added suite there
    must escalate both -- escalating only the first would leave the ROCm steps
    it also creates unrun."""
    shared = {
        c.config.name
        for c in state.pipelines
        if ".buildkite/hardware_tests" in c.config.job_dirs
    }
    assert len(shared) >= 2, "hardware_tests no longer shared; pick a new dir"
    sel = select(state, [".buildkite/hardware_tests/some_brand_new_suite.yaml"])
    assert set(sel.run_all) == shared


def test_a_generator_pattern_escalates_only_its_pipeline(state):
    """run-amd-test.sh matches ci_config_rocm.yaml's run_all_patterns, so it
    escalates the ROCm pipeline and nothing else, matching CI."""
    sel = select(state, [".buildkite/scripts/hardware_ci/run-amd-test.sh"])
    assert set(sel.run_all) == {"vllm_rocm_ci"}


@pytest.mark.quiet_preflight
def test_a_dockerfile_executed_ci_script_rests_at_the_floor(state):
    """check-wheel-size.py runs inside the image build, and the builds are
    always-run, so the floor is its complete test."""
    sel = select(state, [".buildkite/check-wheel-size.py"])
    claim = sel.claims[0]
    assert claim.rule == "inert" and not sel.run_all
    assert not _non_always(sel, state)


@pytest.mark.quiet_preflight
def test_a_consumerless_ci_script_rests_at_the_floor(state):
    """A .buildkite subdir script no surface reaches selects the floor only."""
    sel = select(state, [".buildkite/scripts/rerun-test.sh"])
    claim = sel.claims[0]
    assert claim.rule == "inert" and not sel.run_all
    assert not _non_always(sel, state)


def test_the_abi_audit_script_routes_to_its_step(state):
    """check-torch-abi.py is the torch-stable-abi-audit step's own script, so
    it routes there instead of running everything."""
    sel = select(state, [".buildkite/check-torch-abi.py"])
    assert not sel.run_all
    assert any("torch-stable-abi-audit" in s for s in sel.selected)


def test_added_test_without_owning_target_selects_the_floor(state):
    """An added test whose directory no step sweeps selects the floor: no job
    can run it. A step yaml added with it escalates the pipeline through the
    job_dirs guard."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    path = "tests/brand_new_area/test_x.py"
    ctx = DiffContext(base="b", head="h", status={path: "A"})
    claim = _classify(state, path, ctx)
    assert claim.rule == "added-test"
    assert not claim.run_all
    assert not claim.step_ids and not claim.test_files
    assert "no step sweeps" in claim.detail


def test_added_test_under_a_swept_directory_routes_to_its_steps(state):
    """An added test under a directory a live step's command targets runs in
    exactly those steps, existing or not -- the sweep is string-based."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    path = "tests/basic_correctness/test_shiny_new_thing.py"
    ctx = DiffContext(base="b", head="h", status={path: "A"})
    claim = _classify(state, path, ctx)
    assert claim.rule == "added-test"
    assert claim.step_ids and not claim.run_all


def test_added_vllm_file_with_no_head_coverage_fails_open(state):
    """An added vllm/ .py with no registered keys and no head-side importer
    reaching live coverage has unknown reach and fails open. Inheriting the
    sibling directory's closure over-selects (its files sit in the import
    cycle); diff-side import parsing is the queued sound route."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    path = "vllm/v1/worker/gpu/sample/brand_new_helper.py"
    ctx = DiffContext(base="b", head="h", status={path: "A"})
    claim = _classify(state, path, ctx)
    assert claim.rule == "fail-open"
    assert claim.run_all == {p.config.name for p in state.pipelines}


def test_unmapped_device_disables_no_hardware_rule(state):
    """The no-hardware rule must never fail closed: an unmappable device means
    family_steps() is incomplete, so the rule disables and tpu.py falls to graph."""
    import dataclasses

    pf = dataclasses.replace(state.preflight, unmapped_devices=frozenset({"v6e-8"}))
    st2 = dataclasses.replace(state, preflight=pf)
    sel = select(st2, ["vllm/platforms/tpu.py"])
    assert sel.claims[0].rule != "no-hardware"


def test_unmapped_device_keeps_build_map_scoping_for_mapped_steps(state, monkeypatch):
    """An unclaimed csrc/rocm/ file fails open to its family, scoped by the
    build map. A device the taxonomy cannot place keeps its own steps in, and
    takes no other step's scoping with it."""
    path = "csrc/rocm/attention.cu"
    assert state.build_map.families.get(path) == frozenset({"amd"})
    stray_state, stray, on = with_unmapped_device(state, monkeypatch, "xpu", path)
    sel = select(stray_state, [path])
    assert sel.claims[0].rule == "fail-open"
    picked = set(sel.selected)
    assert stray in picked
    assert picked - {stray} == on, sorted(picked ^ (on | {stray}))[:5]


# ---- examples-step recall (demoted members must keep their example steps) --


def test_eagle_proposer_selects_examples_steps(state):
    """The steps run `spec_decode_offline.py --method eagle`: demotion must
    not drop them (the examples-step under-selection regression)."""
    sel = select(state, ["vllm/v1/spec_decode/eagle.py"])
    assert "vllm_ci:examples" in sel.selected


def test_pooling_runner_selects_examples_steps(state):
    """Same regression, different demotion shape: a runner rather than a
    proposer."""
    sel = select(state, ["vllm/v1/worker/gpu/pool/pooling_runner.py"])
    assert "vllm_ci:examples" in sel.selected


def test_eagle_config_selects_examples_steps(state):
    """And again from the config side, which reaches the step by a third
    route."""
    sel = select(state, ["vllm/transformers_utils/configs/eagle.py"])
    assert "vllm_ci:examples" in sel.selected


def test_examples_route_by_workdir_affinity_not_zero_claims(state):
    """Every examples file reaches its tree's steps, never a zero claim.

    The Examples step invokes each example by name, so it declares file
    targets and no directory target and the directory leg cannot fire. Its
    working_dir carries the tree instead. The floor below checks that leg is
    alive, since without it the tree falls back to the declarations.
    """
    from ci_selector.codemap.classify import (
        _classify_testside,
        _steps_targeting,
        _workdir_affinity_steps,
    )

    examples = sorted(
        f.relative_to(state.repo).as_posix()
        for f in (state.repo / "examples").rglob("*")
        if f.is_file()
    )
    assert len(examples) > 100, "examples tree collapsed; refresh the fixture"
    affinity = _workdir_affinity_steps(state, examples[0])
    assert affinity & state.auto_step_ids, (
        "no auto step declares an examples working_dir; the tree would fall "
        "back to the declarations"
    )
    for path in examples[:200]:
        covering = _steps_targeting(state, path)
        assert covering & state.auto_step_ids, f"{path} lost its tree's steps"
        claim = _classify_testside(state, path)
        assert claim is not None and claim.step_ids & state.auto_step_ids


def test_no_examples_file_reaches_the_terminal_fail_open(state):
    """The acceptance bar for widening the testside gate: routing examples/
    must never push one to run-all. A naive PACKAGE_ROOTS change did exactly
    that to 75 of them, which is why the gate moved instead."""
    from ci_selector.codemap.classify import _classify

    examples = sorted(
        f.relative_to(state.repo).as_posix()
        for f in (state.repo / "examples").rglob("*")
        if f.is_file()
    )
    assert len(examples) > 100, "examples tree collapsed; refresh the fixture"
    fail_open = [f for f in examples if _classify(state, f, None).run_all]
    assert not fail_open, (
        f"{len(fail_open)} examples files run everything: {fail_open[:3]}"
    )


# ---- graph-blind files -----------------------------------------------------


def _rust_declarers(state, path):
    """The steps that declare `path`, derived rather than listed.

    The list used to be written out, and vLLM rewrote every id in it by
    relabelling and then keying the steps. Asking which steps declare the file
    says the same thing and survives both.
    """
    declarers = declaring_steps(state, path)
    assert len(declarers) >= 5, drift_message(
        f"only {len(declarers)} steps declare {path}; the rust frontend suite named 9",
        "both rust routing cases assert those declarers survive selection -- "
        "that a rocm-named .rs file escapes amd-exclusive subtraction, and "
        "that a binary-only crate file keeps them; with none left to survive, "
        "a rule that dropped every rust step reads green",
        "if the crate moved, probe a path the suite still declares",
        "if the steps stopped declaring rust/, the source_file_dependencies in "
        ".buildkite/test_areas/rust_frontend.yaml are what changed",
    )
    # The count alone cannot see this: the set could shed both mirrors, land on
    # the floor, and stay green with the only steps amd-exclusive subtraction
    # can reach gone.
    by_id = steps_by_id(state)
    assert any(by_id[s].mirror_hw == "amd" for s in declarers), drift_message(
        f"no step declaring {path} is an AMD mirror; the rust frontend suite "
        "mirrored two (openai-coverage and serve-admin-coverage)",
        "the rocm-named case is about a .rs file escaping amd-exclusive "
        "subtraction, and a mirror is the only kind of step that subtraction "
        "removes; with the mirrors gone that case survives on steps it was "
        "never about and asserts nothing it is named for",
        "if the suite mirrors onto AMD by some new mechanism, derive the "
        "mirrors from that rather than from Step.mirror_hw",
        "if vLLM stopped mirroring the rust suite onto AMD, the subtraction "
        "has no rust subject left and test_rocm_named_rust_file_selects_"
        "rust_steps is what to retire",
    )
    return declarers


def test_rust_toolchain_routes_to_cargo_steps(state):
    sel = select(state, ["rust-toolchain.toml"])
    assert not sel.run_all
    assert "vllm_ci:rust-frontend-cargo-tests" in sel.selected


def test_cmake_cpu_extension_routes_to_the_cpu_family(state):
    """The CPU family, whose suites compile the extension in-step (previously
    excluded, then run-all)."""
    sel = select(state, ["cmake/cpu_extension.cmake"])
    assert not sel.run_all
    for sid in (
        "vllm_ci:cpu-kernel-tests",
        "vllm_rocm_ci:cpu-kernel-tests",
    ):
        assert sid in sel.selected, sid


def test_rocm_named_rust_file_selects_rust_steps(state):
    """The basename hardware-token heuristic is a Python/shell convention; a
    rocm-named rust file must keep its declaring h200 steps (.rs is not subject
    to amd-exclusive subtraction)."""
    path = "rust/src/rocm_support.rs"
    sel = select(state, [path])
    assert not sel.run_all
    assert set(sel.selected) >= _rust_declarers(state, path)


def test_undeclared_oddball_still_fails_open(state):
    sel = select(state, ["tools/install_gdrcopy.sh"])
    assert set(sel.run_all) == {"vllm_ci", "vllm_intel_ci", "vllm_rocm_ci"}


def test_a_mapped_build_file_fails_open_scoped_not_run_all(state):
    """The terminal fail-open consults the build map: a {cpu}-mapped cmake
    file runs its device family (~24 steps, CI's own 21 on PR 50219) instead
    of everything, and the step_ids claim leaves the coverage stage armed on
    the rest of the diff, where a run_all claim vetoed every drop PR-wide.

    The no-device steps are deliberately shed — torch-stable-abi-audit
    included: the audited wheel is CUDA-built and the lane-2 containment
    measurement endorsed exactly this class (build-map-endorsed misses)."""
    from ci_selector.codemap.classify import _classify

    audit = "vllm_ci:torch-stable-abi-audit"
    assert audit in state.auto_step_ids, "fixture drift: the audit step moved"
    claim = _classify(state, "cmake/cpu_extension.cmake", None)
    assert claim.rule == "fail-open" and not claim.run_all
    assert "build-map scoped to ['cpu']" in claim.detail
    kept = set(claim.step_ids) & state.auto_step_ids
    assert 0 < len(kept) < 60
    assert audit not in claim.step_ids
    assert not claim.droppable_step_ids


def test_the_scoped_terminal_stands_down_with_the_build_map_off(state, monkeypatch):
    """The knob disarms the scoping, never the selection: off means back to
    running everything, the wider answer."""
    from ci_selector.codemap import build_map
    from ci_selector.codemap.classify import _classify

    monkeypatch.setenv(build_map.ENV_VAR, "off")
    claim = _classify(state, "cmake/cpu_extension.cmake", None)
    assert claim.rule == "fail-open" and claim.run_all


def test_an_empty_scoped_complement_falls_back_to_run_all(state, monkeypatch):
    """Nothing structurally forbids a family with zero live steps; the guard
    must refuse to convert run-everything into run-nothing."""
    from ci_selector.codemap import classify as cl

    monkeypatch.setattr(cl, "_build_map_allowed", lambda s, f: set())
    claim = cl._classify(state, "cmake/cpu_extension.cmake", None)
    assert claim.rule == "fail-open" and claim.run_all


def test_family_exclusive_no_declarers_keeps_complement(state):
    """A family-exclusive path with no auto declarer keeps the device-family
    complement."""
    from ci_selector.codemap.classify import _classify

    claim = _classify(state, "tools/rocm_env_check.sh", None)
    assert claim.rule == "fail-open" and not claim.run_all and claim.step_ids


def test_family_exclusive_inside_roots_keeps_complement(state):
    """A cpu-exclusive vllm asset keeps the complement."""
    from ci_selector.codemap.classify import _classify

    path = "vllm/v1/worker/cpu_tuning_table.json"
    claim = _classify(state, path, None)
    assert claim.rule == "fail-open" and not claim.run_all


def test_manual_only_declarers_keep_complement(state):
    """Family-exclusive path whose declarers are all manual-only falls back to
    the complement rather than selecting nothing."""
    import dataclasses

    from ci_selector.codemap.classify import _classify

    path = "csrc/cpu/cpu_attn.cpp"
    declarers = declaring_steps(state, path)
    st2 = dataclasses.replace(state, auto_step_ids=state.auto_step_ids - declarers)
    claim = _classify(st2, path, None)
    assert claim.rule == "fail-open" and not claim.run_all and claim.step_ids


# ---- R3: target-coverage (tests/benchmarks-side empty-closure files) --------


def test_tests_side_script_zero_coverage_selects_nothing(state):
    """#50110: an unimported .sh in a directory no step covers or declares routes to
    nothing. Synthetic path because every real tests/*.sh now sits under a declared
    tree, so this exercises the truly-unclaimed branch."""
    from ci_selector.codemap.classify import _classify

    path = "tests/__unclaimed_helper_area__/run_nothing.sh"
    assert not declaring_steps(state, path), "synthetic path unexpectedly declared"
    claim = _classify(state, path, None)
    assert claim.rule == "target-coverage"
    assert not claim.run_all and not claim.step_ids


def test_tests_yaml_dir_target_coverage(state):
    """A tests-side yaml under a step's directory target routes to that step. Synthetic
    path because a real config yaml rides an asset edge into conftest, routes broad."""
    sel = select(state, ["tests/config/__target_coverage_probe__.yaml"])
    assert not sel.run_all and _non_always(sel, state)
    assert any(c.rule == "target-coverage" for c in sel.claims)


def test_eval_config_yaml_routes_to_the_lists_naming_it(state):
    """#49881, sharpened by vllm#56740: an eval config yaml sits beside every
    gsm8k step's test file, but the harness reads only the files a step's
    --config-list-file names. DeepSeek-R1-DP.yaml is in models-h200.txt,
    which only the H200 step reads (optional to CI, ordinary to the selector)."""
    from ci_selector.codemap.classify import _classify

    claim = _classify(state, "tests/evals/gsm8k/configs/DeepSeek-R1-DP.yaml", None)
    assert claim.rule == "target-coverage"
    assert "vllm_ci:lm-eval-large-models-8xh200" in claim.step_ids
    assert "vllm_ci:lm-eval-small-models" not in claim.step_ids


def test_eval_config_in_a_list_routes_to_that_lists_steps(state):
    from ci_selector.codemap.classify import _classify

    configs = state.repo / "tests/evals/gsm8k/configs"

    def entries(name):
        text = (configs / name).read_text()
        return [
            line.strip()
            for line in text.splitlines()
            if line.strip() and line[0] != "#"
        ]

    small = entries("models-small.txt")
    claim = _classify(state, f"tests/evals/gsm8k/configs/{small[0]}", None)
    assert "vllm_ci:lm-eval-small-models" in claim.step_ids
    assert "vllm_ci:lm-eval-large-models-8xh200" not in claim.step_ids
    # Outside the harness default, a step passing no list cannot read it.
    blackwell = next(e for e in entries("models-blackwell.txt") if e not in small)
    claim = _classify(state, f"tests/evals/gsm8k/configs/{blackwell}", None)
    assert "vllm_ci:lm-eval-small-models" not in claim.step_ids
    assert "vllm_ci:kv-offload-small" not in claim.step_ids, (
        "runs a test beside the configs that reads none of them"
    )


def test_a_config_list_routes_to_the_steps_reading_it(state):
    from ci_selector.codemap.classify import _classify

    claim = _classify(state, "tests/evals/gsm8k/configs/models-small.txt", None)
    assert "vllm_ci:lm-eval-small-models" in claim.step_ids
    assert "vllm_ci:lm-eval-large-models-8xh200" not in claim.step_ids


def test_a_yaml_config_list_lists_every_platforms_entries(tmp_path):
    """A yaml list keeps `common` plus per-platform entries; any platform may
    run them, so a change to any entry routes to the steps reading it."""
    from types import SimpleNamespace

    from ci_selector.codemap.classify import _list_entries

    (tmp_path / "models-small.yaml").write_text(
        "# comment\ncommon:\n- a.yaml\n- b.yaml\nrocm:\n- c.yaml\n"
    )
    repo = SimpleNamespace(repo=tmp_path)
    entries = _list_entries(repo, "models-small.yaml", None)
    assert entries == {"a.yaml", "b.yaml", "c.yaml"}
    (tmp_path / "broken.yaml").write_text("common: [a.yaml\n")
    assert _list_entries(repo, "broken.yaml", None) == set()


def test_the_harness_default_list_is_read_from_its_conftest(state):
    from ci_selector.codemap.classify import _default_list

    assert (
        _default_list(state, "tests/evals/gsm8k/configs")
        == "tests/evals/gsm8k/configs/models-small.txt"
    )
    assert _default_list(state, "tests/v1/core") is None


def test_a_config_named_only_at_head_follows_the_changed_list(tmp_path):
    """vllm#56740 added a config and its line in models-blackwell-ep.txt in one
    diff: at base no list names it, at head the changed one does."""
    import subprocess
    from types import SimpleNamespace

    from ci_selector.codemap.classify import _config_list_readers
    from ci_selector.codemap.state import DiffContext

    repo = tmp_path / "r"
    cfg = repo / "tests/evals/h/configs"
    cfg.mkdir(parents=True)

    def git(*a):
        return subprocess.run(
            ["git", "-C", str(repo), *a], capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (cfg / "a.txt").write_text("old.yaml\n")
    (cfg / "b.txt").write_text("other.yaml\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    (cfg / "a.txt").write_text("old.yaml\nnew.yaml\n")
    (cfg / "new.yaml").write_text("x: 1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "head")
    head = git("rev-parse", "HEAD")

    def targets(*lists):
        return SimpleNamespace(
            data_files=list(lists),
            config_lists=list(lists),
            targets=[],
            scripts_seen=[],
        )

    state = SimpleNamespace(
        repo=repo,
        pipelines=[
            SimpleNamespace(
                targets={
                    "reads-a": targets("tests/evals/h/configs/a.txt"),
                    "reads-b": targets("tests/evals/h/configs/b.txt"),
                    "no-list": targets(),
                }
            )
        ],
    )
    ctx = DiffContext(base, head, {"tests/evals/h/configs/new.yaml": "A"})
    covering = {"reads-a", "reads-b", "no-list", "affinity"}
    got = _config_list_readers(state, "tests/evals/h/configs/new.yaml", covering, ctx)
    assert got == {"reads-a", "no-list", "affinity"}, (
        "no conftest declares a default here, so the list-less step could read "
        "anything; a step outside the pipelines' targets is left alone"
    )


def test_an_optional_steps_script_selects_that_step(state):
    """A tests .sh only an optional step runs selects that step: optional is
    CI's scheduling choice, not the selector's. It used to land in manual_hits
    and run nothing."""
    path = "tests/weight_loading/run_model_weight_loading_test.sh"
    sel = select(state, [path])
    assert not sel.run_all
    assert "vllm_ci:weight-loading-multiple-gpu" in sel.selected
    assert not sel.manual_hits


def test_added_init_under_covered_tests_dir_routes(state):
    """#50330 shape: an added tests __init__ under a directory a step targets
    routes to that step (not run-all)."""
    from ci_selector.codemap.classify import _classify

    claim = _classify(state, "tests/v1/e2e/spec_decode/zz_new/__init__.py", None)
    assert claim.rule == "target-coverage"
    assert not claim.run_all and claim.step_ids & state.auto_step_ids


# ---- R4: added-trivial-init (added trivial __init__.py under vllm/) --------


def test_trivial_init_units():
    from ci_selector.codemap.classify import _is_trivial_init

    assert _is_trivial_init("# SPDX header only\n")
    assert _is_trivial_init('"""a docstring"""\n')
    assert _is_trivial_init("")
    assert not _is_trivial_init("__all__ = []\n")
    assert not _is_trivial_init("import x\n")
    assert not _is_trivial_init("def f(:\n")  # syntax error -> not trivial


def test_added_trivial_init_routes_to_package_closure(state, monkeypatch):
    """#50131 shape: a new SPDX-only __init__ routes to its package subtree's
    reverse closure, not run-all."""
    from ci_selector.codemap import registry_diff
    from ci_selector.codemap.classify import _classify_added_init
    from ci_selector.codemap.state import DiffContext

    monkeypatch.setattr(registry_diff, "git_show", lambda r, ref, p: "# SPDX\n")
    ctx = DiffContext(base="b", head="h", status={})
    claim = _classify_added_init(
        state, "vllm/model_executor/layers/mamba/ops/__init__.py", ctx
    )
    assert claim is not None and claim.rule == "added-trivial-init"
    assert claim.test_files and not claim.run_all


def test_added_nontrivial_or_new_package_init_falls_through(state, monkeypatch):
    from ci_selector.codemap import registry_diff
    from ci_selector.codemap.classify import _classify_added_init
    from ci_selector.codemap.state import DiffContext

    ctx = DiffContext(base="b", head="h", status={})
    monkeypatch.setattr(registry_diff, "git_show", lambda r, ref, p: "import x\n")
    assert (
        _classify_added_init(
            state, "vllm/model_executor/layers/mamba/ops/__init__.py", ctx
        )
        is None
    )
    monkeypatch.setattr(registry_diff, "git_show", lambda r, ref, p: "\n")
    assert _classify_added_init(state, "vllm/zz_brand_new_pkg/__init__.py", ctx) is None


def test_added_init_in_keyed_package_prefers_key_routing(state):
    """The added-in-claimed-package rule wins before added-trivial-init when
    the package is string-keyed (order guard)."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    path = "vllm/models/minimax_m3/zz_new/__init__.py"
    ctx = DiffContext(base="b", head="h", status={path: "A"})
    claim = _classify(state, path, ctx)
    assert claim.rule == "added-in-claimed-package"


# ---- R5: package-data (non-.py data files under vllm/) ---------------------


def test_mamba_tuning_json_routes_scoped(state):
    """#50006: a mamba tuning json routes to its owning package's tests plus the amd
    family parsed from device_name= in the filename, not run-all."""
    path = (
        "vllm/model_executor/layers/mamba/ops/configs/selective_state_update/"
        "headdim=64,dstate=128,device_name=AMD_Instinct_MI300X,cache_dtype=float32.json"
    )
    sel = select(state, [path])
    assert not sel.run_all
    assert any(c.rule == "package-data" for c in sel.claims)
    assert set(sel.selected) & state.family_steps("amd")


def test_helion_config_json_routes_to_consumers(state):
    """#50345 shape: a helion config json routes to the helion tests plus the
    cuda family from its nvidia_b200 filename."""
    path = "vllm/kernels/helion/configs/fused_qk_norm_rope/nvidia_b200.json"
    sel = select(state, [path])
    assert not sel.run_all
    assert any(c.rule == "package-data" for c in sel.claims)
    assert set(sel.selected) & state.family_steps("cuda")


def test_unmodelable_vllm_asset_is_package_data(state):
    """An unmodelable vllm asset (tuning json) is owned by package-data and
    never runs-all."""
    from ci_selector.codemap.classify import _classify

    path = "vllm/model_executor/layers/fused_moe/configs/zzz_probe.json"
    claim = _classify(state, path, None)
    assert claim.rule == "package-data" and not claim.run_all


# ---- R5b: the import-cycle guard on package data ---------------------------

_H20_TABLE = (
    "vllm/model_executor/layers/fused_moe/configs/"
    "E=128,N=384,device_name=NVIDIA_H20.json"
)
_MOE_PKG = "vllm/model_executor/layers/fused_moe"


def test_package_data_inside_the_cycle_routes_by_colocation(state, monkeypatch):
    """An owning module in the import cycle has a reverse closure of every test
    in the repo, so it routes nothing. Co-located tests answer instead, and
    turning the rule off must bring the useless wider answer back."""
    from ci_selector.codemap import colocation
    from ci_selector.codemap.classify import _classify

    swapped = _classify(state, _H20_TABLE, None)
    assert swapped.rule == "package-data"
    assert "routed by co-located tests instead" in swapped.detail
    monkeypatch.setattr(colocation, "mode", lambda: "off")
    kept = _classify(state, _H20_TABLE, None)
    assert "co-located tests instead" not in kept.detail
    assert swapped.test_files < kept.test_files


def test_a_tuning_table_no_longer_implicates_every_test_in_the_repo(state):
    """#54668 stated exactly: the table's owning modules are in the cycle, so
    its reverse closure was set-equal to the whole suite. A route returning
    every test in the repo is not a route, and no number of device tables can
    make it one."""
    from ci_selector.codemap.classify import _classify

    claim = _classify(state, _H20_TABLE, None)
    every_test = set(state.test_index().files)
    assert every_test, "no test index to compare against"
    assert not every_test <= claim.test_files
    assert claim.test_files & every_test, "routed to no test at all"


def test_the_cycle_swap_keeps_the_closure_of_the_package_s_outside_half(state):
    """The swap is decided per owning module, not per package. A package
    straddling the cycle keeps the real reach of the half outside it, which is
    reach the cycle never collapsed and colocation has no right to drop."""
    from ci_selector.codemap.classify import _boot_gated_tests, _classify

    blind = state.full.import_cycle().reach_blind
    owning = [
        f for f in state.full.index.file_to_module if f.rsplit("/", 1)[0] == _MOE_PKG
    ]
    outside = [f for f in owning if f not in blind]
    assert outside and len(outside) < len(owning), (
        f"{_MOE_PKG} no longer straddles the cycle ({len(outside)}/{len(owning)} "
        "outside); this test needs a package that still does"
    )

    def closure_tests(module):
        closure = state.full.graph.reverse_closure({module})
        return _boot_gated_tests(state, module, closure)

    claim = _classify(state, _H20_TABLE, None)
    inside = [f for f in owning if f in blind]
    assert not any(closure_tests(m) <= claim.test_files for m in inside), (
        "every in-cycle module's full closure survived, so nothing was swapped "
        "and the outside-half assertion below would hold vacuously"
    )
    for module in outside:
        assert closure_tests(module) <= claim.test_files, module


def test_one_declining_owner_re_absorbs_the_whole_package_s_saving(state):
    """The union is only as narrow as its widest owner that did NOT swap, so a
    package can route entirely by co-location and still land on the closure.
    Pinned because the detail string must not read as a narrowing when this
    happens, and because a future fix here must be a deliberate one."""
    from ci_selector.codemap import colocation
    from ci_selector.codemap.classify import _classify

    path = "vllm/utils/numa_wrapper.sh"
    swapped = _classify(state, path, None)
    assert "routed by co-located tests instead" in swapped.detail
    assert "keep their closures" in swapped.detail

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(colocation, "mode", lambda: "off")
        kept = _classify(state, path, None)
    assert swapped.test_files == kept.test_files


def test_the_cycle_swap_keeps_the_scripts_the_closure_reached(state):
    """The swap replaces a module's tests, not the examples and benchmarks its
    closure reached: those run the asset directly and no co-located test file
    stands in for them. Skipping the union drops ~230 scripts per asset."""
    from ci_selector.codemap.classify import _classify

    claim = _classify(state, _H20_TABLE, None)
    assert "routed by co-located tests instead" in claim.detail
    scripts = {
        f for f in claim.test_files if f.startswith(("examples/", "benchmarks/"))
    }
    assert len(scripts) > 100, len(scripts)


def test_the_cycle_swap_declines_rather_than_route_to_tests_nothing_runs(state):
    """Direction guard on all three ways of not knowing. Declining keeps the
    closure, which over-selects; routing to co-located tests no auto-run step
    collects would select nothing and lose whatever the closure covered."""
    import dataclasses

    from ci_selector.codemap import colocation
    from ci_selector.codemap.classify import _cycle_colocated_tests

    module = f"{_MOE_PKG}/fused_moe.py"
    assert module in state.full.import_cycle().reach_blind
    assert _cycle_colocated_tests(state, module)

    # Must be a file that would pass the tests-exist gate, or it exits through
    # that gate and the cycle gate below it is never reached.
    blind = state.full.import_cycle().reach_blind
    outsider = next(
        (
            f
            for f in state.full.index.file_to_module
            if f not in blind
            and colocation.implicated_tests(state, f)[0] & state.invoked
        ),
        None,
    )
    assert outsider, "no out-of-cycle module with collected co-located tests at HEAD"
    assert _cycle_colocated_tests(state, outsider) is None

    uncollected = dataclasses.replace(state, invoked=set())
    assert _cycle_colocated_tests(uncollected, module) is None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(colocation, "mode", lambda: "off")
        assert _cycle_colocated_tests(state, module) is None


@pytest.mark.drift
def test_release_pipeline_files_still_exist(vllm_repo):
    """The release pipeline sits in no job_dir, so it is named by hand rather
    than derived. A rename leaves the name matching nothing and the file falls
    through to whatever rule catches it next, with no sign anything changed."""
    from ci_selector.handwritten import RELEASE_PIPELINE_FILES

    missing = [p for p in RELEASE_PIPELINE_FILES if not (vllm_repo / p).is_file()]
    assert not missing, drift_message(
        f"RELEASE_PIPELINE_FILES names files that do not exist: {missing}",
        "These route to the release pipeline, which Buildkite runs directly "
        "rather than through the configs we parse. An entry matching nothing "
        "sends release-only edits down the ordinary rules instead.",
        f"the pipeline file was renamed: update RELEASE_PIPELINE_FILES in {HW}",
        f"the release pipeline is gone: delete the entry from {HW}",
    )


def test_release_refs_follow_one_level_of_indirection(vllm_repo):
    """A file a release script references (not named directly in the release yaml)
    is release-only too; one-level recursion catches manylinux.sh, so no run-all."""
    from ci_selector.codemap.externals import _REPO_PATH_RE, release_pipeline_refs
    from ci_selector.handwritten import RELEASE_PIPELINE_FILES

    refs = release_pipeline_refs(vllm_repo)
    direct: set[str] = set()
    for rel in RELEASE_PIPELINE_FILES:
        try:
            text = (vllm_repo / rel).read_text()
        except OSError:
            continue
        direct |= {m for m in _REPO_PATH_RE.findall(text) if (vllm_repo / m).is_file()}
    assert refs - direct, "recursion found no transitively-referenced release file"


def test_package_data_zero_auto_coverage_falls_open(state):
    """Direction guard: a data file whose owning closure auto-runs nowhere and
    parses no family must keep the run-all fail-open, not select nothing."""
    import dataclasses

    from ci_selector.codemap.classify import _classify

    st2 = dataclasses.replace(
        state, invoked=set(), auto_run_files=set(), auto_prefixes=()
    )
    path = "vllm/model_executor/layers/fused_moe/configs/zzz_probe.json"
    claim = _classify(st2, path, None)
    assert claim.rule == "fail-open" and claim.run_all


# ---- R6: release-ci + docker-input relabel ---------------------------------


def test_release_file_with_auto_declarer_selects_it(state):
    """A release-pipeline file a live test reads must select that test's step:
    Docker Build Metadata runs docker-build-metadata-args.sh in its test, which
    names it by basename. The declaration is only this test's oracle."""
    path = ".buildkite/scripts/docker-build-metadata-args.sh"
    declarers = declaring_steps(state, path, auto_only=True)
    assert declarers, drift_message(
        f"no auto step declares {path} any more",
        "this is the one case where the release-ci rule must NOT zero a file, "
        "so with no live declarer the test passes on a file nothing runs",
        "find another release-referenced script a live auto step declares, or "
        "the release-ci exception itself is what died",
    )
    sel = select(state, [path])
    assert not sel.run_all
    assert declarers <= set(sel.selected)


@pytest.mark.quiet_preflight
def test_release_only_script_selects_nothing(state):
    path = ".buildkite/scripts/build-macos-wheel.sh"
    assert path in state.release_refs, "fixture drift: not a release ref"
    sel = select(state, [path])
    assert not sel.run_all and not _non_always(sel, state)
    assert any(c.rule == "release-ci" for c in sel.claims)


def test_rocm_release_script_zero_claims_before_family_fail_open(state):
    """A non-.buildkite release script with a rocm basename must be zeroed
    before the amd scoped fail-open would swallow it."""
    from ci_selector.codemap.classify import _classify

    path = "tools/vllm-rocm/generate-rocm-wheels-root-index.sh"
    claim = _classify(state, path, None)
    assert claim.rule == "release-ci" and not claim.run_all and not claim.step_ids


def test_release_refs_derived_and_never_hide_live_steps(state):
    """The derived release refs are non-empty and include the tools/ member. A ref
    a modeled step also consumes (the ROCm release runs CI's build.sh) keeps that
    step's claim: the release pipeline never zeroes a file live jobs use."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.handwritten import RELEASE_PIPELINE_FILES

    refs = state.release_refs
    assert len(refs) >= 10
    assert "tools/vllm-rocm/generate-rocm-wheels-root-index.sh" in refs
    live: set[str] = set()
    for p in state.pipelines:
        for st in p.targets.values():
            live |= set(st.scripts_seen) | set(st.data_files)
            live |= {t.path for t in st.targets}
    for path in sorted(refs & live):
        claim = _classify(state, path, None)
        assert claim.rule != "release-ci" and (claim.run_all or claim.step_ids), (
            path,
            claim.rule,
        )
    for rel in RELEASE_PIPELINE_FILES:
        assert not any(rel == p.config.config_file for p in state.pipelines)


def test_unreferenced_rocm_ci_script_escalates_its_own_pipeline(state):
    """A `.buildkite/scripts/rocm/` script no live step references matches the
    ROCm config's run_all_patterns prefix, so it escalates that pipeline only,
    never every pipeline and never the floor."""
    sel = select(state, [".buildkite/scripts/rocm/ci-bake-rocm.sh"])
    assert set(sel.run_all) == {"vllm_rocm_ci"}


def test_rocm_stack_tooling_never_runs_the_cuda_pipeline(state):
    """therock_wheels.py is a ROCm stack input (build.sh's stack key, the stack
    Dockerfile's COPY): a change to it may run every AMD job, never all of CI."""
    sel = select(state, ["tools/vllm-rocm/therock_wheels.py"])
    assert not {"vllm_ci", "vllm_intel_ci"} & set(sel.run_all), sel.run_all


def test_docker_input_relabel_still_run_all(state):
    """A docker-image COPY source keeps its run-all but says why."""
    from ci_selector.codemap.classify import _classify

    path = "tools/ep_kernels/install_python_libraries.sh"
    assert path in state.docker_inputs, "fixture drift: not a docker input"
    claim = _classify(state, path, None)
    assert claim.rule == "fail-open"
    assert set(claim.run_all) == {"vllm_ci", "vllm_intel_ci", "vllm_rocm_ci"}
    assert "docker-image build input" in claim.detail


# ---- R7: rename pairing + added-file head-closure --------------------------


def test_diff_context_carries_rename_map(state, monkeypatch):
    """A rename source gets status D (it vanishes); a copy source keeps its
    real status (it still exists at head)."""
    import ci_selector.codemap.classify as sel_mod
    from ci_selector.codemap.classify import _diff_context

    files = [
        DiffFile("R", "new_r.py", old_path="old_r.py"),
        DiffFile("C", "new_c.py", old_path="old_c.py"),
    ]
    monkeypatch.setattr(sel_mod, "diff_files", lambda vllm_repo, base, head: files)
    ctx = _diff_context(state, "b", "h")
    assert ctx.renames == {"new_r.py": "old_r.py", "new_c.py": "old_c.py"}
    assert ctx.status["old_r.py"] == "D"
    assert "old_c.py" not in ctx.status


def test_renamed_path_claims_via_old_closure(state):
    """A renamed new path routes via the old path's base closure, not run-all."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    old = "vllm/v1/spec_decode/eagle.py"
    new = "vllm/v1/spec_decode/eagle_renamed.py"
    ctx = DiffContext(base="b", head="h", status={new: "R"}, renames={new: old})
    claim = _classify(state, new, ctx)
    assert claim.rule == "renamed"
    assert not claim.run_all and claim.step_ids
    assert f"renamed from {old}" in claim.detail


def test_renamed_path_with_unclaimed_old_still_fails_open(state):
    """The old path being unclaimed carries run-all forward (never a double
    fail-open, direction intact)."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    new, old = "vllm/ghost_new.py", "vllm/ghost_zzz_helper.py"
    ctx = DiffContext(base="b", head="h", status={new: "R"}, renames={new: old})
    claim = _classify(state, new, ctx)
    assert claim.rule == "renamed" and claim.run_all


def test_copied_path_routes_via_source(state):
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    old = "vllm/v1/spec_decode/eagle.py"
    new = "vllm/v1/spec_decode/eagle_copy.py"
    ctx = DiffContext(base="b", head="h", status={new: "C"}, renames={new: old})
    claim = _classify(state, new, ctx)
    assert claim.rule == "renamed" and "copied from" in claim.detail


def test_a_rename_keeps_the_droppability_it_routed_through(state):
    """`graph` is the only rule that grants droppability, so a rebuild that
    forgets to carry it makes the step permanently un-droppable, and nothing
    reports that it happened."""
    from ci_selector.codemap.classify import _classify, _classify_graph
    from ci_selector.codemap.state import DiffContext

    old = "vllm/v1/spec_decode/eagle.py"
    new = "vllm/v1/spec_decode/eagle_renamed.py"
    base = _classify_graph(state, old)
    assert base is not None and base.droppable_step_ids, "fixture no longer droppable"

    ctx = DiffContext(base="b", head="h", status={new: "R"}, renames={new: old})
    claim = _classify(state, new, ctx)
    assert claim.droppable_step_ids >= base.droppable_step_ids
    assert claim.droppable_test_files == base.droppable_test_files


def test_a_rename_keeps_its_device_scope(state, vllm_repo):
    """The unsafe half of the same omission. `device_scope` stops a
    device-named data file selecting steps no other device can read, so losing
    it on a rename widens rather than narrows."""
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    cfgs = sorted(
        (vllm_repo / "vllm/model_executor/layers/fused_moe/configs").glob(
            "*device_name=NVIDIA_H*.json"
        )
    )
    assert cfgs, "no H-series tuning config at HEAD to exercise scoping"
    old = str(cfgs[0].relative_to(vllm_repo))
    expected = _classify(state, old, None).device_scope
    assert expected, "fixture is no longer device-scoped"

    # The name carries the device, so the renamed path keeps the same scope.
    new = str(Path(old).with_name("renamed_" + Path(old).name))
    ctx = DiffContext(base="b", head="h", status={new: "R"}, renames={new: old})
    assert _classify(state, new, ctx).device_scope == expected


def _head_stub(closure, reverse=None):
    from types import SimpleNamespace

    return SimpleNamespace(
        graph=SimpleNamespace(
            reverse_closure=lambda files, include_boot=True: closure,
            reverse=reverse or {},
        )
    )


def test_added_head_closure_maps_to_base_steps(state, monkeypatch):
    """An added vllm/ file whose HEAD closure reaches a test under a base
    step's directory target routes there, not run-all."""
    import ci_selector.codemap.classify as sel_mod
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    closure = {
        "vllm/newarea/brand_new.py",
        "tests/v1/e2e/spec_decode/eagle/test_head_new.py",
    }
    monkeypatch.setattr(sel_mod, "_head_graph", lambda st, ctx: _head_stub(closure))
    ctx = DiffContext(base="b", head="h", status={"vllm/newarea/brand_new.py": "A"})
    claim = _classify(state, "vllm/newarea/brand_new.py", ctx)
    assert claim.rule == "added-head-closure"
    assert not claim.run_all and claim.test_files


@pytest.mark.parametrize("importer_status", ["M", None])
def test_added_head_closure_is_weighed_by_its_changed_importers(
    state, monkeypatch, importer_status
):
    """vllm#58686: a new module only a changed function of hf.py calls. When
    every non-test importer changed in the same diff, the record can weigh
    those importers, so the claim is droppable. An untouched importer keeps
    the old, held routing."""
    import ci_selector.codemap.classify as sel_mod
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    new = "vllm/newarea/brand_new.py"
    importer = "vllm/newarea/user.py"
    closure = {new, importer, "tests/v1/e2e/spec_decode/eagle/test_head_new.py"}
    reverse = {new: {importer, "tests/v1/e2e/spec_decode/eagle/test_head_new.py"}}
    monkeypatch.setattr(
        sel_mod, "_head_graph", lambda st, ctx: _head_stub(closure, reverse)
    )
    status = {new: "A"}
    if importer_status:
        status[importer] = importer_status
    claim = _classify(state, new, DiffContext(base="b", head="h", status=status))
    assert claim.rule == "added-head-closure"
    if importer_status:
        assert claim.droppable_test_files
        assert claim.evidence_paths == frozenset({new, importer})
    else:
        assert not claim.droppable_test_files


def test_added_head_closure_empty_falls_through(state, monkeypatch):
    """A closure with no test/script members falls through to fail-open (the
    file may be dynamically loaded)."""
    import ci_selector.codemap.classify as sel_mod
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    monkeypatch.setattr(
        sel_mod, "_head_graph", lambda st, ctx: _head_stub({"vllm/a.py", "vllm/b.py"})
    )
    ctx = DiffContext(base="b", head="h", status={"vllm/newarea/brand_new.py": "A"})
    claim = _classify(state, "vllm/newarea/brand_new.py", ctx)
    assert claim.rule == "fail-open" and claim.run_all


def test_added_head_closure_unmappable_falls_through(state, monkeypatch):
    """A closure test in a brand-new dir no base step covers -> fail-open (the
    zero-step-mapping guard, never a silent empty claim)."""
    import ci_selector.codemap.classify as sel_mod
    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    monkeypatch.setattr(
        sel_mod,
        "_head_graph",
        lambda st, ctx: _head_stub({"tests/brand_new_zzz_dir/test_x.py"}),
    )
    ctx = DiffContext(base="b", head="h", status={"vllm/newarea/brand_new.py": "A"})
    claim = _classify(state, "vllm/newarea/brand_new.py", ctx)
    assert claim.rule == "fail-open" and claim.run_all


def test_head_graph_inert_without_ctx(state, monkeypatch):
    """ctx=None must never build a head graph (ref-less select stays as-is)."""
    import ci_selector.codemap.classify as sel_mod
    from ci_selector.codemap.classify import _classify

    def boom(*a, **k):
        raise AssertionError("head graph must not be built without a diff ctx")

    monkeypatch.setattr(sel_mod, "_head_graph", boom)
    claim = _classify(state, "vllm/whatever_totally_new.py", None)
    assert claim.rule == "fail-open"


# --- item 3: exclusivity subtracts inferred reach, never direct collection ---


def _targets(**kw):
    from ci_selector.codemap.pipeline.targets import StepTargets

    st = StepTargets(step_id="s")
    for path, kind in kw.pop("targets", ()):
        st.add_target(path, kind)
    for k, v in kw.items():
        setattr(st, k, list(v))
    return st


def test_directly_collects_dir_target_covers_member():
    from ci_selector.codemap.selection import _directly_collects

    st = _targets(targets=[("tests/v1/attention", "pytest")])
    assert _directly_collects(st, "tests/v1/attention/test_rocm_backends.py")
    assert not _directly_collects(st, "tests/v1/other/test_rocm_backends.py")
    assert not _directly_collects(None, "tests/v1/attention/test_rocm_backends.py")


def test_directly_collects_honours_ignore():
    """`pytest kernels/ --ignore=kernels/attention` never imports the ignored
    subtree, so it is not proof of collection and must not disarm the rule."""
    from ci_selector.codemap.selection import _directly_collects

    st = _targets(
        targets=[("tests/kernels", "pytest")], ignored=["tests/kernels/attention"]
    )
    assert _directly_collects(st, "tests/kernels/test_rocm_misc.py")
    assert not _directly_collects(st, "tests/kernels/attention/test_rocm_mla.py")


def test_directly_collects_scripts_and_data():
    from ci_selector.codemap.selection import _directly_collects

    assert _directly_collects(_targets(scripts_seen=["a/run.sh"]), "a/run.sh")
    assert _directly_collects(_targets(data_files=["a/cfg.json"]), "a/cfg.json")


def test_rocm_named_test_selects_the_cuda_jobs_that_collect_it(state):
    """A rocm-named test under a directory a CUDA job pytest-collects runs on
    that job: a bad import there fails it, so the AMD-exclusive rule must not
    subtract it. Regression for the verified under-selection."""
    path = "tests/v1/attention/test_rocm_attention_backends_selection.py"
    sel = select(state, [path])
    picked = _selected(sel)
    assert "vllm_ci:v1-attention-h100-mi300" in picked, sorted(picked)
    assert "vllm_ci:v1-attention-b200" in picked, sorted(picked)
    assert "vllm_ci:v1-attention-h100-mi300-amd:amd" in picked, sorted(picked)


@pytest.mark.quiet_preflight
def test_disarm_is_not_a_blanket_revert(state):
    """Every CUDA step an AMD-exclusive test selects must be one that actually
    collects it. Stated as the invariant rather than against a fixed example,
    since which jobs collect which directory changes constantly."""
    from ci_selector.codemap import hardware
    from ci_selector.codemap.selection import _directly_collects

    targets = {sid: st for p in state.pipelines for sid, st in p.targets.items()}
    by_id = steps_by_id(state)
    paths = [
        f
        for f in state.catalog
        if hardware.exclusive_family_of_path(f) == "amd"
        and f.startswith("tests/")
        # exclusive_disabled turns the whole rule off for these (a cross-family
        # module-level importer exists), so there is no subtraction to disarm
        and f not in state.exclusive_disabled
    ]
    assert len(paths) > 5, f"too few rocm-named tests to be a real check: {paths}"
    for path in paths:
        for sid in _non_always(select(state, [path]), state):
            step = by_id.get(sid)
            if step is None or step.mirror_hw:
                continue
            # The rule only ever subtracts a step on a KNOWN device of another
            # family; unmapped and device-less steps are kept by design.
            if hardware.family_of_device(step.device) in (None, "amd"):
                continue
            assert _directly_collects(targets.get(sid), path), (
                f"{sid} selected for {path} without collecting it"
            )


# --- item 5: rule names are emitted and pinned ---


def test_selected_rules_parallel_to_reasons(state):
    sel = select(state, ["vllm/v1/attention/selector.py"])
    assert set(sel.selected_rules) == set(sel.selected)
    assert set(sel.selected_paths) == set(sel.selected)
    for sid, reasons in sel.selected.items():
        assert len(sel.selected_rules[sid]) == len(reasons), sid
        # The record pairs these by index. An entry missing from one list silently
        # shifts every later reason onto the wrong rule and the wrong file,
        # which is how an always-run step reads as attributable and droppable.
        assert len(sel.selected_paths[sid]) == len(reasons), sid


def test_always_run_is_never_attributable(state):
    # The one _record bypass. It writes the dicts directly, so it is the site
    # where the three lists can fall out of step.
    sel = select(state, ["vllm/v1/attention/selector.py"])
    for sid, rules in sel.selected_rules.items():
        for rule, paths in zip(rules, sel.selected_paths[sid]):
            if rule in ("always-run", "run-all", "preflight"):
                assert paths is None, (sid, rule)


def test_precommit_hooks_do_not_run_the_pipeline(state):
    from ci_selector.codemap.classify import _classify, _lint_only_files

    hooks = _lint_only_files(state)
    # Detection floor: an empty parse would silently disable the rule and
    # every lint edit would go back to running everything.
    assert len(hooks) > 5, hooks

    for path in [".pre-commit-config.yaml", *sorted(hooks)]:
        claim = _classify(state, path, None)
        assert not claim.run_all, f"{path} still runs everything"


def test_a_hook_script_ci_also_runs_keeps_its_steps(state, monkeypatch):
    # The rule must not zero a file just because pre-commit names it. If a
    # Buildkite step references it too, that reference wins.
    from ci_selector.codemap import classify as sel
    from ci_selector.codemap.classify import _classify

    path = "tools/pre_commit/mypy.py"
    assert _classify(state, path, None).rule == "no-code"
    monkeypatch.setattr(sel, "_direct_step_refs", lambda _s, _p: {"vllm_ci:some-step"})
    assert _classify(state, path, None).rule != "no-code"


def test_a_tools_file_precommit_does_not_name_is_untouched(state):
    # Narrow by construction: living under tools/ earns nothing from the
    # lint-only rule; an unreferenced one lands on the inert floor instead.
    from ci_selector.codemap.classify import _classify

    claim = _classify(state, "tools/not_a_real_hook_script.py", None)
    assert claim.rule == "inert"


def test_a_cycle_file_is_routed_by_colocation_and_selects_far_less(state):
    """The rule's whole point. Inside the cycle every file reaches the same
    closure, so reach selects near-everything and co-location has to cut it."""
    path = "vllm/lora/layers/base.py"
    assert path in state.full.import_cycle().reach_blind
    on = select(state, [path])
    assert any(c.rule == "colocated-tests" for c in on.claims)
    assert not on.run_all
    with_reach = _select_without_colocation(state, path)
    assert len(on.selected) < len(with_reach.selected) / 2, (
        len(on.selected),
        len(with_reach.selected),
    )


def _without_colocation(call):
    import os

    from ci_selector.codemap.colocation import ENV_VAR

    previous = os.environ.get(ENV_VAR)
    os.environ[ENV_VAR] = "off"
    try:
        return call()
    finally:
        if previous is None:
            del os.environ[ENV_VAR]
        else:
            os.environ[ENV_VAR] = previous


def _select_without_colocation(state, path):
    return _without_colocation(lambda: select(state, [path]))


def _classify_graph_without_colocation(state, path):
    from ci_selector.codemap.classify import _classify_graph

    return _without_colocation(lambda: _classify_graph(state, path))


def test_a_cycle_file_with_no_mirror_falls_back_to_the_graph_rule(state):
    """The fallback is the safety property: declining has to hand the file to
    reach, not select nothing."""
    path = "vllm/device_allocator/cumem.py"
    assert path in state.full.import_cycle().reach_blind
    sel = select(state, [path])
    assert not any(c.rule == "colocated-tests" for c in sel.claims)
    assert sel.selected or sel.run_all


def test_a_below_gate_file_outside_the_cycle_is_untouched_by_colocation(state):
    """Outside the knot a narrow closure is information, so below the size
    gate the rule must not fire."""
    from ci_selector.codemap import colocation
    from ci_selector.codemap.colocation import _pr_auto_selected

    path = "vllm/parser/mistral.py"
    assert path not in state.full.import_cycle().reach_blind
    reach_claim = _classify_graph_without_colocation(state, path)
    assert len(_pr_auto_selected(state, reach_claim)) < colocation.MIN_GRAPH_STEPS, (
        f"{path} crossed the hub gate; this test needs a below-gate fixture"
    )
    assert not any(c.rule == "colocated-tests" for c in select(state, [path]).claims)
    assert set(select(state, [path]).selected) == set(
        _select_without_colocation(state, path).selected
    )


def test_an_above_gate_hub_outside_the_cycle_is_routed_by_colocation(state):
    """The extension's point: a non-cycle file whose closure has gone hub-like
    is routed by its tests like a cycle member, and the answer must narrow."""
    path = "vllm/compilation/decorators.py"
    assert path not in state.full.import_cycle().reach_blind
    sel = select(state, [path])
    assert any(c.rule == "colocated-tests" for c in sel.claims)
    assert not sel.run_all
    with_reach = _select_without_colocation(state, path)
    assert len(sel.selected) < len(with_reach.selected) / 2, (
        len(sel.selected),
        len(with_reach.selected),
    )


def test_cycle_only_mode_keeps_the_pre_extension_behavior(state, monkeypatch):
    """cycle-only is the measurement arm: cycle members keep colocation while
    non-cycle hubs keep the closure. The A/B harnesses ride on this split."""
    from ci_selector.codemap.colocation import ENV_VAR

    monkeypatch.setenv(ENV_VAR, "cycle-only")
    hub = select(state, ["vllm/compilation/decorators.py"])
    assert not any(c.rule == "colocated-tests" for c in hub.claims)
    member = select(state, ["vllm/lora/layers/base.py"])
    assert any(c.rule == "colocated-tests" for c in member.claims)


def test_an_above_gate_file_without_a_mirror_keeps_the_closure(state, monkeypatch):
    """The `if colocated` fallback guard holds outside the cycle too. No real
    file above the gate lacks a mirror at this base, so the guard is exercised
    by stubbing the mirror away from a real hub."""
    from ci_selector.codemap import colocation
    from ci_selector.codemap.classify import _classify_graph

    monkeypatch.setattr(
        colocation, "implicated_tests", lambda st, p: (frozenset(), None)
    )
    claim = _classify_graph(state, "vllm/compilation/decorators.py")
    assert claim is not None and claim.rule == "graph"


def test_a_would_widen_hub_keeps_the_closure(state, monkeypatch):
    """The strict clamp: a mirror answer no narrower than the graph answer must
    not fire. Unreachable on a real file at this base, since zero widened files
    at the gate is how MIN_GRAPH_STEPS was derived, so the widening is
    manufactured by handing the mirror every invoked test."""
    from ci_selector.codemap import colocation
    from ci_selector.codemap.classify import _classify_graph

    path = "vllm/compilation/decorators.py"
    everything = frozenset(f for f in state.invoked if f.startswith("tests/"))
    monkeypatch.setattr(
        colocation, "implicated_tests", lambda st, p: (everything, "tests/")
    )
    claim = _classify_graph(state, path)
    assert claim is not None and claim.rule == "graph"


def test_a_hub_claim_carries_the_plain_static_floor(state):
    """A hub claim must keep every test reaching the file through plain
    module-level imports. PR 38962's CPU-only breakage was caught by tests that
    import the file transitively, which no mirror or direct-importer union
    sees."""
    from ci_selector.codemap.classify import _classify_graph
    from ci_selector.codemap.colocation import _plain_static_tests

    path = "vllm/compilation/decorators.py"
    claim = _classify_graph(state, path)
    assert claim is not None and claim.rule == "colocated-tests", (
        "fixture went stale: expected hub routing, got "
        f"{claim.rule if claim else None!r}"
    )
    floor = _plain_static_tests(state, path)
    assert len(floor) > 20, "fixture went stale: decorators lost its plain fan-in"
    assert floor <= claim.test_files


def test_a_hub_routed_registered_file_keeps_its_own_key_steps(state):
    """Outside the cycle a file's OWN registered keys are kept: by-name e2e
    coverage no mirror or importer can see. Only closure-derived keys are
    dropped."""
    from ci_selector.codemap.classify import _classify_graph

    path = "vllm/model_executor/models/llama.py"
    own = state.keys.steps_naming(state.keys.for_file(path))
    assert len(own) > 10, "fixture went stale: llama.py no longer keys steps"
    claim = _classify_graph(state, path)
    assert claim is not None and claim.rule == "colocated-tests", (
        "fixture went stale: expected hub routing, got "
        f"{claim.rule if claim else None!r}"
    )
    assert own <= claim.step_ids


def test_a_cycle_file_that_fails_preflight_still_fails_open(state, monkeypatch):
    """Both preflight guards say the graph is known-incomplete here. Answering
    from co-location instead would be trusting it anyway."""
    from dataclasses import replace

    from ci_selector.codemap.classify import _classify

    path = "vllm/lora/layers/base.py"
    for field in ("parse_error_paths", "unclassified_sites"):
        broken = replace(state.preflight, **{field: frozenset({path})})
        monkeypatch.setattr(state, "preflight", broken)
        claim = _classify(state, path, None)
        assert claim.rule == "fail-open", (field, claim.rule)
        assert claim.run_all


def test_colocated_claims_keep_the_droppability_contract(state):
    """Same contract the graph rule owes: droppables are a subset, and hardware
    tagging never becomes droppable."""
    from ci_selector.codemap import hardware
    from ci_selector.codemap.classify import _classify

    cycle = state.full.import_cycle().reach_blind
    # Both arms owe the contract, so the sample carries hub-routed files too.
    # Their liveness floor is the COLOCATED_HUBS test above, which asserts
    # every member routes here.
    hubs = [p for p in COLOCATED_HUBS if p not in cycle]
    assert hubs, "every COLOCATED_HUBS member is in the cycle; add a hub fixture"
    sample = sorted(cycle)[:400] + hubs
    claims = [_classify(state, p, None) for p in sample]
    colocated = [c for c in claims if c is not None and c.rule == "colocated-tests"]
    assert colocated, "no sampled file routed by co-location; the sample is wrong"
    for claim in colocated:
        assert claim.droppable_step_ids <= claim.step_ids
        assert claim.droppable_test_files
    rocm = "vllm/platforms/rocm.py"
    family = hardware.family_of_path(rocm)
    claim = _classify(state, rocm, None)
    if family:
        assert not (claim.droppable_step_ids & state.family_steps(family))


def test_reach_steps_are_droppable_but_hardware_tagging_is_not(state):
    from ci_selector.codemap import hardware
    from ci_selector.codemap.classify import _classify

    # Both reachability rules owe the same contract, so assert it on both
    # rather than on whichever one happens to claim this path today.
    reach_rules = ("graph", "colocated-tests")
    path = "vllm/v1/attention/selector.py"
    claim = _classify(state, path, None)
    assert claim.rule in reach_rules
    assert claim.droppable_step_ids <= claim.step_ids
    # An empty droppable set would stop scoping silently, reading as a clean 0.
    assert claim.droppable_test_files

    rocm = "vllm/platforms/rocm.py"
    fam = hardware.family_of_path(rocm)
    hw_claim = _classify(state, rocm, None)
    if fam and hw_claim.rule in reach_rules:
        assert not (hw_claim.droppable_step_ids & state.family_steps(fam))


def test_droppable_steps_must_be_a_subset(state):
    import pytest
    from ci_selector.codemap.claim import Claim

    with pytest.raises(ValueError, match="subset of step_ids"):
        Claim("graph", "d", step_ids={"a"}, droppable_step_ids={"a", "b"})


def test_every_emitted_rule_is_pinned(state):
    from ci_selector.codemap.claim import OUTPUT_RULES

    sel = select(state, ["vllm/v1/attention/selector.py", "requirements/cuda.txt"])
    emitted = {r for rules in sel.selected_rules.values() for r in rules}
    assert emitted <= OUTPUT_RULES, emitted - OUTPUT_RULES
    assert "always-run" in emitted


def test_unpinned_rule_raises():
    import pytest
    from ci_selector.codemap.claim import Claim

    with pytest.raises(ValueError, match="unpinned claim rule"):
        Claim("not-a-rule", "detail")


def test_render_json_carries_rules(state):
    import json

    from ci_selector.report import render_json

    d = json.loads(render_json(select(state, ["vllm/v1/attention/selector.py"])))
    assert set(d["selected_rules"]) == set(d["selected"])


def test_rules_constant_matches_the_claims_actually_constructed():
    """Derived, not duplicated: scan for Claim(...) literals and compare. A new
    rule, a rename, or a removal all show up here without anyone maintaining a
    second list. RULES is a contract because the record routes on these names."""
    import ast
    from pathlib import Path

    from ci_selector.codemap.claim import RULES

    src_dir = Path(__file__).resolve().parents[1] / "ci_selector"
    found = set()
    for py in src_dir.rglob("*.py"):
        for node in ast.walk(ast.parse(py.read_text())):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", None) == "Claim"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                found.add(node.args[0].value)
    assert found, "scanner found no Claim(...) literals; it has gone blind"
    assert found == RULES, {"unpinned": found - RULES, "stale": RULES - found}


# --- item 7: the blanket-declarer divergence, and its gate ---


def test_unmodeled_dynamic_site_does_not_restore_the_yaml_declarers(state):
    """An unclassified site used to put every catch-all `vllm/`/`tests/`
    declarer back for every changed file, on every PR, until someone noticed.
    That leaned on the yaml this tool exists to delete, and it was never the
    net it looked like: catch-all declarers are a fraction of the pipeline, so
    they could not have covered an unknown edge anyway."""
    import dataclasses

    path = "vllm/model_executor/layers/quantization/fp8.py"
    assert (state.repo / path).exists(), f"{path} moved; pick another specimen"
    gated = dataclasses.replace(
        state,
        preflight=dataclasses.replace(
            state.preflight,
            unclassified_sites=frozenset({"vllm/utils/humming.py"}),
        ),
    )
    assert _selected(select(gated, [path])) == _selected(select(state, [path]))


def test_the_site_file_itself_still_fails_open(state):
    """What is left of the protection, and it must stay: changing the file that
    holds the unfollowable import runs everything, because what it loads is the
    part we cannot see."""
    import dataclasses

    site = "vllm/utils/humming.py"
    gated = dataclasses.replace(
        state,
        preflight=dataclasses.replace(
            state.preflight, unclassified_sites=frozenset({site})
        ),
    )
    sel = select(gated, [site])
    claim = next(c for c in sel.claims)
    assert claim.rule == "fail-open", claim.rule
    assert "unmodeled dynamic import" in claim.detail
    assert _selected(sel) > _selected(select(state, [site]))


def _as_site(state, path):
    import dataclasses

    return dataclasses.replace(
        state,
        preflight=dataclasses.replace(
            state.preflight, unclassified_sites=frozenset({path})
        ),
    )


@pytest.mark.parametrize(
    "site",
    [
        "tests/v1/kv_connector/unit/offloading_connector/utils.py",
        "tests/v1/kv_connector/nixl_integration/test_accuracy.py",
    ],
)
def test_a_tests_site_routes_by_what_runs_it(state, site):
    """vllm#58967: a ROCm PD helper under tests/ loads its connector's test by
    f-string, and failing open on it ran 187 steps for the 2 that import it.
    The unknown edges point out of the site, and its importers are known, so
    it routes as if it held no dynamic import. Unlike vllm/, where that
    reverse reach is most of the pipeline and the guard above stays."""
    from ci_selector.codemap.classify import _classify

    assert (state.repo / site).exists(), f"{site} moved; pick another specimen"
    gated = _as_site(state, site)
    claim = _classify(gated, site, None)
    assert claim.rule != "fail-open" and not claim.run_all, claim.detail
    assert _selected(select(gated, [site])) == _selected(select(state, [site]))


def test_a_changed_tests_site_helper_keeps_its_file_level_closure(state):
    """A site helper never routes by changed names. Its dynamic import may sit
    in a module-level `m = import_module(...)`, which runs for every importer,
    while the name rule would follow only the importers that spell `m`. The
    specimen is vllm#54379's edit to tests/utils.py, which changes only
    function bodies, replayed as if that helper were a site: by name it
    reaches 164 test files, by closure 1545."""
    import subprocess

    from ci_selector.codemap.classify import _classify
    from ci_selector.codemap.state import DiffContext

    edit = "e41011129bd54c9e8e12b645ea9b964027d2363f"
    helper = "tests/utils.py"
    probe = subprocess.run(
        ["git", "-C", str(state.repo), "cat-file", "-e", f"{edit}^"],
        capture_output=True,
    )
    if probe.returncode != 0:
        pytest.skip("vllm#54379 not present locally (shallow clone)")
    ctx = DiffContext(f"{edit}^", edit, {helper: "M"})
    by_name = _classify(state, helper, ctx)
    assert by_name.rule == "test-helper-symbols", "specimen no longer narrows"
    claim = _classify(_as_site(state, helper), helper, ctx)
    assert claim.rule == "graph", (claim.rule, claim.detail)
    assert claim.test_files == _classify(state, helper, None).test_files
    assert by_name.test_files < claim.test_files


@pytest.mark.quiet_preflight
def test_selected_by_file_covers_every_attributable_step(state):
    """The per-file inverse of `selected`, and its completeness contract.

    Deciding between the map and the coverage record has to happen per
    changed file: the record is competent for files inside its root and blind
    to the rest, so a whole-diff answer cannot be split. Nothing else in
    `Selection` carries that: every other field is step-keyed.

    Anything absent from the map is file-independent, always-on rather than
    not-needed, and a consumer has to read it that way.
    """
    paths = ["vllm/lora/lora_weights.py", "tests/lora/test_layers.py"]
    sel = select(state, paths)
    assert sel.selected_by_file, "no per-file attribution recorded"
    assert set(sel.selected_by_file) <= set(paths), "attributed to an unchanged file"

    attributed = {s for steps in sel.selected_by_file.values() for s in steps}
    assert attributed <= set(sel.selected), "attributed a step that was not selected"

    always = always_run_ids(state)
    unattributed = set(sel.selected) - attributed
    assert unattributed <= always, (
        f"steps selected with no file and no always-run reason: "
        f"{sorted(unattributed - always)[:3]}"
    )


def test_run_all_is_attributed_to_the_file_that_caused_it(state):
    """A run-all sweep records every step in the pipeline, so without naming
    the file that escalated it the whole selection would look file-independent
    and the per-file split would collapse to 'everything, always'."""
    escalates = "tools/install_gdrcopy.sh"  # unclaimed by any rule: fail-open
    sel = select(state, [escalates, "vllm/lora/lora_weights.py"])
    assert sel.run_all, f"fixture drift: {escalates} no longer escalates"
    assert set(sel.run_all_paths) == set(sel.run_all)
    assert set(sel.run_all_paths.values()) == {escalates}, sel.run_all_paths
    assert len(sel.selected_by_file.get(escalates, [])) > 100


class _HostileOrderSet(set):
    """A set that iterates worst-first.

    A real set's order moves with the interpreter's hash seed, which is fixed
    for the life of a process and so cannot be varied from inside a test. This
    stands in for it: any code that trusts iteration order gets the answer it
    deserves, deterministically.
    """

    def __iter__(self):
        return iter(sorted(super().__iter__(), reverse=True))


def test_the_cited_test_file_does_not_depend_on_set_iteration_order():
    """Reasons must not change between two runs of identical code.

    `_targets_cover` picks the test file a reason quotes ("src -> THIS ->
    step"). It used to return the first match while iterating `test_files`,
    which is a set, and set order for strings moves with the interpreter's
    hash seed, so output fields differed run to run on an unchanged diff.
    Harmless to the step list, but every before/after check of a refactor then
    needs a normaliser, which taxes exactly the work that proves a change safe.
    """
    from ci_selector.codemap.pipeline.targets import StepTargets, Target
    from ci_selector.codemap.selection import _targets_cover

    st = StepTargets(
        step_id="p:s", targets=[Target(path="tests/models", kind="pytest")]
    )
    members = [f"tests/models/test_{n}.py" for n in ("zeta", "alpha", "mid", "beta")]
    hostile = _HostileOrderSet(members)

    # Detection floor: the stand-in must actually mislead. If it ever yields
    # the answer first, the assertion below passes without discriminating.
    assert next(iter(hostile)) == max(members), "the hostile set stopped being hostile"

    assert _targets_cover(st, hostile) == min(members), (
        "the cited file follows iteration order; two runs will disagree"
    )


# ---- rust two-root rule ----------------------------------------------------


def test_rust_binary_only_file_stays_off_the_image_union(state):
    """The whole point of the rust rule: a binary-only crate file keeps its
    declarers, gate-env steps and hardware-image consumers, and nothing else.
    Borrowed whole-context images used to balloon it. The ceiling is loose on
    purpose so pipeline churn does not break the test."""
    path = "rust/src/server/src/lib.rs"
    sel = select(state, [path])
    assert not sel.run_all
    assert set(sel.selected) >= _rust_declarers(state, path)
    vllm_ci = {s for s in sel.selected if s.startswith("vllm_ci:")}
    assert len(vllm_ci) < 60, sorted(vllm_ci)


def test_rust_cdylib_file_carries_the_pyo3_bridge(state):
    """A parser-closure file affects vllm._rust_tool_parser, which production
    parsers import with no env gate, so it inherits the bridge file's whole
    claim on top of the binary route."""
    bridge = select(state, ["vllm/tool_parsers/rust_tool_parser.py"])
    sel = select(state, ["rust/src/parser/src/lib.rs"])
    assert not sel.run_all
    assert set(sel.selected) >= set(bridge.selected)


def test_rust_root_change_without_the_pyo3_bridge_does_not_fail_open(
    state, tmp_path, monkeypatch
):
    """vllm#59744 removed vllm/tool_parsers/rust_tool_parser.py. At such a
    base nothing claims the bridge, so borrowing its claim failed open and
    every root-crate change ran the whole pipeline. The suite's pin still has
    the file, so the test removes it from a copy of the state and makes the
    bridge unclaimed, as it is after #59744."""
    import dataclasses

    import ci_selector.codemap.classify as classify
    from ci_selector.handwritten import RUST_PYO3_BRIDGE_FILE

    real = classify._classify

    def gone(st, path, ctx):
        if path == RUST_PYO3_BRIDGE_FILE:
            return classify.Claim(
                "fail-open",
                f"{path} is unclaimed by any rule; running everything",
                run_all={"vllm_ci"},
            )
        return real(st, path, ctx)

    monkeypatch.setattr(classify, "_classify", gone)
    no_bridge = dataclasses.replace(state, repo=tmp_path)
    binary = set(select(no_bridge, ["rust/src/server/src/lib.rs"]).selected)
    for path in ("rust/Cargo.lock", "rust/src/parser/src/lib.rs"):
        sel = select(no_bridge, [path])
        assert not sel.run_all, (path, sel.run_all)
        assert set(sel.selected) >= binary


def test_rust_workspace_root_is_union_of_both_routes(state):
    """Cargo.lock can change both artifacts, so it takes at least everything
    either bucket takes."""
    binary = select(state, ["rust/src/server/src/lib.rs"])
    cdylib = select(state, ["rust/src/parser/src/lib.rs"])
    root = select(state, ["rust/Cargo.lock"])
    assert not root.run_all
    assert set(root.selected) >= set(binary.selected) | set(cdylib.selected)


def test_rust_file_keeps_env_keyed_steps(state):
    """Leg 1 in isolation: the gate-env search must find the e2e steps and the
    rule must carry them, so a step that opts in without declaring rust/ still
    runs on rust changes."""
    from ci_selector.handwritten import RUST_GATE_ENV_VARS

    gate_steps = state.keys.steps_running({f"{v}=1" for v in RUST_GATE_ENV_VARS})
    assert gate_steps, "no step exports the rust gates; leg 1 is dead"
    sel = select(state, ["rust/src/server/src/lib.rs"])
    assert gate_steps & state.auto_step_ids <= set(sel.selected)


def _rust_change_selects(state, commands, env):
    """Whether a rust change selects one step with these yaml commands and env,
    mapped and indexed the way RepoState.build does it."""
    import dataclasses

    from ci_selector.codemap.classify import _classify_rust
    from ci_selector.codemap.pipeline.scripts import scan_script
    from ci_selector.codemap.pipeline.step import Step
    from ci_selector.codemap.pipeline.targets import console_scripts, map_step
    from ci_selector.codemap.registered_names import KeyIndex
    from ci_selector.codemap.state import PipelineData

    config = state.pipelines[0].config
    step = Step(
        pipeline=config.name,
        source_file=".buildkite/test_areas/entrypoints.yaml",
        label="Rust gate probe",
        key="rust-gate-probe",
        group=None,
        commands=commands,
        source_file_dependencies=None,
        env=env,
    )
    targets = {
        step.step_id: map_step(
            state.repo, step, scan_script, console_scripts(state.repo)
        )
    }
    keys = KeyIndex.build(
        state.repo, state.full, [PipelineData(config, [step], targets)]
    )
    probe = dataclasses.replace(state, keys=keys, auto_step_ids={step.step_id})
    claim = _classify_rust(probe, "rust/src/server/src/lib.rs")
    return step.step_id in claim.step_ids


@pytest.mark.parametrize(
    ("commands", "env", "selected"),
    [
        pytest.param(
            ["pytest -v -s tests/entrypoints/openai"],
            {"VLLM_USE_RUST_FRONTEND": "0"},
            False,
            id="env-0",
        ),
        pytest.param(
            [
                "export VLLM_USE_RUST_FRONTEND=0 && pytest -v -s tests/entrypoints/openai"
            ],
            {},
            False,
            id="export-0",
        ),
        pytest.param(
            ["pytest -v -s tests/entrypoints/openai"],
            {"VLLM_USE_RUST_FRONTEND": "1"},
            True,
            id="env-1",
        ),
        pytest.param(
            [
                "export VLLM_USE_RUST_FRONTEND=1",
                "pytest -v -s tests/entrypoints/openai",
            ],
            {},
            True,
            id="export-1",
        ),
        pytest.param(
            [
                "export VLLM_USE_RUST_FRONTEND=0",
                "pytest -v -s tests/entrypoints/openai",
                "VLLM_USE_RUST_FRONTEND=1 pytest -v -s tests/entrypoints/openai",
            ],
            {},
            True,
            id="0-then-1",
        ),
        pytest.param(
            ["cargo test --manifest-path rust/Cargo.toml"],
            {"VLLM_USE_RUST_FRONTEND": "0"},
            True,
            id="env-0-and-rust-path",
        ),
        pytest.param(
            ["VLLM_USE_RUST_BENCH=1 vllm bench serve --model facebook/opt-125m"],
            {"VLLM_USE_RUST_FRONTEND": "0"},
            True,
            id="env-0-and-bench-gate",
        ),
    ],
)
def test_rust_frontend_pinned_to_0_is_not_a_rust_step(state, commands, env, selected):
    """vllm#72769 defaults VLLM_USE_RUST_FRONTEND to auto and pins the Python
    frontend's e2e steps to 0. Naming the gate only to pin it off runs no rust
    code, so a rust change must not pull those steps in; anything else in the
    step that runs rust still counts."""
    assert _rust_change_selects(state, commands, env) is selected


def test_image_union_exempt_membership(state):
    """Every entry is a decision that a rule's own answer beats the build
    graph's, so force a re-read on any change. "inert" is here so the image
    COPY does not borrow consumer steps back onto a file proved unreferenced."""
    from ci_selector.codemap.unions import _IMAGE_UNION_EXEMPT

    assert (
        frozenset(
            {
                "no-code",
                "no-hardware",
                "legacy-ci",
                "inert-ci",
                "inert",
                "release-ci",
                "rust",
            }
        )
        == _IMAGE_UNION_EXEMPT
    )
    # "buildkite" must stay out: step yamls opt out per path, via
    # Claim.image_union_exempt. Exempting the rule would take the union off
    # every other file the rule claims, which the membership diff alone reads
    # as a one-line edit rather than as lost tests.
    from ci_selector.codemap.classify import _classify

    claim = _classify(state, ".buildkite/image_build/image_build.sh", None)
    assert {s for s, rule in claim.step_rule.items() if rule == "image-copy"}, (
        "a non-defining buildkite file lost its image-copied steps; the "
        "exemption is per path, not per rule"
    )


def test_rust_reaches_hardware_image_consumers(state, vllm_repo):
    """Leg 2 pinned both ways: the ROCm bake steps and CPU suites compile rust
    in-step so they stay; the intel test steps only consume a prebuilt image
    whose rust is inert without the gate, so they go. The derived replacement
    for rust/ in rocm's run_all_patterns."""
    sel = select(state, ["rust/src/server/src/lib.rs"])
    # The ROCm base step of each build layout (build.sh replaced ensure-ci-base-amd).
    base_step = (
        "vllm_rocm_ci:refresh-rocm-base-amd"
        if (vllm_repo / ".buildkite/scripts/rocm/build.sh").exists()
        else "vllm_rocm_ci:ensure-ci-base-amd"
    )
    for sid in (
        "vllm_rocm_ci:cpu-kernel-tests",
        "vllm_rocm_ci:image-build-amd",
        base_step,
        "vllm_intel_ci:image-build-xpu",
    ):
        assert sid in sel.selected, sid
    intel_tests = {
        s
        for s in sel.selected
        if s.startswith("vllm_intel_ci:") and "image-build" not in s
    }
    assert not intel_tests, sorted(intel_tests)


# ---- requirements Phase A --------------------------------------------------


@pytest.mark.drift
def test_requirements_family_map_pins_the_tree(state):
    """Drift pin for every requirements/ file's derived family, including the
    cuda mapping PATH_TOKEN_FAMILIES cannot carry: a global cuda token would
    misfire on vllm/ paths and on the generic Dockerfile. An unknown-token new
    file maps to None and keeps the image widening, which fails safe.

    The paths are checked against the tree as well as the tokenizer. Without
    that this pinned a pure string function and a renamed requirements file
    moved nothing, despite the name.
    """
    from ci_selector.codemap.hardware import requirements_family_of_path

    expected = {
        "requirements/cuda.txt": "cuda",
        "requirements/build/cuda.txt": "cuda",
        "requirements/test/cuda.in": "cuda",
        "requirements/test/cuda.txt": "cuda",
        "requirements/rocm.txt": "amd",
        "requirements/kv_connectors_rocm.txt": "amd",
        "requirements/cpu.txt": "cpu",
        "requirements/xpu.txt": "xpu",
        "requirements/tpu.txt": "tpu",
        "requirements/common.txt": None,
        "requirements/lint.txt": None,
        "requirements/build/rust.txt": None,
        "requirements/test/nightly-torch.txt": None,
    }
    got = {f: requirements_family_of_path(f) for f in expected}
    assert got == expected
    gone = sorted(f for f in expected if not (state.repo / f).is_file())
    assert not gone, drift_message(
        f"These requirements files no longer exist: {gone}",
        "Each one is here because its name is what gives it a hardware "
        "family. A path that is gone pins a spelling nothing uses, and the "
        "file that replaced it is untested.",
        "the file moved or was renamed: update the path in this test",
        f"a family lost its requirements file: check REQUIREMENTS_EXTRA_TOKEN_"
        f"FAMILIES in {HW} still earns its place",
    )


def test_requirements_cuda_token_stays_inside_requirements():
    """The cuda token must not leak into the global tokenizer: vllm/ paths and
    the generic Dockerfile stay family-less, or the image rules quietly change
    which files they treat as shared."""
    from ci_selector.codemap.hardware import (
        family_of_path,
        requirements_family_of_path,
    )

    assert requirements_family_of_path("vllm/cuda_utils.py") is None
    assert family_of_path("requirements/cuda.txt") is None
    assert family_of_path("docker/Dockerfile") is None


def test_requirements_build_validated_files_select_the_floor(state):
    """lint.txt and dev.txt exist for tooling no test imports, so their honest
    reach is the steps installing them by name plus the always-run builds, not
    the full docker-image widening."""
    for path in ("requirements/lint.txt", "requirements/dev.txt"):
        sel = select(state, [path])
        assert not sel.run_all, path
        assert len(sel.selected) < 20, (path, len(sel.selected))


@pytest.mark.drift
def test_requirements_build_validated_members_exist(state):
    from ci_selector.handwritten import REQUIREMENTS_BUILD_VALIDATED

    missing = [
        p for p in REQUIREMENTS_BUILD_VALIDATED if not (state.repo / p).is_file()
    ]
    assert not missing, drift_message(
        f"REQUIREMENTS_BUILD_VALIDATED names files that no longer exist: {missing}",
        "Listed files skip the docker-image widening because no test imports "
        "them. An entry naming nothing exempts nothing, and the next "
        "tooling-only requirements file added is widened instead.",
        f"the file moved: update the path in REQUIREMENTS_BUILD_VALIDATED in {HW}",
        f"the file is gone for good: delete the entry from {HW}",
    )


def test_requirements_cuda_keeps_unlabeled_consumers(state):
    """The anti-under-selection finding: the image widening's answer for a cuda
    requirements file includes device-less steps that are real CUDA suites.
    Family-scoping would drop them, so the widening stays."""
    sel = select(state, ["requirements/cuda.txt"])
    assert not sel.run_all
    assert "vllm_ci:kernels-attention-test" in sel.selected


def test_reasons_are_attributed_per_step(state):
    """Each step is told why it was selected, not why the claim exists."""
    from ci_selector.codemap.classify import _classify

    # Not a step yaml: those are image-union exempt, so the split this test
    # checks cannot arise there.
    path = "csrc/attention/attention_dtypes.h"
    claim = _classify(state, path, None)
    copied = {s for s, rule in claim.step_rule.items() if rule == "image-copy"}
    own = claim.step_ids - set(claim.step_rule)
    assert copied, "the image copy added nothing; this specimen no longer bites"
    assert own, "every step was image-copied; nothing left to contrast against"
    assert set(claim.step_detail) == claim.step_ids, "a step has no reason of its own"

    for sid in copied:
        assert "runs on that image" in claim.step_detail[sid]
        assert claim.detail != claim.step_detail[sid]

    # The claim's own steps share the reason frozen before the image union
    # appended its sentence, so they never inherit a summary of steps they are
    # not.
    pinned = {claim.step_detail[sid] for sid in own}
    assert len(pinned) == 1, pinned
    frozen = pinned.pop()
    assert claim.detail.startswith(frozen) and claim.detail != frozen
    for sid in own:
        assert "runs on that image" not in claim.step_detail[sid]
        # No override: the claim's own rule stands for these.
        assert sid not in claim.step_rule


def test_release_pipeline_yaml_selects_nothing(state):
    """The release pipeline's own yaml is a release-ci claim, and no step is
    added to it: a declaration of the file is never read."""
    from ci_selector.codemap.classify import _classify

    path = ".buildkite/release-pipeline.yaml"
    claim = _classify(state, path, None)
    assert claim.rule == "release-ci"
    assert not claim.step_ids and not claim.step_rule


def test_per_step_reason_keys_stay_within_step_ids(state):
    """The dataclass check runs at construction and the image union mutates
    after it, so only a sweep catches a stray key."""
    import subprocess

    from helpers import drift_message

    files = subprocess.check_output(
        ["git", "-C", str(state.repo), "ls-files", "csrc/", ".buildkite/"],
        text=True,
    ).split()
    assert len(files) >= 400, drift_message(
        f"the sweep resolved to only {len(files)} files",
        "the invariant is not being exercised against the tree it watches",
        "the ls-files prefixes in this test",
    )
    checked = 0
    seen: set[str] = set()
    for f in files:
        for claim in select(state, [f]).claims:
            assert set(claim.step_detail) <= claim.step_ids, f
            assert set(claim.step_rule) <= claim.step_ids, f
            checked += len(claim.step_detail)
            seen |= set(claim.step_rule.values())
    assert checked > 0, "no per-step reason was written anywhere; the sweep is blind"
    assert "image-copy" in seen, sorted(seen)


@pytest.mark.parametrize(
    "path, family",
    [
        ("vllm/v1/kv_offload/cpu/spec.py", None),
        ("vllm/distributed/ec_transfer/ec_connector/cpu/connector.py", None),
        (
            "vllm/distributed/kv_transfer/kv_connector/v1/simple_cpu_offload_connector.py",
            None,
        ),
        ("vllm/platforms/cpu.py", "cpu"),
        ("vllm/model_executor/layers/fused_moe/experts/cpu_moe.py", "cpu"),
    ],
)
def test_host_memory_cpu_paths_are_not_the_cpu_platform(path, family):
    """vllm#58497: kv_offload/cpu keeps KV blocks in host memory inside GPU
    jobs, and the `cpu` token sent it to eight CPU steps that record nothing."""
    from ci_selector.codemap.hardware import family_of_path

    assert family_of_path(path) == family


@pytest.mark.drift
def test_host_memory_cpu_paths_exist(state):
    from ci_selector.handwritten import PATH_TOKEN_NOT_PLATFORM

    for prefix in PATH_TOKEN_NOT_PLATFORM["cpu"]:
        assert (state.repo / prefix).exists(), drift_message(
            f"{prefix} is gone",
            "an entry naming nothing exempts nothing",
            "update or delete it in PATH_TOKEN_NOT_PLATFORM in ci_selector/handwritten.py",
        )


def test_an_env_var_the_build_never_reads_skips_the_image_union(tmp_path):
    """vllm#58919: a new VLLM_MOONCAKE_CONNECTOR_TIMEOUT entry in vllm/envs.py
    sent every image step along, because setup.py loads the module. The build
    reads only what setup.py names as envs.<NAME>."""
    import subprocess
    from types import SimpleNamespace

    from ci_selector.codemap.classify import _env_change_misses_build
    from ci_selector.codemap.state import DiffContext

    repo = tmp_path / "r"
    (repo / "vllm").mkdir(parents=True)

    def git(*a):
        return subprocess.run(
            ["git", "-C", str(repo), *a], capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    envs = (
        "import os\n\nenvironment_variables = {\n"
        '    "MAX_JOBS": lambda: os.getenv("MAX_JOBS"),\n'
        '    "VLLM_A": lambda: os.getenv("VLLM_A"),\n}\n'
    )
    (repo / "vllm/envs.py").write_text(envs)
    (repo / "setup.py").write_text("jobs = envs.MAX_JOBS\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")

    def after(text):
        (repo / "vllm/envs.py").write_text(text)
        git("commit", "-qam", "c")
        head = git("rev-parse", "HEAD")
        state = SimpleNamespace(repo=repo)
        return _env_change_misses_build(
            state, "vllm/envs.py", DiffContext(base, head, {"vllm/envs.py": "M"})
        )

    added = envs.replace(
        "}\n",
        '    "VLLM_NEW": lambda: float(\n        os.getenv("VLLM_NEW", "3")\n    ),\n}\n',
    )
    assert after(added)
    assert not after(envs.replace('getenv("MAX_JOBS")', 'getenv("MAX_JOBS", "8")'))
    assert not after(envs + "print('side effect')\n")


@pytest.mark.parametrize(
    "path", ["cmake/hipify.py", "cmake/patches/pytorch_stable_string.patch"]
)
def test_a_file_the_build_runs_by_path_is_not_inert(state, path):
    """Nothing compiles either file, so the build map does not know them, but
    CMake runs hipify.py and applies the patch by path. With declarations no
    longer read, the inert floor called both "nothing to run"."""
    from ci_selector.codemap.classify import _classify, _cmake_named_files

    assert path in _cmake_named_files(state), "the CMake reference moved"
    claim = _classify(state, path, None)
    assert claim.rule != "inert"
    assert claim.run_all or claim.step_ids & state.auto_step_ids


# ---- quiet Python changes: dead modules and comment-only edits -------------


def _commit_tree(repo, files: dict[str, str | None], msg: str) -> str:
    import subprocess

    for path, text in files.items():
        p = repo / path
        if text is None:
            p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-qm", msg], check=True, capture_output=True)
    return subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def tiny_repo(tmp_path):
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    base = _commit_tree(
        tmp_path,
        {
            "vllm/__init__.py": "",
            "vllm/scripts.py": "def main():\n    return 1\n",
            "vllm/used.py": "X = 1\n",
            "vllm/sibling.py": "from .rel import Y\n",
            "vllm/rel.py": "Y = 2\n",
            "vllm/app.py": "from vllm.used import X\n",
            "vllm/doc.py": '"""Old."""\n\n# old comment\ndef f(a):\n    return a\n',
            ".buildkite/npu.yaml": 'deps:\n  - "!vllm/scripts.py"\n',
            # Mentions that are not uses: a link to an old tree and a logger
            # name that merely starts with the module's dotted name.
            "docs/design.md": "- <https://github.com/x/blob/abc/vllm/scripts.py#L1>\n",
            "tools/tune.py": 'log = get("vllm.scripts.tune")\n',
        },
        "base",
    )
    return tmp_path, base


def test_a_deleted_module_nothing_names_is_dead(tiny_repo):
    from ci_selector.codemap.classify import _deleted_and_unreferenced

    repo, _ = tiny_repo
    # Only a `!path` exclusion in a step's deps still names it.
    head = _commit_tree(repo, {"vllm/scripts.py": None}, "drop scripts")
    assert _deleted_and_unreferenced(repo, head, "vllm/scripts.py")


def test_a_deleted_module_still_imported_or_named_is_not_dead(tiny_repo):
    from ci_selector.codemap.classify import _deleted_and_unreferenced

    repo, _ = tiny_repo
    head = _commit_tree(repo, {"vllm/used.py": None, "vllm/rel.py": None}, "drop")
    entry = _commit_tree(
        repo,
        {"vllm/scripts.py": None, "pyproject.toml": 'x = "vllm.scripts:main"\n'},
        "ep",
    )
    assert not _deleted_and_unreferenced(repo, entry, "vllm/scripts.py")  # entry point
    assert not _deleted_and_unreferenced(repo, head, "vllm/used.py")  # dotted import
    assert not _deleted_and_unreferenced(repo, head, "vllm/rel.py")  # relative import
    assert not _deleted_and_unreferenced(repo, head, "vllm/__init__.py")
    assert not _deleted_and_unreferenced(repo, "no-such-ref", "vllm/scripts.py")


def test_a_relative_import_of_a_namesake_does_not_keep_a_module_alive(tiny_repo):
    """The relative-import grep matches whole names only: `.relx` and
    `prelude` are other modules, while `rel as r` in a list is a real use."""
    from ci_selector.codemap.classify import _deleted_and_unreferenced

    repo, _ = tiny_repo
    namesakes = _commit_tree(
        repo,
        {
            "vllm/rel.py": None,
            "vllm/sibling.py": "from .relx import Z\nfrom . import prelude\n",
        },
        "namesakes",
    )
    assert _deleted_and_unreferenced(repo, namesakes, "vllm/rel.py")
    listed = _commit_tree(
        repo, {"vllm/sibling.py": "from . import a, rel as r\n"}, "listed"
    )
    assert not _deleted_and_unreferenced(repo, listed, "vllm/rel.py")


def test_a_comment_only_edit_has_the_same_ast(tiny_repo):
    from ci_selector.codemap.classify import _same_python_ast

    repo, base = tiny_repo
    path = "vllm/doc.py"
    comments = _commit_tree(
        repo,
        {path: '"""Old."""\n# new comment\n\ndef f(a):  # why\n    return a\n'},
        "c",
    )
    assert _same_python_ast(repo, base, comments, path)
    docstring = _commit_tree(repo, {path: '"""New."""\ndef f(a):\n    return a\n'}, "d")
    assert not _same_python_ast(repo, comments, docstring, path)
    code = _commit_tree(repo, {path: '"""New."""\ndef f(a):\n    return a + 1\n'}, "e")
    assert not _same_python_ast(repo, docstring, code, path)


def test_quiet_python_changes_select_nothing(state, monkeypatch):
    """vllm#60923 deleted vllm/scripts.py, a shim nothing imported. The
    empty-closure fail-open ran all 194 steps; a dead module or a comment-only
    edit now selects nothing and leaves the rest of the diff to decide."""
    import ci_selector.codemap.classify as classify
    from ci_selector.codemap.state import DiffContext

    path = "vllm/entrypoints/cli/main.py"
    ctx = DiffContext(base="b", head="h", status={path: "D"})
    monkeypatch.setattr(classify, "_deleted_and_unreferenced", lambda *a: True)
    claim = classify._classify(state, path, ctx)
    assert claim.rule == "inert" and not claim.run_all and not claim.step_ids

    ctx = DiffContext(base="b", head="h", status={path: "M"})
    monkeypatch.setattr(classify, "_same_python_ast", lambda *a: True)
    claim = classify._classify(state, path, ctx)
    assert claim.rule == "inert" and not claim.run_all and not claim.step_ids

    # A real edit keeps the ordinary rules.
    monkeypatch.setattr(classify, "_same_python_ast", lambda *a: False)
    assert classify._classify(state, path, ctx).step_ids


# --- a step yaml claims only the steps whose definition changed ---


def test_a_changed_step_entry_is_the_only_one_named():
    from ci_selector.codemap.classify import changed_step_entries

    before = {
        "group": "Q",
        "steps": [{"key": "a", "commands": ["x"]}, {"label": "B", "commands": ["y"]}],
    }
    after = {
        "group": "Q",
        "steps": [
            {"key": "a", "commands": ["x"], "automatic_shard": True},
            {"label": "B", "commands": ["y"]},
        ],
    }
    changed, added, mirror_only = changed_step_entries(before, after)
    assert set(changed) == {"a"} and not added and not mirror_only
    assert changed_step_entries(before, before) == ({}, {}, {})


def test_a_change_outside_the_step_list_keeps_every_step():
    from ci_selector.codemap.classify import changed_step_entries

    before = {"group": "Q", "depends_on": ["image-build"], "steps": [{"key": "a"}]}
    after = {"group": "Q", "depends_on": ["image-build-cpu"], "steps": [{"key": "a"}]}
    assert changed_step_entries(before, after) is None
    # an unnamed entry cannot be placed either
    assert changed_step_entries({"steps": [{"commands": ["x"]}]}, after) is None


def test_added_removed_and_mirror_only_entries_are_told_apart():
    from ci_selector.codemap.classify import changed_step_entries

    before = {
        "steps": [
            {"key": "gone"},
            {"key": "m", "commands": ["x"], "mirror": {"amd": {"device": "mi300_1"}}},
        ]
    }
    after = {
        "steps": [
            {"key": "m", "commands": ["x"], "mirror": {"amd": {"device": "mi355_1"}}},
            {"key": "new", "commands": ["y"]},
        ]
    }
    changed, added, mirror_only = changed_step_entries(before, after)
    assert not changed and set(added) == {"new"} and set(mirror_only) == {"m"}


def _claim_for(state, monkeypatch, path, edit):
    import copy

    from ci_selector.codemap import classify
    from ci_selector.codemap.state import DiffContext

    before = yaml.safe_load((state.repo / path).read_text())
    after = copy.deepcopy(before)
    edit(after)
    docs = {"base": before, "head": after}
    monkeypatch.setattr(classify, "_yaml_at", lambda st, p, ref: docs[ref])
    ctx = DiffContext(base="base", head="head", status={path: "M"})
    return classify._classify_buildkite(
        state, path, [p.config for p in state.pipelines], ctx
    )


def test_a_changed_step_brings_its_mirror_and_nothing_else(state, monkeypatch):
    """vllm#61832 added `automatic_shard` to four steps in four files and
    selected all 74 steps those files define."""
    from ci_selector.codemap import classify

    path = ".buildkite/test_areas/quantization.yaml"

    def edit(doc):
        step = next(s for s in doc["steps"] if s.get("key") == "quantized-models-test")
        step["automatic_shard"] = True

    claim = _claim_for(state, monkeypatch, path, edit)
    parents = {s for s in claim.step_ids if s.endswith(":quantized-models-test")}
    targeted = classify._steps_targeting(state, path)
    assert parents
    assert claim.step_ids - targeted <= {
        s for s in claim.step_ids if "quantized-models-test" in s
    }
    assert "quantized-models-test" in claim.changed_step_keys


def test_an_added_step_is_named_by_its_head_key(state, monkeypatch):
    """A step the diff adds is in no base state; its head key is how CI is
    told to run it."""
    path = ".buildkite/test_areas/quantization.yaml"

    def edit(doc):
        doc["steps"].append(
            {
                "label": "New Thing",
                "key": "brand-new-step",
                "commands": ["pytest x"],
                "optional": True,
            }
        )

    claim = _claim_for(state, monkeypatch, path, edit)
    assert claim.changed_step_keys == {"brand-new-step"}
    assert "changes the definition of 1" in claim.detail

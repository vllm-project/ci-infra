# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""The payoff estimator, and the bracket that keeps it honest.

The measurement's own bias is the subject. Our table was recorded after every
measured PR merged, so it holds code those PRs added, and reading it straight
credits drops production could not make. The pessimistic pass removes that
credit; these pin both ends and the invariant between them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ci_selector.codemap.selection import Selection
from ci_selector.coverage.changed_funcs import Attribution, FileQuery, Query
from ci_selector.coverage.model import MIN_ROWS_FOR_BREADTH
from ci_selector.coverage.phase import DEFAULT_MODE, PhaseMode
from ci_selector.coverage.rules import (
    RowKeys,
    read_pr,
    row_key_for,
    unknown_names,
)

from .helpers import Repo, make_table


class TestRowKeyFor:
    def test_strips_the_pipeline_prefix(self):
        assert row_key_for("vllm_ci:lora") == "lora"

    def test_a_keyless_label_with_colons_survives(self):
        assert row_key_for("vllm_ci:AMD: Kernels MoE Test") == "AMD: Kernels MoE Test"

    def test_a_mirror_does_not_resolve_to_its_parent(self):
        # The invariant, in the one place it could be broken by accident. The
        # hardware suffix stays on, so the key matches no row, so the mirror is
        # kept. No list of mirror names to maintain.
        assert row_key_for("vllm_ci:lora:amd") != row_key_for("vllm_ci:lora")

    def test_an_id_without_a_pipeline_has_no_row(self):
        assert row_key_for("lora") is None


class TestRowKeys:
    """A bare key is unique only WITHIN a pipeline.

    `vllm_intel_ci` defines its own `engine`, `quantization`, `regression` and
    ten more in a directory of its own, on Intel GPUs. Stripping the prefix
    hands those steps the NVIDIA rows of the same name, which is the mirror
    invariant broken one level up.
    """

    OWNED = {"vllm_ci": 1.0, "vllm_intel_ci": 0.06, "vllm_rocm_ci": 0.0}

    def test_the_owning_pipeline_keeps_its_rows(self):
        keys = RowKeys.from_match_rates(self.OWNED)
        assert keys.owners == {"vllm_ci"}
        assert keys.key_for("vllm_ci:engine") == "engine"

    def test_another_pipeline_reusing_the_key_gets_no_row(self):
        keys = RowKeys.from_match_rates(self.OWNED)
        assert keys.key_for("vllm_intel_ci:engine") is None

    def test_a_mirror_still_does_not_resolve_to_its_parent(self):
        keys = RowKeys.from_match_rates(self.OWNED)
        assert keys.key_for("vllm_ci:lora:amd") != keys.key_for("vllm_ci:lora")

    def test_a_mirror_reads_its_own_row_once_the_steps_are_resolved(self):
        # Real CI spells the mirror `amd-lora`, so the shape alone finds no row
        # and every AMD step is kept. Resolving through the step recovers it,
        # and the invariant holds: NVIDIA's `lora` row is still a different row.
        keys = RowKeys.from_match_rates(
            self.OWNED, {"vllm_ci:lora-amd:amd": "amd-lora", "vllm_ci:lora": "lora"}
        )
        assert keys.key_for("vllm_ci:lora-amd:amd") == "amd-lora"
        assert keys.key_for("vllm_ci:lora") == "lora"

    def test_a_step_the_checkout_does_not_explain_reads_no_row(self):
        keys = RowKeys.from_match_rates(self.OWNED, {"vllm_ci:lora": "lora"})
        assert keys.key_for("vllm_ci:since-deleted") is None

    def test_the_owner_is_whichever_pipeline_explains_the_most_rows(self):
        keys = RowKeys.from_match_rates({"vllm_ci": 0.4, "vllm_intel_ci": 0.3})
        assert keys.owners == {"vllm_ci"}

    def test_no_match_rates_means_no_owner_and_so_no_rows(self):
        # The degraded reading has to keep everything rather than stop the run:
        # no owner, so no step resolves to a row, so the table changes nothing.
        keys = RowKeys.from_match_rates({})
        assert keys.owners == set()
        assert keys.key_for("vllm_ci:engine") is None


@pytest.fixture
def table(tmp_path: Path, tmp_repo: Repo):
    return make_table(
        tmp_path,
        tmp_repo,
        {
            "runs-plain": [("mod.py", "plain"), ("mod.py", "<module>")],
            "runs-method": [("mod.py", "Holder.method"), ("mod.py", "<module>")],
            "elsewhere": [("other.py", "<module>"), ("other.py", "elsewhere")],
        },
    )


def result_for(*step_ids: str, paths: tuple[str, ...] = ("vllm/mod.py",), **extra):
    """A `Selection`, as the code map would have produced it.

    Attribution is present by default, as in production. Absent attribution
    means "not droppable", so a fixture that omitted it would keep every step
    and test nothing. Pass `selected_paths={}` to exercise that deliberately.
    """
    fields = {
        "selected": {s: [] for s in step_ids},
        "selected_paths": {sid: [list(paths)] for sid in step_ids},
    }
    # `paths=` shapes the default attribution; the rest are Selection fields.
    fields.update({k: v for k, v in extra.items() if k != "paths"})
    return Selection(**fields)


def query_for(path: str, *names: str, **kwargs) -> Query:
    return Query(
        base="base",
        head="head",
        files=[
            FileQuery(
                path=path,
                status=Attribution.ATTRIBUTED,
                head_names=frozenset(names),
                **kwargs,
            )
        ],
    )


UNION = {
    "vllm/mod.py": frozenset({"plain", "<module>", "Holder.method"}),
    "vllm/other.py": frozenset({"<module>", "elsewhere"}),
}
KNOWN = frozenset(UNION)
ALL_STEPS = ("vllm_ci:runs-plain", "vllm_ci:runs-method", "vllm_ci:elsewhere")


OWNER = RowKeys({"vllm_ci"}, {"vllm_ci": 1.0})


class FakeStep:
    """The slice of `Step` that `RowKeys.candidates()` and `restrict_to` read."""

    def __init__(
        self,
        manual_only: bool = False,
        identity: tuple | None = None,
        step_id: str | None = None,
    ):
        self.manual_only = manual_only
        # Rename-tolerant, so a test can pose the same step under two labels.
        self.identity = identity
        # Only base steps need one: `restrict_to` files a match under it.
        self.step_id = step_id


# CI outcomes are not part of a Selection; they reach the rule as keywords.
_OUTCOMES = ("failed_ran", "matched_slugs", "failed_missed")


def read(table, query, *steps, fresh=None, **extra):
    # Attribute each step to the files the query is actually about, so a fixture
    # can never disagree with its own query. Override with `paths=` or
    # `selected_paths=` to test a mismatch on purpose.
    extra.setdefault("paths", tuple(f.path for f in query.files))
    outcomes = {k: extra.pop(k) for k in _OUTCOMES if k in extra}
    stale = frozenset(extra.pop("stale", ()))
    mode = extra.pop("mode", DEFAULT_MODE)
    return read_pr(
        table,
        result_for(*(steps or ALL_STEPS), **extra),
        query,
        unknown_names(query, UNION, fresh or {}),
        KNOWN,
        OWNER,
        stale,
        mode=mode,
        **outcomes,
    )


class TestFreshnessGate:
    """A row may only drop a step it still describes.

    The gate itself lives in `freshness.py` and has its own tests; this pins the
    check inside `read_pr` that consumes it, which had no test at all -- nothing
    anywhere passed `stale`.
    """

    def test_a_stale_step_is_never_dropped(self, table):
        query = query_for("vllm/mod.py", "plain")
        without = read(table, query, "vllm_ci:elsewhere")
        assert without.dropped == ["vllm_ci:elsewhere"], "fixture: nothing to gate"

        gated = read(table, query, "vllm_ci:elsewhere", stale={"vllm_ci:elsewhere"})
        assert gated.dropped == []
        assert "vllm_ci:elsewhere" in gated.kept
        assert gated.reasons["row-is-stale"] == 1

    def test_evidence_only_through_an_op_wrapper_stand_in_is_marked(self, table):
        """A stand-in answers for a changed csrc file, which the kernel record
        answers for too and more precisely, so the kernel record is told which
        keeps rest on nothing else (decide._protected_from_kernel_drops)."""
        proxied = read(
            table, query_for("vllm/mod.py", "plain", proxy=True), "vllm_ci:runs-plain"
        )
        assert proxied.executes == ["vllm_ci:runs-plain"]
        assert proxied.executes_by_proxy == ["vllm_ci:runs-plain"]
        direct = read(table, query_for("vllm/mod.py", "plain"), "vllm_ci:runs-plain")
        assert direct.executes == ["vllm_ci:runs-plain"]
        assert direct.executes_by_proxy == []

    def test_staleness_does_not_block_a_positive_match(self, table):
        """Only the DROP direction is gated. A row showing the step ran the
        changed code is still proof it is relevant, stale or not -- and the
        keep it produces is credited to the evidence, not to the gate."""
        reading = read(
            table,
            query_for("vllm/mod.py", "plain"),
            "vllm_ci:runs-plain",
            stale={"vllm_ci:runs-plain"},
        )
        assert reading.reasons["row-executes-a-changed-function"] == 1
        assert not reading.reasons["row-is-stale"]


class TestTheAdditiveHalf:
    """The record SELECTS, it does not only remove.

    The record shipped as a one-way narrower, and the `authorizes_drop` single
    authority encoded that: a row could only ever take a step away. But a row
    showing that a step executed a changed file is proof the step is relevant,
    whatever the map concluded, and that direction is the cheaper one --
    presence needs a single observation where absence needs the recording to
    be complete.
    """

    # `candidates()` walks the resolved steps and reads `manual_only` off each,
    # so the fixtures have to be step-shaped rather than bare sentinels.
    OWNER_WITH_STEPS = RowKeys(
        {"vllm_ci"}, {"vllm_ci": 1.0}, steps={s: FakeStep() for s in ALL_STEPS}
    )

    def test_a_manual_only_step_is_never_added(self, table):
        """The sweeps unblocked the optional steps so the table would cover
        them, so it holds rows for nightlies and AMD mirrors CI does not run on
        a PR. Adding one is not over-selection, it is naming a step the
        generator will not emit -- and it was 43% of the additive half's cost
        before this filter. The subtractive direction needs no equivalent: its
        population is the map's selection, which never holds a manual-only
        step.
        """
        owner = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            steps={"vllm_ci:elsewhere": FakeStep(manual_only=True)},
        )
        assert owner.candidates() == []
        reading = read_pr(
            table,
            result_for("vllm_ci:runs-plain"),
            query_for("vllm/other.py", "<module>"),
            {},
            KNOWN,
            owner,
        )
        assert reading.added == []

    def test_the_optional_experiment_lets_a_row_add_a_manual_only_step(
        self, monkeypatch
    ):
        """CI_SELECTOR_RECORD_OPTIONAL=1 lifts the filter above and nothing
        else: the step still needs a row, so a key the table cannot spell
        stays out."""
        from ci_selector.coverage.rules import RECORD_OPTIONAL_ENV

        owner = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            steps={"vllm_ci:elsewhere": FakeStep(manual_only=True)},
        )
        monkeypatch.setenv(RECORD_OPTIONAL_ENV, "1")
        assert owner.candidates() == ["vllm_ci:elsewhere"]
        monkeypatch.setenv(RECORD_OPTIONAL_ENV, "0")
        assert owner.candidates() == []

    def test_a_step_absent_at_base_is_never_added(self, table):
        """The two-clock bug. These ids were resolved at the TABLE's commit and
        the emitter names steps from the base, so a label rename on main leaves
        the record adding a step the emitter cannot name. Its answer is to omit
        the variable, and omission means run everything: one stale row buys a
        full pipeline. Measured at HEAD, several keyless ids existed that main
        did not, most of them carrying large rows.
        """
        owner = RowKeys(
            {"vllm_ci"}, {"vllm_ci": 1.0}, steps={s: FakeStep() for s in ALL_STEPS}
        )
        owner.restrict_to(frozenset({"vllm_ci:runs-plain"}))
        assert "vllm_ci:elsewhere" not in owner.candidates()

        reading = read_pr(
            table,
            result_for("vllm_ci:runs-plain", paths=("vllm/other.py",)),
            query_for("vllm/other.py", "<module>"),
            {},
            KNOWN,
            owner,
        )
        assert reading.added == []

    @pytest.mark.parametrize(
        "spellings",
        [{"vllm_ci:Old Label": "old-key"}, None],
        ids=["resolved-spellings", "raw-ids"],
    )
    def test_a_renamed_step_keeps_its_add_under_its_base_id(self, spellings):
        """The step exists at base under a different label, hence a different
        `step_id`, and only `identity` says it is the same step.

        It must come back under the base id, since the emitter names steps
        from the base and an id it cannot find omits the whole emission. Its
        row is still filed under the old spelling, so `key_for` reads that.
        """
        identity = ("vllm_ci", "a.yaml", ("pytest x",), None)
        recorded = FakeStep(identity=identity)
        at_base = FakeStep(identity=identity, step_id="vllm_ci:New Label")
        owner = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            spellings=spellings,
            steps={"vllm_ci:Old Label": recorded},
        )
        owner.restrict_to(frozenset({"vllm_ci:New Label"}), {identity: (at_base,)})
        assert owner.candidates() == ["vllm_ci:New Label"]
        assert owner.steps["vllm_ci:New Label"] is at_base
        expected_row = "old-key" if spellings else "Old Label"
        assert owner.key_for("vllm_ci:New Label") == expected_row
        assert owner.restricted_away == []

    def test_an_identity_two_base_steps_share_is_dropped_and_counted(self, table):
        """Two base steps with one identity are twins: nothing says which one
        the row describes, so neither is guessed at. Counted as ambiguous, not
        absent: the step is there, twice."""
        identity = ("vllm_ci", "a.yaml", ("pytest x",), None)
        twins = (
            FakeStep(identity=identity, step_id="vllm_ci:twin-1"),
            FakeStep(identity=identity, step_id="vllm_ci:twin-2"),
        )
        owner = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            steps={"vllm_ci:Old Label": FakeStep(identity=identity)},
        )
        owner.restrict_to(
            frozenset({"vllm_ci:twin-1", "vllm_ci:twin-2"}), {identity: twins}
        )
        assert owner.candidates() == []
        assert owner.restricted_ambiguous == ["vllm_ci:Old Label"]
        assert owner.restricted_away == []

        query = query_for("vllm/other.py", "<module>")
        reading = read_pr(
            table,
            result_for("vllm_ci:runs-plain", paths=("vllm/other.py",)),
            query,
            {},
            KNOWN,
            owner,
        )
        assert reading.reasons["candidate-ambiguous-at-base"] == 1
        assert reading.reasons["candidate-absent-at-base"] == 0

    def test_a_match_by_id_wins_over_a_match_by_identity(self):
        """The base id a renamed step would move to is already held by a step
        kept under its own id. The id match is the stronger evidence, so it
        keeps its place and its row; the identity match is dropped and counted
        rather than overwriting either."""
        identity = ("vllm_ci", "a.yaml", ("pytest x",), None)
        same_id = FakeStep(identity=("vllm_ci", "b.yaml", ("pytest y",), None))
        renamed = FakeStep(identity=identity)
        at_base = FakeStep(identity=identity, step_id="vllm_ci:taken")
        owner = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            spellings={"vllm_ci:taken": "taken-row", "vllm_ci:Old Label": "old-row"},
            steps={"vllm_ci:taken": same_id, "vllm_ci:Old Label": renamed},
        )
        owner.restrict_to(frozenset({"vllm_ci:taken"}), {identity: (at_base,)})
        assert owner.steps == {"vllm_ci:taken": same_id}
        assert owner.key_for("vllm_ci:taken") == "taken-row"
        assert owner.restricted_ambiguous == ["vllm_ci:Old Label"]
        assert owner.restricted_away == []

    def test_two_recorded_steps_claiming_one_base_step_are_both_dropped(self):
        """Two table steps that both match one base step by identity: either
        row could be the right one, so neither is used."""
        identity = ("vllm_ci", "a.yaml", ("pytest x",), None)
        at_base = FakeStep(identity=identity, step_id="vllm_ci:New")
        owner = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            steps={
                "vllm_ci:Old A": FakeStep(identity=identity),
                "vllm_ci:Old B": FakeStep(identity=identity),
            },
        )
        owner.restrict_to(frozenset({"vllm_ci:New"}), {identity: (at_base,)})
        assert owner.candidates() == []
        assert owner.restricted_ambiguous == ["vllm_ci:Old A", "vllm_ci:Old B"]
        assert owner.restricted_away == []

    def test_a_renamed_step_the_map_selected_is_judged_by_its_old_row(self, table):
        """`key_for` serves the drop side too. A renamed step the map selected
        had no row under its new id, so it was always kept. Re-keyed, it reads
        the row recorded under its old id, which can drop it like any step
        matched by id."""
        identity = ("vllm_ci", "a.yaml", ("pytest x",), None)
        at_base = FakeStep(identity=identity, step_id="vllm_ci:renamed")
        query = query_for("vllm/mod.py", "plain")

        def reading(re_keyed: bool):
            owner = RowKeys(
                {"vllm_ci"},
                {"vllm_ci": 1.0},
                spellings={"vllm_ci:elsewhere": "elsewhere"},
                steps={"vllm_ci:elsewhere": FakeStep(identity=identity)},
            )
            if re_keyed:
                owner.restrict_to(
                    frozenset({"vllm_ci:renamed"}), {identity: (at_base,)}
                )
            return read_pr(
                table,
                result_for("vllm_ci:renamed"),
                query,
                unknown_names(query, UNION, {}),
                KNOWN,
                owner,
            )

        assert reading(re_keyed=False).dropped == [], "no row: kept"
        assert reading(re_keyed=True).dropped == ["vllm_ci:renamed"]

    def test_a_step_that_really_left_is_still_dropped_and_counted(self):
        """Widening the survival test must not disarm it. A step present in
        neither spelling is gone, and the drop is now countable rather than a
        silent absence from the histogram."""
        gone = FakeStep(identity=("vllm_ci", "gone.yaml", ("pytest y",), None))
        owner = RowKeys(
            {"vllm_ci"}, {"vllm_ci": 1.0}, steps={"vllm_ci:elsewhere": gone}
        )
        other = ("vllm_ci", "other.yaml", ("pytest z",), None)
        owner.restrict_to(
            frozenset({"vllm_ci:runs-plain"}),
            {other: (FakeStep(identity=other, step_id="vllm_ci:runs-plain"),)},
        )
        assert owner.candidates() == []
        assert owner.restricted_away == ["vllm_ci:elsewhere"]

    def test_an_unreadable_base_pipeline_changes_nothing(self, table):
        """The floor, and it matters: an empty set is "we could not look", not
        "no step exists". Treating the two alike would silently disable the
        whole add side on any base we failed to parse."""
        owner = RowKeys(
            {"vllm_ci"}, {"vllm_ci": 1.0}, steps={s: FakeStep() for s in ALL_STEPS}
        )
        owner.restrict_to(frozenset())
        assert "vllm_ci:elsewhere" in owner.candidates()

    def _read(self, table, query, *selected):
        return read_pr(
            table,
            result_for(*selected, paths=tuple(f.path for f in query.files)),
            query,
            unknown_names(query, UNION, {}),
            KNOWN,
            self.OWNER_WITH_STEPS,
        )

    def test_a_row_adds_a_step_the_map_never_selected(self, table):
        """`elsewhere` recorded `vllm/other.py`, and the map picked only
        `runs-plain`. The observation outranks the map's silence.

        On a CALL frame: since 2A the add side refuses import-time names, and
        `<module>` -- what this used to assert on -- is one."""
        reading = self._read(
            table, query_for("vllm/other.py", "elsewhere"), "vllm_ci:runs-plain"
        )
        assert "vllm_ci:elsewhere" in reading.added

    def test_an_import_time_name_alone_never_adds(self, table):
        """The 2A asymmetry, on one reading. `<module>` is in every (row, file)
        pair there is, so it says "this step imported the file" and cannot
        separate one row from another. The drop side still honours it, on
        purpose."""
        reading = self._read(
            table, query_for("vllm/other.py", "<module>"), "vllm_ci:runs-plain"
        )
        assert reading.added == []

    def test_a_step_already_selected_is_not_added_twice(self, table):
        reading = self._read(
            table, query_for("vllm/other.py", "<module>"), "vllm_ci:elsewhere"
        )
        assert reading.added == []

    def test_a_step_with_no_row_is_never_added(self, table):
        """The third arm. No row is not evidence of anything, so the record
        must stay quiet rather than add on a hunch. The subtractive twin of
        this lives in test_decide.py under nearly the same name."""
        owner = RowKeys(
            {"vllm_ci"}, {"vllm_ci": 1.0}, steps={"vllm_ci:never-recorded": object()}
        )
        reading = read_pr(
            table,
            result_for("vllm_ci:runs-plain"),
            query_for("vllm/mod.py", "plain"),
            {},
            KNOWN,
            owner,
        )
        assert reading.added == []

    def test_the_gate_is_counted_in_the_reason_histogram(self, table):
        """`row-adds-a-step-the-map-missed` is what says whether this half ran
        at all, and it was pinned by nothing. It counts adds AFTER the breadth
        gate, so a gated PR reads as "fired and found nothing" rather than
        "never ran"."""
        reading = self._read(
            table, query_for("vllm/other.py", "<module>"), "vllm_ci:runs-plain"
        )
        assert reading.reasons["row-adds-a-step-the-map-missed"] == len(reading.added)

    def test_the_two_halves_decide_independently(self, table):
        """The asymmetry, pinned on one reading. Same diff, same table: one
        step is dropped on an absence while another is added on a presence.
        Neither answer derives from the other, which is the point of splitting
        the authority: a single keep-or-drop verdict per selected step could
        not have produced the second."""
        reading = read_pr(
            table,
            result_for("vllm_ci:runs-plain", paths=("vllm/other.py",)),
            query_for("vllm/other.py", "elsewhere"),
            {},
            KNOWN,
            self.OWNER_WITH_STEPS,
        )
        assert reading.dropped == ["vllm_ci:runs-plain"]
        assert "vllm_ci:elsewhere" in reading.added


class TestPerReasonScoping:
    """One unanswerable file must not silence the whole PR.

    But narrowing is only safe on a path set that is COMPLETE for the step:
    `look_up` is anti-monotone in the query, so removing a file can only remove
    a fail-open or remove a matching name, and both turn a keep into a drop.
    These pin the two directions.
    """

    MIXED = Query(
        base="base",
        head="head",
        files=[
            FileQuery(
                path="vllm/mod.py",
                status=Attribution.ATTRIBUTED,
                head_names=frozenset({"plain"}),
            ),
            FileQuery(
                path="tests/test_thing.py",
                status=Attribution.ATTRIBUTED,
                head_names=frozenset({"test_thing"}),
                in_recorder_scope=False,
            ),
        ],
    )

    def test_an_unrelated_unanswerable_file_no_longer_blocks(self, table):
        # The whole point. `runs-method` does not execute `plain`, and the
        # tests/ file had nothing to do with why it was selected.
        reading = read(
            table,
            self.MIXED,
            "vllm_ci:runs-method",
            selected_paths={"vllm_ci:runs-method": [["vllm/mod.py"]]},
        )
        assert reading.dropped == ["vllm_ci:runs-method"]

    def test_the_unanswerable_file_still_blocks_its_own_steps(self, table):
        # Two gates would each catch this and the earlier one wins: the file's
        # names are in no row at all, so the unknown-code gate fires before the
        # table is consulted. Both are keeps; what matters is that scoping did
        # not release the step whose reason really was the tests/ file.
        reading = read(
            table,
            self.MIXED,
            "vllm_ci:runs-method",
            selected_paths={"vllm_ci:runs-method": [["tests/test_thing.py"]]},
        )
        assert reading.dropped == []
        assert reading.reasons["unknown-code-blocks-narrowing"] == 1

    def test_an_out_of_scope_file_alone_fails_the_query_open(self, table):
        query = Query(
            base="base",
            head="head",
            files=[
                FileQuery(
                    path="tests/test_thing.py",
                    status=Attribution.ATTRIBUTED,
                    in_recorder_scope=False,
                )
            ],
        )
        reading = read(
            table,
            query,
            "vllm_ci:runs-method",
            selected_paths={"vllm_ci:runs-method": [["tests/test_thing.py"]]},
        )
        assert reading.dropped == []
        assert reading.reasons["query-cannot-answer"] == 1

    def test_one_not_droppable_reason_holds_the_step(self, table):
        # Hardware tagging, run-all, preflight or always-run.
        # It stands on its own no matter what the rows say about the rest.
        reading = read(
            table,
            self.MIXED,
            "vllm_ci:runs-method",
            selected_paths={"vllm_ci:runs-method": [["vllm/mod.py"], None]},
        )
        assert reading.dropped == []
        assert reading.reasons["not droppable-reason"] == 1

    def test_no_attributed_file_is_a_keep(self, table):
        reading = read(
            table,
            self.MIXED,
            "vllm_ci:runs-method",
            selected_paths={"vllm_ci:runs-method": [[]]},
        )
        assert reading.dropped == []
        assert reading.reasons["no-attributed-file"] == 1

    def test_a_row_running_an_out_of_scope_change_still_keeps(self, table):
        """Scoping may narrow what you examine, never who may be doubted.

        The map cited `other.py` for this step, so scoping alone would examine
        only that and read the row's silence about it as a drop -- while the
        row demonstrably executes `plain` from `mod.py`, which the same diff
        changed. 221 drops in the benchmark had this shape.
        """
        both = Query(
            base="base",
            head="head",
            files=[
                FileQuery(
                    path="vllm/mod.py",
                    status=Attribution.ATTRIBUTED,
                    head_names=frozenset({"plain"}),
                ),
                FileQuery(
                    path="vllm/other.py",
                    status=Attribution.ATTRIBUTED,
                    head_names=frozenset({"plain"}),
                ),
            ],
        )
        reading = read(table, both, "vllm_ci:runs-plain", paths=("vllm/other.py",))
        assert reading.dropped == []
        assert reading.reasons["row-executes-a-changed-function"] == 1

    @pytest.mark.parametrize(
        "mode,kept",
        [(PhaseMode.OFF, True), (PhaseMode.CARVED, True), (PhaseMode.STRICT, False)],
    )
    def test_an_import_time_name_counts_as_use(self, table, mode, kept):
        """An import is use under OFF, and that reading is the expensive half
        of a measured trade.

        The stricter reading is that import-time frames run in every step that
        imports the file, so they separate nothing and cannot be positive
        evidence. True as far as it goes, and it caused half of the harmful
        drops when those were judged one at a time: a step that only imports a
        changed file can still break on it, and nearly every row records the
        most-touched file at import time alone, which made it permanently
        droppable.

        CARVED keeps that rescue for exactly this shape, a file whose changed
        names are ALL import-time, where no call evidence could ever exist.
        STRICT refuses it, which is why STRICT is a ceiling and not a rule: no
        row in any table can match, so the verdict is a constant.
        """
        module_only = Query(
            base="base",
            head="head",
            files=[
                FileQuery(
                    path="vllm/mod.py",
                    status=Attribution.ATTRIBUTED,
                    head_names=frozenset({"<module>"}),
                    import_time=frozenset({"<module>"}),
                ),
            ],
        )
        reading = read(table, module_only, "vllm_ci:runs-plain", mode=mode)
        if kept:
            assert reading.reasons["row-executes-a-changed-function"] == 1
            assert reading.dropped == []
        else:
            assert reading.dropped == ["vllm_ci:runs-plain"]
            assert reading.reasons["diff-named-no-callable-function"] == 1

    def test_a_crosscheck_without_attribution_cannot_refute_anything(self, table):
        """Absent attribution is an authority question, not a scope one.

        This used to fall back to the whole diff, described as "strictly more
        conservative than any subset" -- true of the scope and false of what it
        granted. On an input missing the key, every step became droppable,
        preflight-forced and always-run ones included.
        """
        reading = read(table, self.MIXED, "vllm_ci:runs-method", selected_paths={})
        assert reading.dropped == []
        assert reading.reasons["no-attribution"] == 1


class TestPhaseModes:
    """The three readings of "the row ran this", and that they stay distinct.

    The design hazard is CARVED collapsing onto OFF. A per-NAME carve-out does
    exactly that: `import_time_names` always yields `<module>`, so `<module>`
    is in `FileQuery.import_time` whenever it is in `names`, and a per-name
    rule could never deny the one name that matters. The carve-out is per FILE
    for that reason, and these tests are what hold it there.
    """

    @staticmethod
    def _mixed() -> Query:
        """A file that changed a real function AND its module body.

        The common shape, not a corner: `<module>` owns the `def` line, so it
        joins the changed set whenever a signature moves. `runs-method`
        recorded `<module>` for mod.py and never `plain`, so it is the row that
        separates "imported the file" from "ran the change".
        """
        return query_for(
            "vllm/mod.py", "<module>", "plain", import_time=frozenset({"<module>"})
        )

    @pytest.mark.parametrize(
        "mode,dropped",
        [(PhaseMode.OFF, False), (PhaseMode.CARVED, True), (PhaseMode.STRICT, True)],
    )
    def test_a_file_that_changed_a_function_loses_its_import_rescue(
        self, table, mode, dropped
    ):
        """The arm that pays for itself. Under OFF the `<module>` entry keeps a
        step that only ever imported the file; once the file changed a real
        function, CARVED stops accepting that."""
        reading = read(table, self._mixed(), "vllm_ci:runs-method", mode=mode)
        assert (reading.dropped == ["vllm_ci:runs-method"]) is dropped

    def test_both_predicate_sites_move_together(self, table):
        """The trap this whole design exists to prevent.

        `look_up` re-makes the keep check's match further down. Swap only the
        check and `look_up` keeps the step anyway; swap only `look_up` and the
        check never reaches it. Both halves read as "the mode buys nothing", so
        assert the drop AND the vanished reason: the first fails if `look_up`
        was missed, the second if the check was.
        """
        reading = read(
            table, self._mixed(), "vllm_ci:runs-method", mode=PhaseMode.CARVED
        )
        assert reading.dropped == ["vllm_ci:runs-method"]
        assert "row-executes-a-changed-function" not in reading.reasons

    def test_a_row_that_ran_the_function_keeps_at_every_mode(self, table):
        """The floor. A mode may only withdraw evidence that never
        discriminated; real call evidence has to survive all three."""
        for mode in PhaseMode:
            reading = read(table, self._mixed(), "vllm_ci:runs-plain", mode=mode)
            assert reading.dropped == [], mode
            assert reading.reasons["row-executes-a-changed-function"] == 1, mode


class TestRestrict:
    def test_a_rename_matches_on_either_side(self):
        q = Query(
            base="b",
            head="h",
            files=[
                FileQuery(
                    path="vllm/new.py",
                    old_path="vllm/old.py",
                    status=Attribution.ATTRIBUTED,
                )
            ],
        )
        # The map sees both sides of a rename; the diff yields one record under
        # the head path, so attribution by the old path must still find it.
        assert len(q.restrict({"vllm/old.py"}).files) == 1
        assert len(q.restrict({"vllm/new.py"}).files) == 1
        assert q.restrict({"vllm/other.py"}).files == []

    def test_marks_set_after_restriction_are_still_visible(self):
        from ci_selector.coverage.changed_funcs import mark_unfaithful

        q = Query(
            base="b",
            head="h",
            files=[FileQuery(path="vllm/mod.py", status=Attribution.ATTRIBUTED)],
        )
        narrowed = q.restrict({"vllm/mod.py"})
        mark_unfaithful(q, {"vllm/mod.py"})
        # Shared objects, not copies: the unfaithful flag is what keeps the
        # AST-rewriting kernel files from reading as real absences.
        assert narrowed.files[0].unfaithful and narrowed.fail_open


class TestReadings:
    def test_a_step_running_the_change_is_kept_and_others_drop(self, table):
        reading = read(table, query_for("vllm/mod.py", "plain"))
        assert reading.kept == ["vllm_ci:runs-plain"]
        assert sorted(reading.dropped) == ["vllm_ci:elsewhere", "vllm_ci:runs-method"]

    def test_a_mirror_is_never_cleared_by_its_parents_row(self, table):
        reading = read(
            table, query_for("vllm/mod.py", "plain"), "vllm_ci:runs-method:amd"
        )
        assert reading.dropped == []
        assert reading.reasons["no-row"] == 1


class TestAbsenceOfEvidence:
    """A function missing from EVERY row is no data at all.

    Missing from one step's row is evidence about that step. Missing everywhere
    is a gap in the recordings, and the design forbids narrowing on it. This is
    not a bias correction, so it binds both ends of the bracket.
    """

    def test_a_name_no_row_has_ever_seen_falls_back_to_the_file(self, table):
        reading = read(table, query_for("vllm/mod.py", "never_recorded"))
        # Steps that run the file keep, because the unknown code could be
        # reached from what they do run. The step that never touches it drops.
        assert reading.dropped == ["vllm_ci:elsewhere"]
        assert reading.reasons["file-projection-keeps"] == 2

    def test_a_name_in_a_file_no_row_has_seen_stops_everything(self, table):
        reading = read(table, query_for("vllm/newfile.py", "anything"))
        assert reading.dropped == []
        assert reading.reasons["unknown-code-blocks-narrowing"] == 3


class TestBracket:
    """The measurement bias, isolated: a name the table only knows because it
    was recorded after the PR merged."""

    def test_new_at_base_is_the_only_difference_between_the_ends(self, table):
        query = query_for("vllm/mod.py", "plain")
        optimistic = read(table, query)
        pessimistic = read(table, query, fresh={"vllm/mod.py": frozenset({"plain"})})

        # Straight read: nobody but runs-plain ran it, so the rest go.
        assert sorted(optimistic.dropped) == [
            "vllm_ci:elsewhere",
            "vllm_ci:runs-method",
        ]
        # Honest read: the function did not exist at the base, so it is unknown
        # and steps running its file keep.
        assert pessimistic.dropped == ["vllm_ci:elsewhere"]
        assert len(pessimistic.dropped) <= len(optimistic.dropped)


class TestSafety:
    def test_dropping_a_step_that_actually_failed_is_recorded(self, table):
        # The number that outranks every ratio in the report.
        reading = read(
            table,
            query_for("vllm/mod.py", "plain"),
            "vllm_ci:elsewhere",
            failed_ran={"elsewhere-job": "FAILURE"},
            matched_slugs={"vllm_ci:elsewhere": ["elsewhere-job"]},
        )
        assert reading.dropped_and_failed == ["vllm_ci:elsewhere"]

    def test_an_unanswerable_file_drops_nothing(self, table):
        reading = read(
            table,
            query_for("vllm/mod.py", "plain", in_recorder_scope=False),
            "vllm_ci:runs-method",
            "vllm_ci:elsewhere",
        )
        assert reading.dropped == []


class TestTheBreadthGate:
    """A name nearly every row holds is not evidence about any of them.

    `Row.contains` is a membership test, so 194 of 196 rows reads exactly like
    1 of 196. `<module>` sits in every (row, file) pair there is, which made the
    add side assert only "the step imports the changed file", measured at over
    a thousand steps added and none dropped against a narrower code map.

    Only this side is gated. On the drop side the same breadth argues the other
    way, on purpose.
    """

    # Enough rows for share to mean something. `tmp_repo` writes only mod.py and
    # other.py, so every pair has to name one of those.
    # `plain` is a CALL frame, so the add side will look at it; `<module>` is
    # refused on phase before breadth is consulted, which is a different gate.
    WIDE = {f"row{i}": [("mod.py", "plain")] for i in range(24)}
    WIDE["narrow"] = [("mod.py", "plain"), ("mod.py", "Holder.method")]

    @pytest.fixture
    def wide_table(self, tmp_path: Path, tmp_repo: Repo):
        return make_table(tmp_path, tmp_repo, self.WIDE)

    @staticmethod
    def _owner(keys):
        return RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            steps={f"vllm_ci:{k}": FakeStep() for k in keys},
        )

    def _read(self, table, keys, query, *selected):
        return read_pr(
            table,
            result_for(*selected, paths=tuple(f.path for f in query.files)),
            query,
            unknown_names(query, UNION, {}),
            KNOWN,
            self._owner(keys),
        )

    def test_a_name_nearly_every_row_holds_does_not_authorize_an_add(self, wide_table):
        """`<module>` is in all 25 rows. Every one of them "contains" the
        changed name, which is exactly why none of them may be added on it."""
        reading = self._read(
            wide_table,
            self.WIDE,
            query_for("vllm/mod.py", "plain"),
            "vllm_ci:row0",
        )
        assert reading.added == []

    def test_a_name_one_row_holds_still_authorizes_an_add(self, wide_table):
        """The gate removes evidence that separates nothing, not the half. One
        row ran `plain`; that observation still outranks the map's silence."""
        reading = self._read(
            wide_table,
            self.WIDE,
            query_for("vllm/mod.py", "Holder.method"),
            "vllm_ci:row0",
        )
        assert "vllm_ci:narrow" in reading.added

    def test_the_gate_stands_down_on_a_table_too_small_to_measure(
        self, tmp_path: Path, tmp_repo: Repo
    ):
        """On three rows every pair is 33%, 67% or 100%, so a share threshold
        would be reading noise. Below the floor it behaves as it always did:
        fail-open, which is the safe direction for an add."""
        keys = {f"row{i}": [("mod.py", "plain")] for i in range(3)}
        small = make_table(tmp_path, tmp_repo, keys)
        assert len(small) < MIN_ROWS_FOR_BREADTH
        reading = self._read(
            small, keys, query_for("vllm/mod.py", "plain"), "vllm_ci:row0"
        )
        assert "vllm_ci:row1" in reading.added


class TestProxyEvidence:
    """Wrapper stand-ins for a csrc change: the drop side weighs them, the
    add side ignores them, and an unrecorded name keeps the step."""

    def _proxy_query(self, *names, status=Attribution.ATTRIBUTED):
        return Query(
            base="base",
            head="head",
            files=[
                FileQuery(
                    path="vllm/mod.py",
                    status=status,
                    head_names=frozenset(names),
                    proxy=True,
                )
            ],
        )

    def test_the_positive_check_reads_proxy_wrappers(self, table):
        reading = read(table, self._proxy_query("plain"), "vllm_ci:runs-plain")
        assert "vllm_ci:runs-plain" in reading.kept
        assert reading.reasons["row-executes-a-changed-function"] == 1

    def test_a_silent_row_drops_on_proxy_evidence(self, table):
        reading = read(table, self._proxy_query("plain"), "vllm_ci:elsewhere")
        assert "vllm_ci:elsewhere" in reading.dropped
        assert reading.reasons["proxy-evidence-consulted"] == 1
        assert reading.reasons["proxy-evidence-drop"] == 1

    def test_an_unrecorded_proxy_name_fails_open(self, table):
        reading = read(
            table,
            self._proxy_query("ghost_wrapper", status=Attribution.FAILED),
            "vllm_ci:elsewhere",
        )
        assert "vllm_ci:elsewhere" in reading.kept
        assert not reading.dropped
        assert reading.reasons["query-cannot-answer"] == 1

    def test_a_proxy_never_adds(self, table):
        keys = RowKeys(
            {"vllm_ci"}, {"vllm_ci": 1.0}, steps={s: FakeStep() for s in ALL_STEPS}
        )

        def run(query):
            return read_pr(
                table,
                result_for("vllm_ci:elsewhere", paths=("vllm/mod.py",)),
                query,
                unknown_names(query, UNION, {}),
                KNOWN,
                keys,
            )

        control = run(query_for("vllm/mod.py", "plain"))
        assert "vllm_ci:runs-plain" in control.added  # the detection floor
        proxied = run(self._proxy_query("plain"))
        assert "vllm_ci:runs-plain" not in proxied.added


class TestBehaviourPreserving:
    """A step the map picked only for files whose change the code cannot see
    (annotations, layout, line endings) has nothing to test."""

    def test_a_step_picked_only_for_inert_files_drops(self, table):
        query = Query(base="base", head="head", files=[], inert=["vllm/mod.py"])
        reading = read(table, query, "vllm_ci:runs-plain", paths=("vllm/mod.py",))
        assert reading.dropped == ["vllm_ci:runs-plain"]
        assert reading.reasons["only-behaviour-preserving-changes"] == 1

    def test_a_real_change_beside_an_inert_file_keeps_it(self, table):
        query = query_for("vllm/other.py", "elsewhere")
        query.inert.append("vllm/mod.py")
        reading = read(
            table,
            query,
            "vllm_ci:elsewhere",
            paths=("vllm/mod.py", "vllm/other.py"),
        )
        assert "vllm_ci:elsewhere" in reading.kept
        assert not reading.reasons["only-behaviour-preserving-changes"]


class TestRecorderScope:
    """tests/ is recorded before the selector reads it. A changed file outside
    the recorder scope adds nothing, even when rows hold its names."""

    def test_an_out_of_scope_file_never_adds(self, tmp_path: Path, tmp_repo: Repo):
        from ci_selector.coverage.table import load
        from ci_selector.scripts.build import merge_build, write_table

        from .helpers import Build, process_file

        tmp_repo.write("tests/utils.py", "def helper():\n    return 1\n")
        build = Build(tmp_path / "sweep" / "b", "1", tmp_repo.commit("helper"))
        process_file(
            build.job("j0", step_key="runs-helper") / "fn.a.txt",
            [("mod.py", "plain")],
            tests=[("utils.py", "helper")],
        )
        process_file(
            build.job("j1", step_key="quiet") / "fn.a.txt",
            [("other.py", "elsewhere")],
        )
        out = tmp_path / "table.json"
        write_table(merge_build(build.finish(), tmp_repo.root), out)
        rows = load(out)
        assert rows.row("runs-helper").contains_call("tests/utils.py", "helper")
        keys = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            steps={"vllm_ci:runs-helper": FakeStep(), "vllm_ci:quiet": FakeStep()},
        )

        def added(in_scope):
            query = query_for("tests/utils.py", "helper", in_recorder_scope=in_scope)
            reading = read_pr(
                rows,
                result_for("vllm_ci:quiet", paths=("tests/utils.py",)),
                query,
                unknown_names(query, {"tests/utils.py": frozenset({"helper"})}, {}),
                KNOWN,
                keys,
            )
            return reading.added

        assert "vllm_ci:runs-helper" in added(True), "the detection floor"
        assert added(False) == []


class TestPlatformBranches:
    """A file whose changes all sit in another family's platform branch
    neither keeps nor adds a step, and a step picked only for it drops."""

    def test_a_cuda_step_drops_an_xpu_only_change(self, table):
        from dataclasses import replace

        query = query_for("vllm/mod.py", "plain")
        query.files[0] = replace(query.files[0], platform=frozenset({"xpu"}))
        keys = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            steps={
                "vllm_ci:runs-plain": FakeStep(),
                "vllm_ci:xpu-plain": FakeStep(),
            },
        )
        keys.steps["vllm_ci:runs-plain"].device = "h200"
        keys.steps["vllm_ci:runs-plain"].mirror_hw = ""
        reading = read_pr(
            table,
            result_for("vllm_ci:runs-plain", paths=("vllm/mod.py",)),
            query,
            unknown_names(query, UNION, {}),
            KNOWN,
            keys,
        )
        assert reading.dropped == ["vllm_ci:runs-plain"]
        assert reading.reasons["changed-code-runs-on-another-platform"] == 1

    def test_a_step_that_ran_a_platform_patching_test_keeps(self, table):
        """vllm#51274's test sets `is_rocm` true on a CUDA job, so a ROCm-only
        change runs there. A step whose row ran the changed file and a test
        listed for it keeps it; one that ran no such test does not."""
        from dataclasses import replace

        query = query_for("vllm/mod.py", "plain")
        query.files[0] = replace(
            query.files[0],
            platform=frozenset({"amd"}),
            platform_guards=frozenset({"is_rocm"}),
        )
        keys = RowKeys(
            {"vllm_ci"},
            {"vllm_ci": 1.0},
            steps={"vllm_ci:runs-plain": FakeStep()},
        )
        keys.steps["vllm_ci:runs-plain"].device = "h200"
        keys.steps["vllm_ci:runs-plain"].mirror_hw = ""

        def read(mockers):
            return read_pr(
                table,
                result_for("vllm_ci:runs-plain", paths=("vllm/mod.py",)),
                query,
                unknown_names(query, UNION, {}),
                KNOWN,
                keys,
                platform_mockers=mockers,
            )

        # the fixture row holds no tests/ path, so the changed file stands in
        assert read({}).dropped == ["vllm_ci:runs-plain"]
        assert read({"vllm/mod.py": frozenset({"tests/elsewhere.py"})}).dropped == [
            "vllm_ci:runs-plain"
        ]
        kept = read({"vllm/mod.py": frozenset({"vllm/mod.py"})})
        assert kept.dropped == [] and kept.executes == ["vllm_ci:runs-plain"]


class TestTestsRecordingAge:
    """A row recorded before the recorder wrote tests/ cannot speak for a
    changed tests/ file; one recorded after can."""

    def _table(self, tmp_path, tmp_repo, new: bool, with_tests: bool = True):
        from ci_selector.coverage.table import load
        from ci_selector.scripts.build import merge_build, write_table

        from .helpers import Build, process_file

        tmp_repo.write("tests/utils.py", "def helper():\n    return 1\n\n\ndef other():\n    return 2\n")
        build = Build(tmp_path / "sweep" / "b", "1", tmp_repo.commit("helper"))
        # The recorder that writes tests/ also writes `#pkg` lines; an old one
        # writes neither.
        process_file(
            build.job("j0", step_key="runs-plain") / "fn.a.txt",
            [("mod.py", "plain")],
            tests=[("utils.py", "other")] if new and with_tests else None,
            packages=["torch"] if new else None,
        )
        out = tmp_path / "table.json"
        write_table(merge_build(build.finish(), tmp_repo.root), out)
        return load(out)

    def _read(self, table):
        query = query_for("tests/utils.py", "helper")
        return read_pr(
            table,
            result_for("vllm_ci:runs-plain", paths=("tests/utils.py",)),
            query,
            unknown_names(query, {"tests/utils.py": frozenset({"helper", "other"})}, {}),
            KNOWN | {"tests/utils.py"},
            OWNER,
        )

    def test_an_old_row_keeps(self, tmp_path, tmp_repo):
        reading = self._read(self._table(tmp_path, tmp_repo, new=False))
        assert reading.kept == ["vllm_ci:runs-plain"]
        assert reading.reasons["row-predates-tests-recording"] == 1

    def test_a_new_row_that_never_ran_the_helper_drops(self, tmp_path, tmp_repo):
        reading = self._read(self._table(tmp_path, tmp_repo, new=True))
        assert reading.dropped == ["vllm_ci:runs-plain"]

    def test_a_new_row_that_entered_no_tests_file_drops(self, tmp_path, tmp_repo):
        # A step that runs only scripts (examples, lm-eval) records no tests/
        # path at all. That is evidence, not an old recording.
        reading = self._read(self._table(tmp_path, tmp_repo, new=True, with_tests=False))
        assert reading.dropped == ["vllm_ci:runs-plain"]
        assert not reading.reasons["row-predates-tests-recording"]


class TestDeferredToTheKernelRecord:
    """A step selected for a csrc file and a Python file. This record cannot
    weigh the csrc file and the kernel record cannot weigh the Python one, so
    each held the step for the other. With the csrc file deferred, this
    record weighs the rest and hands over the steps it clears (`cleared`),
    still kept: the drop is the kernel record's."""

    KERNEL = "csrc/k.cu"

    def _read(self, table, query, step, files, paths, deferred):
        sel = Selection(
            selected={step: ["r"] * len(files)},
            selected_paths={step: paths},
            selected_files={step: files},
        )
        return read_pr(
            table,
            sel,
            query,
            unknown_names(query, UNION, {}),
            KNOWN,
            OWNER,
            deferred=frozenset(deferred),
        )

    def _query(self, *extra: FileQuery) -> Query:
        q = query_for("vllm/mod.py", "plain")
        q.files.append(
            FileQuery(
                path=self.KERNEL, status=Attribution.ATTRIBUTED, head_names=frozenset()
            )
        )
        q.files.extend(extra)
        return q

    def test_a_deferred_csrc_reason_no_longer_holds_the_step(self, table):
        args = (
            table,
            self._query(),
            "vllm_ci:elsewhere",
            ["vllm/mod.py", self.KERNEL],
            [["vllm/mod.py"], None],
        )
        before = self._read(*args, deferred=())
        assert before.kept == ["vllm_ci:elsewhere"] and before.cleared == []
        assert before.reasons["not droppable-reason"] == 1
        after = self._read(*args, deferred={self.KERNEL})
        assert after.kept == ["vllm_ci:elsewhere"] and after.dropped == []
        assert after.cleared == ["vllm_ci:elsewhere"]
        assert after.reasons["cleared-pending-kernel-record"] == 1

    def test_a_row_running_the_python_change_is_not_cleared(self, table):
        r = self._read(
            table,
            self._query(),
            "vllm_ci:runs-plain",
            ["vllm/mod.py", self.KERNEL],
            [["vllm/mod.py"], None],
            deferred={self.KERNEL},
        )
        assert r.cleared == [] and r.executes == ["vllm_ci:runs-plain"]

    def test_a_reason_about_a_file_not_deferred_still_holds(self, table):
        r = self._read(
            table,
            self._query(),
            "vllm_ci:elsewhere",
            ["vllm/mod.py", self.KERNEL, "docker/Dockerfile"],
            [["vllm/mod.py"], None, None],
            deferred={self.KERNEL},
        )
        assert r.cleared == []

    def test_stand_ins_for_a_deferred_file_are_set_aside(self, table):
        """An op-wrapper stand-in answers for the csrc file, coarsely: every op
        the file binds. The kernel record answers for it per kernel, so once
        the file is deferred the stand-in no longer keeps the step."""
        stand_in = FileQuery(
            path="vllm/other.py",
            status=Attribution.ATTRIBUTED,
            head_names=frozenset({"elsewhere"}),
            proxy=True,
        )
        args = (
            table,
            self._query(stand_in),
            "vllm_ci:elsewhere",
            ["vllm/mod.py", self.KERNEL],
            [["vllm/mod.py"], ["vllm/other.py"]],
        )
        before = self._read(*args, deferred=())
        assert before.executes_by_proxy == ["vllm_ci:elsewhere"]
        after = self._read(*args, deferred={self.KERNEL})
        assert after.cleared == ["vllm_ci:elsewhere"]
        # another csrc file, not deferred, may own the stand-in: it stays
        other = self._query(stand_in)
        other.files.append(
            FileQuery(
                path="csrc/other.cu",
                status=Attribution.ATTRIBUTED,
                head_names=frozenset(),
            )
        )
        partial = self._read(
            table,
            other,
            "vllm_ci:elsewhere",
            ["vllm/mod.py", self.KERNEL],
            [["vllm/mod.py"], ["vllm/other.py"]],
            deferred={self.KERNEL},
        )
        assert partial.cleared == []


class TestMirrorTwinAdditiveFallback:
    """When a step is missing from the recording sweep (`row is None`), positive
    execution evidence from its recorded mirror twin recovers it on shared
    (non-exclusive, non-foreign) Python code. Strictly ADD-only."""

    @staticmethod
    def _steps_and_keys(parent_has_row: bool = False):
        from types import SimpleNamespace

        parent = SimpleNamespace(
            step_id="vllm_ci:pcp",
            device="b200-k8s",
            mirror_hw=None,
            mirror_of=None,
            manual_only=False,
        )
        mirror = SimpleNamespace(
            step_id="vllm_ci:pcp:amd",
            device="mi355_4",
            mirror_hw="amd",
            mirror_of="vllm_ci:pcp",
            manual_only=False,
        )
        spellings = {"vllm_ci:pcp": "pcp", "vllm_ci:pcp:amd": "amd-pcp"}
        steps = {"vllm_ci:pcp": parent, "vllm_ci:pcp:amd": mirror}
        return RowKeys({"vllm_ci"}, {"vllm_ci": 1.0}, spellings=spellings, steps=steps)

    @staticmethod
    def _table(tmp_path, tmp_repo, rows_map):
        jobs = dict(rows_map)
        # Extra dummy rows so table.discriminates() passes (<95% of rows).
        for i in range(4):
            jobs[f"other-{i}"] = [("unrelated.py", "u")]
        return make_table(tmp_path, tmp_repo, jobs)

    def test_unrecorded_parent_is_added_when_mirror_ran_shared_function(
        self, tmp_path, tmp_repo
    ):
        table = self._table(
            tmp_path,
            tmp_repo,
            {"amd-pcp": [("mod.py", "plain")]},
        )
        keys = self._steps_and_keys()
        q = query_for("vllm/mod.py", "plain")
        sel = Selection()
        reading = read_pr(
            table,
            sel,
            q,
            {},
            frozenset({"vllm/mod.py"}),
            keys,
        )
        assert "vllm_ci:pcp:amd" in reading.added
        assert "vllm_ci:pcp" in reading.added
        assert reading.reasons["mirror-row-adds-unrecorded-step"] == 1

    def test_unrecorded_parent_not_added_for_amd_exclusive_file(
        self, tmp_path, tmp_repo
    ):
        tmp_repo.write("vllm/platforms/rocm.py", "def rocm_only():\n    return 1\n")
        tmp_repo.commit("add rocm")
        table = self._table(
            tmp_path,
            tmp_repo,
            {"amd-pcp": [("platforms/rocm.py", "rocm_only")]},
        )
        keys = self._steps_and_keys()
        q = query_for("vllm/platforms/rocm.py", "rocm_only")
        reading = read_pr(
            table,
            Selection(),
            q,
            {},
            frozenset({"vllm/platforms/rocm.py"}),
            keys,
        )
        assert "vllm_ci:pcp:amd" in reading.added
        assert "vllm_ci:pcp" not in reading.added
        assert reading.reasons["mirror-row-adds-unrecorded-step"] == 0

    def test_recorded_parent_uses_its_own_row_not_mirror(self, tmp_path, tmp_repo):
        table = self._table(
            tmp_path,
            tmp_repo,
            {
                "pcp": [("other.py", "elsewhere")],
                "amd-pcp": [("mod.py", "plain")],
            },
        )
        keys = self._steps_and_keys()
        q = query_for("vllm/mod.py", "plain")
        reading = read_pr(
            table,
            Selection(),
            q,
            {},
            frozenset({"vllm/mod.py", "vllm/other.py"}),
            keys,
        )
        assert "vllm_ci:pcp:amd" in reading.added
        assert "vllm_ci:pcp" not in reading.added
        assert reading.reasons["mirror-row-adds-unrecorded-step"] == 0

    def test_mirror_row_never_drops_unrecorded_parent(self, tmp_path, tmp_repo):
        table = self._table(
            tmp_path,
            tmp_repo,
            {"amd-pcp": [("other.py", "elsewhere")]},
        )
        keys = self._steps_and_keys()
        q = query_for("vllm/mod.py", "plain")
        sel = Selection(
            selected={"vllm_ci:pcp": ["graph"]},
            selected_paths={"vllm_ci:pcp": [["vllm/mod.py"]]},
            selected_files={"vllm_ci:pcp": ["vllm/mod.py"]},
        )
        reading = read_pr(
            table,
            sel,
            q,
            {},
            frozenset({"vllm/mod.py", "vllm/other.py"}),
            keys,
        )
        assert reading.dropped == []
        assert reading.kept == ["vllm_ci:pcp"]

    def test_twin_row_keys_survive_restrict_to_when_mirror_absent_at_base(
        self, tmp_path, tmp_repo
    ):
        from types import SimpleNamespace

        parent = SimpleNamespace(
            step_id="vllm_ci:pcp",
            buildkite_key="pcp",
            label="pcp",
            device="b200-k8s",
            mirror_hw=None,
            mirror_of=None,
            manual_only=False,
            identity=("vllm_ci", "a.yaml", ("pytest a.py",), None, "b200-k8s"),
        )
        mirror = SimpleNamespace(
            step_id="vllm_ci:pcp-amd:amd",
            buildkite_key="amd-pcp",
            label="amd-pcp",
            device="mi355_4",
            mirror_hw="amd",
            mirror_of="vllm_ci:pcp",
            manual_only=False,
            identity=("vllm_ci", "a.yaml", ("pytest a.py",), "amd", "mi355_4"),
        )
        pdata = SimpleNamespace(
            config=SimpleNamespace(name="vllm_ci"),
            steps=[parent, mirror],
        )
        table = self._table(
            tmp_path,
            tmp_repo,
            {"amd-pcp": [("mod.py", "plain")]},
        )
        keys = RowKeys.resolve_from_pipelines(set(table._rows), [pdata])
        # Base only has the parent step (mirror added later at table commit).
        keys.restrict_to(frozenset({"vllm_ci:pcp"}))
        assert keys.twin_keys_for("vllm_ci:pcp") == ["amd-pcp"]
        reading = read_pr(
            table,
            Selection(),
            query_for("vllm/mod.py", "plain"),
            {},
            frozenset({"vllm/mod.py"}),
            keys,
        )
        assert reading.added == ["vllm_ci:pcp"]
        assert reading.reasons["mirror-row-adds-unrecorded-step"] == 1

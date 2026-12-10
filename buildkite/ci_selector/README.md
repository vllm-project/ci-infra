# ci-selector

Works out which vLLM CI jobs a diff needs to run. It derives the answer from the source tree and the Buildkite config, then checks that against a record of what each CI step actually executed.

It picks the jobs for every vLLM pull request build. **New here, or wondering why your PR ran what it ran? Start with [HOW_IT_WORKS.md](HOW_IT_WORKS.md).** The rest of this file is for working on the selector itself.

## How it works

**The code map** reads the repo and the CI config (import graph, registries, step targets, container-build DAG) and works out which steps a diff could affect. When it cannot work something out it selects more, never less.

**The coverage record** is a table of what each step actually ran on real CI builds, one row per step, produced by an instrumented build. The recorder that produces it is `recorders/fnrec/`, loaded into every Python process of a step when the build has `VLLM_CI_FNREC=1`; `scripts/` turns a build's recordings into the table.

**The kernel record** is the same idea for `csrc/`, where no Python frame exists: a table of the GPU kernels each step launched (CUPTI on NVIDIA or [ROCProfiler SDK on AMD](recorders/kernrec/ROCM.md)) joined to a map of which csrc file each kernel was compiled from (read off the image build's objects). `recorders/kernrec/` collects the tables; vLLM's image builds produce the maps.

**The library record** answers for a dependency bump, where the changed file is a version pin: the same recorder also writes, per step, which functions of a few watched libraries (flashinfer, DeepGEMM, flash-attn, Triton; `coverage/libraries.py`) code outside them called at runtime. A diff that only moves such a pin runs the steps that called the library instead of every step on its image. It only drops, only steps selected for such pins alone, and a row recorded before the library was watched keeps its step. Torch is not watched: a torch bump runs everything.

Neither is a stage of the other. `decide.py` reads all of them, per changed file:

| for file F and step S | decides |
| --- | --- |
| S has a row, and it shows S ran F (a function, or a kernel compiled from F) | **select**, and the map gets no vote |
| S has a row, and it shows S ran none of F | **drop**, if every gate agrees |
| S has no row, or F is outside what the record can see | **the map decides** |

A changed `.cu` votes with the kernels its diff touched, not the whole file: `coverage/changed_kernels.py` reads both sides of the file, finds the definition each changed line falls in (a `__global__`, a `__device__` helper and the kernels reaching it, a host launcher and the kernels it launches, a constant and the functions using it) and joins the names back to the map's symbols. Anything it cannot name falls back to the whole file. `CI_SELECTOR_KERNEL_ATTRIBUTION=file` restores the whole-file reading for measurement.

Selecting takes one observation and carries no gate. Dropping carries all of them. For the kernel record the gates are: the row is healthy (every job passed, every shard reported, clean native traces, no dropped records), the file is clearable (compiled into kernels and into no host-only object, so a header `torch_bindings.cpp` includes may select but never drop), the step was selected for nothing but files the record can clear, and the table and map come from the same commit.

## In CI

The pipeline generator calls the selector on every PR, branch and main build (a main build diffs against its parent commit) (`buildkite/pipeline_generator/selector_gate.py`), loading the Python function record (`fnrec`), the CUDA kernel record (`latest.json`), and the ROCm kernel record (`latest.rocm.json`, non-fatal if absent). The selector's step keys decide which jobs run, image builds and other prerequisites included; every other job is deferred into the build's **Run more jobs** input step. Release branches, nightly, AITER nightly and run-all builds (which includes the scheduled full CI runs), and builds that name their own steps (`VLLM_CI_ONLY_STEP_KEYS`) keep the generator's own rules, and so does any build where the selector fails, times out, or names a step the generator does not know.

`VLLM_CI_SELECTOR` overrides it for one build: `shadow` runs the selector and records its decision without applying it (also capping AMD to shadow), `off` skips it.

`VLLM_CI_SELECTOR_AMD` governs AMD steps (native and `amd-` mirrors): `shadow` (the default) loads the ROCm kernel record and logs the selector's AMD picks in `ci_selector_decision.json` (`selector_amd_keys`, `selector_amd_left_to_todays_rules`) while AMD keeps the `source_file_dependencies` rules; `on` lets the selector choose AMD steps too, while preserving fail-open guardrails for `amd_run_all_patterns`, ROCm stack files (`docker/Dockerfile.rocm_base`, `tools/vllm-rocm/therock_wheels.py`), and AMD native runtime scripts; `off` leaves AMD on today's rules.

Each build it runs on uploads `.buildkite/ci_selector_decision.json` as an artifact of the bootstrap job: the keys today's rules would have run (`legacy_keys`), the selector's (`selector_keys`), what was scheduled (`scheduled_keys`), the recordings and ci-infra commit it decided with, any fallback, and `explain`, which gives per step the map's reasons and what each record did (`kept`, `dropped-by-coverage`, `dropped-by-kernels`, `added-by-coverage`, ...). `ci-select --explain FILE` writes the same `explain` locally.

## Setup

Needs a local vLLM checkout to analyze against.

```bash
uv sync
source .venv/bin/activate
```

Both coverage records are fetched the same way, into `coverage-data/`:

```bash
ci-fetch-function-record        # the Python record
ci-fetch-kernel-record          # the kernel record, which answers for csrc/
```

Each follows its own `latest.json` in the public `vllm-ci-selector` bucket, validates what it downloaded, and only then replaces what is on disk.

Override the locations with `--table` or `$CI_SELECTOR_TABLE`, and `--kernel-table` / `--kernel-symbol-map` or `$CI_SELECTOR_KERNEL_TABLE` / `$CI_SELECTOR_KERNEL_SYMBOL_MAP`. With no Python table named or on disk, `ci-select` downloads the latest itself and parses it once. A named table that is missing or unreadable leaves the selector on the code map alone, and it says so on stderr; without the kernel record csrc files do the same, which today means every step on the CUDA image.

## Commands

```bash
# Both inputs. This is the answer CI would use.
ci-select --repo /path/to/vllm --diff origin/main...HEAD

# What the code alone says, for comparison and debugging.
ci-select codemap --repo /path/to/vllm --diff origin/main...HEAD
```

A two-ended range is required. `origin/main...HEAD` is the PR's merge-base diff, which is what CI sees. Output is JSON: the steps to run, why each was selected, and any run-all fallbacks.

### Step keys for CI

`--emit-keys` prints the selection as the key list Buildkite consumes, spelled the way the pipeline generator spells it.

```bash
ci-select --repo /path/to/vllm --diff origin/main...HEAD --emit-keys
```

For a vLLM pull request, `ci-select pr` prints what the selector would run next to today's rules, as a PR comment; `--post` puts it on the PR, editing its own earlier comment instead of adding a new one. It fetches the latest published records first (`--no-fetch` to use what is in `coverage-data/`). Shadow only: it changes nothing about what CI runs.

```bash
ci-select pr 55755 --repo /path/to/vllm          # print the comment
ci-select pr 55755 --repo /path/to/vllm --post   # post or update it on the PR
ci-select pr 55755 --repo /path/to/vllm --results --post --json-out ledger.jsonl
```

`--results`, once the PR's CI has run, adds every failed job and whether the selector would have run it. A failed job it would skip is checked against main's statuses near the commit the PR branched from, stopping before the PR's own merge, so a failure main already had reads as pre-existing rather than as a miss. GitHub statuses only; no Buildkite token. `--json-out` appends one line per run for tallying a trial across PRs.

### Crosscheck

Replays real PRs and compares our selection against what CI actually ran, and what failed. Needs `gh`.

```bash
ci-validate crosscheck --repo /path/to/vllm --prs 50378 47189
```

Each line reads CI ran / code map alone / records + code map, and `kern +a/-d` is the kernel record's share. `--kernel-table` and `--kernel-symbol-map` point it at a specific pair; `CI_SELECTOR_KERNEL_UNMATCHED_DROPS=1` lets a table and map from different commits drop steps, which is for measuring against older data and never for production.

Run it after any change to selection. It exits 1 on a problem, and also when it finds nothing at all, because a detector that has stopped detecting looks like a clean result from the outside. Anything checkable from a plain checkout is a drift-marked test instead, see Tests below.

### Leak replay

`test-selection/selection-leaks.json` at the repository root is the curated corpus of confirmed selection leaks: jobs that did not run on a pull request and then failed on main because of it. Replaying it asks the recall question crosscheck cannot: would we have reached the job that broke?

```bash
ci-validate leaks --repo /path/to/vllm
```

Each leaked job scores as `selected` (in the emitted selection, so it runs), `optional reached` (a rule reached it, but the step is optional and the emitter leaves optional steps out; the generator would run it if named, so this is a policy choice), or `missed`. Today's rules score zero on this corpus by construction. Re-run it after any change to selection; the counts must never fall.

## Tests

```bash
# All tests, against the commit in VLLM_PIN.
uv run pytest tests -q

# Just the drift guards: the ones that fail when vLLM moved under us, or the
# generator beside us did, rather than when our code is wrong.
uv run pytest tests -m drift -q

# Against a checkout of your own, read as it is. This is how drift against a
# newer vLLM gets found.
VLLM_REPO=/path/to/vllm uv run pytest tests -q
```

The suite clones vLLM once into `~/.cache/vllm-ci-selector/vllm` and keeps it at the pin, so a run does not depend on what your own checkout is sitting at, and never touches it. `VLLM_REF` points that clone at another commit, `CI_SELECTOR_VLLM_CLONE` moves it, and `VLLM_REPO` bypasses it. Every run says which one it read, and says so again if it was not the pin.

A `drift` failure means a hardcoded fact went stale. Usually the fix is editing `handwritten.py` or teaching a parser; for one of the values we re-export from the generator, it is editing the generator's own `amd.py`. `pytest tests -m drift --collect-only -q` lists what is watched.

`tests/` covers the code map and reads a real vLLM checkout. `tests/coverage/` covers the coverage half and builds throwaway repos, so it needs nothing.

## The pin

`VLLM_PIN` holds one vLLM commit. It means **this version of the tool is green against that version of vLLM**.

**It only ever moves as part of a repair.** Teach the parser, then advance the pin, in one commit. A bump on its own is a claim nobody checked, and it silently turns a guard that was protecting you into one that is just green.

It has to be a commit reachable in `vllm-project/vllm`, because CI and the suite both clone that repo and check it out.

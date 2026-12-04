
#!/bin/bash

set -euo pipefail

if [[ -z "${RUN_ALL:-}" ]]; then
    RUN_ALL=0
fi

if [[ -z "${NIGHTLY:-}" ]]; then
    NIGHTLY=0
fi

if [[ -z "${TORCH_NIGHTLY:-}" ]]; then
    TORCH_NIGHTLY=0
fi

if [[ -z "${AITER_NIGHTLY:-}" ]]; then
    AITER_NIGHTLY=0
fi

if [[ -z "${ROCM_TOT:-}" ]]; then
    ROCM_TOT=0
fi

# The ROCm tip-of-tree stack has no AITER nightly wheel; each nightly needs its own build.
if [[ "${AITER_NIGHTLY}" == "1" && "${ROCM_TOT}" == "1" ]]; then
    buildkite-agent annotate --style error "AITER_NIGHTLY and ROCM_TOT cannot be combined" || true
    exit 1
fi

if [[ -z "${VLLM_CI_BRANCH:-}" ]]; then
    VLLM_CI_BRANCH="main"
fi

if [[ -z "${AMD_MIRROR_HW:-}" ]]; then
    AMD_MIRROR_HW="amdproduction"
fi

if [[ -z "${DOCS_ONLY_DISABLE:-}" ]]; then
    DOCS_ONLY_DISABLE=0
fi

# The AITER and ROCm nightlies test main as-is; a docs-only head commit must not skip them.
if [[ "${AITER_NIGHTLY}" == "1" || "${ROCM_TOT}" == "1" ]]; then
    DOCS_ONLY_DISABLE=1
fi

# ROCm base image cache: the main build vLLM's /ci rocm cache starts with ROCM_PROMOTE_PR/SHA/IMAGES.
ROCM_PROMOTE=""
if [[ -n "${ROCM_PROMOTE_PR:-}" ]]; then
    ROCM_PROMOTE=run
    DOCS_ONLY_DISABLE=1
fi

if [[ -z "${COV_ENABLED:-}" ]]; then
    COV_ENABLED=0
fi

# Like upstream CI, PR builds run only on an explicit `/amd-ci run` comment.
if [[ "${BUILDKITE_SOURCE:-}" == "webhook" && "${BUILDKITE_PULL_REQUEST:-false}" != "false" ]]; then
    buildkite-agent annotate "AMD CI does not start automatically on PRs. Comment \`/amd-ci run\` to start it." --style "info" || true
    exit 0
fi

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------
fetch_origin_ref() {
    local ref="$1"
    git fetch --no-tags --depth=50 origin "${ref}:refs/remotes/origin/${ref}" >/dev/null 2>&1 || \
        git fetch --no-tags origin "${ref}:refs/remotes/origin/${ref}" >/dev/null 2>&1
}

get_pr_labels() {
    if [[ "${BUILDKITE_PULL_REQUEST:-false}" == "false" ]]; then
        return 0
    fi

    curl -fsSL "https://api.github.com/repos/vllm-project/vllm/pulls/$BUILDKITE_PULL_REQUEST" 2>/dev/null | \
        jq -r '.labels[].name' 2>/dev/null || true
}

join_file_diff() {
    if [[ -z "${1:-}" ]]; then
        return 0
    fi

    printf '%s\n' "$1" | tr -d '\r' | paste -sd'|' -
}

# ---------------------------------------------------------------------------
# Git setup: ensure origin/main is available and compute merge base once.
# On K8s (blobless clones with --filter=blob:none), origin/main may not be
# fetched yet if the agent only fetched the PR branch. Also mark the repo
# as safe in case the checkout uid differs from the running uid.
# ---------------------------------------------------------------------------
git config --global --add safe.directory "$(pwd)" 2>/dev/null || true

if git rev-parse --is-shallow-repository 2>/dev/null | grep -q "true"; then
    echo "Shallow repository detected, deepening history..."
    git fetch --no-tags --deepen=50 origin >/dev/null 2>&1 || true
fi

if ! git rev-parse --verify origin/main >/dev/null 2>&1; then
    echo "origin/main not found, fetching..."
    fetch_origin_ref main || true
fi

diff_unavailable=0
if [[ -z "${MERGE_BASE_COMMIT:-}" ]]; then
    MERGE_BASE_COMMIT=$(git merge-base origin/main HEAD 2>/dev/null || echo "")
    if [[ -z "$MERGE_BASE_COMMIT" ]]; then
        echo "WARNING: Could not compute merge base, falling back to run_all=1"
        RUN_ALL=1
        diff_unavailable=1
        MERGE_BASE_COMMIT="HEAD"
    fi
fi

check_run_all_label() {
    RUN_ALL_LABEL="ready-run-all-tests"
    # If BUILDKITE_PULL_REQUEST != "false", then we check the PR labels using curl and jq
    if [ "$BUILDKITE_PULL_REQUEST" != "false" ]; then
        PR_LABELS=$(get_pr_labels)
        if [[ $PR_LABELS == *"$RUN_ALL_LABEL"* ]]; then
            echo true
        else
            echo false
        fi
    else
        echo false  # not a PR or BUILDKITE_PULL_REQUEST not set
    fi
}

# ---------------------------------------------------------------------------
# get_diff: compute changed files between commits only (no index staging).
#
# IMPORTANT: Do NOT use "git add ." here. On K8s blobless clones
# (--filter=blob:none), git add . fetches and stages the entire repo,
# producing a diff with every file and eventually exceeding ARG_MAX.
# We only need committed changes between refs.
# ---------------------------------------------------------------------------
get_diff() {
    git diff --name-only --diff-filter=ACMDR "$MERGE_BASE_COMMIT" HEAD 2>/dev/null
}

get_diff_main() {
    git diff --name-only --diff-filter=ACMDR HEAD~1 HEAD 2>/dev/null
}

# ---------------------------------------------------------------------------
# upload_pipeline: render and upload the Buildkite pipeline YAML
# ---------------------------------------------------------------------------
upload_pipeline() {
    echo "Uploading pipeline..."
    # Install minijinja
    ls .buildkite || buildkite-agent annotate --style error 'Please merge upstream main branch for buildkite CI'
    curl -sSfL https://github.com/mitsuhiko/minijinja/releases/download/2.3.1/minijinja-cli-installer.sh | sh
    TEMPLATE_PATH=".buildkite/test-template-amd.j2"
    CARGO_ENV="${CARGO_HOME:-$HOME/.cargo}/env"
    if [[ ! -f "$CARGO_ENV" ]]; then
        echo "Error: Cargo env file not found at $CARGO_ENV"
        exit 1
    fi
    # shellcheck disable=SC1090
    source "$CARGO_ENV"

    if [[ $BUILDKITE_PIPELINE_SLUG == "fastcheck" ]]; then
        AMD_MIRROR_HW="amdtentative"
    fi
    curl -fsSL -o "$TEMPLATE_PATH" \
        "https://raw.githubusercontent.com/vllm-project/ci-infra/$VLLM_CI_BRANCH/buildkite/test-template-amd.j2?$(date +%s)"
    if [[ $ROCM_PROMOTE == run ]] && ! grep -q 'rocm_promote == "run"' "$TEMPLATE_PATH"; then
        buildkite-agent annotate --style error "ROCm base image cache: ci-infra $VLLM_CI_BRANCH cannot render it" || true
        exit 1
    fi


    echo "List file diff: $LIST_FILE_DIFF"
    echo "Run all: $RUN_ALL"
    echo "Nightly: $NIGHTLY"
    echo "Torch Nightly: $TORCH_NIGHTLY"
    echo "AITER Nightly: $AITER_NIGHTLY"
    echo "ROCm ToT: $ROCM_TOT"
    echo "AMD Mirror HW: $AMD_MIRROR_HW"

    cd .buildkite
    AMD_BUILD_STEPS="[]"
    if [[ -f scripts/rocm/build.sh ]]; then
        # vLLM defines its ROCm build steps in hardware_tests/amd.yaml. The one trust rule: only non-PR builds
        # of vllm-project/vllm main, AITER and ROCm nightlies and builds triggered from another build
        # excluded, write rocm/vllm-ci. Exported for $ROCM_CI_REPO in amd.yaml.
        ROCM_CI_REPO=rocm/vllm-dev
        if [[ ${BUILDKITE_PULL_REQUEST:-} == false && ${BUILDKITE_BRANCH:-} == main \
              && ${BUILDKITE_REPO:-} =~ [/:]vllm-project/vllm(\.git)?$ && $AITER_NIGHTLY != 1 && $ROCM_TOT != 1 \
              && ${BUILDKITE_SOURCE:-} != trigger_job && -z ${BUILDKITE_TRIGGERED_FROM_BUILD_ID:-} ]]; then
            ROCM_CI_REPO=rocm/vllm-ci
        fi
        export ROCM_CI_REPO
        echo '{{ steps | tojson }}' > amd-build-steps.j2
        AMD_BUILD_STEPS=$(minijinja-cli amd-build-steps.j2 hardware_tests/amd.yaml)
    fi
    # Without vLLM's resolver build.sh builds the pinned ROCm, and the build would pass untested.
    if [[ $ROCM_TOT == 1 && ! -f scripts/rocm/select_rocm_nightly.py ]]; then
        buildkite-agent annotate --style error "ROCM_TOT needs vLLM's .buildkite/scripts/rocm/select_rocm_nightly.py" || true
        exit 1
    fi
    if [[ $ROCM_PROMOTE == run ]] && ! [[ ${ROCM_CI_REPO:-} == rocm/vllm-ci \
          && $ROCM_PROMOTE_PR =~ ^[0-9]+$ && ${ROCM_PROMOTE_SHA:-} =~ ^[0-9a-f]{40}$ ]]; then
        buildkite-agent annotate --style error "ROCm base image cache needs a main build of vllm-project/vllm and a PR number and SHA" || true
        exit 1
    fi
    (
        set -x
        # Output pipeline.yaml with all blank lines removed
        minijinja-cli test-template-amd.j2 test-amd.yaml \
            -D branch="$BUILDKITE_BRANCH" \
            -D list_file_diff="$LIST_FILE_DIFF" \
            -D run_all="$RUN_ALL" \
            -D nightly="$NIGHTLY" \
            -D aiter_nightly="$AITER_NIGHTLY" \
            -D rocm_tot="$ROCM_TOT" \
            -D mirror_hw="$AMD_MIRROR_HW" \
            -D amd_build_steps:="$AMD_BUILD_STEPS" \
            -D ci_repo="${ROCM_CI_REPO:-}" \
            -D rocm_base_refresh_skip="${ROCM_BASE_REFRESH_SKIP:-0}" \
            -D rocm_base_refresh_force="${ROCM_BASE_REFRESH_FORCE:-0}" \
            -D rocm_promote="$ROCM_PROMOTE" \
            -D promote_pr="${ROCM_PROMOTE_PR:-}" \
            | sed '/^[[:space:]]*$/d' \
            > pipeline.yaml
    )
    cat pipeline.yaml
    buildkite-agent artifact upload pipeline.yaml
    buildkite-agent pipeline upload pipeline.yaml
    exit 0
}

# ---------------------------------------------------------------------------
# Compute file diff
# ---------------------------------------------------------------------------
if [[ $BUILDKITE_BRANCH == "main" ]] && ! git rev-parse --verify HEAD~1 >/dev/null 2>&1; then
    echo "HEAD~1 not available on main, fetching one more commit..."
    git fetch --no-tags --deepen=1 origin >/dev/null 2>&1 || true
fi

if [[ $BUILDKITE_BRANCH == "main" ]] && ! git rev-parse --verify HEAD~1 >/dev/null 2>&1; then
    echo "WARNING: Could not resolve HEAD~1 on main, falling back to run_all=1"
    RUN_ALL=1
    diff_unavailable=1
fi

if [[ $BUILDKITE_BRANCH == "main" ]]; then
    if [[ $diff_unavailable -eq 1 ]]; then
        file_diff=""
    elif ! file_diff=$(get_diff_main); then
        echo "WARNING: Could not compute main commit diff, falling back to run_all=1"
        RUN_ALL=1
        diff_unavailable=1
        file_diff=""
    else
        :
    fi
elif [[ $diff_unavailable -eq 1 ]]; then
    file_diff=""
elif ! file_diff=$(get_diff); then
    echo "WARNING: Could not compute branch diff, falling back to run_all=1"
    RUN_ALL=1
    diff_unavailable=1
    file_diff=""
else
    :
fi

ROCM_BASE_DOCKERFILE="docker/Dockerfile.rocm_base"

# ----------------------------------------------------------------------
# Early exit start: skip pipeline if conditions are met
# ----------------------------------------------------------------------

# skip pipeline if *every* changed file is docs/** OR recipes/** OR **/*.md OR mkdocs.yaml
if [[ "${DOCS_ONLY_DISABLE}" != "1" ]]; then
  if [[ -n "${file_diff:-}" ]]; then
    docs_only=1
    # Iterate robustly over newline-separated paths
    while IFS= read -r f; do
      [[ -z "$f" ]] && continue
      # Match any of: docs/**  OR  recipes/**  OR  **/*.md  OR  mkdocs.yaml
      if [[ "${f#docs/}" != "$f" || "${f#recipes/}" != "$f" || "$f" == *.md || "$f" == "mkdocs.yaml" ]]; then
        continue
      else
        docs_only=0
        break
      fi
    done < <(printf '%s\n' "$file_diff" | tr -d '\r')

    if [[ "$docs_only" -eq 1 ]]; then
      buildkite-agent annotate ":memo: CI skipped — docs/Markdown/mkdocs-only changes detected

\`\`\`
$(printf '%s\n' "$file_diff" | tr -d '\r')
\`\`\`" --style "info" || true
      echo "[docs-only] All changes are docs/**, recipes/**, *.md, or mkdocs.yaml. Exiting before pipeline upload."
      exit 0
    fi
  fi
fi

# ----------------------------------------------------------------------
# Early exit end
# ----------------------------------------------------------------------

patterns=(
    "docker/Dockerfile.rocm"
    "CMakeLists.txt"
    "requirements/common.txt"
    "requirements/rocm.txt"
    "requirements/build/rocm.txt"
    "requirements/test/rocm.txt"
    "setup.py"
    "csrc/"
    "cmake/"
)

ignore_patterns=(
    "csrc/cpu"
    "cmake/cpu_extension.cmake"
)

nightly_patterns=(
    "$ROCM_BASE_DOCKERFILE"
)

while IFS= read -r file; do
    [[ -z "$file" ]] && continue
    matches_nightly=0
    for pattern in "${nightly_patterns[@]}"; do
        if [[ $file == $pattern* ]] || [[ $file == $pattern ]]; then
            matches_nightly=1
            NIGHTLY=1
            echo "Found changes: $file. Running nightly AMD coverage"
            break
        fi
    done
    if [[ $matches_nightly -eq 1 ]]; then
        continue
    fi

    # First check if file matches any pattern
    matches_pattern=0
    for pattern in "${patterns[@]}"; do
        if [[ $file == $pattern* ]] || [[ $file == $pattern ]]; then
            matches_pattern=1
            break
        fi
    done

    # If file matches pattern, check it's not in ignore patterns
    if [[ $matches_pattern -eq 1 ]]; then
        matches_ignore=0
        for ignore in "${ignore_patterns[@]}"; do
            if [[ $file == $ignore* ]] || [[ $file == $ignore ]]; then
                matches_ignore=1
                break
            fi
        done

        if [[ $matches_ignore -eq 0 ]]; then
            RUN_ALL=1
            echo "Found changes: $file. Run all tests"
        fi
    fi
done < <(printf '%s\n' "$file_diff" | tr -d '\r')

# Check for ready-run-all-tests label
LABEL_RUN_ALL=$(check_run_all_label)
if [[ $LABEL_RUN_ALL == true ]]; then
    RUN_ALL=1
    NIGHTLY=1
    echo "Found 'ready-run-all-tests' label. Running all tests including optional tests."
fi

# Decide whether to use precompiled wheels
# Relies on existing patterns array as a basis.
if [[ -n "${VLLM_USE_PRECOMPILED:-}" ]]; then
    echo "VLLM_USE_PRECOMPILED is already set to: $VLLM_USE_PRECOMPILED"
elif [[ $RUN_ALL -eq 1 || $NIGHTLY -eq 1 ]]; then
    export VLLM_USE_PRECOMPILED=0
    echo "Detected full AMD coverage, building wheels from source"
else
    export VLLM_USE_PRECOMPILED=1
    echo "No critical changes, using precompiled wheels"
fi

# Build LIST_FILE_DIFF from the already-computed file_diff. Use a short sentinel
# for full-coverage modes instead of passing a potentially large diff.
if [[ $RUN_ALL -eq 1 ]]; then
    LIST_FILE_DIFF="run_all"
elif [[ $NIGHTLY -eq 1 ]]; then
    LIST_FILE_DIFF="nightly"
else
    LIST_FILE_DIFF=$(join_file_diff "$file_diff")
fi

upload_pipeline

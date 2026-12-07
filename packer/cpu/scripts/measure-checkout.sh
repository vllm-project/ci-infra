#!/bin/bash
# Canary only: time a cold clone against the agent's mirror checkout.
set -euo pipefail
REPO_URL="https://github.com/vllm-project/vllm.git"
MIRROR="/var/lib/buildkite-agent/git-mirrors/${REPO_URL//[^a-zA-Z0-9]/-}"
COMMIT=$(git ls-remote "${REPO_URL}" refs/heads/main | cut -f1)
work=$(mktemp -d)
t0=$(date +%s%N)
git clone -q "${REPO_URL}" "${work}/cold" && git -C "${work}/cold" checkout -q "${COMMIT}"
t1=$(date +%s%N)
# What the agent does with a mirror: fetch the job's commit into it, then clone with --reference.
git -C "${MIRROR}" fetch -q origin "${COMMIT}"
git clone -q --reference "${MIRROR}" "${REPO_URL}" "${work}/mirror" && git -C "${work}/mirror" checkout -q "${COMMIT}"
t2=$(date +%s%N)
echo "MEASURE checkout commit=${COMMIT} cold_ms=$(( (t1 - t0) / 1000000 )) mirror_ms=$(( (t2 - t1) / 1000000 ))"
du -sh "${work}/cold/.git" "${work}/mirror/.git"
rm -rf "${work}"

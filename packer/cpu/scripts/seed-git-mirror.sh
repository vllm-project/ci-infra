#!/bin/bash
# Seed the agent's git mirror for vLLM so a job's checkout fetches only what
# changed since the bake instead of cloning the whole repository.
#
# The path is the one Elastic CI Stack uses when BuildkiteAgentEnableGitMirrors
# is true, and the directory name is the agent's dirForRepository() of the
# repository URL. On a stack with EnableInstanceStorage=true the stack bind-mounts
# an empty instance-store directory over this path, hiding the seeded mirror.
set -euo pipefail

REPO_URL="https://github.com/vllm-project/vllm.git"
MIRRORS_DIR="/var/lib/buildkite-agent/git-mirrors"
MIRROR="${MIRRORS_DIR}/${REPO_URL//[^a-zA-Z0-9]/-}"

sudo install -d -o buildkite-agent -g buildkite-agent "${MIRRORS_DIR}"
sudo -u buildkite-agent git clone --mirror "${REPO_URL}" "${MIRROR}"
sudo -u buildkite-agent git -C "${MIRROR}" rev-parse --verify refs/heads/main
sudo du -sh "${MIRROR}"

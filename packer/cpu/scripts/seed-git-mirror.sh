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
# Branches and tags only: a plain --mirror also takes every refs/pull/* ref
# (2.3 GB vs about 0.4 GB in the 2026-12-07 canary). The agent fetches the
# job's own commit into the mirror at checkout time.
sudo -u buildkite-agent git init --bare --quiet "${MIRROR}"
sudo -u buildkite-agent git -C "${MIRROR}" remote add origin "${REPO_URL}"
sudo -u buildkite-agent git -C "${MIRROR}" config remote.origin.mirror true
sudo -u buildkite-agent git -C "${MIRROR}" fetch --quiet origin "+refs/heads/*:refs/heads/*" "+refs/tags/*:refs/tags/*"
sudo -u buildkite-agent git -C "${MIRROR}" rev-parse --verify refs/heads/main
sudo du -sh "${MIRROR}"

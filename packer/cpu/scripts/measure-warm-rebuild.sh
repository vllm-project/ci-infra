#!/bin/bash
# Canary only: rebuild the warmed target for a one-line Python commit on top of
# the warmed commit, the way a CI job on this AMI would, and report its time and
# the bytes it still downloads. The warm-cache step's own time is the cold baseline.
set -euo pipefail
ECR_REGISTRY="936637512419.dkr.ecr.us-east-1.amazonaws.com"
echo "$ECR_TOKEN" | docker login --password-stdin --username AWS "$ECR_REGISTRY"
rm -rf /tmp/vllm-next && cp -a /tmp/vllm /tmp/vllm-next
cd /tmp/vllm-next
echo "# canary one-line change" >> vllm/logger.py
git -c user.name=canary -c user.email=canary@localhost commit -qam "canary one-line change"
t0=$(date +%s)
docker buildx bake -f /tmp/ci-bake-config.json -f /tmp/cache-warm-overlay.hcl \
  --set "cache-warm.cache-from=type=registry,ref=${CACHE_FROM_REF},mode=max" \
  --progress plain cache-warm 2>&1 | tee /tmp/warm-rebuild.log | grep -E "DONE [0-9.]{3,}s|CACHED" | tail -5
t1=$(date +%s)
# Count bytes from BuildKit's "<digest> <n>MB / <n>MB <t>s done" download lines; none means 0.
dl=$(awk '/sha256:[0-9a-f]+ [0-9.]+[kMG]?B \/ [0-9.]+[kMG]?B [0-9.]+s done/ {
  for (i = 1; i <= NF; i++) if ($i ~ /^sha256:/) { v = $(i+1); u = v; gsub(/[0-9.]/, "", u); gsub(/[A-Za-z]/, "", v)
    s += v * (u == "GB" ? 1024 : u == "MB" ? 1 : u == "kB" ? 1/1024 : 1/1048576) } }
  END { printf "%.0f", s }' /tmp/warm-rebuild.log)
echo "MEASURE warm_rebuild_s=$((t1 - t0)) downloaded_mib=${dl:-0} cached_steps=$(awk '/ CACHED/ {n++} END {print n+0}' /tmp/warm-rebuild.log)"
docker logout "$ECR_REGISTRY"
rm -rf /tmp/vllm-next /tmp/warm-rebuild.log

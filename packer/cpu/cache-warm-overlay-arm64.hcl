# cache-warm-overlay-arm64.hcl - cache-warm target for the arm64 CUDA test image.
# Same as cache-warm-overlay.hcl, but inherits the arm64 target from the CI
# bake config (test-ci-arm64, .buildkite/image_build/arm64.hcl in vLLM).
target "cache-warm" {
  inherits = ["test-ci-arm64"]
  output   = ["type=cacheonly"]
  cache-to = []
  tags     = []
}

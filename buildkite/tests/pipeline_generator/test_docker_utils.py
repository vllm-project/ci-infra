import utils_lib.docker_utils as docker_utils


def _cfg(**overrides):
    cfg = {
        "registries": "example.com/vllm",
        "repositories": {
            "main": "vllm-ci-postmerge-repo",
            "premerge": "vllm-ci-test-repo",
        },
        "branch": "main",
        "torch_nightly": "0",
    }
    cfg.update(overrides)
    return cfg


def test_get_image_bare_when_not_nightly(monkeypatch):
    monkeypatch.setattr(docker_utils, "get_global_config", lambda: _cfg())
    assert (
        docker_utils.get_image()
        == "example.com/vllm/vllm-ci-postmerge-repo:$BUILDKITE_COMMIT"
    )


def test_get_image_uses_torch_nightly_tag(monkeypatch):
    monkeypatch.setattr(
        docker_utils, "get_global_config", lambda: _cfg(torch_nightly="1")
    )
    # Every step's image switches to the dedicated -torch-nightly tag so the
    # nightly run can't overwrite / race with the shared postmerge image.
    assert (
        docker_utils.get_image()
        == "example.com/vllm/vllm-ci-postmerge-repo:$BUILDKITE_COMMIT-torch-nightly"
    )
    # cpu/arm64 suffixes come after the nightly suffix.
    assert (
        docker_utils.get_image(cpu=True)
        == "example.com/vllm/vllm-ci-postmerge-repo:$BUILDKITE_COMMIT-torch-nightly-cpu"
    )


def test_get_image_uses_torch_test_tag_for_the_test_channel(monkeypatch):
    monkeypatch.setattr(
        docker_utils,
        "get_global_config",
        lambda: _cfg(torch_nightly="1", torch_channel="test"),
    )
    base = "example.com/vllm/vllm-ci-postmerge-repo:$BUILDKITE_COMMIT"
    assert docker_utils.get_image() == f"{base}-torch-test"
    assert docker_utils.get_image(cpu=True) == f"{base}-torch-test-cpu"
    assert docker_utils.get_image(arm64=True) == f"{base}-torch-test-arm64"
    assert docker_utils.get_torch_nightly_image() == f"{base}-torch-test"


def test_torch_nightly_image_keeps_nightly_tag_by_default(monkeypatch):
    monkeypatch.setattr(
        docker_utils, "get_global_config", lambda: _cfg(torch_nightly="1")
    )
    assert (
        docker_utils.get_torch_nightly_image()
        == "example.com/vllm/vllm-ci-postmerge-repo:$BUILDKITE_COMMIT-torch-nightly"
    )


def test_get_image_arm64_cpu_matches_the_arm64_cpu_build(monkeypatch):
    # image_build_cpu_arm64.sh pushes $REPO:<commit>-arm64-cpu, nightly or not.
    monkeypatch.setattr(
        docker_utils, "get_global_config", lambda: _cfg(torch_nightly="1")
    )
    assert (
        docker_utils.get_image(cpu=True, arm64=True)
        == "example.com/vllm/vllm-ci-postmerge-repo:$BUILDKITE_COMMIT-arm64-cpu"
    )
    monkeypatch.setattr(docker_utils, "get_global_config", lambda: _cfg(branch="my-pr"))
    assert (
        docker_utils.get_image(cpu=True, arm64=True)
        == "example.com/vllm/vllm-ci-test-repo:$BUILDKITE_COMMIT-arm64-cpu"
    )

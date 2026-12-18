import pytest

import amd
import buildkite_step
from plugin import k8s_plugin
import selector_gate
import step as step_module


@pytest.fixture(autouse=True)
def _clear_git_ancestry_cache():
    k8s_plugin._head_includes_commit.cache_clear()
    yield
    k8s_plugin._head_includes_commit.cache_clear()


@pytest.fixture(autouse=True)
def _selector_off(monkeypatch):
    """The selector is on by default and would clone ci-infra and run for
    real. Tests that exercise it turn it back on themselves."""
    monkeypatch.setenv(selector_gate.SELECTOR_ENV_VAR, "off")


@pytest.fixture
def fake_global_config(monkeypatch):
    monkeypatch.delenv(buildkite_step.SKIP_TIMEOUT_ENV_VAR, raising=False)
    config = {
        "name": "vllm_ci",
        "github_repo_name": "vllm-project/vllm",
        "job_dirs": [],
        "registries": "example.com/vllm",
        "repositories": {
            "main": "vllm-ci-postmerge-repo",
            "premerge": "vllm-ci-test-repo",
        },
        "branch": "test-branch",
        "commit": "abc123",
        "pull_request": "false",
        "docs_only_disable": "1",
        "nightly": "0",
        "torch_nightly": "0",
        "aiter_nightly": "0",
        "rocm_tot": "0",
        "run_all": False,
        "list_file_diff": [],
        "fail_fast": False,
        "only_step_keys": None,
        "platform": None,
    }
    monkeypatch.setattr(step_module, "get_global_config", lambda: config)
    monkeypatch.setattr(buildkite_step, "get_global_config", lambda: config)
    monkeypatch.setattr(k8s_plugin, "get_global_config", lambda: config)
    monkeypatch.setattr(amd, "get_global_config", lambda: config)
    monkeypatch.setattr(
        buildkite_step,
        "get_ecr_cache_registry",
        lambda: ("cache-from", "cache-to"),
    )
    monkeypatch.setattr(
        buildkite_step,
        "get_image",
        lambda cpu=False, arm64=False, xpu=False: "test-image",
    )
    monkeypatch.setattr(
        buildkite_step,
        "get_torch_nightly_image",
        lambda: "torch-nightly-image",
    )
    return config

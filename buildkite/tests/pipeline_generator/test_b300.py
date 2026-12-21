# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project

import global_config
from buildkite_step import _get_step_plugin, _uses_k8s_plugin, get_agent_queue
from constants import AgentQueue, DeviceType
from plugin.docker_plugin import get_docker_plugin
from step import Step


def _patch_config(monkeypatch) -> None:
    monkeypatch.setattr(
        global_config,
        "config",
        {
            "name": "vllm_ci",
            "branch": "main",
            "registries": "public.ecr.aws/q9t5s3a7",
            "repositories": {
                "main": "vllm-ci-postmerge-repo",
                "premerge": "vllm-ci-test-repo",
            },
            "commit": "deadbeef",
            "torch_nightly": "0",
            "github_repo_name": "vllm-project/vllm",
            "pull_request": "false",
        },
    )


def test_b300_routes_to_b300_8_queue(monkeypatch):
    _patch_config(monkeypatch)
    step = Step(label=":nvidia: (B300) Smoke", device=DeviceType.B300.value)
    assert get_agent_queue(step) == AgentQueue.B300_8
    assert AgentQueue.B300_8.value == "b300-8"


def test_b300_uses_standalone_docker_plugin(monkeypatch):
    _patch_config(monkeypatch)
    step = Step(label=":nvidia: (B300) Smoke", device=DeviceType.B300.value)
    assert not _uses_k8s_plugin(step)

    plugin_cfg = get_docker_plugin(step, "example/vllm:test")
    assert plugin_cfg["image"] == "example/vllm:test"
    assert plugin_cfg["gpus"] == "all"
    assert "/dev/shm:/dev/shm" in plugin_cfg["volumes"]
    assert "/root/.cache/huggingface:/root/.cache/huggingface" in plugin_cfg["volumes"]
    assert all("/fsx/" not in v for v in plugin_cfg["volumes"])
    assert "HF_HOME=/root/.cache/huggingface" in plugin_cfg["environment"]
    assert "HF_TOKEN" in plugin_cfg["environment"]
    assert all(not e.startswith("HF_HOME=/fsx") for e in plugin_cfg["environment"])

    step_plugin = _get_step_plugin(step)
    assert "docker#v5.2.0" in step_plugin

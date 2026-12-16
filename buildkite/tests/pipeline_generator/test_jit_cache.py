"""The node's persistent compile cache on H200 MIG jobs (jit_cache.py).

Pull requests mount it read-only and compile into a private copy; only main
builds publish to it, file by file through a rename. Other queues are
untouched.
"""

import os
import subprocess
import sys
import time

import buildkite_step
import jit_cache
import jit_cache_job
import pytest
from step import Step

pytestmark = pytest.mark.usefixtures("fake_global_config")
JOB = jit_cache_job.__file__


def _step(device="h200_35gb", num_nodes=None):
    return Step(
        label=":nvidia: (H200 MIG 35GB) Quantization",
        key="quantization",
        group="quantization",
        commands=["pytest -v -s quantization"],
        device=device,
        num_devices=1,
        num_nodes=num_nodes,
        working_dir="tests",
    )


def _render(step, branch, monkeypatch):
    monkeypatch.setitem(buildkite_step.get_global_config(), "branch", branch)
    group = buildkite_step.convert_group_step_to_buildkite_step({step.group: [step]})[0]
    steps = group["steps"] if isinstance(group, dict) else group.steps
    return next(s for s in steps if getattr(s, "key", None) == step.key)


def _volumes(rendered):
    return [
        v
        for p in rendered.plugins or []
        for c in p.values()
        if isinstance(c, dict)
        for v in c.get("volumes", [])
    ]


def test_a_pull_request_mounts_the_cache_read_only_and_never_publishes(monkeypatch):
    rendered = _render(_step(), "pr-branch", monkeypatch)
    assert f"{jit_cache.HOST_DIR}:{jit_cache.MOUNT}:ro" in _volumes(rendered)
    assert any(" start " in c and jit_cache.SCRIPT in c for c in rendered.commands)
    assert not any(" publish " in c for c in rendered.commands)


def test_main_mounts_it_writable_and_publishes_after_the_steps_commands(monkeypatch):
    rendered = _render(_step("h200_18gb"), "main", monkeypatch)
    assert f"{jit_cache.HOST_DIR}:{jit_cache.MOUNT}" in _volumes(rendered)
    commands = rendered.commands
    test = next(i for i, c in enumerate(commands) if "pytest -v -s quantization" in c)
    publish = next(i for i, c in enumerate(commands) if " publish " in c)
    assert publish > test


@pytest.mark.parametrize("status, publishes", [("", True), ("0", True), ("1", False)])
def test_main_publishes_only_when_no_command_failed(status, publishes, monkeypatch):
    monkeypatch.setitem(buildkite_step.get_global_config(), "branch", "main")
    # The uploaded pipeline turns $$ into $; CONTINUE_ON_FAILURE sets the status.
    (command,) = jit_cache.publish_commands(_step())
    command = command.replace("$$", "$")
    script = f"python3() {{ echo published; }}\nCI_OVERALL_STATUS={status}\n{command}"
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert out.returncode == 0
    assert ("published" in out.stdout) == publishes


@pytest.mark.parametrize("device", ["h100", "b200-k8s", "l4", "cpu"])
def test_other_queues_off_switch_and_fnrec_builds_are_untouched(device, monkeypatch):
    for step, env, fnrec in (
        (_step(device), "on", ""),
        (_step(num_nodes=2), "on", ""),
        (_step(), "off", ""),
        (_step(), "on", "1"),
    ):
        monkeypatch.setenv(jit_cache.JIT_CACHE_ENV_VAR, env)
        monkeypatch.setenv("VLLM_CI_FNREC", fnrec)
        rendered = _render(step, "main", monkeypatch)
        assert not any(jit_cache.SCRIPT in c for c in rendered.commands)
        assert not any(jit_cache.HOST_DIR in v for v in _volumes(rendered))


def _job(*args, env=None):
    return subprocess.run(
        [sys.executable, JOB, *args],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        check=True,
    )


def test_a_job_works_in_a_private_copy_of_a_read_only_seed(tmp_path):
    root, work = tmp_path / "seed", tmp_path / "work"
    key = jit_cache_job.toolchain_key()
    (root / key / "triton" / "abc").mkdir(parents=True)
    (root / key / "triton" / "abc" / "k.cubin").write_bytes(b"kernel")
    for path in (
        root / key / "triton" / "abc",
        root / key / "triton",
        root / key,
        root,
    ):
        os.chmod(path, 0o555)
    try:
        exports = _job("start", str(root), str(work)).stdout
        assert f"export TRITON_CACHE_DIR={work}/triton" in exports
        assert (work / "triton" / "abc" / "k.cubin").read_bytes() == b"kernel"
        (work / "triton" / "abc" / "new.cubin").write_bytes(
            b"compiled here"
        )  # a cache miss
        assert sorted(os.listdir(root / key / "triton" / "abc")) == ["k.cubin"]
    finally:
        for path in (
            root,
            root / key,
            root / key / "triton",
            root / key / "triton" / "abc",
        ):
            os.chmod(path, 0o755)


def test_main_publishes_only_new_kept_files_and_meta_json_last(tmp_path, monkeypatch):
    root, work = tmp_path / "seed", tmp_path / "work"
    root.mkdir()
    key = "gpu-0123456789abcdef"
    (root / key / "mod").mkdir(parents=True)
    (root / key / "mod" / "old.o").write_bytes(b"same")
    old_mtime = os.path.getmtime(root / key / "mod" / "old.o")
    files = {
        "mod/old.o": b"same",
        "mod/new.o": b"new",
        "mod/meta.json": b"{}",
        "flashinfer/.cache/flashinfer/0.7/100a/cached_ops/x/build.ninja": b"",
        "flashinfer/.cache/flashinfer/0.7/100a/cached_ops/x/x.so": b"so",
        "vllm/autotune/r.json": b"{}",
        "flashinfer_jit.log": b"log",
    }
    for rel, data in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_bytes(data)
    order = []
    publish_file = jit_cache_job._publish_file
    monkeypatch.setattr(
        jit_cache_job,
        "_publish_file",
        lambda src, dst: order.append(os.path.basename(dst)) or publish_file(src, dst),
    )
    monkeypatch.setenv("CI_JIT_CACHE_KEY", key)
    jit_cache_job.publish(str(work), str(root), 1024)
    published = sorted(
        str(p.relative_to(root / key)) for p in (root / key).rglob("*") if p.is_file()
    )
    assert published == [
        "mod/meta.json",
        "mod/new.o",
        "mod/old.o",
        "vllm/autotune/r.json",
    ]
    assert order.index("meta.json") > order.index("new.o")
    assert os.path.getmtime(root / key / "mod" / "old.o") == old_mtime
    assert not list(root.rglob("*.tmp"))


def test_publish_keeps_the_node_under_its_cap(tmp_path, monkeypatch):
    root = tmp_path / "seed"
    for name, age_days in (("stale", 8), ("older", 2), ("newer", 1)):
        (root / name).mkdir(parents=True)
        when = time.time() - age_days * 86400
        os.utime(root / name, (when, when))
    sizes = iter([30, 10])  # over the cap until the older toolchain goes
    monkeypatch.setattr(jit_cache_job, "size_mb", lambda path: next(sizes, 10))
    jit_cache_job.trim(str(root), str(root / "current"), 20)
    assert sorted(os.listdir(root)) == ["newer"]

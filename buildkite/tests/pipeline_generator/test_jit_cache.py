"""Compile cache seeds for GPU test jobs (jit_cache.py, jit_cache_job.py)."""

import functools
import gzip
import http.server
import io
import os
import shutil
import subprocess
import sys
import tarfile
import threading

import buildkite_step
import jit_cache
import jit_cache_job
import pytest
from step import Step

pytestmark = pytest.mark.usefixtures("fake_global_config")
QUEUES = "h200_35gb, b200-k8s,amd_mi355_dpx, "
KEY = "quantization"


def _render(monkeypatch, device, branch, triggered="", env=None, **fields):
    """The step, or its AMD mirror when device is AMD's, and the upload step."""
    config = buildkite_step.get_global_config()
    monkeypatch.setitem(config, "branch", branch)
    monkeypatch.setitem(config, "only_step_keys", frozenset({KEY, f"amd-{KEY}"}))
    for name, value in {
        jit_cache.QUEUES_ENV_VAR: QUEUES,
        "BUILDKITE_BRANCH": branch,
        "BUILDKITE_PULL_REQUEST": "false" if branch == "main" else "1",
        "BUILDKITE_REPO": "https://github.com/vllm-project/vllm.git",
        "BUILDKITE_SOURCE": "trigger_job" if triggered else "webhook",
        "BUILDKITE_TRIGGERED_FROM_BUILD_ID": triggered,
        **(env or {}),
    }.items():
        monkeypatch.setenv(name, value)
    amd = device.startswith("mi")
    step = Step(
        **{
            "label": "Quantization",
            "key": KEY,
            "group": KEY,
            "commands": ["pytest quantization"],
            "device": "h200_35gb" if amd else device,
            "mirror": {"amd": {"device": device, "dind": False}} if amd else None,
            "working_dir": "/vllm-workspace/tests",
            "timeout_in_minutes": 30,
            **fields,
        }
    )
    groups = buildkite_step.convert_group_step_to_buildkite_step({KEY: [step]})
    key = f"amd-{KEY}" if amd else KEY
    (rendered,) = [s for g in groups for s in g.steps if s.key == key]
    return rendered, jit_cache.upload_step(groups)


def _script(rendered):
    """What the job's shell runs: an AMD step's commands ride in its env."""
    amd = (rendered.env or {}).get("VLLM_TEST_COMMANDS")
    return (amd or "\n".join(rendered.commands)).replace("$$", "$")


@pytest.fixture
def shell(tmp_path):
    """Run a job's script with stand-ins for the tools it calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def run(script, **tools):
        tools = {
            "timeout": 'shift; exec "$@"',  # macOS has none
            "python3": f'exec {sys.executable} "$@"',
            "amd_smi": "",
            **tools,
        }
        for tool, body in tools.items():
            path = bin_dir / tool.replace("_", "-")
            path.write_text(f"#!/bin/bash\n{body}\n")
            path.chmod(0o755)
        return subprocess.run(
            ["bash", "-e", "-c", script],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        )

    return run


@pytest.fixture
def bucket(tmp_path):
    """A stand-in for the bucket: its directory and its URL."""
    root = tmp_path / "bucket"
    root.mkdir()
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=str(root)
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.parametrize("device", ["h200_35gb", "b200-k8s", "mi355_dpx"])
def test_what_main_compiles_reaches_a_pull_request(
    device, bucket, shell, tmp_path, monkeypatch
):
    """The whole path, in the shell each kind of queue runs it in: a main job,
    its artifact, the upload step, the bucket, a pull request's job."""
    root, url = bucket
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()

    def job(branch, command, disk):
        rendered, upload = _render(
            monkeypatch, device, branch, commands=[command], working_dir=None
        )
        script = _script(rendered).replace(jit_cache.SEED_URL, f"{url}/ci/jit-cache")
        script = script.replace(jit_cache.ROOT, str(tmp_path / disk))
        out = shell(script, buildkite_agent=f"cp -R jit-cache {artifacts}")
        assert out.returncode == 0, out.stderr
        return rendered, upload, out

    new = """
mkdir -p $TRITON_CACHE_DIR/a $VLLM_CACHE_ROOT/deep_gemm $VLLM_CACHE_ROOT/torch_compile_cache
mkdir -p $FLASHINFER_WORKSPACE_BASE/ops
echo kernel | tee $TRITON_CACHE_DIR/a/k.cubin $TRITON_CACHE_DIR/a/k.lock > $VLLM_CACHE_ROOT/deep_gemm/k
echo state | tee $VLLM_CACHE_ROOT/torch_compile_cache/m > $FLASHINFER_WORKSPACE_BASE/ops/build.ninja"""
    rendered, upload, _ = job("main", new.replace("$", "$$"), "main")
    if device == "h200_35gb":  # its container has no agent to upload with
        assert rendered.plugins[0]["docker#v5.2.0"]["mount_buildkite_agent"] is True
    assert upload.soft_fail and rendered.key in upload.depends_on
    assert upload.agents == {"queue": "small_cpu_queue_postmerge"}
    out = shell(
        "\n".join(upload.commands).replace("$$", "$"),
        buildkite_agent=f"""
if [ "$2" = search ]; then cd {artifacts} && ls jit-cache/*/*.tar.gz
else mkdir -p "$(dirname "$3")" && cp "{artifacts}/$3" "$3"; fi""",
        aws=f'to={root}/${{4#s3://*/}}; mkdir -p "$(dirname "$to")"; cp "$3" "$to"',
    )
    assert out.returncode == 0, out.stderr
    (seed,) = root.rglob("*.tar.gz")
    assert seed.name == f"{rendered.agents['queue']}-{rendered.key}-0.tar.gz"

    # A pull request starts from the kernels, not from per-commit state, locks
    # or build trees, and uploads nothing.
    show = "cd $$TRITON_CACHE_DIR/.. && find . -type f | sort"
    rendered, upload, out = job("pr-branch", show, "pr")
    seeded = [line for line in out.stdout.split() if line.startswith("./")]
    assert seeded == ["./triton/a/k.cubin", "./vllm/deep_gemm/k"]
    assert jit_cache.PACK_COMMAND not in _script(rendered) and upload is None

    # The next main job compiles a kernel again and loses another: nothing new.
    shutil.rmtree(artifacts / "jit-cache")
    again = (
        "echo kernel > $$TRITON_CACHE_DIR/a/k.cubin; rm $$VLLM_CACHE_ROOT/deep_gemm/k"
    )
    job("main", again, "main2")
    assert not (artifacts / "jit-cache").exists()


def test_untrusted_and_deferred_jobs_never_upload(monkeypatch):
    # A PR job can upload a trigger step that claims main, or name the pack
    # command in its own yaml.
    pack = [f"{jit_cache.PACK_COMMAND} x"]
    for branch, triggered in (("main", "0193-abcd"), ("pr-branch", "")):
        _, upload = _render(
            monkeypatch, "b200-k8s", branch, triggered=triggered, commands=pack
        )
        assert upload is None
    monkeypatch.setenv("NOAUTO", "1")
    rendered, upload = _render(monkeypatch, "b200-k8s", "main")
    assert rendered.deferred and upload is None
    assert jit_cache.PACK_COMMAND not in _script(rendered)


@pytest.mark.parametrize(
    "device, env, fields",
    [
        ("h200_35gb", {jit_cache.QUEUES_ENV_VAR: ""}, {}),  # the default
        ("h200_35gb", {"VLLM_CI_FNREC": "1"}, {}),
        ("h200_35gb", {"TORCH_NIGHTLY": "1"}, {}),
        # These run on the host, or in a container the commands do not reach.
        ("h200_35gb", {}, {"no_plugin": True}),
        ("h200_35gb", {}, {"num_nodes": 2, "num_devices": 1}),
        ("mi355_dpx", {}, {"mirror": {"amd": {"device": "mi355_dpx"}}}),  # dind
    ],
)
def test_steps_without_a_seed_are_untouched(device, env, fields, monkeypatch):
    rendered, upload = _render(monkeypatch, device, "main", env=env, **fields)
    assert jit_cache.ROOT not in _script(rendered)
    assert upload is None or rendered.key not in upload.depends_on


@pytest.mark.parametrize("device", ["b200-k8s", "mi355_dpx"])  # lines, or joined by &&
@pytest.mark.parametrize(
    "commands, keep_going",
    [(["pytest a\ntrue"], ""), (["pytest a", "true"], ""), (["pytest a"], "1")],
)
@pytest.mark.parametrize(
    "branch, tests_rc, cache_rc",
    [("main", 0, 0), ("main", 0, 1), ("main", 3, 0), ("pr-branch", 0, 1)],
)
def test_the_step_keeps_its_own_result(
    device,
    commands,
    keep_going,
    branch,
    tests_rc,
    cache_rc,
    shell,
    tmp_path,
    monkeypatch,
):
    rendered, _ = _render(
        monkeypatch,
        device,
        branch,
        env={"CONTINUE_ON_FAILURE": keep_going},
        working_dir=None,
        commands=commands,
    )
    (tmp_path / "out").mkdir()
    out = shell(
        _script(rendered).replace(jit_cache.ROOT, str(tmp_path)),
        pytest=f"echo tests ran; exit {tests_rc}",
        python3=f'[ "$2" = pack ] && echo packed; exit {cache_rc}',
        buildkite_agent="echo uploaded; exit 1",  # a failed upload fails nothing
    )
    assert "tests ran" in out.stdout
    assert (out.returncode == 0) == (tests_rc == 0)
    assert ("packed" in out.stdout) == (branch == "main" and tests_rc == 0)
    assert ("uploaded" in out.stdout) == (tests_rc == cache_rc == 0)


def _tarball():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("triton/a")
        info.size = 1 << 16
        tar.addfile(info, io.BytesIO(os.urandom(info.size)))
    return buf.getvalue()


def _bad_crc():
    """One byte changed in a stored block: the archive reads cleanly, only the
    gzip trailer tells."""
    packed = bytearray(gzip.compress(_tarball()))
    packed[2000] ^= 0xFF
    return bytes(packed)


@pytest.mark.parametrize("seed", ["truncated", "bad CRC", "unreachable", "disk full"])
def test_an_unusable_seed_leaves_the_job_cold(
    seed, tmp_path, bucket, monkeypatch, capsys
):
    root, url = bucket
    good = gzip.compress(_tarball())
    (root / jit_cache_job.toolchain()).mkdir()
    (root / jit_cache_job.toolchain() / "a.tar.gz").write_bytes(
        {"truncated": good[: 1 << 15], "bad CRC": _bad_crc()}.get(seed, good)
    )
    if seed == "disk full":
        monkeypatch.setattr(jit_cache_job, "MIN_FREE_DISK", 1 << 60)
    work, out = tmp_path / "work", tmp_path / "out"
    jit_cache_job.start(
        "http://127.0.0.1:9" if seed == "unreachable" else url, "a", str(work)
    )
    assert "running cold" in capsys.readouterr().err
    assert os.listdir(work) == []
    # Its cold caches must not replace the seed it missed.
    (work / "triton").mkdir()
    (work / "triton" / "b").write_text("kernel")
    jit_cache_job.pack(str(work), str(out), "a")
    assert not out.exists()

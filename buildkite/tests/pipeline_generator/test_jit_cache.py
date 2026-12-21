"""Compile cache seeds for GPU test jobs (jit_cache.py, jit_cache_job.py)."""

import functools
import gzip
import http.server
import io
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time

import buildkite_step
import jit_cache
import jit_cache_job
import pytest
from step import Step

pytestmark = pytest.mark.usefixtures("fake_global_config")
QUEUES = "h200_35gb,l4-k8s,mithril-h100-pool,b200-k8s,amd_mi355_dpx"
KEY = "quantization"


def _render(monkeypatch, device, branch, queues=QUEUES, triggered="", **fields):
    """The step, or its AMD mirror when device is AMD's, and the upload step."""
    config = buildkite_step.get_global_config()
    monkeypatch.setitem(config, "branch", branch)
    monkeypatch.setitem(config, "only_step_keys", frozenset({KEY, f"amd-{KEY}"}))
    for name, value in {
        jit_cache.QUEUES_ENV_VAR: queues,
        "BUILDKITE_BRANCH": branch,
        "BUILDKITE_PULL_REQUEST": "false" if branch == "main" else "1",
        "BUILDKITE_REPO": "https://github.com/vllm-project/vllm.git",
        "BUILDKITE_SOURCE": "trigger_job" if triggered else "webhook",
        "BUILDKITE_TRIGGERED_FROM_BUILD_ID": triggered,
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


DEVICES = ["h200_35gb", "l4", "h100", "b200-k8s", "mi355_dpx"]


@pytest.mark.parametrize("device", DEVICES)
def test_a_pull_request_only_fetches_and_main_also_uploads(device, monkeypatch):
    rendered, upload = _render(monkeypatch, device, "pr-branch")
    script = _script(rendered)
    (name,) = re.findall(rf"start {jit_cache.SEED_URL} (\S+) ", script)
    assert name.endswith(f"-{rendered.key}-${{BUILDKITE_PARALLEL_JOB:-0}}")
    assert script.index(" start ") < script.index("pytest quantization")
    assert jit_cache.PACK_COMMAND not in script and upload is None

    rendered, upload = _render(monkeypatch, device, "main")
    script = _script(rendered)
    assert script.index("pytest quantization") < script.index(jit_cache.PACK_COMMAND)
    assert name in script[script.index(jit_cache.PACK_COMMAND) :]
    assert rendered.key in upload.depends_on
    assert upload.soft_fail and upload.agents == {"queue": "small_cpu_queue_postmerge"}
    if device == "h200_35gb":  # its container has no agent to upload with
        assert rendered.plugins[0]["docker#v5.2.0"]["mount_buildkite_agent"] is True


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
    assert rendered.deferred and " start " in _script(rendered)
    assert jit_cache.PACK_COMMAND not in _script(rendered) and upload is None


@pytest.mark.parametrize(
    "device, queues, fnrec, fields",
    [
        ("h200_35gb", "", "", {}),  # the default
        ("h200_35gb", "b200-k8s", "", {}),
        ("h200_35gb", QUEUES, "1", {}),
        ("h200_35gb", QUEUES, "", {"num_nodes": 2, "num_devices": 1}),
        ("h200_35gb", QUEUES, "", {"no_plugin": True}),
        ("mi355_dpx", QUEUES, "", {"mirror": {"amd": {"device": "mi355_dpx"}}}),  # dind
        ("mi355_dpx", "h200_35gb", "", {}),  # only the mirrored step's queue is on
    ],
)
def test_other_steps_are_untouched(device, queues, fnrec, fields, monkeypatch):
    monkeypatch.setenv("VLLM_CI_FNREC", fnrec)
    rendered, upload = _render(monkeypatch, device, "main", queues, **fields)
    assert jit_cache.ROOT not in _script(rendered)
    assert upload is None or rendered.key not in upload.depends_on


@pytest.mark.parametrize("stack", jit_cache.NIGHTLY_STACKS)
def test_nightly_stacks_neither_use_nor_replace_seeds(stack, monkeypatch):
    monkeypatch.setenv(stack, "1")
    rendered, upload = _render(monkeypatch, "l4", "main")
    assert jit_cache.ROOT not in _script(rendered) and upload is None


def test_a_native_amd_step_uses_its_own_queue(monkeypatch):
    step = Step(
        label="Native",
        device="mi300_1",
        commands=["pytest"],
        mirror={"amd": {"device": "mi355_dpx", "dind": False}},
        dind=False,
    )
    for queue, seeded in (("amd_mi300_1", True), ("amd_mi355_dpx", False)):
        monkeypatch.setenv(jit_cache.QUEUES_ENV_VAR, queue)
        start, _ = buildkite_step._jit_cache_commands(step, "amd")
        assert (f"{queue}-native-" in "".join(start)) == seeded


def test_an_unknown_queue_fails_the_generator(monkeypatch):
    with pytest.raises(ValueError, match="unknown queues"):
        _render(monkeypatch, "l4", "main", "l4-k8s,no-such-queue")


def test_cache_work_does_not_eat_the_steps_timeout(monkeypatch):
    cold, _ = _render(monkeypatch, "l4", "main", queues="")
    warm, _ = _render(monkeypatch, "l4", "main")
    assert warm.timeout_in_minutes == cold.timeout_in_minutes + jit_cache.EXTRA_MINUTES


@pytest.fixture
def shell(tmp_path):
    """Run a script with stand-ins for the tools it calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def run(script, **tools):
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


@pytest.mark.parametrize("device", ["b200-k8s", "mi355_dpx"])  # lines, or joined by &&
@pytest.mark.parametrize("keep_going", ["", "1"])
@pytest.mark.parametrize("tests_rc", [0, 3])
@pytest.mark.parametrize("python_rc", [0, 1])
def test_the_step_keeps_its_own_result(
    device, keep_going, tests_rc, python_rc, shell, tmp_path, monkeypatch
):
    monkeypatch.setenv("CONTINUE_ON_FAILURE", keep_going)
    monkeypatch.setattr(jit_cache, "ROOT", str(tmp_path))
    monkeypatch.setattr(jit_cache, "PACKED", str(tmp_path))
    # Under `set -e` a failure in the middle of a command fails the step.
    tests = "pytest quantization" + ("" if keep_going else "\ntrue")
    rendered, _ = _render(
        monkeypatch, device, "main", working_dir=None, commands=[tests]
    )
    out = shell(
        _script(rendered),
        pytest=f"echo tests ran; exit {tests_rc}",
        python3=f'[ "$2" = pack ] && echo packed; exit {python_rc}',
        buildkite_agent="echo uploaded; exit 1",  # a failed upload fails nothing
        amd_smi="",
    )
    assert "tests ran" in out.stdout
    assert (out.returncode == 0) == (tests_rc == 0)
    assert ("packed" in out.stdout) == (tests_rc == 0)
    assert ("uploaded" in out.stdout) == (tests_rc == python_rc == 0)


def test_one_failed_upload_does_not_stop_the_others(shell, tmp_path, monkeypatch):
    _, upload = _render(monkeypatch, "l4", "main")
    out = shell(
        "\n".join(upload.commands).replace("$$", "$"),
        buildkite_agent="""
if [ "$2" = search ]; then printf 'jit-cache/k/a.tar.gz\\njit-cache/k/b.tar.gz\\n'
else mkdir -p jit-cache/k; touch "$3"; [ "$3" != jit-cache/k/a.tar.gz ]; fi""",
        aws='echo "$4"; ls jit-cache/k',
    )
    assert out.returncode == 1
    assert out.stdout.split() == [
        "s3://vllm-ci-selector/ci/jit-cache/k/b.tar.gz",
        "b.tar.gz",  # one on disk at a time
    ]


# The job's side.


@pytest.fixture
def bucket(tmp_path):
    """A stand-in for the bucket: its directory for this toolchain, its URL."""
    root = tmp_path / "bucket" / jit_cache_job.toolchain()
    root.mkdir(parents=True)
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=str(root.parent)
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture(autouse=True)
def _disk(monkeypatch):
    """Room whatever the test host has; a test can fill it."""
    usage = {"free": 1 << 50}
    real = shutil.disk_usage("/")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: real._replace(**usage))
    return usage


def _write(root, files):
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)


def _tarball(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_what_main_compiles_reaches_the_next_job_and_nothing_else(tmp_path, bucket):
    root, url = bucket
    main, pr = tmp_path / "main", tmp_path / "pr"
    kept = {
        "triton/abc/k.cubin": b"kernel",
        "vllm/deep_gemm/cache/k/kernel.cubin": b"kernel",
        "vllm/deep_gemm/cache/k/.committed": b"",
        "vllm/flashinfer_autotune_cache/0.7/h/autotune.json": b"{}",
        "flashinfer/.cache/flashinfer/0.7/cached_ops/m/m.so": b"so",
    }
    jit_cache_job.start(url, "a-0", str(main))  # cold: nothing in the bucket yet
    _write(main, kept)
    _write(
        main,
        {
            "triton/abc/k.lock": b"",
            "flashinfer/.cache/flashinfer/0.7/cached_ops/n/build.ninja": b"",
            "flashinfer/.cache/flashinfer/0.7/cached_ops/n/obj/n.o": b"o",
            "flashinfer/.cache/flashinfer/0.7/generated/g.cu": b"",
            "vllm/torch_compile_cache/0123abcd/a.py": b"",
            "vllm/gpu_p2p_access_cache_for_0,1.json": b"{}",
        },
    )
    os.symlink("/etc/passwd", main / "triton" / "link")
    jit_cache_job.pack(str(main), str(root.parent), "a-0")
    assert os.listdir(root) == ["a-0.tar.gz"]

    jit_cache_job.start(url, "a-0", str(pr))
    assert jit_cache_job._files(str(pr)) == sorted(kept)
    assert sum(len(files) for _, _, files in os.walk(pr)) == len(kept)

    # Rewritten with the same bytes, or touched on a hit: nothing to upload.
    _write(pr, {"triton/abc/k.cubin": b"kernel"})
    os.utime(pr / "vllm/deep_gemm/cache/k/.committed", (0, 0))
    jit_cache_job.pack(str(pr), str(tmp_path / "out"), "a-0")
    assert not (tmp_path / "out").exists()
    _write(pr, {"triton/abc/k.cubin": b"kernal"})  # same size, new content
    jit_cache_job.pack(str(pr), str(tmp_path / "out"), "a-0")
    assert list((tmp_path / "out").rglob("*.tar.gz"))


def _bad_crc():
    """One byte changed in a stored block, and padding after the tar's end
    marker: the archive reads cleanly, only the gzip trailer tells."""
    packed = bytearray(
        gzip.compress(_tarball({"triton/a": os.urandom(1 << 16)}) + bytes(1 << 16))
    )
    packed[2000] ^= 0xFF
    return bytes(packed)


GOOD = gzip.compress(_tarball({"triton/a": os.urandom(1 << 16)}))


@pytest.mark.parametrize(
    "seed",
    [
        GOOD[: 1 << 15],
        _bad_crc(),
        gzip.compress(_tarball({"triton/a": b"x", "../escaped": b"x"})),
        b"not a tarball",
        "disk full",
        "slow",
        "unreachable",
    ],
    ids=lambda seed: seed if isinstance(seed, str) else None,
)
def test_an_unusable_seed_leaves_the_job_cold(
    seed, tmp_path, bucket, _disk, monkeypatch, capsys
):
    root, url = bucket
    (root / "a-0.tar.gz").write_bytes(GOOD if isinstance(seed, str) else seed)
    if seed == "disk full":
        _disk["free"] = 1 << 19
    if seed == "unreachable":
        url = "http://127.0.0.1:9"
    if seed == "slow":  # inside os.walk, which swallows an OSError
        scandir = os.scandir
        monkeypatch.setattr(jit_cache_job, "START_SECONDS", 1)
        monkeypatch.setattr(os, "scandir", lambda p: time.sleep(1.5) or scandir(p))
    work = tmp_path / "job" / "work"
    jit_cache_job.start(url, "a-0", str(work))
    out = capsys.readouterr()
    assert "running cold" in out.err
    assert f"export TRITON_CACHE_DIR={work}/triton" in out.out
    monkeypatch.undo()
    assert os.listdir(work) == [] and os.listdir(work.parent) == ["work"]
    # Its cold caches must not replace the seed it missed.
    _write(work, {"triton/b": b"kernel"})
    with pytest.raises(FileNotFoundError):
        jit_cache_job.pack(str(work), str(tmp_path / "out"), "a-0")
    assert not (tmp_path / "out").exists()


def test_a_full_seed_rolls_over_to_the_entries_the_job_added(
    tmp_path, bucket, monkeypatch
):
    root, url = bucket
    entry = "vllm/deep_gemm/cache/k"
    old = {"triton/old/k.cubin": bytes(900), f"{entry}/.committed": b""}
    (root / "a-0.tar.gz").write_bytes(gzip.compress(_tarball(old)))
    work, out = tmp_path / "work", tmp_path / "out"
    jit_cache_job.start(url, "a-0", str(work))
    _write(work, {f"{entry}/kernel.cubin": bytes(200)})
    monkeypatch.setattr(jit_cache_job, "MAX_BYTES", 1000)
    jit_cache_job.pack(str(work), str(out), "a-0")
    (packed,) = out.rglob("*.tar.gz")
    with tarfile.open(packed) as tar:
        # Whole entries: a completion marker never without its kernel.
        assert tar.getnames() == [f"{entry}/.committed", f"{entry}/kernel.cubin"]

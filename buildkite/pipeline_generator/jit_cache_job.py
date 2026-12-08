"""Persistent compile and JIT caches, inside a CI job's container.

    jit_cache_job.py start SEED_ROOT WORK
        Copy this toolchain's seed (SEED_ROOT/<key>) into WORK, a directory
        only this job writes, and print the shell exports that point
        torch.compile, Inductor, Triton, DeepGEMM and FlashInfer at it.
    jit_cache_job.py publish WORK SEED_ROOT MAX_MB
        Main builds only: add WORK's new files to the seed, each copied beside
        its target and renamed into place, then keep SEED_ROOT under MAX_MB.

SEED_ROOT is a host directory every job on the node mounts: read-only on pull
requests, writable on main. Every entry in these caches is keyed by its
content (vLLM: config and traced source; Inductor: graph and torch version;
Triton: kernel source, version and GPU; FlashInfer: version, arch and kernel
parameters), so the seed is split only by what those keys leave out: the
installed compilers and the GPU. Autotune results are kept: Triton's and
FlashInfer's are keyed the same way. Ninja build trees, generated sources and
JIT logs are not kept (as in FlashInfer's own CI).
Standard library only: it runs in the test image's python3.
"""

import fcntl
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from importlib import metadata

PACKAGES = ("torch", "triton", "flashinfer-python", "nvidia-cutlass-dsl")
STALE_SECONDS = 7 * 24 * 3600  # a toolchain unused for a week leaves the node
META = "meta.json"  # a CuTe-DSL module is usable once its meta.json is there


def toolchain_key() -> str:
    parts = []
    for package in PACKAGES:
        try:
            parts.append(f"{package}={metadata.version(package)}")
        except metadata.PackageNotFoundError:
            pass
    try:
        gpu = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,compute_cap",
                "--format=csv,noheader",
                "-i",
                "0",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        gpu = "no-gpu"
    raw = ";".join(parts + [gpu])
    readable = re.sub(r"[^A-Za-z0-9.+=_-]+", "_", gpu)[:40]
    return f"{readable}-{hashlib.sha256(raw.encode()).hexdigest()[:16]}"


def size_mb(path: str) -> int:
    out = subprocess.run(["du", "-sm", path], capture_output=True, text=True)
    return int(out.stdout.split()[0]) if out.returncode == 0 and out.stdout else 0


def prune(root: str) -> None:
    """Drop what must not move between jobs: Ninja build trees (their mtimes
    and paths are the image's), generated sources, logs."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        if "build.ninja" in filenames and "/cached_ops/" in dirpath + "/":
            shutil.rmtree(dirpath, ignore_errors=True)
            dirnames[:] = []
            continue
        for name in list(dirnames):
            parts = os.path.join(dirpath, name).split(os.sep)
            if name == "generated" and ".cache" in parts and "flashinfer" in parts:
                shutil.rmtree(os.path.join(dirpath, name), ignore_errors=True)
                dirnames.remove(name)
        for name in filenames:
            if name == "flashinfer_jit.log":
                os.remove(os.path.join(dirpath, name))


def start(seed_root: str, work: str, max_mb: int) -> None:
    key = toolchain_key()
    seed = os.path.join(seed_root, key)
    os.makedirs(work, exist_ok=True)
    began = time.time()
    note = "no seed yet"
    if os.path.isdir(seed):
        if size_mb(seed) > max_mb:
            note = f"seed over {max_mb} MB, skipped"
        elif subprocess.run(["cp", "-a", seed + "/.", work + "/"]).returncode == 0:
            subprocess.run(
                ["chmod", "-R", "u+w", work]
            )  # the copy is the job's to write
            note = f"seed copied ({size_mb(work)} MB)"
        else:
            # A half-copied module would load a truncated object: run cold.
            shutil.rmtree(work, ignore_errors=True)
            os.makedirs(work, exist_ok=True)
            note = "seed copy failed, running cold"
    print(f"jit cache {key}: {note} in {time.time() - began:.1f} s", file=sys.stderr)
    exports = {
        "CI_JIT_CACHE_KEY": key,
        "VLLM_CACHE_ROOT": os.path.join(
            work, "vllm"
        ),  # torch.compile, Inductor, DeepGEMM
        "TRITON_CACHE_DIR": os.path.join(work, "triton"),
        "FLASHINFER_WORKSPACE_BASE": os.path.join(work, "flashinfer"),
        "FLASHINFER_CUTE_DSL_STRICT_CACHE_KEY": "1",
    }
    for name, value in exports.items():
        print(f"export {name}={shlex.quote(value)}")


def _publish_file(src: str, dst: str) -> bool:
    if os.path.islink(src) or not os.path.isfile(src):
        return False
    if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src):
        return False
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = os.path.join(
        os.path.dirname(dst), f".{os.path.basename(dst)}.{uuid.uuid4().hex}.tmp"
    )
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)  # atomic: a reader sees the old file or the whole new one
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return True


def trim(seed_root: str, keep: str, max_mb: int) -> None:
    """Keep the node's seed root under max_mb: toolchains unused for a week go
    first, then the least recently used, and last the current one."""
    now = time.time()
    others = sorted(
        (os.path.getmtime(p), p)
        for p in (os.path.join(seed_root, d) for d in os.listdir(seed_root))
        if os.path.isdir(p) and p != keep
    )
    for mtime, path in others:
        if now - mtime > STALE_SECONDS:
            shutil.rmtree(path, ignore_errors=True)
    others = [(m, p) for m, p in others if os.path.isdir(p)]
    while size_mb(seed_root) > max_mb and others:
        shutil.rmtree(others.pop(0)[1], ignore_errors=True)
    if size_mb(seed_root) > max_mb:
        print(
            f"jit cache: over {max_mb} MB with one toolchain, clearing it",
            file=sys.stderr,
        )
        shutil.rmtree(keep, ignore_errors=True)


def publish(work: str, seed_root: str, max_mb: int) -> None:
    key = os.environ.get("CI_JIT_CACHE_KEY") or toolchain_key()
    seed = os.path.join(seed_root, key)
    prune(work)
    added = 0
    with open(os.path.join(seed_root, ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one main job writes or trims at a time
        for dirpath, _, filenames in os.walk(work):
            rel = os.path.relpath(dirpath, work)
            for name in sorted(filenames, key=lambda n: n == META):
                if name.endswith(".tmp") or name.endswith(".lock"):
                    continue
                added += _publish_file(
                    os.path.join(dirpath, name),
                    os.path.normpath(os.path.join(seed, rel, name)),
                )
        if os.path.isdir(seed):
            os.utime(seed)
        trim(seed_root, seed, max_mb)
    print(f"jit cache {key}: published {added} files", file=sys.stderr)


def main(argv) -> int:
    command, *args = argv
    if command == "start":
        seed_root, work = args[:2]
        start(seed_root, work, int(args[2]) if len(args) > 2 else 20480)
    elif command == "publish":
        work, seed_root, max_mb = args
        publish(work, seed_root, int(max_mb))
    else:
        raise SystemExit(f"unknown command {command}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as error:  # a cache must never fail the job
        print(f"jit cache: {error!r}; continuing without it", file=sys.stderr)
        sys.exit(0)

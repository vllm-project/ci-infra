"""Keep compile and JIT caches across CI jobs, inside a job's container.

    jit_cache_job.py start SEED_URL NAME WORK
        Fetch SEED_URL/<toolchain>/NAME.tar.gz into WORK, a directory only
        this job writes, and print the shell exports that point Triton,
        DeepGEMM and FlashInfer at it.
    jit_cache_job.py pack WORK OUT NAME
        If WORK holds files its seed did not, write them all to
        OUT/<toolchain>/NAME.tar.gz, which the build uploads.

Every entry in these caches is keyed by its content (kernel source or
parameters, compiler version, GPU architecture), so a stale seed is only
partly useful, never wrong. A missing, unreadable or slow seed leaves the job
cold, never failed. Standard library only: it runs in the test image's python3.
"""

import contextlib
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.request
from importlib import metadata

PACKAGES = ("torch", "triton", "flashinfer-python", "nvidia-cutlass-dsl")
GB = 10**9
MAX_SEED = 1 * GB  # unpacked; a step with more keeps its last seed
MIN_FREE_DISK = 10 * GB  # with less, the job runs cold
# Kept under VLLM_CACHE_ROOT: compiler and autotune state keyed by its inputs.
# The rest (torch.compile and its Inductor cache, keyed by the vLLM version;
# model info; P2P probes; startup plans) is per commit or per node.
VLLM_KEEP = ("deep_gemm", "flashinfer_autotune_cache")


def toolchain() -> str:
    """Python and the installed compilers: a version bump starts new seeds."""
    versions = {"python": sys.implementation.cache_tag}
    for package in PACKAGES:
        with contextlib.suppress(metadata.PackageNotFoundError):
            versions[package] = metadata.version(package)
    digest = hashlib.sha256(json.dumps(versions).encode()).hexdigest()[:16]
    torch = re.sub(r"[^A-Za-z0-9.-]+", "_", versions.get("torch", "none"))
    return f"torch-{torch}-{digest}"


def _files(root: str) -> list:
    """What may move between jobs. Not vLLM state outside VLLM_KEEP, Ninja
    build trees (their mtimes and paths are the image's), generated sources,
    logs, locks, temporaries or links."""
    kept = []
    for dirpath, dirnames, filenames in os.walk(root):
        if "build.ninja" in filenames:
            dirnames.clear()
            continue
        for name in filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            top, *rest = rel.split(os.sep)
            if not (
                (top == "vllm" and rest[0] not in VLLM_KEEP)
                or (top == "flashinfer" and "generated" in rest)
                or name.endswith((".lock", ".tmp", "flashinfer_jit.log"))
                or os.path.islink(path)
            ):
                kept.append(rel)
    return sorted(kept)


def _digests(root: str) -> dict:
    digests = {}
    for rel in _files(root):
        with open(os.path.join(root, rel), "rb") as f:
            digests[rel] = hashlib.file_digest(f, "sha256").hexdigest()
    return digests


def _fetch(url: str, work: str) -> str:
    free = shutil.disk_usage(work).free
    if free < MIN_FREE_DISK:
        raise OSError(f"only {free / GB:.1f} GB of disk free")
    try:
        response = urllib.request.urlopen(url, timeout=10)
    except urllib.error.HTTPError as error:
        if error.code in (403, 404):  # S3 answers 403 for a missing key
            return f"no seed yet (HTTP {error.code})"
        raise
    with response, gzip.GzipFile(fileobj=response) as unzipped:
        with tarfile.open(fileobj=unzipped, mode="r|") as tar:
            tar.extractall(work, filter="data")
        while unzipped.read(1 << 20):  # to the end, where gzip checks the CRC
            pass
    return "seed fetched"


def _seed_list(work: str) -> str:
    return work.rstrip("/") + ".seed.json"  # beside WORK, so never packed with it


def start(seed_url: str, name: str, work: str) -> None:
    began = time.monotonic()
    os.makedirs(work, exist_ok=True)
    try:
        key = toolchain()
        note = _fetch(f"{seed_url}/{key}/{name}.tar.gz", work)
        seed = {"toolchain": key, "files": _digests(work)}
        with open(_seed_list(work), "w") as f:
            json.dump(seed, f)
    except Exception as error:
        # A half-restored entry could load a truncated object: run cold. With
        # no seed list, pack does not replace the seed this job missed.
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work, exist_ok=True)
        note = f"no seed ({error!r}), running cold"
    print(f"jit cache: {note} in {time.monotonic() - began:.1f} s", file=sys.stderr)
    exports = {
        "VLLM_CACHE_ROOT": os.path.join(work, "vllm"),  # DeepGEMM, autotune
        "TRITON_CACHE_DIR": os.path.join(work, "triton"),
        "FLASHINFER_WORKSPACE_BASE": os.path.join(work, "flashinfer"),
        "FLASHINFER_CUTE_DSL_STRICT_CACHE_KEY": "1",
    }
    for variable, value in exports.items():
        print(f"export {variable}={shlex.quote(value)}")


def pack(work: str, out: str, name: str) -> None:
    if not os.path.exists(_seed_list(work)):
        print("jit cache: the seed was not restored, not packing", file=sys.stderr)
        return
    with open(_seed_list(work)) as f:
        seed = json.load(f)
    files = _digests(work)
    size = sum(os.path.getsize(os.path.join(work, rel)) for rel in files)
    summary = f"{len(files)} files, {size / GB:.2f} GB"
    if (
        files.items() <= seed["files"].items()  # nothing new
        or size > MAX_SEED
        or shutil.disk_usage(work).free < MIN_FREE_DISK
    ):
        print(f"jit cache: not packed: {summary}", file=sys.stderr)
        return
    target = os.path.join(out, seed["toolchain"], f"{name}.tar.gz")
    os.makedirs(os.path.dirname(target))
    with tarfile.open(target, "w:gz", compresslevel=1) as tar:
        for rel in files:
            tar.add(os.path.join(work, rel), arcname=rel)
    print(f"jit cache: packed {summary}", file=sys.stderr)


if __name__ == "__main__":
    {"start": start, "pack": pack}[sys.argv[1]](*sys.argv[2:])

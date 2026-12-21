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
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from importlib import metadata

PACKAGES = ("torch", "triton", "flashinfer-python", "nvidia-cutlass-dsl")
MAX_BYTES = 1 << 30  # one seed, unpacked
START_SECONDS = 60  # a seed slower than this to restore is dropped for a cold run
ROOM = 10  # the cache takes at most a tenth of the disk space left
# Kept under VLLM_CACHE_ROOT: compiler and autotune state keyed by its inputs.
# The rest (torch.compile and its Inductor cache, keyed by the vLLM version;
# model info; P2P probes; startup plans) is per commit or per node.
VLLM_KEEP = ("deep_gemm", "flashinfer_autotune_cache")


class Deadline(Exception):
    """Not an OSError, which os.walk would swallow."""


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


def _need_room(path: str, size: int) -> None:
    free = shutil.disk_usage(path).free
    if size * ROOM > free:
        raise OSError(f"{size >> 20} MB is over 1/{ROOM} of {free >> 20} MB free")


def _fetch(url: str, work: str) -> str:
    try:
        response = urllib.request.urlopen(url, timeout=30)
    except urllib.error.HTTPError as error:
        if error.code in (403, 404):  # S3 answers 403 for a missing key
            return f"no seed yet (HTTP {error.code})"
        raise
    with response, tempfile.TemporaryFile() as f:
        size = int(response.headers["Content-Length"])
        _need_room(tempfile.gettempdir(), size)
        shutil.copyfileobj(response, f, 1 << 20)
        if f.tell() != size:
            raise OSError(f"got {f.tell()} of {size} bytes")
        f.seek(0)
        with tarfile.open(fileobj=f, mode="r:gz") as tar:
            unpacked = sum(m.size for m in tar.getmembers())
            _need_room(work, unpacked)
            tar.extractall(work, filter="data")
            # Read on to the gzip trailer, so a bad CRC fails before any use.
            while tar.fileobj.read(1 << 20):
                pass
    return f"seed fetched ({size >> 20} MB, {unpacked >> 20} MB unpacked)"


def _seed_list(work: str) -> str:
    return work.rstrip("/") + ".seed.json"  # beside WORK, so never packed with it


def _too_slow(signum, frame):
    raise Deadline(f"seed took over {START_SECONDS} s")


def start(seed_url: str, name: str, work: str) -> None:
    began = time.monotonic()
    os.makedirs(work, exist_ok=True)
    signal.signal(signal.SIGALRM, _too_slow)
    signal.alarm(START_SECONDS)
    try:
        key = toolchain()
        note = _fetch(f"{seed_url}/{key}/{name}.tar.gz", work)
        seed = {"toolchain": key, "files": _digests(work)}
        with open(_seed_list(work), "w") as f:
            json.dump(seed, f)
    except Exception as error:
        signal.alarm(0)  # nothing may interrupt the cleanup
        # A half-restored entry could load a truncated object: run cold. And
        # leave no seed list, so pack does not replace the seed it missed.
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            os.remove(_seed_list(work))
        note = f"no seed ({error!r}), running cold"
    finally:
        signal.alarm(0)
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
    with open(_seed_list(work)) as f:
        seed = json.load(f)
    digests = _digests(work)
    new = [rel for rel, digest in digests.items() if seed["files"].get(rel) != digest]

    def size(files):
        return sum(os.path.getsize(os.path.join(work, rel)) for rel in files)

    members = list(digests)
    if size(members) > MAX_BYTES:
        # The entries this job added, whole, start a new seed.
        entries = {os.path.dirname(rel) for rel in new}
        members = [rel for rel in members if os.path.dirname(rel) in entries]
    if not new or size(members) > MAX_BYTES:
        print(f"jit cache: {len(new)} new files, not packed", file=sys.stderr)
        return
    target = os.path.join(out, seed["toolchain"], f"{name}.tar.gz")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    _need_room(os.path.dirname(target), size(members))
    # Renamed when whole: the upload's glob matches no partial archive.
    with tarfile.open(target + ".tmp", "w:gz", compresslevel=1) as tar:
        for rel in members:
            tar.add(os.path.join(work, rel), arcname=rel)
    os.replace(target + ".tmp", target)
    print(f"jit cache: packed {len(members)} files, {len(new)} new", file=sys.stderr)


if __name__ == "__main__":
    try:
        {"start": start, "pack": pack}[sys.argv[1]](*sys.argv[2:])
    except Exception as error:  # a cache must never fail the job
        print(f"jit cache: {error!r}; continuing without it", file=sys.stderr)

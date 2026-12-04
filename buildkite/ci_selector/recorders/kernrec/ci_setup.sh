#!/bin/sh
# Sourced before CI workloads. CUDA uses the shipped CUPTI tool; ROCm builds
# our tool against the image's preprovisioned ROCProfiler SDK. Setup failures
# leave the workload runnable and an unavailable recording sidecar.
#
# POSIX sh only: NVIDIA docker jobs source this from /bin/sh (dash), AMD jobs
# from bash. test_ci_setup.sh runs every case under both.

kernrec_write_sidecar() {
  [ -n "${KERNREC_DIR:-}" ] && [ -d "$KERNREC_DIR" ] || return 0
  "${KERNREC_PYTHON:-python3}" - "${1:-null}" <<'PY' 2>/dev/null || true
import importlib.metadata
import json
import os
import platform
import sys
from pathlib import Path

env = os.environ
versions = {}
if env.get("KERNREC_SDK_VERSION"):
    versions["rocprofiler-sdk"] = env["KERNREC_SDK_VERSION"]
for package in ("torch", "amd-aiter", "triton", "pytorch-triton-rocm"):
    try:
        versions[package] = importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        pass
try:
    versions["rocm"] = (
        Path(env.get("ROCM_PATH", "/opt/rocm")) / ".info" / "version"
    ).read_text().strip()
except OSError:
    pass
names = {"ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES",
         "HSA_OVERRIDE_GFX_VERSION", "VLLM_WORKER_MULTIPROC_METHOD",
         "VLLM_WORKER_SHUTDOWN_TIMEOUT_SECONDS"}
backend = env.get("KERNREC_BACKEND", "cuda")
data = {
    "step_key": env.get("BUILDKITE_STEP_KEY", ""),
    "label": env.get("BUILDKITE_LABEL", ""),
    "job_id": env.get("BUILDKITE_JOB_ID", "local"),
    "build": env.get("BUILDKITE_BUILD_NUMBER", ""),
    "commit": env.get("BUILDKITE_COMMIT", ""),
    "parallel_job": env.get("BUILDKITE_PARALLEL_JOB", ""),
    "parallel_job_count": env.get("BUILDKITE_PARALLEL_JOB_COUNT", ""),
    "exit_status": None if sys.argv[1] == "null" else int(sys.argv[1]),
    "host": platform.node(),
    "backend": backend,
    "recorder": "rocprofiler-sdk" if backend == "rocm" else "cupti",
    "collection_available": env.get("KERNREC_COLLECTION_AVAILABLE") == "1",
    "collection_error": env.get("KERNREC_COLLECTION_ERROR") or None,
    "provenance": {
        "ci_infra_branch": env.get("KERNREC_BRANCH", env.get("VLLM_CI_BRANCH", "main")),
        "versions": versions,
        "expected_rocprofiler_sdk": env.get("KERNREC_SDK_VERSION") if backend == "rocm" else None,
        "environment": {key: value for key, value in sorted(env.items())
                        if key in names or key.startswith("VLLM_ROCM_USE_AITER")},
    },
}
path = Path(env["KERNREC_DIR"]) / "kernrec.json"

# Initializes the GPU like a workload process would, so the recorder loads.
PROBE = r"""
import ctypes
import sys
library = ctypes.CDLL(sys.argv[2])
status = getattr(library, "cuInit" if sys.argv[1] == "cuda" else "hipInit")(0)
if status:
    sys.exit("GPU init returned %d" % status)
"""


def hip_library():
    """The HIP runtime torch's HIP library resolves here, else the system one."""
    import glob
    import importlib.util
    import re
    import subprocess
    try:
        spec = importlib.util.find_spec("torch")
    except (ImportError, ValueError):
        spec = None
    if spec and spec.origin:
        lib = Path(spec.origin).parent / "lib"
        try:
            linked = subprocess.run(["ldd", str(lib / "libtorch_hip.so")], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=10).stdout
            match = re.search(r"libamdhip64\.so\S* => (/\S+)", linked)
            if match:
                return match.group(1)
        except (OSError, subprocess.SubprocessError):
            pass
        bundled = sorted(glob.glob(str(lib / "libamdhip64.so*")))
        if bundled:
            return bundled[0]
    system = Path(env.get("ROCM_PATH", "/opt/rocm")) / "lib" / "libamdhip64.so"
    return str(system) if system.exists() else "libamdhip64.so"


# An armed job that passed and left no recording either ran no GPU process or
# lost its recorder. Show the recorder loads here, writing outside the upload.
# Whether the recording proves it is kernel_table's call (_empty_probe_ok).
def empty_probe():
    import resource
    import shutil
    import signal
    import subprocess
    import tempfile
    scratch = tempfile.mkdtemp(prefix="kernrec-probe-")
    try:
        library = "libcuda.so.1" if backend == "cuda" else hip_library()
        process = subprocess.Popen(
            [sys.executable, "-S", "-c", PROBE, backend, library], cwd=scratch,
            env=dict(env, KERNREC_DIR=scratch), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
        try:
            _, stderr = process.communicate(timeout=float(env.get("KERNREC_PROBE_TIMEOUT") or 60))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                # Stuck in the driver: leave it rather than hold the job.
                return {"ok": False, "detail": "GPU init probe hung in " + library}
            return {"ok": False, "detail": "GPU init probe timed out in " + library}
        if process.returncode:
            status = process.returncode
            detail = ("probe killed by signal %d" % -status if status < 0
                      else "probe exited %d" % status)
            lines = [line for line in stderr.decode(errors="replace").splitlines()
                     if line.strip() and not line.startswith("***")]
            return {"ok": False, "detail": (detail + (": " + lines[-1] if lines else ""))[:400]}
        files = sorted(Path(scratch).iterdir())
        if len(files) != 1 or not files[0].name.startswith("kern."):
            return {"ok": False, "detail": "probe wrote %d files with %s, expected one recording"
                    % (len(files), library)}
        return {"ok": True, "detail": "recorder loaded with " + library,
                "recording": files[0].read_text(errors="replace")[:4096]}
    except Exception as error:
        return {"ok": False, "detail": ("probe failed: %r" % error)[:300]}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if data["exit_status"] is not None:
    # Inventory at finish, so the collector can tell a partial download apart.
    data["recordings"] = sorted(p.name for p in Path(env["KERNREC_DIR"]).glob("kern.*.txt"))
    try:
        previous = json.loads(path.read_text())
    except (OSError, ValueError):
        previous = None
    # The setup sidecar must still be there: a wiped job directory is not empty.
    if (data["exit_status"] == 0 and data["collection_available"]
            and not data["collection_error"] and not data["recordings"]
            and backend in ("cuda", "rocm") and isinstance(previous, dict)
            and previous.get("collection_available") is True):
        # kernrec_finish can run twice (generator command, then EXIT trap).
        if previous.get("recordings") == [] and isinstance(previous.get("empty_probe"), dict):
            data["empty_probe"] = previous["empty_probe"]
        else:
            data["empty_probe"] = empty_probe()
temporary = path.with_suffix(".json.tmp")
temporary.write_text(json.dumps(data, indent=2) + "\n")
temporary.chmod(0o666)
temporary.replace(path)
PY
}

# Whether $1 already holds a kern.*.txt recording, without a bash-only glob test.
kernrec_has_recordings() {
  for kernrec_file in "$1"/kern.*.txt; do
    [ -e "$kernrec_file" ] && return 0
  done
  return 1
}

kernrec_finish() {
  local rc="${1:-0}"
  kernrec_write_sidecar "$rc"
  if [ -n "${KERNREC_ROOT:-}" ]; then
    chmod -R a+rwX "$KERNREC_ROOT/.kernrec" 2>/dev/null || true
  fi
}

# Installs a startup hook module ($3) next to a .pth in site-packages.
# CUDA: kernrec_torch.py makes CUPTI's single activity client step aside when a
# torch.profiler starts. ROCm: kernrec_rocm_kineto.py puts libtorch_cpu.so in the
# global scope before torch import, so Kineto registers with the SDK alongside
# the recorder. Best effort: on failure the step still records.
kernrec_install_torch_hook() {
  local dir="$1" base="$2" module="$3"
  if [ ! -s "$dir/$module.py" ]; then
    curl -sSfL --retry 3 --max-time 60 -o "$dir/$module.py.tmp" "$base/$module.py" \
      && mv "$dir/$module.py.tmp" "$dir/$module.py" || return 1
  fi
  KERNREC_TORCH_HOOK="$dir/$module.py" KERNREC_TORCH_MODULE="$module" "${KERNREC_PYTHON:-python3}" - <<'PY'
import os
import shutil
import site
import sys

target = os.environ.get("KERNREC_SITE_DIR") or next(
    (p for p in site.getsitepackages() if os.path.isdir(p)), None
)
if not target:
    sys.exit(1)
module = os.environ["KERNREC_TORCH_MODULE"]
shutil.copyfile(os.environ["KERNREC_TORCH_HOOK"], os.path.join(target, module + ".py"))
with open(os.path.join(target, module + ".pth"), "w") as pth:
    pth.write(f"import {module}\n")
PY
}

kernrec_setup() {
  local branch="${KERNREC_BRANCH:-${VLLM_CI_BRANCH:-main}}"
  local base="https://raw.githubusercontent.com/vllm-project/ci-infra/${branch}/buildkite/ci_selector/recorders/kernrec"
  local dir="${KERNREC_CACHE_DIR:-/tmp/kernrec/${BUILDKITE_JOB_ID:-local}}"
  local root="" candidate
  for candidate in "${KERNREC_CHECKOUT_PATH:-}" "${BUILDKITE_BUILD_CHECKOUT_PATH:-}" /workdir; do
    if [ -n "$candidate" ] && [ -d "$candidate" ]; then root="$candidate"; break; fi
  done
  [ -n "$root" ] || root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
  export KERNREC_ROOT="$root" KERNREC_DIR="$root/.kernrec/${BUILDKITE_JOB_ID:-local}"
  export KERNREC_BACKEND="${KERNREC_BACKEND:-cuda}"
  export KERNREC_COLLECTION_AVAILABLE=0 KERNREC_COLLECTION_ERROR="setup incomplete"
  unset KERNREC_SDK_VERSION
  mkdir -p "$KERNREC_DIR" && chmod 0777 "$root/.kernrec" "$KERNREC_DIR" || return 1
  kernrec_write_sidecar null
  # The generator also calls finish: another prelude may replace the EXIT trap.
  trap 'kernrec_finish $?' EXIT
  # The host found no checkout to upload from, so a recording here would be lost.
  if [ "${KERNREC_DISABLE:-}" = 1 ]; then
    KERNREC_COLLECTION_ERROR="checkout unavailable; recordings cannot be uploaded"
    return 1
  fi
  if [ "${KERNREC_ACTIVE_DIR:-}" != "$KERNREC_DIR" ] && kernrec_has_recordings "$KERNREC_DIR"; then
    KERNREC_COLLECTION_ERROR="existing recordings require a fresh job directory"
    return 1
  fi
  mkdir -p "$dir" || return 1

  case "$KERNREC_BACKEND" in
    cuda)
      if [ ! -s "$dir/libkernrec.so" ]; then
        KERNREC_COLLECTION_ERROR="CUDA recorder download failed"
        curl -sSfL --retry 3 --max-time 60 -o "$dir/libkernrec.so.tmp" "$base/libkernrec.so" \
          && mv "$dir/libkernrec.so.tmp" "$dir/libkernrec.so" || return 1
      fi
      local cupti
      cupti=$("${KERNREC_PYTHON:-python3}" - <<'PY' 2>/dev/null
import glob
import os
import sysconfig
root = os.path.join(sysconfig.get_paths()["purelib"], "nvidia")
hits = sorted(glob.glob(os.path.join(root, "**", "libcupti.so.1[0-9]"), recursive=True))
print(os.path.dirname(hits[0]) if hits else "")
PY
      )
      if [ -n "$cupti" ]; then
        export LD_LIBRARY_PATH="$cupti${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
      fi
      export CUDA_INJECTION64_PATH="$dir/libkernrec.so"
      export VLLM_WORKER_SHUTDOWN_TIMEOUT_SECONDS="${VLLM_WORKER_SHUTDOWN_TIMEOUT_SECONDS:-30}"
      kernrec_install_torch_hook "$dir" "$base" kernrec_torch \
        || echo "kernrec: torch.profiler hand-off not installed; a CUDA profiler in this step will see no GPU activity" >&2
      ;;
    rocm)
      # Torch import initializes the SDK before vLLM's first device call.
      # Respect workloads that explicitly require fork by leaving them unarmed.
      KERNREC_COLLECTION_ERROR="ROCm collection requires VLLM_WORKER_MULTIPROC_METHOD=spawn"
      [ "${VLLM_WORKER_MULTIPROC_METHOD:-spawn}" = spawn ] || return 1
      local rocm="${ROCM_PATH:-/opt/rocm}" sdk_include sdk_lib source file
      sdk_include="${ROCPROFILER_SDK_INCLUDE:-$rocm/include}"
      sdk_lib="${ROCPROFILER_SDK_LIB:-$rocm/lib}"
      KERNREC_COLLECTION_ERROR="preprovisioned ROCProfiler SDK or compiler unavailable"
      [ -f "$sdk_include/rocprofiler-sdk/rocprofiler.h" ] && [ -f "$sdk_lib/librocprofiler-sdk.so" ] || return 1
      command -v "${CXX:-g++}" >/dev/null 2>&1 || return 1
      KERNREC_COLLECTION_ERROR="another ROCProfiler tool is already configured"
      [ -z "${ROCP_TOOL_LIBRARIES:-}" ] || [ "$ROCP_TOOL_LIBRARIES" = "$dir/libkernrec_rocm.so" ] || return 1
      if [ ! -s "$dir/libkernrec_rocm.so" ]; then
        source="${KERNREC_SOURCE_DIR:-$dir/source}"
        mkdir -p "$source" || return 1
        if [ -z "${KERNREC_SOURCE_DIR:-}" ]; then
          KERNREC_COLLECTION_ERROR="ROCm recorder source download failed"
          for file in build-rocm.sh kernrec_rocm.cpp; do
            curl -sSfL --retry 3 --max-time 60 -o "$source/$file" "$base/$file" || return 1
          done
        fi
        KERNREC_COLLECTION_ERROR="ROCm recorder build failed; see setup.log"
        timeout 60 bash "$source/build-rocm.sh" "$dir/libkernrec_rocm.so.tmp" >"$KERNREC_DIR/setup.log" 2>&1 \
          && mv "$dir/libkernrec_rocm.so.tmp" "$dir/libkernrec_rocm.so" || return 1
      fi
      KERNREC_COLLECTION_ERROR="ROCProfiler SDK 1.3.2/1.3.5/1.4.1/1.4.2 runtime preflight failed; see preflight.log"
      timeout 10 "${KERNREC_PYTHON:-python3}" - "$sdk_lib/librocprofiler-sdk.so" "$dir/libkernrec_rocm.so" >"$KERNREC_DIR/preflight.log" 2>&1 <<'PY' || return 1
import ctypes
import sys
sdk = ctypes.CDLL(sys.argv[1])
version = [ctypes.c_uint32() for _ in range(3)]
sdk.rocprofiler_get_version.argtypes = [ctypes.POINTER(ctypes.c_uint32)] * 3
sdk.rocprofiler_get_version.restype = ctypes.c_int
status = sdk.rocprofiler_get_version(*(ctypes.byref(part) for part in version))
actual = tuple(part.value for part in version)
if status != 0 or actual not in {(1, 3, 2), (1, 3, 5), (1, 4, 1), (1, 4, 2)}:
    raise SystemExit(f"expected ROCProfiler SDK 1.3.2, 1.3.5, 1.4.1 or 1.4.2, got {actual}, status={status}")
ctypes.CDLL(sys.argv[2])
print("ROCProfiler SDK %d.%d.%d and recorder dependencies loaded" % actual)
PY
      export VLLM_WORKER_MULTIPROC_METHOD=spawn
      export VLLM_WORKER_SHUTDOWN_TIMEOUT_SECONDS="${VLLM_WORKER_SHUTDOWN_TIMEOUT_SECONDS:-30}"
      KERNREC_SDK_VERSION=$(sed -n 's/^ROCProfiler SDK \([0-9.]*\) .*/\1/p' "$KERNREC_DIR/preflight.log")
      export KERNREC_SDK_VERSION
      export ROCP_TOOL_LIBRARIES="$dir/libkernrec_rocm.so"
      case ":${LD_PRELOAD:-}:" in
        *":$sdk_lib/librocprofiler-sdk.so:"*) ;;
        *) export LD_PRELOAD="$sdk_lib/librocprofiler-sdk.so${LD_PRELOAD:+:$LD_PRELOAD}" ;;
      esac
      kernrec_install_torch_hook "$dir" "$base" kernrec_rocm_kineto \
        || echo "kernrec: Kineto hook not installed; torch.profiler in this step may see no GPU activity" >&2
      ;;
    *) KERNREC_COLLECTION_ERROR="unsupported recorder backend: $KERNREC_BACKEND"; return 1 ;;
  esac
  export KERNREC_COLLECTION_AVAILABLE=1 KERNREC_COLLECTION_ERROR=""
  KERNREC_ACTIVE_DIR="$KERNREC_DIR"
  kernrec_write_sidecar null
  echo "kernrec: on  backend=$KERNREC_BACKEND  dir=$KERNREC_DIR"
}

if ! kernrec_setup; then
  kernrec_write_sidecar null
  echo "kernrec: ${KERNREC_COLLECTION_ERROR:-setup failed}; workload runs without collection"
fi

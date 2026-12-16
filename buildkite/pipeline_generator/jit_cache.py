"""Persistent compile and JIT caches for H200 MIG test jobs.

Every GPU test job starts with empty torch.compile, Inductor, Triton,
DeepGEMM and FlashInfer caches and compiles again: in 200 sampled PR jobs
(Dec 1-9) torch.compile hit its cache 3 times and missed 772, and compiling
was ~8% of H200 MIG test time. A host directory per node keeps those caches
across jobs (jit_cache_job.py does the work inside the container).

Trust: main builds write the host directory; pull requests mount it
read-only and compile into a private copy that is discarded with the job.
Main writes each file beside its target and renames it into place, so a
pull request copying the seed meanwhile never reads half a file.

Disk: main's publish step trims the node's directory to MAX_MB under a lock,
dropping toolchains unused for a week first. Nothing else writes or cleans it.

Only the H200 MIG docker queues mount it. The isolated k8s pools (B200, H100,
L4) admit no host volumes, and AMD's agents are configured on AMD's side.
VLLM_CI_JIT_CACHE=off turns it off.
"""

import base64
import os
import zlib
from typing import List

from constants import DeviceType
from global_config import get_global_config
from recorder_switches import fnrec_enabled
from step import Step

JIT_CACHE_ENV_VAR = "VLLM_CI_JIT_CACHE"
DEVICES = (DeviceType.H200_18GB, DeviceType.H200_35GB)
HOST_DIR = "/mnt/vllm-ci-jit-cache"
MOUNT = "/ci-jit-cache"
WORK = "/tmp/ci-jit-cache/work"
SCRIPT = "/tmp/ci-jit-cache/jit_cache_job.py"
MAX_MB = 20480


def applies(step: Step) -> bool:
    return (
        step.device in DEVICES
        and not step.no_plugin
        and not step.label.startswith(":docker:")
        and not (step.num_nodes and step.num_nodes >= 2)
        and os.getenv(JIT_CACHE_ENV_VAR, "on") != "off"
        # A warm cache skips tracing and compiler passes the recorder must see.
        and not fnrec_enabled()
    )


def _on_main() -> bool:
    return get_global_config()["branch"] == "main"


def volumes(step: Step) -> List[str]:
    """The node's cache, writable only by main builds."""
    if not applies(step):
        return []
    return [f"{HOST_DIR}:{MOUNT}" + ("" if _on_main() else ":ro")]


def _packed_script() -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jit_cache_job.py")
    with open(path) as f:
        return base64.b64encode(zlib.compress(f.read().encode())).decode()


def setup_commands(step: Step) -> List[str]:
    """Write the job script and point the compilers at a private copy of the
    seed. Double quotes only; $$ is a literal $ in the uploaded pipeline."""
    if not applies(step):
        return []
    unpack = "import base64,sys,zlib;sys.stdout.write(zlib.decompress(base64.b64decode(sys.argv[1])).decode())"
    return [
        "echo '--- :floppy_disk: Compile cache'",
        f'mkdir -p {os.path.dirname(SCRIPT)} && python3 -c "{unpack}" {_packed_script()} > {SCRIPT}',
        f'eval "$$(python3 {SCRIPT} start {MOUNT} {WORK} {MAX_MB})"',
    ]


def publish_commands(step: Step) -> List[str]:
    """Main builds only, after the step's commands: only passing runs add to
    the seed (a failed command exits, or sets CI_OVERALL_STATUS when the
    build continues on failure)."""
    if not (applies(step) and _on_main()):
        return []
    return [
        f'{{ [ "$${{CI_OVERALL_STATUS:-0}}" = 0 ] && '
        f"python3 {SCRIPT} publish {WORK} {MOUNT} {MAX_MB}; }}"
        ' || echo "jit cache: publish skipped"'
    ]

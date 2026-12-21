"""Keep compile and JIT caches across GPU test jobs, in S3.

Every GPU test job starts with empty Triton, DeepGEMM and FlashInfer kernel
and autotune caches, and fills them again. On the queues listed in
VLLM_CI_JIT_CACHE_QUEUES (comma-separated, empty by default) a job starts from
its step's seed instead: a tarball a main build left in S3, one per queue,
step, parallel job and toolchain, fetched over anonymous HTTPS.

Main jobs that compiled something new upload their caches as a build artifact,
and the build's upload step, whose agent can write the bucket, copies them
there. jit_cache_job.py does the work inside the container. A missing,
unreadable or slow seed leaves the job cold, never failed.
"""

import base64
import functools
import os
import zlib
from typing import List, Optional

from amd import rocm_build_layout
from constants import AgentQueue
import jit_cache_job
import main_batch
from recorder_switches import fnrec_enabled
from step import Step

QUEUES_ENV_VAR = "VLLM_CI_JIT_CACHE_QUEUES"
NIGHTLY_STACKS = ("TORCH_NIGHTLY", "AITER_NIGHTLY", "ROCM_TOT")
ROOT = "/tmp/ci-jit-cache"
SCRIPT = f"{ROOT}/jit_cache_job.py"
WORK = f"{ROOT}/work"
PACKED = f"{ROOT}/out"
PACK_COMMAND = f"python3 {SCRIPT} pack "
PACK_PREFIX = "{ _jit_rc=$$?; "
PACK_SECONDS = 120  # each of pack and upload, after the tests
# Added to the step's timeout, so cache work never times out a passing job.
EXTRA_MINUTES = -(-(jit_cache_job.START_SECONDS + 2 * PACK_SECONDS) // 60)
BUCKET = "vllm-ci-selector"  # postmerge agents can write it
PREFIX = "ci/jit-cache"  # beside ci/fnrec and ci/kernrec, which anyone can read
SEED_URL = f"https://{BUCKET}.s3.us-west-2.amazonaws.com/{PREFIX}"
ARTIFACTS = "jit-cache/*/*.tar.gz"  # under PACKED, and in the upload step


def _queues() -> set:
    queues = {q.strip() for q in os.getenv(QUEUES_ENV_VAR, "").split(",") if q.strip()}
    unknown = queues - {q.value for q in AgentQueue}
    if unknown:
        raise ValueError(f"{QUEUES_ENV_VAR}: unknown queues {sorted(unknown)}")
    return queues


def seed_name(step: Step, key: str, queue: str, setup_profile: str) -> Optional[str]:
    """The step's tarball, one per parallel job. None when it gets no seed:
    its queue is off, or its commands do not run in a container of its own, or
    the build tests an unreleased PyTorch, AITER or ROCm."""
    if (
        queue not in _queues()
        or setup_profile == "none"
        or step.no_plugin
        or step.label.startswith(":docker:")
        or (step.num_nodes and step.num_nodes >= 2)
        or (setup_profile == "amd" and step.dind and not rocm_build_layout())
        # A warm cache skips compiler code the recorder must see.
        or fnrec_enabled()
        or any(os.getenv(v) == "1" for v in NIGHTLY_STACKS)
    ):
        return None
    return f"{AgentQueue(queue).value}-{key}-$${{BUILDKITE_PARALLEL_JOB:-0}}"


@functools.lru_cache(maxsize=None)
def _packed_script() -> str:
    with open(jit_cache_job.__file__) as f:
        return base64.b64encode(zlib.compress(f.read().encode(), 9)).decode()


# Both command lists: double quotes only, $$ is a literal $ in the uploaded
# pipeline, and each entry is one shell group, since AMD joins entries with &&.


def setup_commands(name: str) -> List[str]:
    unpack = "import base64,sys,zlib;sys.stdout.write(zlib.decompress(base64.b64decode(sys.argv[1])).decode())"
    return [
        "echo '--- :floppy_disk: Compile cache'",
        f'{{ {{ mkdir -p {ROOT} && python3 -c "{unpack}" {_packed_script()} > {SCRIPT}'
        f' && eval "$$(python3 {SCRIPT} start {SEED_URL} {name} {WORK})"; }}'
        ' || echo "jit cache: setup skipped"; }',
    ]


def pack_commands(name: str) -> List[str]:
    """After the step's commands, on trusted main builds: a seed is executable.
    Only passing runs pack (a failed command exits, or sets CI_OVERALL_STATUS
    when the build continues on failure). Not artifact_paths: a failed upload
    there fails the job."""
    if not main_batch.trusted_main():
        return []
    limit = f"timeout {PACK_SECONDS}"
    # $$? first: under `set +e` a failed command can still reach this line,
    # and its status must stay the step's.
    return [
        PACK_PREFIX + '{ [ "$$_jit_rc" = 0 ] && [ "$${CI_OVERALL_STATUS:-0}" = 0 ]'
        f" && {limit} {PACK_COMMAND}{WORK} {PACKED}/jit-cache {name}"
        f' && if [ -d {PACKED} ]; then (cd {PACKED} && {limit} buildkite-agent artifact upload "{ARTIFACTS}"); fi; }}'
        ' || echo "jit cache: upload skipped"; (exit $$_jit_rc); }'
    ]


def upload_step(groups):
    """Copy the packed seeds to the bucket once the steps finish, one at a
    time to bound the disk used. Best effort: a cancelled or timed-out step
    leaves this one waiting (Buildkite's rule, allow_dependency_failure or
    not), and the bucket keeps the previous seeds."""
    from buildkite_step import (
        BuildkiteCommandStep,
        _get_timeout_in_minutes,
        ensure_infra_failure_retry,
    )

    keys = [
        step.key
        for group in groups
        for step in group.steps
        # An AMD step's commands ride in its env.
        if any(
            PACK_COMMAND in str(text)
            for text in [*(step.commands or []), *(step.env or {}).values()]
        )
    ]
    # Its agent can write the bucket: never for a build a PR could steer.
    if not keys or not main_batch.trusted_main():
        return None
    return BuildkiteCommandStep(
        label=":floppy_disk: Upload compile caches",
        key="jit-cache-upload",
        agents={"queue": AgentQueue.SMALL_CPU_POSTMERGE.value},
        commands=[
            f'buildkite-agent artifact search "{ARTIFACTS}" --allow-empty-results --format "%p\\n" > seeds.txt',
            "while read -r seed; do"
            ' { buildkite-agent artifact download "$$seed" .'
            f' && aws s3 cp "$$seed" "s3://{BUCKET}/{PREFIX}/$${{seed#jit-cache/}}" --only-show-errors; }}'
            ' || rc=1; rm -f "$$seed"; done < seeds.txt; exit $${rc:-0}',
        ],
        depends_on=keys,
        allow_dependency_failure=True,
        soft_fail=True,
        timeout_in_minutes=_get_timeout_in_minutes(60),
        retry=ensure_infra_failure_retry(None),
    )

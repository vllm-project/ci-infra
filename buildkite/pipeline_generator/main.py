import os

import click
from pipeline_generator import PipelineGenerator


NOTIFY_TEST_PIPELINE = """# Throwaway test 3: which step.state each status write happens in, and
# whether `step.state != "running" && step.state != "failing"` gives one pending
# write while queued plus one final write (soft-fail, failure, retried shard).
steps:
  - group: "notify test 3"
    key: notify-test3-group
    steps:
      # W: stands in for the image build that real steps wait on.
      - label: "W wait 60s"
        key: notify-test3-w
        agents: {queue: small_cpu_queue_premerge}
        command: "sleep 60"
      # X: 2 shards behind W. One status name per step.state shows which states post.
      - label: "X state probe, waits on W %n"
        key: notify-test3-x
        depends_on: notify-test3-w
        parallelism: 2
        agents: {queue: small_cpu_queue_premerge}
        command: "sleep 20"
        notify:
          - github_commit_status: {context: "ci/step: X state=waiting_for_dependencies"}
            if: step.state == "waiting_for_dependencies"
          - github_commit_status: {context: "ci/step: X state=ready"}
            if: step.state == "ready"
          - github_commit_status: {context: "ci/step: X state=running"}
            if: step.state == "running"
          - github_commit_status: {context: "ci/step: X state=failing"}
            if: step.state == "failing"
          - github_commit_status: {context: "ci/step: X state=finished"}
            if: step.state == "finished"
      # Y: same, with no dependency.
      - label: "Y state probe, no dependency"
        key: notify-test3-y
        agents: {queue: small_cpu_queue_premerge}
        command: "sleep 20"
        notify:
          - github_commit_status: {context: "ci/step: Y state=waiting_for_dependencies"}
            if: step.state == "waiting_for_dependencies"
          - github_commit_status: {context: "ci/step: Y state=ready"}
            if: step.state == "ready"
          - github_commit_status: {context: "ci/step: Y state=running"}
            if: step.state == "running"
          - github_commit_status: {context: "ci/step: Y state=failing"}
            if: step.state == "failing"
          - github_commit_status: {context: "ci/step: Y state=finished"}
            if: step.state == "finished"
      # C1-C5: the candidate filter. Expect pending once, then the final state.
      - label: "C1 3 shards pass %n"
        key: notify-test3-c1
        depends_on: notify-test3-w
        parallelism: 3
        agents: {queue: small_cpu_queue_premerge}
        command: "sleep 20"
        notify:
          - github_commit_status: {context: "ci/step: C1 3 shards pass"}
            if: 'step.state != "running" && step.state != "failing"'
      - label: "C2 failure"
        key: notify-test3-c2
        depends_on: notify-test3-w
        agents: {queue: small_cpu_queue_premerge}
        command: "exit 1"
        notify:
          - github_commit_status: {context: "ci/step: C2 failure"}
            if: 'step.state != "running" && step.state != "failing"'
      - label: "C3 soft fail"
        key: notify-test3-c3
        depends_on: notify-test3-w
        soft_fail: true
        agents: {queue: small_cpu_queue_premerge}
        command: "exit 1"
        notify:
          - github_commit_status: {context: "ci/step: C3 soft fail"}
            if: 'step.state != "running" && step.state != "failing"'
      - label: "C4 shard retried then passes %n"
        key: notify-test3-c4
        depends_on: notify-test3-w
        parallelism: 3
        agents: {queue: small_cpu_queue_premerge}
        command: '[ "$$BUILDKITE_PARALLEL_JOB" != "1" ] || [ "$${BUILDKITE_RETRY_COUNT:-0}" -ge 1 ]'
        retry: {automatic: [{exit_status: 1, limit: 1}]}
        notify:
          - github_commit_status: {context: "ci/step: C4 shard retried then passes"}
            if: 'step.state != "running" && step.state != "failing"'
      - label: "C5 early shard failure %n"
        key: notify-test3-c5
        depends_on: notify-test3-w
        parallelism: 3
        agents: {queue: small_cpu_queue_premerge}
        command: 'if [ "$$BUILDKITE_PARALLEL_JOB" = "1" ]; then exit 1; fi; sleep 60'
        notify:
          - github_commit_status: {context: "ci/step: C5 early shard failure"}
            if: 'step.state != "running" && step.state != "failing"'
"""


@click.command()
@click.option(
    "--pipeline_config_path",
    type=click.Path(exists=True),
    help="Path to the pipeline config file",
)
@click.option(
    "--output_file_path",
    type=click.Path(),
    default=".buildkite/pipeline.yaml",
    show_default=True,
    help="Path to the output file",
)
@click.option(
    "--images_only",
    is_flag=True,
    help=(
        "Only upload the image builds that start before the test selector, "
        "for a step that runs beside bootstrap (VLLM_CI_IMAGES_STEP)."
    ),
)
def main(pipeline_config_path, output_file_path, images_only):
    # Throwaway staging branch, never merged: test step-level commit statuses.
    if os.getenv("VLLM_CI_NOTIFY_TEST") == "1":
        if not images_only:
            with open(output_file_path, "w") as f:
                f.write(NOTIFY_TEST_PIPELINE)
        return
    pipeline_generator = PipelineGenerator(pipeline_config_path, output_file_path)
    if images_only:
        pipeline_generator.generate_images_only()
    else:
        pipeline_generator.generate()


if __name__ == "__main__":
    main()

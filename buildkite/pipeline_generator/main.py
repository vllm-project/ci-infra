import os

import click
from pipeline_generator import PipelineGenerator


NOTIFY_TEST_PIPELINE = """# Throwaway test 4: steps whose dependency fails. Do they post a final
# status with the shipped condition, or stay pending? After a manual retry of
# the dependency passes, do they run and post?
steps:
  - group: "notify test 4"
    key: notify-test4-group
    steps:
      # F: stands in for the image build. Fails on the first run, passes on a manual retry.
      - label: "F4 dependency, fails first run"
        key: notify-test4-f
        agents: {queue: small_cpu_queue_premerge}
        command: 'sleep 45; [ "$${BUILDKITE_RETRY_COUNT:-0}" -ge 1 ]'
        notify:
          - github_commit_status: {context: "ci/step: F4 dependency"}
            if: 'step.state == "waiting_for_dependencies" || step.state == "finished" || step.state == "canceled"'
      # D: 2 shards behind F. One status name per step.state, plus any other state.
      - label: "D4 state probe, waits on F %n"
        key: notify-test4-d
        depends_on: notify-test4-f
        parallelism: 2
        agents: {queue: small_cpu_queue_premerge}
        command: "sleep 10"
        notify:
          - github_commit_status: {context: "ci/step: D4 state=waiting_for_dependencies"}
            if: step.state == "waiting_for_dependencies"
          - github_commit_status: {context: "ci/step: D4 state=ready"}
            if: step.state == "ready"
          - github_commit_status: {context: "ci/step: D4 state=running"}
            if: step.state == "running"
          - github_commit_status: {context: "ci/step: D4 state=failing"}
            if: step.state == "failing"
          - github_commit_status: {context: "ci/step: D4 state=finished"}
            if: step.state == "finished"
          - github_commit_status: {context: "ci/step: D4 state=canceled"}
            if: step.state == "canceled"
          - github_commit_status: {context: "ci/step: D4 state=ignored"}
            if: step.state == "ignored"
          - github_commit_status: {context: "ci/step: D4 state=other"}
            if: 'step.state != "waiting_for_dependencies" && step.state != "ready" && step.state != "running" && step.state != "failing" && step.state != "finished" && step.state != "canceled" && step.state != "ignored"'
      # E: the shipped condition, behind F.
      - label: "E4 shipped condition, waits on F %n"
        key: notify-test4-e
        depends_on: notify-test4-f
        parallelism: 2
        agents: {queue: small_cpu_queue_premerge}
        command: "sleep 10"
        notify:
          - github_commit_status: {context: "ci/step: E4 shipped condition"}
            if: 'step.state == "waiting_for_dependencies" || step.state == "finished" || step.state == "canceled"'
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

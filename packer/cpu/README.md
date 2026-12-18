# Building the CPU Build AMI

This directory contains Packer configuration for building a custom AMI optimized for Docker/vLLM builds.

## Features

- **Pre-pulled vLLM image**: Postmerge image pulled to cache shared layers
- **Optimized buildx**: Pre-configured with `max-parallelism=16` and `gc=false`
- **Persistent builder**: BuildKit container with `restart=always`
- **Fast storage**: gp3 volumes with 6000 IOPS and 500 MB/s throughput
- **Fully automated**: Pipeline updates SSM; new instances use latest AMI via natural turnover
- **Auto-deprecation**: Old AMIs are deprecated after 7 days

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│  AMI Instance                                                   │
│                                                                 │
│  Docker daemon                                                  │
│    ├── buildx_buildkit_baked-vllm-builder (restart=always)      │
│    │     └── BuildKit with max-parallelism=16, gc=false         │
│    │                                                            │
│    └── Cached image layers from:                                │
│          public.ecr.aws/q9t5s3a7/vllm-ci-postmerge-repo:latest  │
│                                                                 │
│  /etc/buildkit/buildkitd.toml      <- BuildKit config           │
└─────────────────────────────────────────────────────────────────┘
```

## Automation Flow

The active daily schedule sets `AMI_LINE=v7`. The former v6 schedule must be disabled; a default run without a line fails before baking. Existing image pins and release promotions require a maintainer to change them.

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  DAILY v7 - Buildkite Scheduled Pipeline (AMI_LINE=v7)                │
│  .buildkite/pipelines/rebuild-cpu-ami.yml                                   │
│                                                                             │
│  1. :packer: Build AMI                                                      │
│     └── Packer builds in us-east-1                                          │
│                                                                             │
│  2. :aws: Update SSM Parameter                                              │
│     └── /buildkite/cpu-build-ami/v7/us-east-1 -> ami-xxx                       │
│                                                                             │
│  3. :broom: Cleanup Old AMIs                                                │
│     └── Keep 3 AMIs older than 3 days, delete the rest                      │
│                                                                             │
│  The pipeline updates the target launch templates and ASGs after SSM.  │
│  (BuildkiteTerminateInstanceAfterJob=true ensures natural instance turnover)│
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

## Manual Build (for testing)

Use the canary build below to bake an image without publishing it. To run the active daily path manually, use `AMI_LINE=v7` on a reviewed `main` commit. That path publishes the AMI and updates its target stacks, so it requires the same deployment checks as a scheduled run.

## Canary Build for a New Elastic CI Stack Version

Before upgrading a queue to a newer Elastic CI Stack, build a canary AMI from
that stack's base to validate it, without touching the AMI the queues use.

Trigger the "Rebuild CPU Build AMI" pipeline manually with the environment
variable `CANARY_STACK_VERSION=<new-stack-version>` (for example `7.2.0`). The
build step then:

- uses the `<new-stack-version>` base AMI,
- keeps the base image's Buildkite agent automatically: `install-agent.sh`
  skips its install whenever the base image's stable agent is at least as new
  as its pin, so newer bases' watchdog never sees a downgrade,
- names the AMI `vllm-buildkite-stack-canary-linux-cpu-build-*`, which the
  cleanup step's `vllm-buildkite-stack-linux-cpu-build-*` filter cannot match,
  so canary AMIs are never auto-deleted.

Canary cleanup is deliberately manual: an age-based rule could deregister an
AMI that an SSM parameter or launch template still references, deleting a live
image. Automatic canary cleanup waits for a reference-aware retention
workflow; until then deregister a canary AMI by hand, only after no stack,
launch template or SSM parameter references it and it is no longer needed
for rollback.

The publish steps (update SSM, update launch templates, cleanup) are skipped
for any non-empty `CANARY_STACK_VERSION`, even on `main`, so a canary build
never rolls anything out. `CANARY_STACK_VERSION` is never set in the
pipeline's env, so the daily v7 schedule does not select canary mode. Don't combine it
with `AGENT_ONLY=1`: the agent-only bake runs first and ignores the canary
version.

## Daily v7 AMI Line

Queues on Elastic CI Stack v7 need AMIs built from the v7 base. The daily schedule on `main` must set `AMI_LINE=v7`; it builds from v7.2.0.

| | Retired v6 default | `AMI_LINE=v7` |
|---|---|---|
| AMI name | No bake | `vllm-buildkite-stack-v7-linux-cpu-build-*` |
| SSM parameter | Existing `/buildkite/cpu-build-ami/us-east-1` retained | `/buildkite/cpu-build-ami/v7/us-east-1` |
| Launch templates updated | None | `bk-cpu-queue-premerge-us-east-1`, `bk-cpu-queue-postmerge-us-east-1` |

A run without `AMI_LINE` fails in `build-ami` before Packer or metadata publication. The downstream SSM, launch-template and cleanup steps depend on that build, so they do not run. Disable the old v6 schedule and account for builds uploaded before this change: those builds retain their earlier commands. Keep the previous v6 AMI registered and its SSM parameter unchanged during the rollback window.

The cleanup step filters on the line's own name prefix, so each line only
deletes its own old AMIs, and neither matches canary AMIs. A v7 queue's stack
should read its AMI from the v7 SSM parameter (`ImageIdParameter`); a pinned
`ImageId` would bring the old AMI back on the next stack update. Setting both
`AMI_LINE` and `CANARY_STACK_VERSION` fails the build.

After the canary AMI exists, point a separate SSM parameter / launch template
at it (managed in the private Terraform repository) and validate a job on it
before switching the queue over in the same private-repo update.

## First-Time Setup

1. Have a maintainer provision the Packer network, IAM and SSM resources using the private infrastructure deployment guidance. Review the plan and use only its approved targets.
2. Bake a canary matching the target stack version. Validate boot, agent registration, checkout and a real job before a queue migration. A v6-derived AMI cannot boot under the v7 template.
3. Point the queue at its matching SSM image parameter in the same stack update as the version change. Drain replacement-capable updates and preserve the old AMI for rollback.
4. Enable exactly one daily `main` schedule with `AMI_LINE=v7`. Verify its first publish and the AMI selected by each target ASG. Leave the retired v6 schedule disabled.

Postmerge is removed from v6 updating before its private stack migration. Add it to the v7 updater only after that migration and real-job validation. Until then it keeps its current image. A rollback must remove it from v7 updating before downgrading the stack; re-enable v6 updating only through a separate reviewed change after the old stack/image pair is restored.

## Configuration Details

### Pre-pulled Images

The postmerge vLLM image is pulled during AMI build, which caches all its shared layers:

```bash
IMAGES=(
  "public.ecr.aws/q9t5s3a7/vllm-ci-postmerge-repo:latest"
)
```

Add more images to the list in `scripts/pull-base-images.sh` as needed.

### BuildKit (`/etc/buildkit/buildkitd.toml`)

```toml
[worker.oci]
  max-parallelism = 16
  gc = false
```

### Builder Container

- Builder name: `baked-vllm-builder`
- Container name: `buildx_buildkit_baked-vllm-builder0` (auto-generated by Docker)
- Restart policy: `always`
- Driver: `docker-container`
- Network: host

### SSM Parameter

The active daily AMI is stored at `/buildkite/cpu-build-ami/v7/us-east-1`. CloudFormation resolves `ImageIdParameter` during a stack update; the daily pipeline separately updates launch-template versions and ASG pointers. The retained `/buildkite/cpu-build-ami/us-east-1` value is a rollback candidate, and is no longer refreshed automatically.

The daily v7 updater targets `bk-cpu-queue-premerge-us-east-1` and `bk-cpu-queue-postmerge-us-east-1`. Each daily AMI is shared by both queues: the updater processes premerge first and stops on an error before reaching later targets. Watch registration and jobs on both queues after every update. The release queues read `/buildkite/release-cpu-build-ami/us-east-1`, which `packer_build_queue` can read but not write. Existing v6 release stacks must retain their current approved AMI while the v6 line is retired. A daily v7 AMI is not a compatible promotion candidate for a v6 stack; moving release to v7 requires a separate reviewed stack/image migration.

For a compatible image promotion, an authorized admin updates the release parameter and applies the matching release Terraform change. The stacks take the promoted value as `ImageId`. Cleanup protects the promoted AMI and any image an ASG can still launch. After the rollback retention window, remove old images only after checking stack, SSM, launch-template and recovery references. Canary image cleanup remains manual.

### AMI Lifecycle

- New AMIs are created with each daily build
- AMIs are automatically deprecated after 7 days (configurable via `deprecate_days` variable)
- AMIs older than 3 days are cleaned up automatically, keeping 3 for rollback
- Snapshots are deleted along with deregistered AMIs

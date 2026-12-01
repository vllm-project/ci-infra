# B200 CI job isolation

The B200 pipeline previously requested host networking, host `/raid` and `/mnt/shared` mounts, and an automatically mounted Kubernetes token. The new template retains the paths inside the container but backs them with fresh per-job `emptyDir` storage. Public-model jobs do not receive an HF token. Optional analytics upload remains an explicitly allowed capability.

## Runtime boundary

- Controller and AWS image-renewal credentials stay in `buildkite`.
- Jobs run in `buildkite-b200-jobs` as `b200-job`, with no RBAC grants and no service-account token.
- `admission.yaml` applies to **every Job and Pod** in that namespace. It does not trust job-supplied labels to distinguish privileged workloads. Metadata-only updates to already-terminating Pods may finalize cleanup; changes to their Pod spec still require validation.
- Jobs cannot use host namespaces, host paths, PVC/CSI/projected-token volumes, arbitrary Secrets, extra containers, privileged mode, unconfined seccomp, or capabilities beyond IPC_LOCK/SYS_RESOURCE.
- Only the pinned Buildkite agent container can reference `buildkite-agent-registration`. Its image, command, environment allowlist, hooks/plugin settings, probes, and mount layout are constrained. The registration credential is still present in that trusted sidecar; this is not a VM boundary or elimination of the credential from the node.
- Network policy permits cluster DNS and public HTTPS; private networks, link-local metadata, Kubernetes API access, and inbound connections are denied. Tests communicating between separate Pods or using non-HTTPS external services require a reviewed exception.
- Only `dgxb200-13` and `dgxb200-16` are in the initial recovery set. The selector label is `vllm.ai/b200-recovery=verified-20261201`. The independent quarantine policy for `dgxb200-15` must remain installed.

## Deployment order

1. Keep `b200-k8s` paused and its production controller at zero replicas. Preserve current manifests privately; never commit Secret values or Helm releases containing them.
2. Apply `admission.yaml` and `rbac.yaml`. Label only checked nodes. Validate with `python3 infra-k8s/b200/validate_admission.py --ssh dgxb200-13`.
3. Provision `buildkite-agent-registration` in the job namespace from the new queue-restricted registration token. Provision only `k8s-ecr-login-renew-docker-secret` for registry pulls there. Never copy `ecr-aws-creds` into the job namespace. Analytics is optional; no HF Secret is required.
4. Merge `controller-config-overlay.yaml` into the current controller configuration, preserving unrelated settings. The file is an overlay, not a complete config. Keep replicas at zero during cutover. Reconcile these settings with the Helm release before its next upgrade.
5. Have the existing image renewer update the pull Secret in the new namespace, using the limited `ecr-renew` role. It can patch that existing Secret, not create arbitrary Secrets. Keep its AWS credential and Pod in `buildkite`.
6. Validate on a temporary queue with a queue-restricted temporary token and one controller slot. Run a pinned main commit through checkout, private image pull, GPU tests, and artifact upload. Test private-network denial from the actual test container, and verify the job service account cannot read Secrets or create Pods.
7. Stop/remove the temporary controller, revoke its token and derived access, and replace temporary job-namespace registration material with the production queue token. Remove temporary jobs before making the production registration Secret immutable.
8. Ensure the trusted pipeline generator uses the updated B200 template before unpausing. Already-uploaded steps with the old template remain invalid: regenerate them from trusted configuration. Other repositories with their own B200 pod templates must migrate separately; do not weaken admission to admit them.
9. Resume at bounded concurrency after the end-to-end validation succeeds. Keep `dgxb200-15` excluded until its independent reimage is verified.

## Compatibility and validation

These constraints are tested against agent-stack-k8s **0.44.0** and the pinned agent image in the manifests. Controller upgrades must update the fixture and re-run live admission tests; fail-closed rejection is intentional when the agent structure changes. Image-check init containers are disabled because only the reviewed copy-agent init container is admitted; normal kubelet image pulls still occur.

The only shared configuration volume is the immutable `b200-trusted-hooks-v1` ConfigMap. Its global post-checkout hook removes repository hooks from the disposable checkout before Buildkite considers any local hook. Local hooks and plugins remain disabled. The current vLLM pre-command hook only prunes Docker images on Arm workers and is unnecessary for B200.

The controller consumes the Kubernetes plugin specification. Runtime bootstrap phases are restricted to `checkout` and `command`, respectively; this avoids executing plugins and the pinned agent's empty-plugin-list error when plugins are disabled.

Cold caches increase downloads and setup time. Keep durable trusted caches out of arbitrary PR write access; any future read-only seed cache or remote cache needs its own provenance/access review. The first acceptance build is a bounded kernel test, not the complete B200 suite.

The fixture contains no credentials. Its normal Job/Pod must pass, while the 58 unsafe variants must be rejected by admission. The unit test in `buildkite/tests/pipeline_generator/test_b200_isolation.py` covers the template's security contract.

Rollback means keeping the queue paused and fixing compatibility; do not restore host mounts, old credentials, or unquarantine a node to make a test pass.

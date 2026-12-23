from plugin.k8s_plugin import b200_plugin_template


def test_b200_jobs_do_not_inherit_host_state_or_cluster_credentials():
    pod = b200_plugin_template["kubernetes"]["podSpec"]
    assert pod["hostNetwork"] is False
    assert pod["dnsPolicy"] == "ClusterFirst"
    assert pod["automountServiceAccountToken"] is False
    assert pod["serviceAccountName"] == "b200-job"
    assert pod["nodeSelector"] == {"vllm.ai/ci-pool": "b200-isolated"}
    assert all("emptyDir" in volume for volume in pod["volumes"])
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    command = pod["containers"][0]
    assert command["securityContext"]["allowPrivilegeEscalation"] is False
    assert "ALL" in command["securityContext"]["capabilities"]["drop"]
    # Only the read-only Hub token may be referenced; no other HF credential.
    hf_env = [env for env in command["env"] if env["name"] == "HF_TOKEN"]
    assert len(hf_env) == 1
    assert hf_env[0]["valueFrom"]["secretKeyRef"] == {
        "name": "hf-readonly-token",
        "key": "token",
        "optional": True,
    }
    env_values = {env["name"]: env["value"] for env in command["env"] if "value" in env}
    assert env_values["NCCL_IB_HCA"] == "=mlx5_0"
    assert env_values["UCX_NET_DEVICES"] == "mlx5_0:1,eth0,lo"
    # Keep existing job paths valid, but back them with per-job storage.
    assert {mount["mountPath"] for mount in command["volumeMounts"]} == {
        "/dev/shm",
        "/raid",
        "/mnt/shared",
    }

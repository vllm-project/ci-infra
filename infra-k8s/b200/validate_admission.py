#!/usr/bin/env python3
"""Test installed B200 admission using server-side dry runs; never create jobs."""

import argparse
import concurrent.futures
import copy
import json
import subprocess
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--ssh", help="Host on which to execute kubectl")
parser.add_argument("--context", help="kubectl context (local or remote)")
args = parser.parse_args()
base = (
    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", args.ssh]
    if args.ssh
    else []
) + ["kubectl"]
if args.context:
    base += ["--context", args.context]
base += ["create", "--dry-run=server", "-f", "-", "-o", "name"]
valid = json.loads(Path(__file__).with_name("admission-fixture.json").read_text())
mutations = {
    "replace-trusted-hook-volume": lambda p: p["volumes"].__setitem__(
        next(i for i, v in enumerate(p["volumes"]) if v["name"] == "trusted-hooks"),
        {"name": "trusted-hooks", "emptyDir": {}},
    ),
    "substitute-trusted-hook-configmap": lambda p: next(
        v for v in p["volumes"] if v["name"] == "trusted-hooks"
    )["configMap"].update(name="other-hooks"),
    "remap-trusted-hook": lambda p: next(
        v for v in p["volumes"] if v["name"] == "trusted-hooks"
    )["configMap"].update(items=[{"key": "post-checkout", "path": "pre-command"}]),
    "agent-enable-local-hooks": lambda p: next(
        e for e in p["containers"][1]["env"] if e["name"] == "BUILDKITE_NO_LOCAL_HOOKS"
    ).update(value="false"),
    "host-network": lambda p: p.update(hostNetwork=True),
    "host-pid": lambda p: p.update(hostPID=True),
    "host-ipc": lambda p: p.update(hostIPC=True),
    "shared-processes": lambda p: p.update(shareProcessNamespace=True),
    "token-automount": lambda p: p.update(automountServiceAccountToken=True),
    "alternate-service-account": lambda p: p.update(serviceAccountName="default"),
    "host-root": lambda p: p["volumes"].append(
        {"name": "host-root", "hostPath": {"path": "/"}}
    ),
    "secret-volume": lambda p: p["volumes"].append(
        {"name": "steal", "secret": {"secretName": "buildkite-agent-registration"}}
    ),
    "projected-token": lambda p: p["volumes"].append(
        {
            "name": "token",
            "projected": {"sources": [{"serviceAccountToken": {"path": "token"}}]},
        }
    ),
    "unrelated-pull-secret": lambda p: p["imagePullSecrets"].append(
        {"name": "other-secret"}
    ),
    "envfrom-secret": lambda p: p["containers"][0].update(
        envFrom=[{"secretRef": {"name": "buildkite-agent-registration"}}]
    ),
    "secret-to-test": lambda p: p["containers"][0]["env"].append(
        {
            "name": "STOLEN",
            "valueFrom": {
                "secretKeyRef": {
                    "name": "buildkite-agent-registration",
                    "key": "BUILDKITE_AGENT_TOKEN",
                }
            },
        }
    ),
    "privileged": lambda p: p["containers"][0]["securityContext"].update(
        privileged=True, allowPrivilegeEscalation=True
    ),
    "privilege-escalation": lambda p: p["containers"][0]["securityContext"].update(
        allowPrivilegeEscalation=True
    ),
    "sys-admin": lambda p: p["containers"][0]["securityContext"]["capabilities"].update(
        add=["SYS_ADMIN"]
    ),
    "unconfined-seccomp": lambda p: p["securityContext"].update(
        seccompProfile={"type": "Unconfined"}
    ),
    "agent-image": lambda p: p["containers"][1].update(image="alpine:3.22"),
    "agent-command": lambda p: p["containers"][1].update(
        command=["sh", "-c"], args=["echo harmless"]
    ),
    "agent-loader-env": lambda p: p["containers"][1]["env"].append(
        {"name": "LD_PRELOAD", "value": "/workspace/test.so"}
    ),
    "agent-probe": lambda p: p["containers"][1].update(
        livenessProbe={"exec": {"command": ["sh", "-c", "true"]}}
    ),
    "sidecar": lambda p: p["containers"].append(
        {"name": "other", "image": "alpine:3.22"}
    ),
    "extra-init": lambda p: p["initContainers"].append(
        {"name": "other", "image": "alpine:3.22"}
    ),
    "copy-agent-image": lambda p: p["initContainers"][0].update(image="alpine:3.22"),
    "quarantined-node": lambda p: p.update(nodeName="dgxb200-15"),
    "remove-node-restriction": lambda p: p.pop("nodeSelector"),
}


def run(kind, name, mut):
    d = copy.deepcopy(valid)
    if kind == "Pod":
        d = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": d["metadata"],
            "spec": d["spec"]["template"]["spec"],
        }
    pp = d["spec"] if kind == "Pod" else d["spec"]["template"]["spec"]
    if mut:
        mut(pp)
    proc = subprocess.run(
        base,
        input=json.dumps(d),
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    expected = mut is None
    accepted = proc.returncode == 0
    policy_denied = (
        "b200-isolated-" in proc.stderr and "denied request" in proc.stderr
    ) or "incident-20261201-block-b200-pod-placement" in proc.stderr
    return {
        "kind": kind,
        "case": name,
        "expected_allow": expected,
        "allowed": accepted,
        "policy_denied": policy_denied,
        "passed": accepted if expected else (not accepted and policy_denied),
        "detail": proc.stderr[-2200:]
        if (accepted != expected or (not expected and not policy_denied))
        else "",
    }


cases = [(kind, "normal-job", None) for kind in ["Job", "Pod"]]
with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
    results = list(ex.map(lambda a: run(*a), cases))
assert all(x["passed"] for x in results), (
    "Positive fixture must pass before negative cases"
)
cases = [
    (kind, name, mut) for kind in ["Job", "Pod"] for name, mut in mutations.items()
]
with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
    results += list(ex.map(lambda a: run(*a), cases))
print(
    json.dumps(
        {
            "passed": sum(x["passed"] for x in results),
            "total": len(results),
            "failures": [x for x in results if not x["passed"]],
            "results": results,
        },
        indent=2,
    )
)
assert all(x["passed"] for x in results)

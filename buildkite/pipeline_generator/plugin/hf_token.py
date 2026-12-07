HF_READONLY_TOKEN_SECRET = "hf-readonly-token"


def get_hf_readonly_token_env():
    """Return HF_TOKEN backed by the isolated pools' read-only Hub token.

    The isolated L4/H100/B200 job namespaces hold only a fine-grained,
    read-only token for gated public models. It is optional so pods still
    start (unauthenticated) when the Secret is not provisioned.
    """
    return {
        "name": "HF_TOKEN",
        "valueFrom": {
            "secretKeyRef": {
                "name": HF_READONLY_TOKEN_SECRET,
                "key": "token",
                "optional": True,
            }
        },
    }

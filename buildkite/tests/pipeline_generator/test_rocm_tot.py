"""ROCM_TOT runs every AMD job on a stack of ROCm nightly wheels."""

import pytest

from amd import AMD_NIGHTLY_SCRIPTS

from .test_aiter_nightly import NIGHTLY_JOBS, build  # noqa: F401


@pytest.fixture
def tot(build, monkeypatch):  # noqa: F811
    monkeypatch.delenv("AITER_NIGHTLY")
    monkeypatch.setenv("ROCM_TOT", "1")
    build.config.update(aiter_nightly="0", rocm_tot="1")
    (build.checkout / AMD_NIGHTLY_SCRIPTS["ROCM_TOT"]).touch()
    return build


def test_runs_every_amd_job_untrusted_and_unrecorded(tot, monkeypatch):
    monkeypatch.setenv("NOAUTO", "1")
    monkeypatch.setenv("VLLM_CI_KERNREC_AMD", "1")
    tot.config.update(list_file_diff=["docs/index.md"], docs_only_disable="0")

    jobs = tot.generate()

    # MI250 too: unlike the AITER nightly, not only the AITER arches.
    assert set(jobs) == NIGHTLY_JOBS | {"amd-mi250", "direct-mi250"}
    assert jobs["refresh-rocm-base-amd"]["env"]["ROCM_CI_REPO"] == "rocm/vllm-dev"
    assert "kernrec" not in tot.pipeline_file.read_text()


def test_fails_on_a_checkout_that_cannot_build_the_nightly(tot):
    # Its build.sh would build the pinned ROCm, and the build would pass.
    (tot.checkout / AMD_NIGHTLY_SCRIPTS["ROCM_TOT"]).unlink()

    with pytest.raises(ValueError, match="select_rocm_nightly.py"):
        tot.generate()
    assert tot.uploads == []

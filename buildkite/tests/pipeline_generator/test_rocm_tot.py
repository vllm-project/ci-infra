"""ROCM_TOT runs every AMD job on a stack of ROCm nightly wheels."""

import pytest

import pipeline_generator
from amd import ROCM_TOT_RESOLVER
from constants import Platform

from .test_aiter_nightly import NIGHTLY_JOBS, build  # noqa: F401


@pytest.fixture
def tot(build, monkeypatch):  # noqa: F811
    monkeypatch.delenv("AITER_NIGHTLY")
    monkeypatch.setenv("ROCM_TOT", "1")
    build.config.update(aiter_nightly="0", rocm_tot="1")
    (build.checkout / ROCM_TOT_RESOLVER).touch()
    return build


def test_runs_every_amd_job_untrusted_and_unrecorded(tot, monkeypatch):
    monkeypatch.setenv("NOAUTO", "1")
    tot.config.update(list_file_diff=["docs/index.md"], docs_only_disable="0")
    monkeypatch.setenv("VLLM_CI_KERNREC_AMD", "1")

    jobs = tot.generate()

    # MI250 too: unlike the AITER nightly, not only the AITER arches.
    assert set(jobs) == NIGHTLY_JOBS | {"amd-mi250", "direct-mi250"}
    assert jobs["refresh-rocm-base-amd"]["env"]["ROCM_CI_REPO"] == "rocm/vllm-dev"
    assert "kernrec" not in tot.pipeline_file.read_text()


def test_images_step_leaves_the_images_to_bootstrap(tot, monkeypatch, capsys):
    monkeypatch.setenv(pipeline_generator.IMAGES_STEP_ENV_VAR, "bootstrap-images")

    tot.generate_images_only()

    assert "Images step failed" not in capsys.readouterr().out
    assert tot.meta_data == {pipeline_generator.EARLY_IMAGES_META_KEY: ""}


def _with_aiter_nightly(tot):
    tot.config["aiter_nightly"] = "1"


def _no_resolver(tot):
    # build.sh would build the pinned ROCm, and the build would pass.
    (tot.checkout / ROCM_TOT_RESOLVER).unlink()


def _cuda_platform(tot):
    tot.config["platform"] = Platform.CUDA


@pytest.mark.parametrize(
    "setup, error",
    [
        (_with_aiter_nightly, "AITER_NIGHTLY and ROCM_TOT cannot be combined"),
        (_no_resolver, "select_rocm_nightly.py"),
        (_cuda_platform, "ROCM_TOT runs only AMD jobs"),
    ],
)
def test_fails_before_uploading_anything(tot, setup, error):
    setup(tot)

    with pytest.raises(ValueError, match=error):
        tot.generate()

    (annotation,) = tot.error_annotations
    assert error in annotation
    assert tot.uploads == []

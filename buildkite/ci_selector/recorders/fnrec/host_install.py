import importlib.util
import os
import pathlib


PACKAGE = os.environ.get("FNREC_PACKAGE") or "vllm"

# ci_setup.sh fetches these next to this script.
HERE = pathlib.Path(__file__).parent
FNREC_SOURCE = (HERE / "fnrec.py").read_text()
# Optional: a missing plugin costs the pytest record, not the recorder.
PYTEST_FILE = HERE / "fnrec_pytest.py"
PYTEST_SOURCE = PYTEST_FILE.read_text() if PYTEST_FILE.is_file() else None


# A plugin-less step runs on the agent host, where a .pth in site-packages
# would load for every later job on that machine. Install per job instead: a
# directory on PYTHONPATH, gone when the checkout is cleaned.
#
# sitecustomize, not a .pth, because only real site directories read .pth files.
# Both load at interpreter start, so subprocesses are covered either way.
target = pathlib.Path(os.environ["FNREC_LIB"])
target.mkdir(parents=True, exist_ok=True)
(target / "fnrec.py").write_text(FNREC_SOURCE)
if PYTEST_SOURCE is not None:
    (target / "fnrec_pytest.py").write_text(PYTEST_SOURCE)
    # Marks the plugin as installed, so a job with no session file is not
    # confused with one whose plugin never installed.
    out = os.environ.get("FNREC_OUT")
    if out:
        # Best effort: this file is optional everywhere it is read, and the
        # install must not fail for it. Without FNREC_ROOT nothing records.
        try:
            marker = pathlib.Path(out) / "pytest.installed"
            marker.write_text("")
            os.chmod(marker, 0o666)
        except OSError:
            pass

# Python imports only the first sitecustomize on sys.path, so shadowing the
# agent's own would disable it. Delegate to it first, then load the recorder.
(target / "sitecustomize.py").write_text(
    "import os, sys\n"
    "_here = os.path.dirname(os.path.abspath(__file__))\n"
    "_saved = sys.path[:]\n"
    "try:\n"
    "    sys.path[:] = [p for p in sys.path if os.path.abspath(p) != _here]\n"
    "    _self = sys.modules.pop('sitecustomize', None)\n"
    "    try:\n"
    "        import sitecustomize  # the host's own, if it has one\n"
    "    except Exception:\n"
    "        pass\n"
    "finally:\n"
    "    sys.path[:] = _saved\n"
    "    sys.modules.setdefault('sitecustomize', _self)\n"
    "try:\n"
    "    import fnrec\n"
    "except Exception:\n"
    "    pass\n"
)

# Same as the container installer: print where the recorded package's code is.
spec = importlib.util.find_spec(PACKAGE)
print(
    pathlib.Path(spec.origin).parent
    if spec is not None and spec.origin
    else target / PACKAGE
)

import contextlib
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FAKES = ROOT / "test" / "fakes"
HARNESS = Path(__file__).resolve().parent / "harness" / "sitecustomize.py"


def d2_checkout():
    """The discovery2-diag checkout the guard tests run against: TD5_D2_DIR, or the one
    tools/run-dev.sh clones into test/devhome."""
    return Path(os.environ.get("TD5_D2_DIR") or ROOT / "test" / "devhome" / "discovery2-diag")


def pytest_report_header(config):
    d2 = d2_checkout()
    try:
        rev = subprocess.run(["git", "-C", str(d2), "log", "-1", "--format=%h %cd", "--date=short"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except OSError:
        rev = ""
    return f"discovery2-diag for the guard tests: {d2} {rev or '(not found)'}"


@contextlib.contextmanager
def environ(**values):
    """Set environment variables for the length of a block. The launcher passes its own
    environment to every helper it starts, so this reaches the helpers too."""
    old = {k: os.environ.get(k) for k in values}
    os.environ.update({k: str(v) for k, v in values.items()})
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(scope="session")
def launcher(tmp_path_factory):
    """launcher.py imported as a module, with HOME in a temporary folder so nothing it reads or
    writes at import (ecu-info.json, the log folders) touches a real home."""
    home = tmp_path_factory.mktemp("home")
    with environ(HOME=home):
        spec = importlib.util.spec_from_file_location("launcher", ROOT / "launcher.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def d2_copy(tmp_path_factory):
    """make(fake) -> a throwaway discovery2-diag folder (src/d2diag and the Dashboard's
    tools/dashboard.py from the checkout) with the named fake pyserial and the attack harness in
    src/, as the launcher's D2_DIR."""
    src = d2_checkout() / "src" / "d2diag"
    if not src.is_dir():
        pytest.fail(f"No discovery2-diag at {d2_checkout()}. Run tools/run-dev.sh once (it clones it "
                    "into test/devhome), or set TD5_D2_DIR. The guard tests must not be skipped.")
    made = {}

    def make(fake):
        if fake not in made:
            d = tmp_path_factory.mktemp(f"d2-{fake}")
            shutil.copytree(src, d / "src" / "d2diag", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(FAKES / fake / "serial", d / "src" / "serial")
            shutil.copy(HARNESS, d / "src" / "sitecustomize.py")
            (d / "tools").mkdir()
            shutil.copy(d2_checkout() / "tools" / "dashboard.py", d / "tools" / "dashboard.py")
            made[fake] = d
        return made[fake]
    return make


@pytest.fixture
def free_cable(launcher):
    """Leave the cable lock free whatever a test does."""
    launcher.free_cable()
    yield
    launcher.free_cable()

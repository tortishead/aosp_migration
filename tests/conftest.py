import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent))

import fixture  # noqa: E402
from qssi_migrate import config, llm  # noqa: E402

_TEMPLATE = {}


@pytest.fixture
def world(tmp_path_factory, tmp_path):
    """A fresh copy of the synthetic AOSP/downstream world (built once per session)."""
    if "root" not in _TEMPLATE:
        root = tmp_path_factory.mktemp("template")
        fixture.build(root)
        _TEMPLATE["root"] = root
    dst = tmp_path / "w"
    shutil.copytree(_TEMPLATE["root"], dst, symlinks=True)
    # absolute paths inside the copied config point at the template: rewrite them
    cfgf = dst / "migration.toml"
    cfgf.write_text(cfgf.read_text().replace(str(_TEMPLATE["root"]), str(dst)))
    yield dst
    llm.set_backend(None)


@pytest.fixture
def cfg(world):
    return config.load(world / "migration.toml")

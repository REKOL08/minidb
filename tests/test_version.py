import re
from importlib.metadata import distribution
from pathlib import Path

import minidb

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_version_coincide_con_pyproject():
    m = re.search(r'^version = "([^"]+)"', PYPROJECT.read_text(encoding="utf-8"), re.MULTILINE)
    assert m and minidb.__version__ == m.group(1)


def test_metadatos_del_paquete():
    d = distribution("minidb-explica")
    assert d.metadata["Name"] == "minidb-explica"
    assert d.version == minidb.__version__
    (script,) = [e for e in d.entry_points if e.group == "console_scripts"]
    assert (script.name, script.value) == ("minidb", "minidb.cli:main")  # el comando sigue siendo `minidb`

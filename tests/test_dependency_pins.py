import json
import tomllib
from importlib import metadata
from pathlib import Path


def test_longport_stays_on_python_312_compatible_major() -> None:
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")

    assert "longport==3.0.23" in pyproject


def test_installed_ues_matches_all_source_declarations():
    root = Path(__file__).resolve().parents[1]
    lock = tomllib.loads((root / "uv.lock").read_text())
    package, = [p for p in lock["package"] if p["name"] == "us-equity-strategies"]
    revision = package["source"]["git"].rsplit("#", 1)[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())
    requirement, = [d for d in project["project"]["dependencies"]
                    if d.startswith("us-equity-strategies @")]
    assert requirement.endswith("@" + revision)
    assert tomllib.loads((root / "qsl.toml").read_text())["qsl"]["requires"]["us_equity_strategies"] == revision
    installed = json.loads(metadata.distribution("us-equity-strategies").read_text("direct_url.json"))
    assert installed["vcs_info"]["commit_id"] == revision

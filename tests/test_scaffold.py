import re
import subprocess
import sys
import tomllib
from pathlib import Path

from fastapi.testclient import TestClient

import stormhook
from stormhook.app import create_app

ROOT = Path(__file__).resolve().parent.parent


def test_health_answers_with_the_version() -> None:
    response = TestClient(create_app()).get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": stormhook.__version__}


def test_the_three_versions_agree() -> None:
    # pyproject.toml, the package and the command line each state the version,
    # and nothing else keeps them in step.
    with (ROOT / "pyproject.toml").open("rb") as f:
        declared = tomllib.load(f)["project"]["version"]
    printed = subprocess.run(
        [sys.executable, "-m", "stormhook", "--version"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert stormhook.__version__ == declared
    assert re.fullmatch(rf"stormhook {re.escape(declared)}\s*", printed)

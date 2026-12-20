"""The example files in examples/ load as they stand and leave nothing missing."""

import shutil
from pathlib import Path

from stormhook import config

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def test_the_examples_load_and_need_nothing_more(tmp_path: Path) -> None:
    shutil.copy(EXAMPLES / "config.toml", tmp_path / config.CONFIG_FILE)
    shutil.copy(EXAMPLES / "secrets.example.toml", tmp_path / config.SECRETS_FILE)
    settings = config.load(tmp_path)
    assert settings.problems() == []
    # One trigger for each source, and for the outlook one categorical and one of a
    # hazard's probability.
    kinds = {(t.source, getattr(t, "product", None)) for t in settings.config.triggers}
    assert kinds == {
        ("nws.alerts", None),
        ("nws.forecast", None),
        ("spc.outlook", "categorical"),
        ("spc.outlook", "tornado"),
        ("spc.md", None),
    }

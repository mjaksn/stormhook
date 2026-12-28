"""Watches public weather data for one location and calls webhooks when triggers fire.

The version here and the one in pyproject.toml are checked against each other by
the test suite.
"""

__all__ = ["DEFAULT_PORT", "__version__"]

__version__ = "0.3.0"

# Not 5001, which readerboard uses and which is likely to be on the same Pi.
DEFAULT_PORT = 5002

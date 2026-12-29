"""Watches public weather data for one location and calls webhooks when triggers fire.

The version here and the one in pyproject.toml are checked against each other by
the test suite.
"""

__all__ = ["DEFAULT_PORT", "__version__"]

__version__ = "0.4.0"

# The port the app's ``ingress_port`` names in home-assistant/config.yaml.
DEFAULT_PORT = 5002

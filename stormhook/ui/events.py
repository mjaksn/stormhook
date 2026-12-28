"""The NWS event names an alert trigger's form offers to pick from.

They ship with stormhook, so the form needs no network. The NWS adds or renames one now
and then: the form also takes a name typed by hand, and a saved name that is not here is
kept as it is.
"""

from dataclasses import dataclass

# Shown first.
COMMON = (
    "Tornado Warning",
    "Tornado Watch",
    "Severe Thunderstorm Warning",
    "Severe Thunderstorm Watch",
    "Flash Flood Warning",
    "Flood Warning",
    "Winter Storm Warning",
    "Winter Weather Advisory",
    "Ice Storm Warning",
    "Blizzard Warning",
    "Freeze Warning",
    "Frost Advisory",
    "Heat Advisory",
    "Extreme Heat Warning",
    "Extreme Wind Warning",
    "High Wind Warning",
    "Wind Advisory",
    "Dense Fog Advisory",
    "Special Weather Statement",
)
# Every name in the table at https://www.weather.gov/help-map as of March 10, 2025, but
# "Test", which names no weather.
NAMES = (
    "911 Telephone Outage",
    "Administrative Message",
    "Air Quality Alert",
    "Air Stagnation Advisory",
    "Ashfall Advisory",
    "Ashfall Warning",
    "Avalanche Advisory",
    "Avalanche Warning",
    "Avalanche Watch",
    "Beach Hazards Statement",
    "Blizzard Warning",
    "Blowing Dust Advisory",
    "Blowing Dust Warning",
    "Blue Alert",
    "Brisk Wind Advisory",
    "Child Abduction Emergency",
    "Civil Danger Warning",
    "Civil Emergency Message",
    "Coastal Flood Advisory",
    "Coastal Flood Statement",
    "Coastal Flood Warning",
    "Coastal Flood Watch",
    "Cold Weather Advisory",
    "Dense Fog Advisory",
    "Dense Smoke Advisory",
    "Dust Advisory",
    "Dust Storm Warning",
    "Earthquake Warning",
    "Evacuation Immediate",
    "Extreme Cold Warning",
    "Extreme Cold Watch",
    "Extreme Fire Danger",
    "Extreme Heat Warning",
    "Extreme Heat Watch",
    "Extreme Wind Warning",
    "Fire Warning",
    "Fire Weather Watch",
    "Flash Flood Statement",
    "Flash Flood Warning",
    "Flash Flood Watch",
    "Flood Advisory",
    "Flood Statement",
    "Flood Warning",
    "Flood Watch",
    "Freeze Warning",
    "Freeze Watch",
    "Freezing Fog Advisory",
    "Freezing Spray Advisory",
    "Frost Advisory",
    "Gale Warning",
    "Gale Watch",
    "Hazardous Materials Warning",
    "Hazardous Seas Warning",
    "Hazardous Seas Watch",
    "Hazardous Weather Outlook",
    "Heat Advisory",
    "Heavy Freezing Spray Warning",
    "Heavy Freezing Spray Watch",
    "High Surf Advisory",
    "High Surf Warning",
    "High Wind Warning",
    "High Wind Watch",
    "Hurricane Force Wind Warning",
    "Hurricane Force Wind Watch",
    "Hurricane Warning",
    "Hurricane Watch",
    "Hydrologic Outlook",
    "Ice Storm Warning",
    "Lake Effect Snow Warning",
    "Lake Wind Advisory",
    "Lakeshore Flood Advisory",
    "Lakeshore Flood Statement",
    "Lakeshore Flood Warning",
    "Lakeshore Flood Watch",
    "Law Enforcement Warning",
    "Local Area Emergency",
    "Low Water Advisory",
    "Marine Weather Statement",
    "Nuclear Power Plant Warning",
    "Radiological Hazard Warning",
    "Red Flag Warning",
    "Rip Current Statement",
    "Severe Thunderstorm Warning",
    "Severe Thunderstorm Watch",
    "Severe Weather Statement",
    "Shelter In Place Warning",
    "Short Term Forecast",
    "Small Craft Advisory",
    "Snow Squall Warning",
    "Special Marine Warning",
    "Special Weather Statement",
    "Storm Surge Warning",
    "Storm Surge Watch",
    "Storm Warning",
    "Storm Watch",
    "Tornado Warning",
    "Tornado Watch",
    "Tropical Cyclone Local Statement",
    "Tropical Storm Warning",
    "Tropical Storm Watch",
    "Tsunami Advisory",
    "Tsunami Warning",
    "Tsunami Watch",
    "Typhoon Warning",
    "Typhoon Watch",
    "Volcano Warning",
    "Wind Advisory",
    "Winter Storm Warning",
    "Winter Storm Watch",
    "Winter Weather Advisory",
)


@dataclass(frozen=True)
class Choices:
    """The names a form shows, in the groups it shows them in."""

    chosen: list[str]
    common: list[str]
    others: list[str]


def chosen(text: str) -> list[str]:
    """Return the event names in ``text``, one per line, each once, ignoring case."""
    names: dict[str, str] = {}
    for line in text.splitlines():
        if name := line.strip():
            names.setdefault(name.casefold(), name)
    return list(names.values())


def choices(text: str) -> Choices:
    """Return the names chosen in ``text``, as they are spelled there, and all the rest."""
    picked = chosen(text)
    # A chosen name is not offered again in the spelling used here.
    seen = {name.casefold() for name in picked}
    common = [name for name in COMMON if name.casefold() not in seen]
    seen |= {name.casefold() for name in common}
    return Choices(picked, common, [name for name in NAMES if name.casefold() not in seen])

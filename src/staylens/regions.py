"""Region presets: destinations with many high-end villas and apartments, so one command can
sweep a market (``discover maps --region uae``) instead of one place at a time. A preset is only
a list of search locations; edit freely or pass ``--location`` for anything else.
"""

from __future__ import annotations

from staylens.errors import ConfigError

REGIONS: dict[str, tuple[str, ...]] = {
    "uae": (
        "Palm Jumeirah, Dubai",
        "Dubai Marina, Dubai",
        "Downtown Dubai",
        "Saadiyat Island, Abu Dhabi",
        "Ras Al Khaimah",
    ),
    "saudi": ("Riyadh", "Jeddah", "AlUla", "Al Khobar"),
    "gulf": ("Doha, Qatar", "The Pearl, Doha", "Muscat, Oman", "Manama, Bahrain", "Kuwait City"),
    "uk": (
        "Cotswolds, England",
        "Cornwall, England",
        "Lake District, England",
        "Scottish Highlands",
        "Mayfair, London",
    ),
    "us": (
        "Miami Beach, Florida",
        "Malibu, California",
        "Palm Springs, California",
        "Aspen, Colorado",
        "The Hamptons, New York",
        "Scottsdale, Arizona",
        "Maui, Hawaii",
    ),
    "europe": (
        "Mykonos, Greece",
        "Santorini, Greece",
        "Ibiza, Spain",
        "Mallorca, Spain",
        "Marbella, Spain",
        "Algarve, Portugal",
        "Amalfi Coast, Italy",
        "Lake Como, Italy",
        "Tuscany, Italy",
        "Saint-Tropez, France",
        "Cannes, France",
        "Dubrovnik, Croatia",
    ),
}

ALIASES = {
    "arab": "saudi",
    "arabia": "saudi",
    "saudi-arabia": "saudi",
    "ksa": "saudi",
    "emirates": "uae",
    "eu": "europe",
    "usa": "us",
    "gb": "uk",
}


def region_locations(name: str) -> tuple[str, ...]:
    key = ALIASES.get(name.strip().lower(), name.strip().lower())
    if key not in REGIONS:
        raise ConfigError(f"unknown region {name!r}; choose from {', '.join(sorted(REGIONS))}")
    return REGIONS[key]

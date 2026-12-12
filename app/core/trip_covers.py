"""Predefined trip cover catalogue.

The images are local frontend assets (frontend/src/assets/covers/); the backend
stores and validates only the cover ID. Keep this list in sync with
frontend/src/assets/covers/catalog.json (a test enforces it).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class TripCover:
    id: str
    name: str
    category: str


TRIP_COVERS: tuple[TripCover, ...] = (
    TripCover("cover-beach", "Sunny Beach", "Beach"),
    TripCover("cover-mountains", "Misty Peaks", "Mountains"),
    TripCover("cover-road-trip", "Open Road", "Road Trip"),
    TripCover("cover-camping", "Starry Campsite", "Camping"),
    TripCover("cover-family", "Family Getaway", "Family Vacation"),
    TripCover("cover-picnic", "Park Picnic", "Picnic"),
    TripCover("cover-adventure", "Sky Adventure", "Adventure"),
    TripCover("cover-city", "City Lights", "City Tour"),
    TripCover("cover-party", "Party Night", "Party"),
    TripCover("cover-travel", "Wanderlust", "General Travel"),
    TripCover("cover-heritage", "Royal Heritage", "Heritage"),
    TripCover("cover-friends", "Squad Goals", "Friends Trip"),
    TripCover("cover-trekking", "Summit Trail", "Trekking"),
    TripCover("cover-train", "Rail Journey", "By Train"),
    TripCover("cover-chill", "Chill Vibes", "Chill"),
)

TRIP_COVER_IDS: frozenset[str] = frozenset(cover.id for cover in TRIP_COVERS)

# Currencies a trip may use. Phase 2 ships with INR only; adding one here (and
# in the frontend list) is all that is needed to support another.
SUPPORTED_CURRENCIES: tuple[str, ...] = ("INR",)

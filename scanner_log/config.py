"""Site settings, all from the environment (/etc/scanner-log.env). Nothing about where you live is
hard-coded: set these for your own area.

  SITE_NAME=scanner-log            # page title
  HOME_NAME=Springfield            # what "near ..." means in the UI, digest and alerts
  HOME_ALIASES=springfield,spring field   # regexes for the town as speech-to-text spells it (default: HOME_NAME)
  HOME_LATLON=44.0000,-88.0000     # centre for distances, the place list and NWS weather alerts
  AREA="Example County, Wisconsin (Springfield, Shelbyville and surrounding towns)"   # for the LLM prompt
  GEO_REGION=Wisconsin             # appended to geocoder and Google Maps queries
  PLACES_FILE=/etc/scanner-log/places.json   # local place list from tools/build_places.py
"""
from __future__ import annotations

import os
import re
from pathlib import Path

SITE_NAME = os.environ.get("SITE_NAME", "scanner-log")
HOME_NAME = os.environ.get("HOME_NAME", "home")
HOME_ALIASES = [a.strip() for a in os.environ.get("HOME_ALIASES", "").split(",") if a.strip()] or (
    [re.escape(HOME_NAME.lower())] if HOME_NAME != "home" else [])
AREA = os.environ.get("AREA", "the local county")
GEO_REGION = os.environ.get("GEO_REGION", "")
PLACES_FILE = Path(os.environ.get("PLACES_FILE", "/etc/scanner-log/places.json"))


def home_latlon() -> tuple[float, float] | None:
    v = os.environ.get("HOME_LATLON", "").strip()
    if not v:
        return None
    lat, lon = (float(x) for x in v.split(","))
    return lat, lon

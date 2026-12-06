import os

# A fictional town, set before scanner_log.config is imported.
os.environ.update(HOME_NAME="Springfield", HOME_ALIASES=r"spring\s?field", HOME_LATLON="44.0000,-88.0000",
                  GEO_REGION="Wisconsin", PLACES_FILE="/nonexistent/places.json", GEOCODE="1")

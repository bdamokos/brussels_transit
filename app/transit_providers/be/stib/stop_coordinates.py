"""Handle stop coordinates with GTFS fallback.

This module provides functions to get stop coordinates from the STIB API,
with a fallback to GTFS data if the API returns null coordinates.

Stop ID Suffix Behavior:
-----------------------
STIB stop IDs can have letter suffixes (e.g., 5710F, 5710G) which indicate different
physical stops that are logically part of the same stop group. Different STIB APIs
handle these suffixes differently:

- Some APIs require the full stop ID with suffix (e.g., waiting times API)
- Some APIs work only with the base stop ID without suffix
- Some APIs accept both formats

This module handles both formats by:
1. First trying the exact stop ID as provided
2. If not found and the ID has no suffix, trying common suffixes (F, G), then Z
3. If not found and the ID has a suffix, trying the base ID without suffix

When a different stop ID format is used than what was provided, a warning is
included in the response metadata to help clients adapt their behavior.
"""

import logging
from pathlib import Path
from typing import Dict, Optional, Tuple, List, Any
import json
from dataclasses import dataclass
from transit_providers.config import get_provider_config
from transit_providers.nearest_stop import Stop, ingest_gtfs_stops
from .gtfs import ensure_gtfs_data

# Get logger
logger = logging.getLogger('stib.stop_coordinates')

# Get provider configuration
provider_config = get_provider_config('stib')
CACHE_DIR = provider_config.get('CACHE_DIR')
GTFS_DIR = provider_config.get('GTFS_DIR')
STOPS_CACHE_FILE = CACHE_DIR / 'stops_gtfs.json'

# Common stop ID suffixes used by STIB
STOP_SUFFIXES = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H']
# A temporary stop during works (e.g. 1040Z). It can stand elsewhere, so it is only the
# last resort for a plain ID, and only as long as the current feed has it.
TEMPORARY_SUFFIX = 'Z'

# Version of stops.txt and its stops, see get_feed_stops
_feed_stops: Tuple[Any, Dict[str, Stop]] = (None, {})

@dataclass
class StopCoordinates:
    """Stop coordinates with source information."""
    lat: float
    lon: float
    source: str  # 'api', 'gtfs', or 'derived'
    original_id: Optional[str] = None  # If coordinates come from a different stop ID

def normalize_stop_id(stop_id: str) -> str:
    """Remove any suffix (letters) from a stop ID.
    
    Args:
        stop_id: The stop ID to normalize (e.g., "5710F")
        
    Returns:
        The normalized stop ID (e.g., "5710")
    """
    return ''.join(c for c in stop_id if c.isdigit())

def get_stop_id_variants(stop_id: str) -> List[str]:
    """Get all possible variants of a stop ID.
    
    Args:
        stop_id: The stop ID to get variants for
        
    Returns:
        List of stop ID variants to try, in order of preference
    """
    base_id = normalize_stop_id(stop_id)
    
    # If the original ID has a suffix, try:
    # 1. Original ID (e.g., 5710F)
    # 2. Base ID (e.g., 5710)
    if base_id != stop_id:
        return [stop_id, base_id]
    
    # If the original ID has no suffix, try:
    # 1. Original ID (e.g., 5710)
    # 2. ID with suffixes (e.g., 5710F, 5710G)
    return [stop_id] + [f"{base_id}{suffix}" for suffix in [*STOP_SUFFIXES, TEMPORARY_SUFFIX]]

def get_cached_coordinates() -> Dict[str, StopCoordinates]:
    """Get cached stop coordinates from the API.

    GTFS coordinates always come from the current feed: temporary stops appear, move and
    disappear with each daily version. Entries an earlier release cached are ignored.
    """
    try:
        if not STOPS_CACHE_FILE.exists():
            return {}

        with open(STOPS_CACHE_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            if data:
                return {
                    stop_id: StopCoordinates(**coords)
                    for stop_id, coords in data.items()
                    if coords.get('source') != 'gtfs'
                }
            else:
                logger.warning(f"Stops cache file {STOPS_CACHE_FILE} is empty")
                return {}
    except Exception as e:
        logger.error(f"Error loading cached coordinates: {e}")
        return {}

def cache_coordinates(coordinates: Dict[str, StopCoordinates]) -> None:
    """Cache stop coordinates to disk."""
    try:
        STOPS_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(STOPS_CACHE_FILE, 'w', encoding='utf-8') as f:
            data = {
                stop_id: {
                    'lat': coords.lat,
                    'lon': coords.lon,
                    'source': coords.source
                }
                for stop_id, coords in coordinates.items()
            }
            json.dump(data, f, indent=2)
        logger.info(f"Successfully cached {len(coordinates)} stop coordinates")
    except Exception as e:
        logger.error(f"Error caching coordinates: {e}")

def get_feed_stops() -> Dict[str, Stop]:
    """Get the stops of the current feed, reading stops.txt again only when it changed."""
    global _feed_stops
    if not ensure_gtfs_data():
        logger.error("Could not ensure GTFS data")
        return {}
    # Taken before reading: a feed published meanwhile is then read on the next call.
    stat = (GTFS_DIR / 'stops.txt').stat()
    version = (GTFS_DIR, stat.st_mtime_ns, stat.st_ino, stat.st_size)
    if _feed_stops[0] != version:
        _feed_stops = (version, ingest_gtfs_stops(GTFS_DIR))
    return _feed_stops[1]

def get_coordinates_from_gtfs(stop_id: str) -> Optional[StopCoordinates]:
    """Get stop coordinates from GTFS data."""
    try:
        stops = get_feed_stops()
        for variant_id in get_stop_id_variants(stop_id):
            stop = stops.get(variant_id)
            if stop:
                logger.debug(f"Found coordinates in GTFS for stop variant {variant_id}")
                return StopCoordinates(
                    lat=stop.lat,
                    lon=stop.lon,
                    source='gtfs',
                    original_id=variant_id if variant_id != stop_id else None
                )

        logger.warning(f"Stop {stop_id} and variants not found in GTFS data")
        return None

    except Exception as e:
        logger.error(f"Error getting coordinates from GTFS: {e}")
        return None

def get_stop_coordinates(stop_id: str, api_coordinates: Optional[Tuple[float, float]] = None) -> Dict[str, Any]:
    """Get stop coordinates with GTFS-first, cached-API-second, API-last approach.
    
    Args:
        stop_id: The stop ID to get coordinates for
        api_coordinates: Optional tuple of (lat, lon) from the API
        
    Returns:
        Dictionary with:
        - coordinates: Dict with 'lat' and 'lon' keys, or None if not found
        - metadata: Dict with additional information:
            - source: Where the coordinates came from ('gtfs', 'cache_api', 'api')
            - original_id: If coordinates came from a different stop ID variant
            - warning: Any warnings about stop ID format
    """
    result = {
        'coordinates': None,
        'metadata': {
            'source': None,
            'original_id': None,
            'warning': None
        }
    }
    
    try:
        stops = get_feed_stops()
    except Exception as e:
        logger.error(f"Error loading GTFS stops: {e}")
        stops = {}
    cache = get_cached_coordinates()

    # For each stop ID variant, the current feed first, then what the API told us earlier
    for variant_id in get_stop_id_variants(stop_id):
        found = stops.get(variant_id) or cache.get(variant_id)
        if found:
            source = 'gtfs' if variant_id in stops else f'cache_{found.source}'
            logger.debug(f"Using coordinates of stop variant {variant_id} (source: {source})")
            result['coordinates'] = {'lat': found.lat, 'lon': found.lon}
            result['metadata'].update({
                'source': source,
                'original_id': variant_id if variant_id != stop_id else None
            })
            break

    # 3. Finally, try API coordinates
    if not result['coordinates'] and api_coordinates and all(c is not None for c in api_coordinates):
        logger.debug(f"Using API coordinates for stop {stop_id}")
        coordinates = StopCoordinates(
            lat=api_coordinates[0],
            lon=api_coordinates[1],
            source='api'
        )
        result['coordinates'] = {'lat': coordinates.lat, 'lon': coordinates.lon}
        result['metadata']['source'] = 'api'
        # Cache the coordinates
        cache[stop_id] = coordinates
        cache_coordinates(cache)
    
    # Add warning if we used a different stop ID
    if result['metadata']['original_id']:
        result['metadata']['warning'] = (
            f"Stop ID format changed: coordinates taken from stop {result['metadata']['original_id']} "
            f"instead of {stop_id}"
        )
    
    if not result['coordinates']:
        logger.warning(f"Could not find coordinates for stop {stop_id} or variants in cache, GTFS, or API")
    
    return result
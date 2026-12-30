# app/transit_providers/config.py

from typing import Dict, Any
import config as app_config
from config import get_config
import logging
from copy import deepcopy
from functools import lru_cache

# Get logger
logger = logging.getLogger("transit_providers.config")

# Registry for provider default configurations
PROVIDER_DEFAULTS: Dict[str, Dict[str, Any]] = {}
PROVIDER_ALIASES = {"tec": "letec"}


def canonical_provider_name(provider_name: str) -> str:
    return PROVIDER_ALIASES.get(provider_name, provider_name)

_SENSITIVE_URL_MARKERS = (
    "api_key",
    "apikey",
    "access_token",
    "subscription-key",
    "password",
    "signature",
    "token=",
    "key=",
)


def redact_config_value(key: str, value: Any) -> Any:
    """Return a log-safe copy of a provider configuration value."""
    upper_key = key.upper()
    if any(marker in upper_key for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
        return "<redacted>"
    if "URL" in upper_key and isinstance(value, str):
        lower_value = value.lower()
        if any(marker in lower_value for marker in _SENSITIVE_URL_MARKERS):
            return "<redacted>"
    if isinstance(value, dict):
        return redact_config(value)
    if isinstance(value, list):
        return [
            redact_config(item) if isinstance(item, dict) else item
            for item in value
        ]
    return value


def redact_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Return a log-safe copy of a provider configuration dictionary."""
    return {
        key: redact_config_value(key, value)
        for key, value in config.items()
    }


def deep_update(base_dict: Dict, update_dict: Dict) -> Dict:
    """Recursively update a dictionary, preserving nested structures.

    When both uppercase and lowercase versions of a key exist:
    1. If updating with uppercase, only update uppercase
    2. If updating with lowercase, update both lowercase and uppercase

    Lists and other non-dict values are always replaced entirely.
    Special cases:
    - When 'stops' is provided (and not None), 'STOP_IDS' is updated with the IDs from the stops list;
      when 'stops' is None, existing 'stops'/'STOP_IDS' values are preserved.
    """
    result = deepcopy(base_dict)

    # Special case: if 'stops' is provided and not None, update STOP_IDS
    if "stops" in update_dict and update_dict["stops"] is not None:
        stop_ids = [stop["id"] for stop in update_dict["stops"]]
        result["STOP_IDS"] = stop_ids

    for key, value in update_dict.items():
        if key == "stops" and value is None:
            continue
        # If the value is a dict and the existing value is also a dict, merge recursively
        if isinstance(value, dict) and key in result and isinstance(result[key], dict):
            result[key] = deep_update(result[key], value)
        # For all other cases (including lists), replace entirely
        else:
            result[key] = deepcopy(value)

        # If we're updating with a lowercase key and an uppercase version exists
        if not key.isupper() and key.upper() in result:
            upper_key = key.upper()
            if isinstance(value, dict) and isinstance(result[upper_key], dict):
                result[upper_key] = deep_update(result[upper_key], value)
            else:
                result[upper_key] = deepcopy(value)

    return result


def register_provider_config(
    provider_name: str, default_config: Dict[str, Any]
) -> None:
    """Register a provider's default configuration"""
    provider_name = canonical_provider_name(provider_name)
    PROVIDER_DEFAULTS[provider_name] = default_config
    logger.debug(f"Registered default config for {provider_name}")


@lru_cache(maxsize=None)
def get_provider_config(provider_name: str) -> Dict[str, Any]:
    """Get merged configuration for a provider (following precedence order from least to most important:
    1. Provider defaults (least important)
    2. default.py (overrides provider defaults)
    3. local.py (most important, overrides both)
    )"""
    provider_name = canonical_provider_name(provider_name)

    # Start with provider-specific defaults (least important)
    config = deepcopy(PROVIDER_DEFAULTS.get(provider_name, {}))
    logger.debug(f"Starting with provider defaults for {provider_name}: {redact_config(config)}")

    # Collect all possible prefixed keys across provider defaults, default.py, and local.py
    possible_keys = set(config.keys())
    for module in (app_config.default_config, app_config.local_config):
        provider_keys = getattr(module, "PROVIDER_KEYS", None)
        if isinstance(provider_keys, dict):
            possible_keys.update(provider_keys.get(provider_name) or ())
    logger.debug(f"Possible keys for {provider_name}: {possible_keys}")

    provider_upper = provider_name.upper()

    # Apply each config module in precedence order (default.py, then local.py)
    # so local prefixed overrides beat default.py PROVIDER_CONFIG and partial
    # local overrides cannot hide other provider defaults.
    for source, module in (
        ("default.py", app_config.default_config),
        ("local.py", app_config.local_config),
    ):
        if module is None:
            continue

        layer_keys = sorted(possible_keys | set(config.keys()))
        for key in layer_keys:
            prefixed_key = (
                f"{provider_upper}_{key}" if not key.startswith(provider_upper) else key
            )
            value = getattr(module, prefixed_key, None)
            logger.debug(
                f"Looking for {source} value for {prefixed_key}: "
                f"{redact_config_value(prefixed_key, value)}"
            )
            if value is not None:
                if (
                    key in config
                    and isinstance(config[key], dict)
                    and isinstance(value, dict)
                ):
                    config[key] = deep_update(config[key], deepcopy(value))
                else:
                    config[key] = deepcopy(value)

        provider_map = getattr(module, "PROVIDER_CONFIG", None)
        if isinstance(provider_map, dict):
            for alias, canonical in PROVIDER_ALIASES.items():
                if canonical == provider_name:
                    alias_entry = provider_map.get(alias)
                    if isinstance(alias_entry, dict):
                        config = deep_update(config, alias_entry)
            provider_entry = provider_map.get(provider_name)
            if isinstance(provider_entry, dict):
                config = deep_update(config, provider_entry)

        logger.debug(f"After {source} for {provider_name}: {redact_config(config)}")

    return config

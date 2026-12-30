"""Tests for the configuration schema and validation"""

import importlib.util
import sys
import types
import pytest
import config as app_config
from types import SimpleNamespace
from collections import UserDict
from copy import deepcopy
from pathlib import Path
from pydantic import ValidationError
from .config_schema import (
    DirectionType,
    LineDestination,
    StopConfig,
    ProviderConfig,
    validate_provider_config
)
from .config import redact_config

# Sample configurations from default.py
SAMPLE_STIB_CONFIG = {
    'STIB_STOPS': [
        {
            'id': '8122',
            'name': 'ROODEBEEK',
            'lines': {
                '1': ['STOCKEL', "GARE DE L'OUEST"],
                '5': ['STOCKEL', "GARE DE L'OUEST"]
            },
            'direction': 'Suburb'
        }
    ],
    'API_KEY': 'dummy_key',
    'API_URL': 'https://example.com/api'
}

SAMPLE_DELIJN_CONFIG = {
    'STOP_IDS': ['307250', '307251'],
    'MONITORED_LINES': ['116', '117', '118', '144'],
    'API_URL': 'https://api.delijn.be/v1',
    'API_KEY': 'dummy_key'
}

SAMPLE_BKK_CONFIG = {
    'PROVIDER_ID': 'mdb-990',
    'STOP_IDS': ['F01111'],
    'MONITORED_LINES': ['3040'],
    'CACHE_DIR': Path('cache/bkk'),
    'GTFS_DIR': Path('gtfs/bkk'),
    'API_KEY': 'dummy_key'
}

def test_line_destination_creation():
    """Test creating LineDestination objects with different types"""
    # Test all direction types
    destinations = [
        LineDestination(type=DirectionType.STOP_NAME, value='ROGIER'),
        LineDestination(type=DirectionType.DIRECTION_NAME, value='City'),
        LineDestination(type=DirectionType.DIRECTION_ID, value=0),
        LineDestination(type=DirectionType.STOP_ID, value='5710'),
        LineDestination(type=DirectionType.HEADSIGN, value='HEYSEL via City')
    ]
    
    # Verify each destination
    assert destinations[0].type == DirectionType.STOP_NAME
    assert destinations[0].value == 'ROGIER'
    assert destinations[1].type == DirectionType.DIRECTION_NAME
    assert destinations[1].value == 'City'
    assert destinations[2].type == DirectionType.DIRECTION_ID
    assert destinations[2].value == 0
    assert destinations[3].type == DirectionType.STOP_ID
    assert destinations[3].value == '5710'
    assert destinations[4].type == DirectionType.HEADSIGN
    assert destinations[4].value == 'HEYSEL via City'

def test_stop_config_creation():
    """Test creating StopConfig objects"""
    # Test minimal stop config
    minimal_stop = StopConfig(id='1234')
    assert minimal_stop.id == '1234'
    assert minimal_stop.name is None
    assert minimal_stop.lines is None
    assert minimal_stop.direction is None

    # Test full stop config
    full_stop = StopConfig(
        id='5678',
        name='Test Stop',
        lines={
            '1': [
                LineDestination(type=DirectionType.STOP_NAME, value='Dest A'),
                LineDestination(type=DirectionType.STOP_NAME, value='Dest B')
            ]
        },
        direction='City'
    )
    assert full_stop.id == '5678'
    assert full_stop.name == 'Test Stop'
    assert len(full_stop.lines['1']) == 2
    assert full_stop.direction == 'City'

def test_legacy_format_conversion():
    """Test converting legacy format to new format"""
    legacy_stop = StopConfig(
        id='1234',
        name='Legacy Stop',
        lines={
            '55': ['DA VINCI', 'ROGIER']
        },
        direction='City'
    )
    
    # After validation, the string destinations should be converted to LineDestination objects
    assert isinstance(legacy_stop.lines['55'][0], LineDestination)
    assert legacy_stop.lines['55'][0].type == DirectionType.STOP_NAME
    assert legacy_stop.lines['55'][0].value == 'DA VINCI'

def test_stib_config_validation():
    """Test validating STIB configuration"""
    validated = validate_provider_config(SAMPLE_STIB_CONFIG)
    
    # Check that the stops were properly converted
    assert len(validated['stops']) == 1
    stop = validated['stops'][0]
    assert stop['id'] == '8122'
    assert stop['name'] == 'ROODEBEEK'
    assert len(stop['lines']['1']) == 2
    
    # Check that provider-specific fields were preserved
    assert validated['provider_specific']['API_KEY'] == 'dummy_key'
    assert validated['provider_specific']['API_URL'] == 'https://example.com/api'


@pytest.mark.parametrize('config', [
    {},
    {'STIB_STOPS': None},
    {'STIB_STOPS': []},
    {'STOP_IDS': None},
    {'STOP_IDS': []},
    {'STIB_STOPS': None, 'STOP_IDS': None},
])
def test_unset_stops_config(config):
    assert validate_provider_config(config)['stops'] == []


@pytest.mark.parametrize('config', [
    {'STIB_STOPS': None, 'STOP_IDS': ['1234']},
    {'STIB_STOPS': [{'id': '1234'}], 'STOP_IDS': None},
])
def test_unset_stops_preserve_other_stop_format(config):
    assert validate_provider_config(config)['stops'] == [{'id': '1234'}]


@pytest.mark.parametrize('stops', [[{}], [{'id': '1234', 'lines': {'1': [None]}}]])
def test_invalid_stib_stops_are_rejected(stops):
    with pytest.raises(ValidationError):
        validate_provider_config({'STIB_STOPS': stops})


@pytest.mark.parametrize('config, expected', [
    ({}, {}),
    ({'API_KEY': 'test_key'}, {'API_KEY': 'test_key'}),
    ({'provider_specific': {'API_KEY': 'test_key'}}, {'API_KEY': 'test_key'}),
    ({'provider_specific': UserDict({'API_KEY': 'test_key'})}, {'API_KEY': 'test_key'}),
    ({'provider_specific': None}, {}),
    ({'provider_specific': {}}, {}),
    ({'provider_specific': None, 'API_KEY': 'test_key'}, {'API_KEY': 'test_key'}),
    ({'provider_specific': {}, 'API_KEY': 'test_key'}, {'API_KEY': 'test_key'}),
    (
        {'provider_specific': {'API_KEY': 'test_key'}, 'RATE_LIMIT_DELAY': 0.5},
        {'API_KEY': 'test_key', 'RATE_LIMIT_DELAY': 0.5},
    ),
])
def test_grouped_provider_settings(config, expected):
    assert validate_provider_config(config)['provider_specific'] == expected


@pytest.mark.parametrize('nested_first', [False, True])
def test_top_level_provider_settings_take_precedence_without_mutating_input(nested_first):
    grouped = {'provider_specific': {
        'API_KEY': 'nested_test_key',
        'OPTIONS': {'languages': ['fr', 'nl']},
    }}
    top_level = {'API_KEY': 'top_test_key'}
    config = {**grouped, **top_level} if nested_first else {**top_level, **grouped}
    original = deepcopy(config)

    validated = validate_provider_config(config)

    assert validated['provider_specific'] == {
        'API_KEY': 'top_test_key',
        'OPTIONS': {'languages': ['fr', 'nl']},
    }
    assert config == original
    validated['provider_specific']['API_KEY'] = 'changed_test_key'
    validated['provider_specific']['OPTIONS']['languages'].append('en')
    assert config == original


@pytest.mark.parametrize('settings', [[], [('API_KEY', 'test_key')], '', 'invalid', 0, 42, False])
def test_malformed_grouped_provider_settings_are_rejected(settings):
    with pytest.raises(ValidationError) as error:
        validate_provider_config({'provider_specific': settings, 'API_KEY': 'test_key'})

    assert any(
        item['loc'] == ('provider_specific',) and item['type'] == 'dict_type'
        for item in error.value.errors()
    )


def test_delijn_config_validation():
    """Test validating De Lijn configuration"""
    validated = validate_provider_config(SAMPLE_DELIJN_CONFIG)
    
    # Check that STOP_IDS were converted to stops
    assert len(validated['stops']) == 2
    assert validated['stops'][0]['id'] == '307250'
    assert validated['stops'][1]['id'] == '307251'
    
    # Check that monitored_lines were preserved
    assert validated['monitored_lines'] == ['116', '117', '118', '144']
    
    # Check that provider-specific fields were preserved
    assert validated['provider_specific']['API_KEY'] == 'dummy_key'
    assert validated['provider_specific']['API_URL'] == 'https://api.delijn.be/v1'

def test_bkk_config_validation():
    """Test validating BKK configuration"""
    validated = validate_provider_config(SAMPLE_BKK_CONFIG)
    
    # Check that STOP_IDS were converted to stops
    assert len(validated['stops']) == 1
    assert validated['stops'][0]['id'] == 'F01111'
    
    # Check that monitored_lines were preserved
    assert validated['monitored_lines'] == ['3040']
    
    # Check that provider-specific fields were preserved
    assert validated['provider_specific']['PROVIDER_ID'] == 'mdb-990'
    assert validated['provider_specific']['CACHE_DIR'] == Path('cache/bkk')
    assert validated['provider_specific']['GTFS_DIR'] == Path('gtfs/bkk')
    assert validated['provider_specific']['API_KEY'] == 'dummy_key'

def test_redact_config_masks_sensitive_values():
    """Test redaction for provider config logging."""
    config = {
        "API_KEY": "secret",
        "MOBILITY_API_PRIMARY_KEY": "secret",
        "LEGACY_REALTIME_URL": "https://example.test/feed?key=secret",
        "provider_specific": {
            "MOBILITY_API_SECONDARY_KEY": "secret",
            "PUBLIC_URL": "https://example.test/feed",
        },
        "stops": [{"id": "5710", "token": "secret"}],
    }

    redacted = redact_config(config)

    assert redacted["API_KEY"] == "<redacted>"
    assert redacted["MOBILITY_API_PRIMARY_KEY"] == "<redacted>"
    assert redacted["LEGACY_REALTIME_URL"] == "<redacted>"
    assert redacted["provider_specific"]["MOBILITY_API_SECONDARY_KEY"] == "<redacted>"
    assert redacted["provider_specific"]["PUBLIC_URL"] == "https://example.test/feed"
    assert redacted["stops"][0]["token"] == "<redacted>"


def test_get_provider_config_debug_logs_do_not_leak_secrets(monkeypatch, caplog):
    """Provider config debug logging must never contain secret values."""
    import logging
    from . import config as provider_config_mod

    secret = "s3cr3t-value-that-must-not-be-logged"
    fake_config = {
        "PROVIDER_KEYS": {"leaktest": ["API_KEY", "STOP_IDS"]},
        "LEAKTEST_API_KEY": secret,
        "LEAKTEST_STOP_IDS": ["1234"],
        "PROVIDER_CONFIG": {
            "leaktest": {"provider_specific": {"MOBILITY_API_PRIMARY_KEY": secret}}
        },
    }
    monkeypatch.setattr(app_config, "local_config", SimpleNamespace(**fake_config))
    provider_config_mod.get_provider_config.cache_clear()
    caplog.set_level(logging.DEBUG, logger="transit_providers.config")
    try:
        merged = provider_config_mod.get_provider_config("leaktest")
    finally:
        provider_config_mod.get_provider_config.cache_clear()

    assert merged["API_KEY"] == secret
    assert merged["provider_specific"]["MOBILITY_API_PRIMARY_KEY"] == secret
    assert "1234" in caplog.text
    assert secret not in caplog.text


@pytest.fixture
def provider_settings(monkeypatch):
    """Keep the registry and memoized settings isolated from other tests."""
    from . import config as providers

    monkeypatch.setattr(providers, "PROVIDER_DEFAULTS", {})
    providers.get_provider_config.cache_clear()
    yield providers
    providers.get_provider_config.cache_clear()


def test_bkk_stop_without_local_file(provider_settings, monkeypatch):
    monkeypatch.setattr(app_config, "local_config", None)
    provider_settings.register_provider_config("bkk", {"STOP_IDS": ["fallback"]})
    assert provider_settings.get_provider_config("bkk")["STOP_IDS"] == ["F01111"]


def test_partial_local_settings_keep_other_defaults(provider_settings, monkeypatch):
    defaults = {
        "bkk": {"stops": [{"id": "F01111"}]},
        "letec": {"provider_specific": {"delay": 1, "limit": 2}},
    }
    local = {"tec": {"provider_specific": {"delay": 3}}}
    monkeypatch.setattr(app_config, "default_config", SimpleNamespace(PROVIDER_CONFIG=defaults))
    monkeypatch.setattr(app_config, "local_config", SimpleNamespace(PROVIDER_CONFIG=local))

    assert provider_settings.get_provider_config("bkk")["STOP_IDS"] == ["F01111"]
    merged = provider_settings.get_provider_config("letec")
    assert merged["provider_specific"] == {"delay": 3, "limit": 2}
    assert defaults["letec"]["provider_specific"]["delay"] == 1


def test_missing_default_file_keeps_provider_and_local_settings(provider_settings, monkeypatch):
    monkeypatch.setattr(app_config, "default_config", None)
    local = {"bkk": {"stops": [{"id": "local"}]}}
    monkeypatch.setattr(app_config, "local_config", SimpleNamespace(PROVIDER_CONFIG=local))
    provider_settings.register_provider_config("bkk", {"STOP_IDS": [], "limit": 1})

    result = provider_settings.get_provider_config("bkk")
    assert result["STOP_IDS"] == ["local"]
    assert result["limit"] == 1


@pytest.mark.parametrize(
    "local_attrs",
    [
        {"PROVIDER_CONFIG": None},
        {"PROVIDER_CONFIG": {"bkk": None, "tec": None}},
        {"PROVIDER_KEYS": None},
        {"PROVIDER_KEYS": {"bkk": None}},
    ],
)
def test_none_provider_config_and_entries_keep_defaults(
    provider_settings, monkeypatch, local_attrs
):
    defaults = {
        "bkk": {"stops": [{"id": "F01111"}]},
        "letec": {"provider_specific": {"delay": 1}},
    }
    monkeypatch.setattr(
        app_config, "default_config", SimpleNamespace(PROVIDER_CONFIG=defaults)
    )
    monkeypatch.setattr(app_config, "local_config", SimpleNamespace(**local_attrs))

    assert provider_settings.get_provider_config("bkk")["STOP_IDS"] == ["F01111"]
    assert provider_settings.get_provider_config("letec")["provider_specific"] == {
        "delay": 1
    }


def test_local_prefixed_keys_override_default_provider_config(
    provider_settings, monkeypatch
):
    defaults = {"bkk": {"stops": [{"id": "F01111"}]}}
    monkeypatch.setattr(
        app_config, "default_config", SimpleNamespace(PROVIDER_CONFIG=defaults)
    )
    monkeypatch.setattr(
        app_config, "local_config", SimpleNamespace(BKK_STOP_IDS=["F09999"])
    )
    provider_settings.register_provider_config("bkk", {"STOP_IDS": ["F01110"]})

    assert provider_settings.get_provider_config("bkk")["STOP_IDS"] == ["F09999"]

    # Within local.py itself, PROVIDER_CONFIG still takes precedence over prefixed keys.
    provider_settings.get_provider_config.cache_clear()
    monkeypatch.setattr(
        app_config,
        "local_config",
        SimpleNamespace(
            BKK_STOP_IDS=["F09999"],
            PROVIDER_CONFIG={"bkk": {"stops": [{"id": "F08888"}]}},
        ),
    )
    assert provider_settings.get_provider_config("bkk")["STOP_IDS"] == ["F08888"]


_REAL_PROVIDER_CONFIG_PATHS = {
    "stib": Path(__file__).resolve().parent / "be" / "stib" / "config.py",
    "delijn": Path(__file__).resolve().parent / "be" / "delijn" / "config.py",
    "bkk": Path(__file__).resolve().parent / "hu" / "bkk" / "config.py",
    "sncb": Path(__file__).resolve().parent / "be" / "sncb" / "config.py",
    "letec": Path(__file__).resolve().parent / "be" / "letec" / "config.py",
}


def _load_real_provider_defaults(monkeypatch, providers_module):
    """Load each real provider config.py into the isolated registry without
    importing provider package __init__.py modules (which can trigger runtime setup).
    """
    alt_providers = sys.modules.get("transit_providers.config")
    if alt_providers is not None and alt_providers is not providers_module:
        monkeypatch.setattr(alt_providers, "PROVIDER_DEFAULTS", {})

    stib_pkg_name = "_isolated_stib_pkg"
    stib_dir = _REAL_PROVIDER_CONFIG_PATHS["stib"].parent
    stib_pkg = types.ModuleType(stib_pkg_name)
    stib_pkg.__path__ = [str(stib_dir)]
    monkeypatch.setitem(sys.modules, stib_pkg_name, stib_pkg)

    mobility_spec = importlib.util.spec_from_file_location(
        f"{stib_pkg_name}.mobility", stib_dir / "mobility.py"
    )
    mobility_mod = importlib.util.module_from_spec(mobility_spec)
    monkeypatch.setitem(sys.modules, f"{stib_pkg_name}.mobility", mobility_mod)
    mobility_spec.loader.exec_module(mobility_mod)

    loaded = {}
    for provider_name, config_path in _REAL_PROVIDER_CONFIG_PATHS.items():
        mod_name = (
            f"{stib_pkg_name}.config"
            if provider_name == "stib"
            else f"_isolated_{provider_name}_config"
        )
        spec = importlib.util.spec_from_file_location(mod_name, config_path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, mod_name, module)
        spec.loader.exec_module(module)
        providers_module.register_provider_config(provider_name, module.DEFAULT_CONFIG)
        loaded[provider_name] = module.DEFAULT_CONFIG

    assert set(providers_module.PROVIDER_DEFAULTS) == set(_REAL_PROVIDER_CONFIG_PATHS)
    return loaded


@pytest.mark.parametrize(
    "provider_name, default_stop_ids, preserved_key, expected_preserved, sibling",
    [
        ("stib", ["8122"], "GTFS_CACHE_DURATION", 86400, "bkk"),
        (
            "delijn",
            ["307250", "307251"],
            "API_URL",
            "https://api.delijn.be/DLKernOpenData/api/v1",
            "bkk",
        ),
        ("bkk", ["F01111"], "PROVIDER_ID", "mdb-990", "delijn"),
        ("sncb", ["8813003"], "PROVIDER_ID", "mdb-1859", "bkk"),
        ("letec", [], "PROVIDER_ID", "f-u0g-tec", "bkk"),
    ],
)
def test_all_real_providers_load_across_config_layers(
    provider_settings,
    monkeypatch,
    provider_name,
    default_stop_ids,
    preserved_key,
    expected_preserved,
    sibling,
):
    real_defaults = _load_real_provider_defaults(monkeypatch, provider_settings)
    defaults_snapshot = deepcopy(real_defaults)
    default_py_snapshot = deepcopy(app_config.default_config.PROVIDER_CONFIG)

    # 1. Missing local.py: real provider defaults + real default.py
    monkeypatch.setattr(app_config, "local_config", None)
    provider_settings.get_provider_config.cache_clear()
    without_local = provider_settings.get_provider_config(provider_name)
    assert without_local["STOP_IDS"] == default_stop_ids
    assert without_local[preserved_key] == expected_preserved
    assert without_local["RATE_LIMIT_DELAY"] == 0.5
    if provider_name == "stib":
        assert without_local["STIB_STOPS"][0]["id"] == "5710"
    assert real_defaults == defaults_snapshot
    assert app_config.default_config.PROVIDER_CONFIG == default_py_snapshot

    # 2. Partial local.py: overrides target provider while preserving defaults & siblings
    local_override = {
        provider_name: {
            "stops": [{"id": "LOCAL_STOP"}],
            "provider_specific": {"RATE_LIMIT_DELAY": 2.5},
        }
    }
    local_snapshot = deepcopy(local_override)
    monkeypatch.setattr(
        app_config, "local_config", SimpleNamespace(PROVIDER_CONFIG=local_override)
    )
    provider_settings.get_provider_config.cache_clear()
    with_partial_local = provider_settings.get_provider_config(provider_name)
    assert with_partial_local["STOP_IDS"] == ["LOCAL_STOP"]
    assert with_partial_local["stops"] == [{"id": "LOCAL_STOP"}]
    assert with_partial_local["provider_specific"]["RATE_LIMIT_DELAY"] == 2.5
    assert with_partial_local[preserved_key] == expected_preserved
    if provider_name in default_py_snapshot:
        assert (
            with_partial_local["provider_specific"]["CACHE_DIR"]
            == default_py_snapshot[provider_name]["provider_specific"]["CACHE_DIR"]
        )
    sibling_merged = provider_settings.get_provider_config(sibling)
    expected_sibling_stops = [
        stop["id"] for stop in default_py_snapshot[sibling]["stops"]
    ]
    assert sibling_merged["STOP_IDS"] == expected_sibling_stops
    assert real_defaults == defaults_snapshot
    assert app_config.default_config.PROVIDER_CONFIG == default_py_snapshot
    assert local_override == local_snapshot

    # 3. Missing default.py: falls back to real provider defaults (with and without local.py)
    monkeypatch.setattr(app_config, "default_config", None)
    monkeypatch.setattr(app_config, "local_config", None)
    provider_settings.get_provider_config.cache_clear()
    provider_only = provider_settings.get_provider_config(provider_name)
    assert provider_only == defaults_snapshot[provider_name]
    assert provider_only is not real_defaults[provider_name]

    monkeypatch.setattr(
        app_config, "local_config", SimpleNamespace(PROVIDER_CONFIG=local_override)
    )
    provider_settings.get_provider_config.cache_clear()
    without_default = provider_settings.get_provider_config(provider_name)
    assert without_default["STOP_IDS"] == ["LOCAL_STOP"]
    assert without_default[preserved_key] == expected_preserved
    assert without_default["RATE_LIMIT_DELAY"] == 0.5
    assert without_default["provider_specific"]["RATE_LIMIT_DELAY"] == 2.5
    assert real_defaults == defaults_snapshot
    assert local_override == local_snapshot


def test_default_provider_config_overrides_default_prefixed_keys(
    provider_settings, monkeypatch
):
    provider_settings.register_provider_config(
        "bkk",
        {"STOP_IDS": ["F01110"], "MONITORED_LINES": ["3000"], "RATE_LIMIT_DELAY": 0.5},
    )
    monkeypatch.setattr(
        app_config,
        "default_config",
        SimpleNamespace(
            BKK_STOP_IDS=["F01112"],
            BKK_RATE_LIMIT_DELAY=1.5,
            PROVIDER_CONFIG={"bkk": {"stops": [{"id": "F01113"}]}},
        ),
    )
    monkeypatch.setattr(app_config, "local_config", None)

    merged = provider_settings.get_provider_config("bkk")
    assert merged["STOP_IDS"] == ["F01113"]
    assert merged["RATE_LIMIT_DELAY"] == 1.5
    assert merged["MONITORED_LINES"] == ["3000"]


def test_tec_alias_and_letec_canonical_precedence_across_layers(
    provider_settings, monkeypatch
):
    provider_settings.register_provider_config(
        "letec",
        {
            "STOP_IDS": ["prov"],
            "provider_specific": {
                "only_prov": "p",
                "def_alias": "p",
                "def_canon": "p",
                "loc_alias": "p",
                "loc_canon": "p",
            },
        },
    )
    default_provider_config = {
        "tec": {
            "stops": [{"id": "def_tec"}],
            "provider_specific": {
                "def_alias": "dt",
                "def_canon": "dt",
                "loc_alias": "dt",
                "loc_canon": "dt",
            },
        },
        "letec": {
            "stops": [{"id": "def_letec"}],
            "provider_specific": {
                "def_canon": "dl",
                "loc_alias": "dl",
                "loc_canon": "dl",
            },
        },
    }
    local_provider_config = {
        "tec": {
            "stops": [{"id": "loc_tec"}],
            "provider_specific": {"loc_alias": "lt", "loc_canon": "lt"},
        },
        "letec": {
            "stops": [{"id": "loc_letec"}],
            "provider_specific": {"loc_canon": "ll"},
        },
    }
    default_snapshot = deepcopy(default_provider_config)
    local_snapshot = deepcopy(local_provider_config)

    monkeypatch.setattr(
        app_config,
        "default_config",
        SimpleNamespace(PROVIDER_CONFIG=default_provider_config),
    )
    monkeypatch.setattr(
        app_config,
        "local_config",
        SimpleNamespace(PROVIDER_CONFIG=local_provider_config),
    )

    for lookup_name in ("letec", "tec"):
        merged = provider_settings.get_provider_config(lookup_name)
        assert merged["STOP_IDS"] == ["loc_letec"]
        assert merged["provider_specific"] == {
            "only_prov": "p",
            "def_alias": "dt",
            "def_canon": "dl",
            "loc_alias": "lt",
            "loc_canon": "ll",
        }

    # Local alias alone still overrides default.py canonical entry.
    provider_settings.get_provider_config.cache_clear()
    monkeypatch.setattr(
        app_config,
        "local_config",
        SimpleNamespace(PROVIDER_CONFIG={"tec": local_provider_config["tec"]}),
    )
    merged_local_alias_only = provider_settings.get_provider_config("letec")
    assert merged_local_alias_only["STOP_IDS"] == ["loc_tec"]
    assert merged_local_alias_only["provider_specific"] == {
        "only_prov": "p",
        "def_alias": "dt",
        "def_canon": "dl",
        "loc_alias": "lt",
        "loc_canon": "lt",
    }
    assert default_provider_config == default_snapshot
    assert local_provider_config == local_snapshot


def test_none_stops_in_provider_config_preserves_defaults(
    provider_settings, monkeypatch
):
    provider_settings.register_provider_config(
        "bkk", {"STOP_IDS": ["F01110"], "MONITORED_LINES": []}
    )
    monkeypatch.setattr(
        app_config,
        "default_config",
        SimpleNamespace(
            PROVIDER_CONFIG={
                "bkk": {
                    "stops": [{"id": "F01111"}],
                    "monitored_lines": ["3060"],
                }
            }
        ),
    )
    monkeypatch.setattr(
        app_config,
        "local_config",
        SimpleNamespace(
            PROVIDER_CONFIG={"bkk": {"stops": None, "monitored_lines": ["3040"]}}
        ),
    )

    merged = provider_settings.get_provider_config("bkk")
    assert merged["STOP_IDS"] == ["F01111"]
    assert merged["stops"] == [{"id": "F01111"}]
    assert merged["MONITORED_LINES"] == ["3040"]

    # None stops in default.py preserves provider default STOP_IDS without adding stops: None.
    provider_settings.get_provider_config.cache_clear()
    monkeypatch.setattr(
        app_config,
        "default_config",
        SimpleNamespace(PROVIDER_CONFIG={"bkk": {"stops": None}}),
    )
    monkeypatch.setattr(app_config, "local_config", None)
    merged_from_default = provider_settings.get_provider_config("bkk")
    assert merged_from_default["STOP_IDS"] == ["F01110"]
    assert "stops" not in merged_from_default

    # Explicit empty stops list still clears STOP_IDS and stops.
    provider_settings.get_provider_config.cache_clear()
    monkeypatch.setattr(
        app_config,
        "default_config",
        SimpleNamespace(PROVIDER_CONFIG={"bkk": {"stops": [{"id": "F01111"}]}}),
    )
    monkeypatch.setattr(
        app_config,
        "local_config",
        SimpleNamespace(PROVIDER_CONFIG={"bkk": {"stops": []}}),
    )
    cleared = provider_settings.get_provider_config("bkk")
    assert cleared["STOP_IDS"] == []
    assert cleared["stops"] == []

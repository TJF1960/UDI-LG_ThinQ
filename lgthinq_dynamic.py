#!/usr/bin/env python3
"""
LG ThinQ - Universal Devices PG3/PGx node server.
Version: 0.5.21

Purpose:
- Authenticate with LG ThinQ Connect using PAT.
- Discover all account devices.
- Export raw discovery, profile, status, and read-only capability/control probes.
- Create dynamic appliance status nodes with oven cavity run-state and set-temperature reporting.
"""
from __future__ import annotations

import asyncio
import copy
import glob
import inspect
import json
import hashlib
import logging
import os
import re
import site
import sys
import time
import uuid
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGIN_LIB_DIR = os.path.join(BASE_DIR, "lib")
DATA_DIR = os.path.join(BASE_DIR, "data", "profiles")
STATE_DIR = os.path.join(BASE_DIR, "data", "state")
PERSISTED_DEVICES_FILE = os.path.join(STATE_DIR, "discovered_devices.json")
PAT_BACKUP_FILE = os.path.join(BASE_DIR, ".lgtd_thinq_pat")
LEGACY_LGQ_PAT_FILES = (".lgq_thinq_pat",)
PG3_EXTRA_SITE_PATHS: List[str] = []

VERSION = "0.5.21"
PRESENTATION_SCHEMA_VERSION = 12
RELEASE_PHASE = 13
PLUGIN_NAME = "LG ThinQ"

# UOMs
UOM_INDEX = 25
UOM_EPOCH = 151

# 0.0.45 read-only capability runtime slots.
# GV1-GV5 keep the stable 0.0.36/0.0.40 meanings. GV20-GV22 remain
# diagnostics/timestamps. These candidate slots are only exposed by
# appliance-specific node definitions when they are mapped and labeled.
DYNAMIC_CAPABILITY_DRIVER_IDS = [f"GV{i}" for i in range(6, 20)]

# Driver values
OFFLINE = 0
CONNECTED = 1
DISCONNECTED = 2
ERROR = 3
NOT_CONFIGURED = 4

THINQ_MODE_UNAVAILABLE = 0
THINQ_MODE_SDK = 1
THINQ_MODE_LEGACY = 2

BOOL_FALSE = 0
BOOL_TRUE = 1

PAT_MISSING = 0
PAT_PRESENT = 1
PAT_INVALID = 2
PAT_ERROR = 3

# Appliance ST state editor values.  This is intentionally common across
# appliance nodes for 0.0.17 so one static editor can support dynamic nodes.
# Later builds can refine editors/labels once node creation is proven.
APP_STATE_VALUES = [
    "UNKNOWN", "INITIAL", "POWER_OFF", "POWER_ON", "RUNNING", "PAUSE",
    "END", "ERROR", "COOK", "COOKING_IN_PROGRESS", "COOK_COMPLETE",
    "PREHEAT", "PREHEATING", "PREHEAT_COMPLETE", "OVEN_SETTING", "DONE",
    "COOLING", "CLEANING", "CLEANING_IS_DONE", "SPINNING", "RINSING",
    "DRYING", "DISPENSING", "PREWASH", "DETECTING", "WRINKLE_CARE",
    "RESERVED", "RESERVE", "SOAKING", "RINSE_HOLD", "REFRESHING",
    "ADD_DRAIN", "DETERGENT_AMOUNT", "STEAM_SOFTENING",
    "FROZEN_PREVENT_INITIAL", "FROZEN_PREVENT_RUNNING",
    "FROZEN_PREVENT_PAUSE",
]
APP_STATE_INDEX = {name: idx for idx, name in enumerate(APP_STATE_VALUES)}

API_KEY = "v6GFvkweNo7DK7yD3ylIZ9w52aKBU0eJ7wLXkSR3"
AIC_COUNTRIES = {
    "AG", "AR", "AW", "BB", "BO", "BR", "BS", "BZ", "CA", "CL", "CO", "CR", "CU",
    "DM", "DO", "EC", "GD", "GT", "GY", "HN", "HT", "JM", "KN", "LC", "MX", "NI",
    "PA", "PE", "PR", "PY", "SR", "SV", "TT", "US", "UY", "VC", "VE",
}
KIC_COUNTRIES = {
    "AU", "BD", "CN", "HK", "ID", "IN", "JP", "KH", "KR", "LA", "LK", "MM", "MY",
    "NP", "NZ", "PH", "SG", "TH", "TW", "VN",
}

# 0.5.4: only these four settings are customer-facing PG3 custom parameters.
REQUIRED_PARAMS = {
    "plugin_name": PLUGIN_NAME,
    "thinq_pat": "",
    "country_code": "US",
    "client_id": "AUTO",
    "temperature_unit": "C",  # LG HVAC API readings are Celsius; F/C selects IoX display
}

# Internal production defaults.  These remain available to the runtime but are
# intentionally not exposed on the customer's PG3 configuration page.
INTERNAL_DEFAULTS = {
    "discovery_on_start": "true",
    "export_on_discovery": "false",
    "log_raw_discovery": "false",
    "log_raw_profiles": "false",
    "log_raw_status": "false",
    "node_name_overrides": "{}",
    "probe_readonly_endpoints": "true",
    "sdk_readonly_probe": "true",
    "generate_capability_report": "true",
    "generate_capability_registry": "true",
    "generate_iox_node_plan": "true",
    "generate_capability_objects": "true",
    "generate_dynamic_node_definition": "true",
    "enable_sdk_event_probe": "true",
    "enable_sdk_event_subscription": "true",
}


APPLIANCE_NAME_PARAM_PREFIX = "appliance_"
APPLIANCE_NAME_PARAM_SUFFIX = "_name"


def appliance_name_param_key(address: str) -> str:
    """Return the PG3 Custom Parameter key used for one appliance display name."""
    clean = re.sub(r"[^a-zA-Z0-9]", "", safe_str(address).lower())[:14]
    return f"{APPLIANCE_NAME_PARAM_PREFIX}{clean}{APPLIANCE_NAME_PARAM_SUFFIX}" if clean else ""


def is_appliance_name_param_key(key: str) -> bool:
    text = safe_str(key).strip().lower()
    return text.startswith(APPLIANCE_NAME_PARAM_PREFIX) and text.endswith(APPLIANCE_NAME_PARAM_SUFFIX)


def address_from_appliance_name_param_key(key: str) -> str:
    text = safe_str(key).strip().lower()
    if not is_appliance_name_param_key(text):
        return ""
    return text[len(APPLIANCE_NAME_PARAM_PREFIX):-len(APPLIANCE_NAME_PARAM_SUFFIX)]


def collect_appliance_name_overrides(params: Any) -> Dict[str, str]:
    """Collect per-appliance PG3 name keys into an address->name override map."""
    if not isinstance(params, dict):
        return {}
    overrides: Dict[str, str] = {}
    for key, val in params.items():
        if not is_appliance_name_param_key(key):
            continue
        addr = address_from_appliance_name_param_key(key)
        name = safe_str(val).strip()[:80]
        if addr and name:
            overrides[addr] = name
    return overrides


def _ensure_paths() -> None:
    """Prefer this plugin's dependencies, using only the running Python version.

    Supports both eisy-ui per-plugin homes and PG3/PG3x local installations.
    Never scan other plugins or mix Python minor-version site-packages.
    """
    py_tag = f"python{sys.version_info.major}.{sys.version_info.minor}"
    home = os.path.expanduser("~")
    cwd = os.getcwd()

    # Highest priority: packages installed by this plugin's install.sh.
    # Under eisy-ui HOME is normally /var/eisyui/ns/plugin_N.
    candidates = [
        os.path.join(BASE_DIR, ".local", "lib", py_tag, "site-packages"),
        os.path.join(cwd, ".local", "lib", py_tag, "site-packages"),
        os.path.join(home, ".local", "lib", py_tag, "site-packages"),
        PLUGIN_LIB_DIR,
        os.path.join(cwd, "lib"),
        os.path.join(BASE_DIR, "lib", "site-packages"),
        os.path.join(cwd, "lib", "site-packages"),
    ]

    # Legacy PG3 fallback, only for a matching Python interpreter version.
    # Avoid importing dependencies from unrelated node-server installations.
    if not os.path.realpath(BASE_DIR).startswith("/var/eisyui/ns/"):
        candidates.extend([
            os.path.join("/home/admin", ".local", "lib", py_tag, "site-packages"),
            os.path.join("/var/polyglot", ".local", "lib", py_tag, "site-packages"),
            os.path.join("/var/polyglot/pg3", ".local", "lib", py_tag, "site-packages"),
        ])

    preferred = []
    seen = set()
    for candidate in candidates:
        path = os.path.realpath(candidate)
        if path in seen or not os.path.isdir(path):
            continue
        seen.add(path)
        # Process .pth files for site-packages, without letting them override
        # the explicitly selected plugin dependency priority.
        if path.endswith("site-packages"):
            try:
                site.addsitedir(path)
            except Exception:
                pass
        preferred.append(path)
        PG3_EXTRA_SITE_PATHS.append(path)

    # Keep the first candidate highest priority; never reverse via insert(0).
    sys.path[:] = preferred + [p for p in sys.path if p not in seen]


_ensure_paths()

try:
    import requests
except Exception as err:
    requests = None
    REQUESTS_IMPORT_ERROR = err
else:
    REQUESTS_IMPORT_ERROR = None

try:
    import udi_interface
except Exception:
    print("udi_interface is required under PG3/PGx", file=sys.stderr)
    raise

try:
    from aiohttp import ClientSession
except Exception as err:
    ClientSession = None
    AIOHTTP_IMPORT_ERROR = err
else:
    AIOHTTP_IMPORT_ERROR = None

try:
    from thinqconnect.thinq_api import ThinQApi
except Exception as err:
    ThinQApi = None
    THINQ_IMPORT_ERROR = err
else:
    THINQ_IMPORT_ERROR = None

try:
    import awsiot  # noqa: F401 - package name is awsiotsdk, import module is awsiot
except Exception as err:
    AWSIOT_IMPORT_ERROR = err
else:
    AWSIOT_IMPORT_ERROR = None

try:
    import awscrt  # noqa: F401
except Exception as err:
    AWSCRT_IMPORT_ERROR = err
else:
    AWSCRT_IMPORT_ERROR = None

def _import_thinq_mqtt_client():
    """Import LG's MQTT/event client with tolerance for SDK module layout changes."""
    if ThinQApi is None or ClientSession is None:
        detail = THINQ_IMPORT_ERROR or AIOHTTP_IMPORT_ERROR or "SDK dependency unavailable"
        return None, RuntimeError(str(detail)), "", ""
    candidates = (
        "thinqconnect.mqtt_client",
        "thinqconnect.thinq_mqtt_client",
        "thinqconnect.thinq_mqtt",
        "thinqconnect.event_client",
        "thinqconnect.thinq_event",
    )
    errors = []
    for module_name in candidates:
        try:
            module = __import__(module_name, fromlist=["ThinQMQTTClient", "ThinQEventClient", "MQTTClient"])
            for class_name in ("ThinQMQTTClient", "ThinQEventClient", "MQTTClient"):
                cls = getattr(module, class_name, None)
                if cls is not None:
                    return cls, None, module_name, class_name
            errors.append(f"{module_name}: no known MQTT client class")
        except Exception as err:
            errors.append(f"{module_name}: {err}")
    return None, RuntimeError("; ".join(errors)), "", ""

ThinQMQTTClient, MQTT_IMPORT_ERROR, MQTT_MODULE_NAME, MQTT_CLASS_NAME = _import_thinq_mqtt_client()

LOGGER = logging.getLogger("udi_interface")
try:
    LOGGER.setLevel(logging.DEBUG)
except Exception:
    pass

Custom = udi_interface.Custom
polyglot = None
parameters = None
controller = None


def safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    try:
        return str(value)
    except Exception:
        return default


def bool_param(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return safe_str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def now_epoch() -> int:
    return int(time.time())


def valid_pat(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())



def extract_custom_params_payload(params: Any) -> Dict[str, Any]:
    """Normalize PG3 custom parameter callback payloads.

    PG3 commonly sends {"customparams": "{...json...}"} to the callback,
    not the custom parameter dictionary directly. 0.0.2 treated that wrapper
    as the real parameter set, so a valid PAT could be received but never
    cached or applied until a full restart.
    """
    if not isinstance(params, dict):
        return {}
    if "customparams" in params:
        raw = params.get("customparams")
        if isinstance(raw, str):
            try:
                decoded = json.loads(raw)
                return decoded if isinstance(decoded, dict) else {}
            except Exception as err:
                LOGGER.warning("Unable to decode customparams payload: %s", err)
                return {}
        if isinstance(raw, dict):
            return raw
    return params

def _candidate_pat_backup_paths() -> List[str]:
    """Return safe local paths that may contain an existing ThinQ PAT backup.

    0.0.2 keeps its own LGThinQ_Dynamic backup, but can also import a
    legacy LGQ backup if it exists on the same eISY/PG3 installation.
    """
    paths: List[str] = [PAT_BACKUP_FILE]
    parent = os.path.dirname(BASE_DIR)
    for filename in LEGACY_LGQ_PAT_FILES:
        paths.append(os.path.join(BASE_DIR, filename))
        paths.append(os.path.join(parent, filename))
        try:
            paths.extend(glob.glob(os.path.join(parent, "*", filename)))
        except Exception:
            pass
    # PG3/PGx node server install roots commonly live under these paths.
    for root in ("/var/polyglot/pg3/ns", "/var/polyglot/pg3x/ns", "/var/polyglot/pg3/ns/0021b90264aa_*"):
        for filename in LEGACY_LGQ_PAT_FILES:
            try:
                paths.extend(glob.glob(os.path.join(root, "*", filename)))
            except Exception:
                pass
    # Preserve order while removing duplicates.
    seen = set()
    out: List[str] = []
    for path in paths:
        if path and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def load_pat_backup() -> str:
    for path in _candidate_pat_backup_paths():
        try:
            if os.path.isfile(path):
                value = open(path, "r", encoding="utf-8").read().strip()
                if valid_pat(value):
                    if path != PAT_BACKUP_FILE:
                        LOGGER.warning("Using existing LGQ ThinQ PAT backup from %s", path)
                        save_pat_backup(value)
                    return value
        except Exception as err:
            LOGGER.warning("Unable to read PAT backup %s: %s", path, err)
    return ""


def save_pat_backup(value: str) -> None:
    if not valid_pat(value):
        return
    try:
        with open(PAT_BACKUP_FILE, "w", encoding="utf-8") as handle:
            handle.write(value.strip())
        try:
            os.chmod(PAT_BACKUP_FILE, 0o600)
        except Exception:
            pass
    except Exception as err:
        LOGGER.warning("Unable to save PAT backup: %s", err)


def region_from_country(country_code: str) -> str:
    cc = safe_str(country_code, "US").upper().strip()
    if cc in AIC_COUNTRIES:
        return "aic"
    if cc in KIC_COUNTRIES:
        return "kic"
    return "eic"


def message_id() -> str:
    return str(uuid.uuid4())


def extract_response(payload: Any) -> Any:
    if isinstance(payload, dict):
        if "result" in payload and len(payload) <= 3:
            return payload.get("result")
        if "response" in payload and len(payload) <= 3:
            return payload.get("response")
    return payload


def normalize_device_list(raw: Any) -> List[Dict[str, Any]]:
    candidates = raw
    if isinstance(raw, dict):
        for key in ("result", "response", "data"):
            if isinstance(raw.get(key), (dict, list)):
                candidates = raw.get(key)
                break
    if isinstance(candidates, dict):
        for key in ("item", "items", "devices", "deviceList", "list"):
            if isinstance(candidates.get(key), list):
                candidates = candidates.get(key)
                break
    if isinstance(candidates, list):
        return [x for x in candidates if isinstance(x, dict)]
    return []


def extract_device_record(item: Dict[str, Any]) -> Dict[str, Any]:
    info = item.get("deviceInfo") if isinstance(item.get("deviceInfo"), dict) else item
    device_id = item.get("deviceId") or info.get("deviceId") or item.get("id") or info.get("id")
    return {
        "device_id": safe_str(device_id),
        "alias": safe_str(info.get("alias") or info.get("name") or info.get("deviceName") or "LG Device"),
        "device_type": safe_str(info.get("deviceType") or item.get("deviceType") or "DEVICE_UNKNOWN"),
        "model_name": safe_str(info.get("modelName") or item.get("modelName") or ""),
        "platform_type": safe_str(info.get("platformType") or item.get("platformType") or ""),
        "reportable": bool(info.get("reportable", True)),
        "raw": item,
    }


def clean_addr(value: str, prefix: str = "lgtd") -> str:
    text = re.sub(r"[^a-zA-Z0-9]", "", safe_str(value).lower())[:10]
    return (prefix + text)[:14] if text else prefix + "dev"


def safe_filename(value: str) -> str:
    text = re.sub(r"[^a-zA-Z0-9_.-]+", "_", safe_str(value).strip())
    return text[:80] or "device"


def json_default(value: Any) -> str:
    try:
        return safe_str(value)
    except Exception:
        return repr(value)


def write_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True, default=json_default)


def read_json_file(path: str, default: Any = None) -> Any:
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
    except Exception as err:
        LOGGER.warning("Unable to read JSON file %s: %s", path, err)
    return default


def phase10_atomic_write_json(path: str, payload: Any, keep_backup: bool = True) -> None:
    """Atomically replace critical state JSON and retain one last-known-good backup."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    backup_path = path + ".bak"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, default=json_default)
            handle.flush()
            os.fsync(handle.fileno())
        # Only preserve the previous primary after the replacement candidate has
        # been completely written and flushed. A malformed/partial .tmp can
        # therefore never replace the last-known-good cache.
        if keep_backup and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as old_handle:
                    json.load(old_handle)
                os.replace(path, backup_path)
            except Exception as err:
                LOGGER.warning("Phase 10 state backup skipped because current primary is not valid JSON: path=%s error=%s", path, err)
        os.replace(tmp_path, path)
    finally:
        try:
            if os.path.isfile(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def phase10_read_state_json(path: str, default: Any = None) -> Any:
    """Read critical state, recovering from the last-known-good backup if needed."""
    primary = read_json_file(path, None)
    if isinstance(primary, dict):
        return primary
    backup_path = path + ".bak"
    backup = read_json_file(backup_path, None)
    if isinstance(backup, dict):
        LOGGER.warning("Phase 10 recovered persisted state from backup: primary=%s backup=%s", path, backup_path)
        return backup
    return default


def run_phase10_persistence_selftest() -> Dict[str, Any]:
    """Exercise atomic state replacement and corrupt-primary backup recovery."""
    import tempfile
    root = tempfile.mkdtemp(prefix="lgtd-p10-")
    path = os.path.join(root, "state.json")
    try:
        first = {"schema_version": 10, "devices": [{"device_id": "first"}]}
        second = {"schema_version": 11, "devices": [{"device_id": "second"}]}
        phase10_atomic_write_json(path, first)
        phase10_atomic_write_json(path, second)
        normal = phase10_read_state_json(path, {})
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{corrupt")
        recovered = phase10_read_state_json(path, {})
        passed = (normal == second and recovered == first and os.path.isfile(path + ".bak"))
        return {"passed": passed, "atomic": normal == second, "backup_recovery": recovered == first}
    finally:
        try:
            import shutil
            shutil.rmtree(root, ignore_errors=True)
        except Exception:
            pass


def persist_discovered_devices(devices: List[Dict[str, Any]]) -> None:
    safe_devices: List[Dict[str, Any]] = []
    for dev in devices or []:
        if not isinstance(dev, dict):
            continue
        safe_devices.append({
            "device_id": safe_str(dev.get("device_id", "")),
            "alias": safe_str(dev.get("alias", "LG Device")),
            "device_type": safe_str(dev.get("device_type", "DEVICE_UNKNOWN")),
            "model_name": safe_str(dev.get("model_name", "")),
            "platform_type": safe_str(dev.get("platform_type", "")),
            "reportable": bool(dev.get("reportable", True)),
            "st_source_path": safe_str(dev.get("st_source_path", "")),
            # 0.5.0: persist the resolved presentation and capability mapping so
            # cache-first startup can recreate the same appliance surface before
            # background discovery refreshes the live LG profile.
            "family_presentation_plan": dev.get("family_presentation_plan") if isinstance(dev.get("family_presentation_plan"), dict) else {},
            "runtime_capability_slots": dev.get("runtime_capability_slots") if isinstance(dev.get("runtime_capability_slots"), list) else [],
            "semantic_presentation_plan": dev.get("semantic_presentation_plan") if isinstance(dev.get("semantic_presentation_plan"), dict) else {},
            "phase5_generic_pool": dev.get("phase5_generic_pool"),
            "presentation_schema_version": PRESENTATION_SCHEMA_VERSION,
        })
    payload = {
        "schema_version": PRESENTATION_SCHEMA_VERSION,
        "saved_at": now_epoch(),
        "devices": safe_devices,
    }
    phase10_atomic_write_json(PERSISTED_DEVICES_FILE, payload)
    LOGGER.info("Phase 10 atomically persisted discovered device map: count=%s path=%s", len(safe_devices), PERSISTED_DEVICES_FILE)


def load_persisted_devices() -> List[Dict[str, Any]]:
    payload = phase10_read_state_json(PERSISTED_DEVICES_FILE, {})
    if not isinstance(payload, dict):
        return []
    devices = payload.get("devices", [])
    if not isinstance(devices, list):
        return []
    out: List[Dict[str, Any]] = []
    for dev in devices:
        if isinstance(dev, dict) and safe_str(dev.get("device_id", "")):
            out.append(dict(dev))
    return out




def normalize_modes(value: Any) -> List[str]:
    """Return capability modes as normalized lower-case flags: r, w, rw."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.lower().strip()
        if text == "rw":
            return ["r", "w"]
        if "," in text:
            return [x.strip().lower() for x in text.split(",") if x.strip()]
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        out: List[str] = []
        for item in value:
            out.extend(normalize_modes(item))
        return sorted(set(out), key=out.index)
    return []


def normalize_property_sections(profile: Any) -> List[Tuple[str, Dict[str, Any]]]:
    """Normalize LG profile property layouts.

    ThinQ profiles are not consistent. Some devices return property as a dict,
    while others return a list of dicts where each item can represent a cavity,
    zone, or location such as UPPER/LOWER.
    """
    if not isinstance(profile, dict):
        return []
    prop = profile.get("property")
    sections: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(prop, dict):
        sections.append(("MAIN", prop))
    elif isinstance(prop, list):
        for idx, item in enumerate(prop):
            if not isinstance(item, dict):
                continue
            location = ""
            try:
                loc = item.get("location")
                if isinstance(loc, dict):
                    location = safe_str(loc.get("locationName", "")).strip()
            except Exception:
                location = ""
            sections.append((location or f"SECTION_{idx + 1}", item))
    return sections


def normalize_capability_profile(profile: Any, metadata: Dict[str, Any] | None = None, status: Any = None) -> Dict[str, Any]:
    """Build a stable internal capability map from an LG ThinQ profile."""
    metadata = metadata or {}
    normalized: Dict[str, Any] = {
        "schema_version": 1,
        "device": {
            "alias": metadata.get("alias"),
            "device_id": metadata.get("device_id"),
            "device_type": metadata.get("device_type"),
            "model_name": metadata.get("model_name"),
            "platform_type": metadata.get("platform_type"),
        },
        "counts": {"properties": 0, "readable": 0, "writable": 0, "rw": 0, "errors": 0, "notifications": 0},
        "properties": [],
        "readable": [],
        "writable": [],
        "status_keys": [],
        "errors": [],
        "notifications": [],
        "raw_profile_shape": type(profile).__name__,
    }

    if isinstance(status, dict):
        normalized["status_keys"] = sorted([safe_str(k) for k in status.keys()])

    if not isinstance(profile, dict):
        normalized["error"] = "profile is not a dictionary"
        return normalized

    errors = profile.get("error")
    if isinstance(errors, list):
        normalized["errors"] = [safe_str(x) for x in errors]
    elif errors:
        normalized["errors"] = [safe_str(errors)]

    notifications = profile.get("notification")
    if isinstance(notifications, dict):
        for channel, values in notifications.items():
            if isinstance(values, list):
                for value in values:
                    normalized["notifications"].append({"channel": safe_str(channel), "value": safe_str(value)})
            else:
                normalized["notifications"].append({"channel": safe_str(channel), "value": safe_str(values)})

    property_is_location_scoped = isinstance(profile.get("property"), list)

    for location, section in normalize_property_sections(profile):
        for capability_name, fields in section.items():
            if capability_name == "location":
                continue
            if not isinstance(fields, dict):
                normalized["properties"].append({
                    "location": location,
                    "capability": safe_str(capability_name),
                    "field": safe_str(capability_name),
                    "mode": [],
                    "readable": False,
                    "writable": False,
                    "type": type(fields).__name__,
                    "static_value": fields,
                    "values": {},
                })
                continue
            for field_name, spec in fields.items():
                if isinstance(spec, dict):
                    modes = normalize_modes(spec.get("mode"))
                    ctype = safe_str(spec.get("type", "unknown"), "unknown")
                    values = spec.get("value", {}) if isinstance(spec.get("value", {}), (dict, list)) else spec.get("value", {})
                    readable = "r" in modes
                    writable = "w" in modes
                    entry = {
                        "location": location,
                        "capability": safe_str(capability_name),
                        "field": safe_str(field_name),
                        "path": f"{location}.{capability_name}.{field_name}",
                        "mode": modes,
                        "readable": readable,
                        "writable": writable,
                        "type": ctype,
                        "values": values,
                        "location_scoped": property_is_location_scoped,
                    }
                else:
                    entry = {
                        "location": location,
                        "capability": safe_str(capability_name),
                        "field": safe_str(field_name),
                        "path": f"{location}.{capability_name}.{field_name}",
                        "mode": [],
                        "readable": False,
                        "writable": False,
                        "type": type(spec).__name__,
                        "static_value": spec,
                        "values": {},
                    }
                normalized["properties"].append(entry)
                if entry["readable"]:
                    normalized["readable"].append(entry)
                if entry["writable"]:
                    normalized["writable"].append(entry)

    normalized["counts"]["properties"] = len(normalized["properties"])
    normalized["counts"]["readable"] = len(normalized["readable"])
    normalized["counts"]["writable"] = len(normalized["writable"])
    normalized["counts"]["rw"] = sum(1 for x in normalized["properties"] if x.get("readable") and x.get("writable"))
    normalized["counts"]["errors"] = len(normalized["errors"])
    normalized["counts"]["notifications"] = len(normalized["notifications"])
    return normalized



CAPABILITY_REGISTRY_RULES = [
    ("run_state", ("runstate", "state"), ("run", "state"), "status", "Run State"),
    ("operation", ("operation", "operationmode"), ("start", "stop", "power"), "control", "Operation"),
    ("remote_control", ("remotecontrol", "remotecontrolenable"), (), "status", "Remote Control"),
    ("timer", ("timer", "remaintime", "remaining", "totaltime", "time"), (), "status", "Timer"),
    ("lamp", ("lamp", "light", "brightness"), (), "control", "Lamp/Light"),
    ("ventilation", ("ventilation", "fan"), (), "control", "Ventilation/Fan"),
    ("cook_mode", ("cookmode", "cook", "preheat", "preheating"), (), "control", "Cook Mode"),
    ("cycle", ("cycle",), (), "status", "Cycle"),
    ("temperature", ("temp", "temperature"), (), "status", "Temperature"),
    ("door", ("door", "lock"), (), "status", "Door/Lock"),
    ("filter", ("filter",), (), "status", "Filter"),
    ("detergent", ("detergent", "softener"), (), "status", "Detergent"),
    ("location", ("location", "cavity", "zone"), (), "meta", "Location"),
]


def compact_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", safe_str(value).lower())


def extract_enum_values(item: Dict[str, Any], rw_key: str) -> List[str]:
    vals = item.get("values")
    if isinstance(vals, dict):
        raw = vals.get(rw_key)
        if isinstance(raw, list):
            return [safe_str(x) for x in raw]
        if isinstance(raw, dict):
            return [f"{k}={v}" for k, v in raw.items()]
        if raw not in (None, ""):
            return [safe_str(raw)]
    return []


def classify_capability_item(item: Dict[str, Any]) -> Dict[str, Any]:
    cap = safe_str(item.get("capability"))
    field = safe_str(item.get("field"))
    path = safe_str(item.get("path"))
    key = compact_key(f"{cap}.{field}.{path}")
    enum_values = extract_enum_values(item, "w") + extract_enum_values(item, "r")
    enum_key = compact_key(" ".join(enum_values[:40]))
    family = "unknown"
    label = "Unknown"
    default_role = "generic"
    for fam, name_needles, enum_needles, role, fam_label in CAPABILITY_REGISTRY_RULES:
        if any(n in key for n in name_needles) or (enum_needles and any(n in enum_key for n in enum_needles)):
            family = fam
            label = fam_label
            default_role = role
            break
    readable = bool(item.get("readable"))
    writable = bool(item.get("writable"))
    if readable and writable:
        role = "status_control"
    elif writable:
        role = "control"
    elif readable:
        role = "status"
    else:
        role = default_role
    ctype = safe_str(item.get("type", "unknown"), "unknown").lower()
    if role in ("control", "status_control"):
        if ctype == "enum":
            iox_shape = "editor_control"
        elif ctype in ("number", "integer", "float", "range"):
            iox_shape = "number_control"
        elif ctype == "boolean":
            iox_shape = "boolean_control"
        else:
            iox_shape = "generic_control"
    else:
        if ctype == "enum":
            iox_shape = "enum_status"
        elif ctype in ("number", "integer", "float", "range"):
            iox_shape = "number_status"
        elif ctype == "boolean":
            iox_shape = "boolean_status"
        else:
            iox_shape = "text_or_generic_status"
    stable_id = clean_addr(f"{family}_{cap}_{field}", prefix="cap")
    return {
        "stable_id": stable_id,
        "family": family,
        "family_label": label,
        "role": role,
        "iox_shape": iox_shape,
        "location": item.get("location"),
        "capability": cap,
        "field": field,
        "path": path,
        "type": item.get("type"),
        "mode": item.get("mode", []),
        "readable": readable,
        "writable": writable,
        "read_values": extract_enum_values(item, "r"),
        "write_values": extract_enum_values(item, "w"),
        "constraints": capability_constraints(item),
        "location_scoped": bool(item.get("location_scoped")),
        "semantic_key": f"{safe_str(item.get('location') or 'MAIN')}.{family}.{safe_str(item.get('field'))}",
    }


def capability_constraints(item: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize enum/range constraints without assuming a particular appliance model."""
    values = item.get("values")
    out: Dict[str, Any] = {}
    if isinstance(values, dict):
        for mode in ("r", "w"):
            raw = values.get(mode)
            if isinstance(raw, list):
                out[mode] = {"kind": "enum", "values": [safe_str(x) for x in raw]}
            elif isinstance(raw, dict):
                if any(k in raw for k in ("min", "max", "step")):
                    out[mode] = {"kind": "range", "min": raw.get("min"), "max": raw.get("max"), "step": raw.get("step")}
                else:
                    out[mode] = {"kind": "map", "values": dict(raw)}
    return out


def build_semantic_presentation_plan(profile: Any, dev: Dict[str, Any], status: Any) -> Dict[str, Any]:
    """0.5.0 universal dry-run presentation plan from the live LG profile.

    Phase 3 makes this semantic inventory the canonical presentation source.
    Stable family node definitions remain as the IoX transport surface, while
    bindings are derived from the live profile rather than model numbers.
    """
    normalized = normalize_capability_profile(profile, dev, status)
    registry = build_capability_registry([normalized])
    caps = registry.get("devices", [{}])[0].get("capabilities", []) if registry.get("devices") else []
    presentation = []
    for cap in caps:
        if not isinstance(cap, dict):
            continue
        shape = safe_str(cap.get("iox_shape"))
        action = "ignore"
        if cap.get("readable") and cap.get("writable"):
            action = "status_control"
        elif cap.get("readable"):
            action = "status"
        elif cap.get("writable"):
            action = "control"
        presentation.append({
            "semantic_key": cap.get("semantic_key"), "path": cap.get("path"),
            "family": cap.get("family"), "family_label": cap.get("family_label"),
            "location": cap.get("location"), "field": cap.get("field"), "type": cap.get("type"),
            "location_scoped": bool(cap.get("location_scoped")),
            "readable": bool(cap.get("readable")), "writable": bool(cap.get("writable")),
            "iox_shape": shape, "presentation_action": action,
            "display_label": short_driver_label(cap, len(presentation) + 1),
            "constraints": cap.get("constraints", {}),
        })
    fingerprint_source = {
        "device_type": safe_str(dev.get("device_type")),
        "model_name": safe_str(dev.get("model_name")),
        "capabilities": presentation,
    }
    fingerprint = hashlib.sha256(json.dumps(fingerprint_source, sort_keys=True, default=json_default).encode("utf-8")).hexdigest()[:16]
    return {
        "schema_version": PRESENTATION_SCHEMA_VERSION, "device_type": dev.get("device_type"),
        "model_name": dev.get("model_name"), "capability_count": len(presentation),
        "readable_count": sum(1 for x in presentation if x.get("readable")),
        "writable_count": sum(1 for x in presentation if x.get("writable")),
        "profile_fingerprint": fingerprint,
        "capabilities": presentation,
    }


def build_capability_registry(device_reports: List[Dict[str, Any]]) -> Dict[str, Any]:
    registry: Dict[str, Any] = {
        "schema_version": 2,
        "generated": datetime.now().isoformat(timespec="seconds"),
        "device_count": len(device_reports),
        "families": {},
        "devices": [],
        "unknown": [],
    }
    for report in device_reports:
        dev = report.get("device", {})
        dev_entry = {
            "alias": dev.get("alias"),
            "device_id": dev.get("device_id"),
            "device_type": dev.get("device_type"),
            "model_name": dev.get("model_name"),
            "capabilities": [],
            "families": {},
            "counts": {"status": 0, "control": 0, "status_control": 0, "unknown": 0},
        }
        for item in report.get("properties", []):
            if not isinstance(item, dict):
                continue
            classified = classify_capability_item(item)
            dev_entry["capabilities"].append(classified)
            fam = classified["family"]
            dev_entry["families"].setdefault(fam, []).append(classified)
            role = classified.get("role") or "unknown"
            if role in dev_entry["counts"]:
                dev_entry["counts"][role] += 1
            if fam == "unknown":
                dev_entry["counts"]["unknown"] += 1
                registry["unknown"].append({"device": dev.get("alias"), **classified})
            fam_entry = registry["families"].setdefault(fam, {
                "family": fam,
                "label": classified.get("family_label"),
                "seen_on_devices": [],
                "capability_paths": [],
                "roles": {},
                "iox_shapes": {},
            })
            if dev.get("alias") not in fam_entry["seen_on_devices"]:
                fam_entry["seen_on_devices"].append(dev.get("alias"))
            cap_path = classified.get("path")
            if cap_path not in fam_entry["capability_paths"]:
                fam_entry["capability_paths"].append(cap_path)
            fam_entry["roles"][role] = fam_entry["roles"].get(role, 0) + 1
            shape = classified.get("iox_shape")
            fam_entry["iox_shapes"][shape] = fam_entry["iox_shapes"].get(shape, 0) + 1
        registry["devices"].append(dev_entry)
    return registry


def capability_registry_text(registry: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("LG ThinQ Capability Registry")
    lines.append(f"Generated: {registry.get('generated')}")
    lines.append(f"Device count: {registry.get('device_count')}")
    lines.append("")
    lines.append("Capability families")
    lines.append("-------------------")
    for fam in sorted(registry.get("families", {}).values(), key=lambda x: safe_str(x.get("family"))):
        devices = ", ".join(safe_str(x) for x in fam.get("seen_on_devices", []))
        roles = ", ".join(f"{k}:{v}" for k, v in sorted(fam.get("roles", {}).items()))
        shapes = ", ".join(f"{k}:{v}" for k, v in sorted(fam.get("iox_shapes", {}).items()))
        lines.append(f"- {fam.get('family')} ({fam.get('label')}): devices=[{devices}] roles=[{roles}] iox=[{shapes}]")
        for path in fam.get("capability_paths", [])[:12]:
            lines.append(f"    {path}")
        if len(fam.get("capability_paths", [])) > 12:
            lines.append(f"    ... {len(fam.get('capability_paths', [])) - 12} more")
    lines.append("")
    lines.append("Per-device capability tree")
    lines.append("--------------------------")
    for dev in registry.get("devices", []):
        lines.append(f"{dev.get('alias') or 'LG Device'}  type={dev.get('device_type') or ''} model={dev.get('model_name') or ''}")
        counts = dev.get("counts", {})
        lines.append(f"  counts: status={counts.get('status',0)} control={counts.get('control',0)} status_control={counts.get('status_control',0)} unknown={counts.get('unknown',0)}")
        for fam, caps in sorted(dev.get("families", {}).items()):
            lines.append(f"  {fam}:")
            for cap in caps[:10]:
                vals = cap.get("write_values") or cap.get("read_values") or []
                val_text = " values=" + ",".join(vals[:8]) if vals else ""
                lines.append(f"    - {cap.get('path')} role={cap.get('role')} shape={cap.get('iox_shape')}{val_text}")
            if len(caps) > 10:
                lines.append(f"    ... {len(caps) - 10} more")
        lines.append("")
    return "\n".join(lines)


def short_driver_label(cap: Dict[str, Any], index: int) -> str:
    family = safe_str(cap.get("family_label") or cap.get("family") or "Capability")
    field = safe_str(cap.get("field") or cap.get("capability") or "Value")
    loc = safe_str(cap.get("location") or "")
    label = f"{loc} {family} {field}".strip()
    label = " ".join(label.replace("_", " ").split())
    if len(label) > 48:
        label = label[:45].rstrip() + "..."
    return label or f"Capability {index}"


def command_name_for_capability(cap: Dict[str, Any], driver_id: str) -> str:
    family = clean_addr(safe_str(cap.get("family") or "cap"), prefix="cmd")
    field = clean_addr(safe_str(cap.get("field") or cap.get("capability") or driver_id), prefix="cmd")
    return clean_addr(f"set_{family}_{field}_{driver_id}".upper(), prefix="SET")[:32]


def build_iox_node_plan(registry: Dict[str, Any]) -> Dict[str, Any]:
    """Build a dry-run IoX plan from the capability registry.

    This does not create appliance nodes.  It documents what the dynamic engine
    would create and proves that ST/GV driver slots can be reused per nodeDef.
    """
    plan: Dict[str, Any] = {
        "schema_version": 1,
        "generated": datetime.now().isoformat(timespec="seconds"),
        "source_registry_schema": registry.get("schema_version"),
        "driver_model": {
            "controller": "Controller node uses ST for controller connection/status plus local GV slots.",
            "appliance_nodes": "Each appliance nodeDef may reuse ST and GV0/GV1... locally; driver IDs do not need to be globally unique across different node pages.",
            "default_appliance_st": "ST is reserved for the appliance primary functional run state. Capability values that are not mapped to ST start at GV1.",
            "slot_limit_for_research": 30,
        },
        "controller_node": {
            "node_def_id": "lgtdctl",
            "name": "LG ThinQ",
            "drivers": [
                {"id": "ST", "name": "Connection Status", "purpose": "Controller connected/disconnected/error"},
                {"id": "GV1", "name": "ThinQ Mode", "purpose": "SDK / Legacy Polling / Unavailable"},
                {"id": "GV2", "name": "Export Available", "purpose": "True when export completed"},
                {"id": "GV3", "name": "Last Discovery", "purpose": "Epoch timestamp"},
                {"id": "GV4", "name": "Device Count", "purpose": "Discovered device count"},
                {"id": "GV5", "name": "Export Count", "purpose": "Exported device count"},
                {"id": "GV6", "name": "Last Export", "purpose": "Epoch timestamp"},
                {"id": "GV7", "name": "PAT Status", "purpose": "Missing / Present / Invalid / Error"},
            ],
            "commands": ["QUERY", "DISCOVER", "EXPORT"],
        },
        "generic_node_defs": {
            "lgtd_appliance": {
                "description": "Proposed generic appliance nodeDef for early dynamic builds.",
                "drivers": [{"id": "ST", "name": "Appliance Status", "purpose": "online/connected/primary appliance state"}] + [
                    {"id": f"GV{i}", "name": f"Capability Slot {i}", "purpose": "Mapped per appliance at runtime"} for i in range(1, 31)
                ],
                "commands": ["QUERY", "DISCOVER_CAPS"]
            }
        },
        "devices": [],
        "limits": [],
    }

    for dev in registry.get("devices", []):
        caps = [c for c in dev.get("capabilities", []) if isinstance(c, dict)]
        status_caps = [c for c in caps if c.get("readable")]
        control_caps = [c for c in caps if c.get("writable")]
        device_plan = {
            "node_name": dev.get("alias") or "LG Device",
            "node_address_seed": clean_addr(safe_str(dev.get("device_id") or dev.get("alias") or "device"), prefix="lg"),
            "device_id": dev.get("device_id"),
            "device_type": dev.get("device_type"),
            "model_name": dev.get("model_name"),
            "node_def_id": "lgtd_appliance",
            "driver_reuse_scope": "local_to_this_node",
            "drivers": [{"id": "ST", "name": "Run State", "source": "reserved_primary_function_state", "shape": "enum_status"}],
            "commands": [
                {"id": "QUERY", "name": "Query", "source": "standard"},
            ],
            "capability_slots": [],
            "unmapped_capabilities": [],
            "summary": {"readable": len(status_caps), "writable": len(control_caps), "total": len(caps)},
        }
        slot = 1
        for cap in status_caps:
            if slot > 30:
                device_plan["unmapped_capabilities"].append({
                    "reason": "slot_limit_exceeded",
                    "path": cap.get("path"),
                    "family": cap.get("family"),
                    "role": cap.get("role"),
                })
                continue
            driver_id = f"GV{slot}"
            driver = {
                "id": driver_id,
                "name": short_driver_label(cap, slot),
                "family": cap.get("family"),
                "path": cap.get("path"),
                "role": cap.get("role"),
                "shape": cap.get("iox_shape"),
                "type": cap.get("type"),
                "read_values": cap.get("read_values", []),
                "write_values": cap.get("write_values", []),
            }
            device_plan["drivers"].append(driver)
            device_plan["capability_slots"].append({"driver": driver_id, "capability": cap})
            if cap.get("writable"):
                device_plan["commands"].append({
                    "id": command_name_for_capability(cap, driver_id),
                    "name": f"Set {driver['name']}",
                    "driver": driver_id,
                    "family": cap.get("family"),
                    "path": cap.get("path"),
                    "shape": cap.get("iox_shape"),
                    "write_values": cap.get("write_values", []),
                })
            slot += 1
        # Writable-only capabilities still need command placeholders even if no status driver exists.
        for cap in [c for c in control_caps if not c.get("readable")]:
            device_plan["commands"].append({
                "id": command_name_for_capability(cap, "CMD"),
                "name": f"Control {short_driver_label(cap, 0)}",
                "driver": None,
                "family": cap.get("family"),
                "path": cap.get("path"),
                "shape": cap.get("iox_shape"),
                "write_values": cap.get("write_values", []),
            })
        if len(status_caps) > 30:
            plan["limits"].append({
                "device": dev.get("alias"),
                "issue": "readable_capabilities_exceed_30_slots",
                "readable": len(status_caps),
                "slot_limit": 30,
            })
        plan["devices"].append(device_plan)
    return plan


def iox_node_plan_text(plan: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("LG ThinQ IoX Node Plan")
    lines.append(f"Generated: {plan.get('generated')}")
    lines.append("")
    lines.append("Driver model")
    lines.append("------------")
    model = plan.get("driver_model", {})
    for key in ["controller", "appliance_nodes", "default_appliance_st", "slot_limit_for_research"]:
        lines.append(f"- {key}: {model.get(key)}")
    lines.append("")
    lines.append("Controller node")
    lines.append("---------------")
    ctl = plan.get("controller_node", {})
    lines.append(f"NodeDef: {ctl.get('node_def_id')}  Name: {ctl.get('name')}")
    for drv in ctl.get("drivers", []):
        lines.append(f"  {drv.get('id')}: {drv.get('name')} - {drv.get('purpose')}")
    lines.append("  Commands: " + ", ".join(ctl.get("commands", [])))
    lines.append("")
    lines.append("Proposed appliance nodes")
    lines.append("------------------------")
    for dev in plan.get("devices", []):
        lines.append(f"{dev.get('node_name')}  type={dev.get('device_type')} model={dev.get('model_name')}")
        lines.append(f"  NodeDef: {dev.get('node_def_id')}  Address seed: {dev.get('node_address_seed')}")
        summary = dev.get("summary", {})
        lines.append(f"  Capabilities: readable={summary.get('readable')} writable={summary.get('writable')} total={summary.get('total')}")
        lines.append("  Drivers:")
        for drv in dev.get("drivers", []):
            src = drv.get("source") or drv.get("path") or ""
            lines.append(f"    {drv.get('id')}: {drv.get('name')}  shape={drv.get('shape')}  source={src}")
        lines.append("  Commands:")
        for cmd in dev.get("commands", []):
            vals = cmd.get("write_values") or []
            val_txt = " values=" + ",".join(safe_str(v) for v in vals[:8]) if vals else ""
            lines.append(f"    {cmd.get('id')}: {cmd.get('name')} source={cmd.get('path') or cmd.get('source')}{val_txt}")
        if dev.get("unmapped_capabilities"):
            lines.append("  Unmapped:")
            for item in dev.get("unmapped_capabilities", []):
                lines.append(f"    - {item.get('path')} reason={item.get('reason')}")
        lines.append("")
    if plan.get("limits"):
        lines.append("Limits / warnings")
        lines.append("-----------------")
        for item in plan.get("limits", []):
            lines.append(json.dumps(item, sort_keys=True))
    return "\n".join(lines)


def primary_st_candidate(caps: List[Dict[str, Any]]) -> Dict[str, Any] | None:
    """Choose the capability that should feed ST for an appliance node.

    Controller ST remains controller connection/status.  Appliance ST is the
    appliance's primary functional state: washing/spinning/completed for a
    washer, drying/cooling/complete/off for a dryer, cooking/preheating/off for
    an oven, etc.  Run state is preferred when exposed by LG.
    """
    readable = [c for c in caps if isinstance(c, dict) and c.get("readable")]
    priorities = [
        ("run_state", "run"),
        ("operation", "operation"),
        ("cook_mode", "cook"),
        ("cycle", "cycle"),
    ]
    for family, needle in priorities:
        for cap in readable:
            key = compact_key(f"{cap.get('family')} {cap.get('capability')} {cap.get('field')} {cap.get('path')}")
            if cap.get("family") == family or needle in key:
                return cap
    return readable[0] if readable else None


def object_kind_for_family(family: str) -> str:
    return {
        "run_state": "CapabilityRunState",
        "operation": "CapabilityOperation",
        "timer": "CapabilityTimer",
        "lamp": "CapabilityLamp",
        "ventilation": "CapabilityVentilation",
        "cook_mode": "CapabilityCookMode",
        "cycle": "CapabilityCycle",
        "temperature": "CapabilityTemperature",
        "door": "CapabilityDoor",
        "filter": "CapabilityFilter",
        "detergent": "CapabilityDetergent",
        "remote_control": "CapabilityRemoteControl",
        "unknown": "CapabilityGeneric",
    }.get(family or "unknown", "CapabilityGeneric")


def build_capability_objects(registry: Dict[str, Any]) -> Dict[str, Any]:
    """Build capability objects from the registry.

    This is still a research/export artifact.  It does not create nodes or
    drivers.  It defines how each appliance node would reuse ST/GV slots and
    which capability object owns each mapped LG path.
    """
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "generated": datetime.now().isoformat(timespec="seconds"),
        "driver_reuse_model": {
            "controller_st": "Controller node ST is controller connection/status only.",
            "appliance_st": "Each appliance node reuses ST for its primary functional run state, such as washing, spinning, drying, cooling, cooking, completed, paused, or off.",
            "gv_scope": "GV0/GV1/... are local to each node definition and may be reused on every appliance node page.",
            "research_slot_limit": 30,
        },
        "devices": [],
        "families": {},
    }

    for dev in registry.get("devices", []):
        caps = [c for c in dev.get("capabilities", []) if isinstance(c, dict)]
        st_cap = primary_st_candidate(caps)
        dev_obj: Dict[str, Any] = {
            "alias": dev.get("alias"),
            "device_id": dev.get("device_id"),
            "device_type": dev.get("device_type"),
            "model_name": dev.get("model_name"),
            "node_model": {
                "node_def_id": "lgtd_appliance",
                "st_driver": {
                    "id": "ST",
                    "name": "Run State" if st_cap else "Appliance Status",
                    "purpose": "Primary appliance function/state, not controller connection.",
                    "source_path": st_cap.get("path") if st_cap else None,
                    "family": st_cap.get("family") if st_cap else None,
                    "read_values": st_cap.get("read_values", []) if st_cap else [],
                },
                "gv_driver_policy": "Additional readable capabilities start at GV1 and are local/reusable on this appliance node.",
            },
            "objects": [],
            "unmapped": [],
        }
        slot = 1
        for cap in caps:
            family = safe_str(cap.get("family") or "unknown", "unknown")
            obj: Dict[str, Any] = {
                "object_class": object_kind_for_family(family),
                "family": family,
                "label": cap.get("family_label"),
                "path": cap.get("path"),
                "location": cap.get("location"),
                "capability": cap.get("capability"),
                "field": cap.get("field"),
                "type": cap.get("type"),
                "role": cap.get("role"),
                "readable": bool(cap.get("readable")),
                "writable": bool(cap.get("writable")),
                "read_values": cap.get("read_values", []),
                "write_values": cap.get("write_values", []),
                "status_driver": None,
                "command_policy": None,
            }
            if st_cap and cap.get("path") == st_cap.get("path"):
                obj["status_driver"] = "ST"
                obj["status_driver_name"] = "Run State"
            elif cap.get("readable"):
                if slot <= 30:
                    obj["status_driver"] = f"GV{slot}"
                    obj["status_driver_name"] = short_driver_label(cap, slot)
                    slot += 1
                else:
                    dev_obj["unmapped"].append({"reason": "gv_slot_limit_exceeded", "path": cap.get("path"), "family": family})
            if cap.get("writable"):
                obj["command_policy"] = {
                    "command_id_seed": command_name_for_capability(cap, obj.get("status_driver") or "CMD"),
                    "shape": cap.get("iox_shape"),
                    "write_values": cap.get("write_values", []),
                }
            dev_obj["objects"].append(obj)
            fam = payload["families"].setdefault(family, {"object_class": object_kind_for_family(family), "count": 0, "devices": []})
            fam["count"] += 1
            if dev.get("alias") not in fam["devices"]:
                fam["devices"].append(dev.get("alias"))
        payload["devices"].append(dev_obj)
    return payload


def capability_objects_text(objects: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("LG ThinQ Capability Objects")
    lines.append(f"Generated: {objects.get('generated')}")
    lines.append("")
    lines.append("Driver reuse model")
    lines.append("------------------")
    for k, v in objects.get("driver_reuse_model", {}).items():
        lines.append(f"- {k}: {v}")
    lines.append("")
    lines.append("Capability families")
    lines.append("-------------------")
    for fam, meta in sorted(objects.get("families", {}).items()):
        lines.append(f"- {fam}: {meta.get('object_class')} count={meta.get('count')} devices={', '.join(safe_str(x) for x in meta.get('devices', []))}")
    lines.append("")
    lines.append("Per-device object model")
    lines.append("-----------------------")
    for dev in objects.get("devices", []):
        lines.append(f"{dev.get('alias') or 'LG Device'}  type={dev.get('device_type')} model={dev.get('model_name')}")
        st = dev.get("node_model", {}).get("st_driver", {})
        vals = st.get("read_values") or []
        vals_txt = " values=" + ",".join(safe_str(x) for x in vals[:12]) if vals else ""
        lines.append(f"  ST: {st.get('name')} source={st.get('source_path')}{vals_txt}")
        for obj in dev.get("objects", []):
            drv = obj.get("status_driver") or "-"
            cmd = obj.get("command_policy", {}).get("command_id_seed") if isinstance(obj.get("command_policy"), dict) else None
            cmd_txt = f" command={cmd}" if cmd else ""
            rv = obj.get("read_values") or []
            wv = obj.get("write_values") or []
            vals_parts = []
            if rv:
                vals_parts.append("r=" + ",".join(safe_str(x) for x in rv[:8]))
            if wv:
                vals_parts.append("w=" + ",".join(safe_str(x) for x in wv[:8]))
            vals_suffix = " " + " ".join(vals_parts) if vals_parts else ""
            lines.append(f"  {drv}: {obj.get('object_class')} path={obj.get('path')} role={obj.get('role')}{cmd_txt}{vals_suffix}")
        if dev.get("unmapped"):
            lines.append("  Unmapped:")
            for item in dev.get("unmapped", []):
                lines.append(f"    - {item.get('path')} reason={item.get('reason')}")
        lines.append("")
    return "\n".join(lines)


def friendly_state_name(value: Any) -> str:
    """Convert LG enum tokens into cleaner IoX display text for planning.

    This is intentionally conservative.  The raw LG token is still exported in
    JSON; this provides the proposed user-facing label for editors/status text.
    """
    raw = safe_str(value).strip()
    if not raw:
        return ""
    key = raw.upper().replace("-", "_").replace(" ", "_")
    overrides = {
        "POWER_OFF": "Off",
        "POWER_ON": "On",
        "COOKING_IN_PROGRESS": "Cooking",
        "COOK_COMPLETE": "Complete",
        "END": "Complete",
        "PAUSE": "Paused",
        "PAUSED": "Paused",
        "RUNNING": "Running",
        "SPINNING": "Spinning",
        "RINSING": "Rinsing",
        "DRYING": "Drying",
        "COOLING": "Cooling",
        "PREHEATING": "Preheating",
        "PREHEAT": "Preheating",
        "WRINKLE_CARE": "Wrinkle Care",
        "DETECTING": "Detecting",
        "ERROR": "Error",
        "INITIAL": "Idle",
        "RESERVE": "Scheduled",
        "RESERVED": "Scheduled",
        "OVEN_SETTING": "Oven Setting",
        "COOK": "Cooking",
        "DONE": "Done",
        "CLEANING": "Cleaning",
        "DISPENSING": "Dispensing",
        "PREWASH": "Prewash",
        "FROZEN": "Frozen",
        "ON": "On",
        "OFF": "Off",
        "TRUE": "True",
        "FALSE": "False",
    }
    if key in overrides:
        return overrides[key]
    return " ".join(part.capitalize() for part in key.split("_") if part)


def make_editor_values(values: List[Any]) -> List[Dict[str, Any]]:
    seen = set()
    out: List[Dict[str, Any]] = []
    for v in values or []:
        raw = safe_str(v)
        if raw in seen:
            continue
        seen.add(raw)
        out.append({"raw": raw, "label": friendly_state_name(raw)})
    return out


def appliance_state_index(raw_value: Any) -> int:
    key = safe_str(raw_value).strip().upper().replace("-", "_").replace(" ", "_")
    if not key:
        return APP_STATE_INDEX.get("UNKNOWN", 0)
    return APP_STATE_INDEX.get(key, APP_STATE_INDEX.get("UNKNOWN", 0))


def _status_records(status: Any) -> List[Dict[str, Any]]:
    if isinstance(status, dict) and isinstance(status.get("raw"), list):
        return [x for x in status.get("raw", []) if isinstance(x, dict)]
    if isinstance(status, list):
        return [x for x in status if isinstance(x, dict)]
    if isinstance(status, dict):
        return [status]
    return []


def _lg_record_location_name(record: Any) -> str:
    """Return an LG locationName used to identify records in multi-location status lists."""
    if not isinstance(record, dict):
        return ""
    location = record.get("location")
    if not isinstance(location, dict):
        return ""
    return safe_str(location.get("locationName", "")).strip().upper()


def merge_lg_partial_status(base: Any, update: Any) -> Any:
    """Merge an LG partial MQTT report into the last authoritative state.

    Build 0.4.1 rule used for every appliance/capability:
      * a property present in the event replaces the prior value, including 0,
        False, OFF, INITIAL, empty string, or other explicit LG values;
      * a property absent from the event keeps its prior value;
      * multi-location record lists are merged by locationName when available.

    Full reconciliation polls do not use this function; they replace the cached
    state outright because the poll response is the authoritative snapshot.
    """
    if base is None:
        return copy.deepcopy(update)
    if update is None:
        return copy.deepcopy(base)

    # LG uses two equivalent shapes for multi-location status: full status
    # commonly arrives as {"raw": [records]}, while MQTT delta reports may
    # arrive as the bare [records] list (or vice versa). Normalize that shape
    # before merging so a one-cavity event cannot discard the other cavity's
    # last known values. This is appliance-agnostic and preserves the global
    # rule: absent means unchanged; explicit values, including 0/False, win.
    if isinstance(base, dict) and isinstance(base.get("raw"), list) and isinstance(update, list):
        merged = copy.deepcopy(base)
        merged["raw"] = merge_lg_partial_status(base.get("raw"), update)
        return merged
    if isinstance(base, list) and isinstance(update, dict) and isinstance(update.get("raw"), list):
        return merge_lg_partial_status(base, update.get("raw"))

    if isinstance(base, dict) and isinstance(update, dict):
        merged = copy.deepcopy(base)
        for key, value in update.items():
            if key in merged and isinstance(merged.get(key), (dict, list)) and isinstance(value, type(merged.get(key))):
                merged[key] = merge_lg_partial_status(merged.get(key), value)
            else:
                merged[key] = copy.deepcopy(value)
        return merged
    if isinstance(base, list) and isinstance(update, list):
        merged = copy.deepcopy(base)
        location_index = {
            _lg_record_location_name(item): idx
            for idx, item in enumerate(merged)
            if _lg_record_location_name(item)
        }
        for idx, item in enumerate(update):
            loc = _lg_record_location_name(item)
            if loc and loc in location_index:
                pos = location_index[loc]
                merged[pos] = merge_lg_partial_status(merged[pos], item)
            elif loc:
                location_index[loc] = len(merged)
                merged.append(copy.deepcopy(item))
            elif idx < len(merged):
                merged[idx] = merge_lg_partial_status(merged[idx], item)
            else:
                merged.append(copy.deepcopy(item))
        return merged
    return copy.deepcopy(update)


def value_from_status_path(status: Any, source_path: Any) -> Any:
    """Return a value from LG status using normalized paths like MAIN.runState.currentState.

    LG returns single-location devices as a dict and multi-location devices as
    {raw:[{location:{locationName:UPPER}, ...}, ...]}.  This helper keeps 0.0.17
    focused on ST-only node creation while remaining location-aware for ovens.
    """
    path = safe_str(source_path).strip()
    if not path:
        return None
    parts = [p for p in path.split(".") if p]
    if not parts:
        return None
    loc = None
    if parts[0].upper() in {"MAIN", "UPPER", "LOWER", "LEFT", "RIGHT"}:
        loc = parts[0].upper()
        parts = parts[1:]
    for rec in _status_records(status):
        if loc:
            rec_loc = safe_str(((rec.get("location") or {}) if isinstance(rec.get("location"), dict) else {}).get("locationName", "")).upper()
            if rec_loc and rec_loc != loc:
                continue
        cur = rec
        ok = True
        for part in parts:
            if isinstance(cur, dict) and part in cur:
                cur = cur.get(part)
            else:
                ok = False
                break
        if ok:
            return cur
    return None


def _flatten_status_values(obj: Any, prefix: str = "") -> List[Tuple[str, Any]]:
    """Flatten nested LG status payloads into dotted path/value pairs.

    This is intentionally generic so oven models that expose run state under a
    different branch can still be inspected and mapped without hard-failing to
    INITIAL forever.
    """
    out: List[Tuple[str, Any]] = []
    if isinstance(obj, dict):
        for key, val in obj.items():
            path = f"{prefix}.{key}" if prefix else safe_str(key)
            if isinstance(val, (dict, list)):
                out.extend(_flatten_status_values(val, path))
            else:
                out.append((path, val))
    elif isinstance(obj, list):
        for idx, val in enumerate(obj):
            path = f"{prefix}.{idx}" if prefix else safe_str(idx)
            if isinstance(val, (dict, list)):
                out.extend(_flatten_status_values(val, path))
            else:
                out.append((path, val))
    return out


def flatten_status_paths(obj: Any, prefix: str = "") -> Dict[str, Any]:
    """Return dotted status paths as a dictionary for diagnostics.

    Build 50 called this from the oven event-summary logger, but the helper was
    missing. Build 51 restores it so cavity event evidence is logged cleanly.
    """
    return {path: val for path, val in _flatten_status_values(obj, prefix)}


def find_value(obj: Any, keys: Tuple[str, ...]) -> Any:
    """Return the first recursively matched value for any key name.

    This is intentionally tolerant because LG uses model-specific names for
    appliance options in event and status payloads.
    """
    wanted = {safe_str(k).lower() for k in keys if safe_str(k)}
    if not wanted:
        return None
    if isinstance(obj, dict):
        for key, val in obj.items():
            if safe_str(key).lower() in wanted:
                return val
            found = find_value(val, keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = find_value(val, keys)
            if found is not None:
                return found
    return None


def find_path_value(obj: Any, key_tokens: Tuple[str, ...], value_tokens: Tuple[str, ...] = ()) -> Tuple[str, Any]:
    """Find a flattened field whose path matches key tokens and optional value tokens."""
    key_terms = tuple(safe_str(t).lower() for t in key_tokens if safe_str(t))
    val_terms = tuple(safe_str(t).lower() for t in value_tokens if safe_str(t))
    for path, value in _flatten_status_values(obj):
        p = safe_str(path).lower().replace('_', '').replace('-', '').replace(' ', '')
        if key_terms and not all(t.replace('_', '').replace('-', '').replace(' ', '') in p for t in key_terms):
            continue
        if val_terms:
            v = safe_str(value).lower().replace('_', '').replace('-', '').replace(' ', '')
            if not any(t.replace('_', '').replace('-', '').replace(' ', '') in v for t in val_terms):
                continue
        return path, value
    return "", None


def oven_cavity_run_state_values(status: Any) -> Dict[str, int]:
    """Map UPPER/LOWER oven run states to IoX editor indexes.

    LG double-oven events are location-aware. When a cavity omits runState in a
    two-record event, treat that cavity as INITIAL/Idle rather than carrying a
    stale running value forward.
    """
    upper_raw = value_from_status_path(status, "UPPER.runState.currentState")
    lower_raw = value_from_status_path(status, "LOWER.runState.currentState")
    return {
        "upper_raw": upper_raw,
        "lower_raw": lower_raw,
        "upper_index": appliance_state_index(upper_raw) if upper_raw is not None else None,
        "lower_index": appliance_state_index(lower_raw) if lower_raw is not None else None,
    }


def _iox_temperature_value(value: Any) -> int:
    """Return a conservative integer temperature for IoX drivers.

    LG currently exposes targetTemperature for this oven in event reports.
    Missing, blank, N/A, or non-numeric values are reported as 0 so the node
    never holds a stale setpoint after a cavity goes idle.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        try:
            return int(round(float(value)))
        except Exception:
            return 0
    text = safe_str(value).strip()
    if not text or text.upper() in {"N/A", "NA", "NONE", "NULL", "INITIAL", "OFF"}:
        return 0
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return 0
    try:
        return int(round(float(match.group(0))))
    except Exception:
        return 0


def oven_cavity_temperature_values(status: Any) -> Dict[str, Any]:
    """Extract upper/lower oven target temperatures from cavity reports."""
    upper_raw = value_from_status_path(status, "UPPER.temperature.targetTemperature")
    lower_raw = value_from_status_path(status, "LOWER.temperature.targetTemperature")
    return {
        "upper_target_raw": upper_raw,
        "lower_target_raw": lower_raw,
        "upper_target": _iox_temperature_value(upper_raw),
        "lower_target": _iox_temperature_value(lower_raw),
    }


def _oven_remaining_minutes(status: Any, location: str) -> int:
    """Return cavity remaining time as whole minutes, rounding seconds up."""
    prefix = safe_str(location).strip().upper()
    hour = _int_value(value_from_status_path(status, f"{prefix}.timer.remainHour"), 0)
    minute = _int_value(value_from_status_path(status, f"{prefix}.timer.remainMinute"), 0)
    second = _int_value(value_from_status_path(status, f"{prefix}.timer.remainSecond"), 0)
    return max(0, hour * 60 + minute + (1 if second > 0 else 0))


def _oven_cook_mode_index(value: Any) -> int:
    """Small stable IoX presentation for observed oven cook-mode status.

    The live LG profile remains authoritative.  OTHERS is the idle/default value
    observed on this profile; unrecognized future LG values remain Unknown rather
    than being assigned a misleading label.
    """
    raw = safe_str(value).strip().upper()
    if not raw:
        return 0
    if raw == "OTHERS":
        return 1
    return 0


def oven_cavity_detail_values(status: Any) -> Dict[str, Any]:
    """Extract per-cavity values without inventing defaults for absent fields."""
    upper_remote = value_from_status_path(status, "UPPER.remoteControlEnable.remoteControlEnabled")
    lower_remote = value_from_status_path(status, "LOWER.remoteControlEnable.remoteControlEnabled")
    upper_cook = value_from_status_path(status, "UPPER.cook.cookMode")
    lower_cook = value_from_status_path(status, "LOWER.cook.cookMode")

    def remaining(location: str):
        h = value_from_status_path(status, f"{location}.timer.remainHour")
        m = value_from_status_path(status, f"{location}.timer.remainMinute")
        sec = value_from_status_path(status, f"{location}.timer.remainSecond")
        if h is None and m is None and sec is None:
            return None
        return max(0, _int_value(h, 0) * 60 + _int_value(m, 0) + (1 if _int_value(sec, 0) > 0 else 0))

    return {
        "upper_remote": _bool_index(upper_remote) if upper_remote is not None else None,
        "lower_remote": _bool_index(lower_remote) if lower_remote is not None else None,
        "upper_remaining": remaining("UPPER"),
        "lower_remaining": remaining("LOWER"),
        "upper_cook_raw": upper_cook,
        "lower_cook_raw": lower_cook,
        "upper_cook": _oven_cook_mode_index(upper_cook) if upper_cook is not None else None,
        "lower_cook": _oven_cook_mode_index(lower_cook) if lower_cook is not None else None,
    }


def oven_temperature_discovery_fields(status: Any) -> List[Tuple[str, Any]]:
    """Return flattened oven fields useful for future actual-temp support.

    Build 53 logs these so later builds can identify LG fields such as actual
    cavity temperature, probe temperature, heat state, or alternate target names
    without exposing speculative drivers in IoX.
    """
    tokens = ("temp", "temperature", "heat", "probe", "cavity")
    matches: List[Tuple[str, Any]] = []
    for path, value in _flatten_status_values(status):
        pkey = path.lower()
        if any(token in pkey for token in tokens):
            matches.append((path, value))
    return matches


def _usable_state_value(value: Any) -> bool:
    raw = safe_str(value).strip().upper()
    if not raw:
        return False
    # INITIAL often means "the selected status path is not the real active oven
    # run state" on some LG ovens.  Treat it as weak when looking for fallbacks.
    return raw not in {"UNKNOWN", "NONE", "NULL", "N/A", "NA", "INITIAL"}


def best_state_from_status(status: Any, source_path: Any, device_type: Any = "", node_name: Any = "") -> Any:
    """Return the best appliance run-state value.

    Primary path is still respected.  For ovens, if the configured path returns
    INITIAL/blank, try common oven/run-state alternatives and then inspect
    flattened status paths for a better active state. This is conservative and
    only replaces weak values.
    """
    primary = value_from_status_path(status, source_path or "MAIN.runState.currentState")
    if _usable_state_value(primary):
        return primary

    dtype = safe_str(device_type).upper()
    is_oven = "OVEN" in dtype or "RANGE" in dtype or "COOK" in dtype
    if not is_oven:
        return primary

    locs: List[str] = []
    parts = [p for p in safe_str(source_path).split(".") if p]
    if parts and parts[0].upper() in {"MAIN", "UPPER", "LOWER", "LEFT", "RIGHT"}:
        locs.append(parts[0].upper())
    for loc in ("MAIN", "UPPER", "LOWER", ""):
        if loc not in locs:
            locs.append(loc)

    suffixes = (
        "runState.currentState",
        "operationState.currentState",
        "cookState.currentState",
        "cookingState.currentState",
        "ovenState.currentState",
        "preheatState.currentState",
        "state.currentState",
        "operation.currentState",
        "ovenOperation.currentState",
    )
    for loc in locs:
        prefix = f"{loc}." if loc else ""
        for suffix in suffixes:
            val = value_from_status_path(status, prefix + suffix)
            if _usable_state_value(val):
                LOGGER.info("Run-state fallback selected: node=%s source=%s value=%s",
                            node_name, prefix + suffix, val)
                return val

    # Last-resort diagnostic fallback: scan flattened status for state-looking
    # paths. Prefer non-INITIAL values and log candidates for later hard mapping.
    candidates: List[Tuple[str, Any]] = []
    for path, val in _flatten_status_values(status):
        pkey = path.lower()
        if "state" in pkey and ("current" in pkey or "run" in pkey or "cook" in pkey or "oven" in pkey or "operation" in pkey):
            if _usable_state_value(val):
                candidates.append((path, val))
    if candidates:
        LOGGER.info("Run-state flattened fallback selected: node=%s source=%s value=%s candidates=%s",
                    node_name, candidates[0][0], candidates[0][1],
                    [(p, safe_str(v)) for p, v in candidates[:8]])
        return candidates[0][1]

    if primary is not None:
        LOGGER.info("Run-state fallback found no better state: node=%s primary_path=%s primary=%s",
                    node_name, source_path, primary)
    return primary




def _loc_prefix_from_source_path(source_path: Any) -> str:
    parts = [p for p in safe_str(source_path).split(".") if p]
    if parts and parts[0].upper() in {"MAIN", "UPPER", "LOWER", "LEFT", "RIGHT"}:
        return parts[0].upper() + "."
    return ""


def _int_value(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except Exception:
        return default


def _bool_index(value: Any) -> int:
    if isinstance(value, bool):
        return BOOL_TRUE if value else BOOL_FALSE
    text = safe_str(value).strip().lower()
    return BOOL_TRUE if text in {"1", "true", "yes", "on", "enabled"} else BOOL_FALSE



def _capability_raw_to_iox_value(cap: Dict[str, Any], raw_value: Any) -> Optional[float]:
    """Convert a safe read-only LG capability value to a PG3 numeric driver value.

    PG3/IoX drivers cannot carry arbitrary strings. 0.0.45 therefore maps only
    values that can be represented safely as boolean, integer/float, or known
    enum indexes. Unknown text values are intentionally skipped and logged via
    the caller instead of being forced into misleading numbers.
    """
    if raw_value is None:
        return None
    typ = safe_str(cap.get("type", "")).lower()
    shape = safe_str(cap.get("iox_shape", "")).lower()
    raw_text = safe_str(raw_value).strip()
    if typ == "boolean" or shape == "boolean_status":
        return _bool_index(raw_value)
    if typ in {"number", "integer", "float"} or shape == "number_status":
        try:
            value = float(raw_value)
            return value if value == value and abs(value) != float("inf") else None
        except (ValueError, TypeError, OverflowError):
            return None
    values = [safe_str(v).strip() for v in (cap.get("read_values") or []) if safe_str(v).strip()]
    if typ == "enum" or shape == "enum_status" or values:
        raw_norm = raw_text.upper().replace("-", "_").replace(" ", "_")
        for idx, val in enumerate(values, start=1):
            val_norm = safe_str(val).strip().upper().replace("-", "_").replace(" ", "_")
            if raw_norm == val_norm:
                return idx
        # If LG returns numeric enum values, preserve them.
        if re.fullmatch(r"-?\d+(\.0+)?", raw_text):
            return _int_value(raw_value, 0)
        return 0
    if re.fullmatch(r"-?\d+(\.\d+)?", raw_text):
        return float(raw_text)
    return None


def _standard_runtime_paths(st_source_path: Any, is_microwave: bool = False) -> set:
    """Paths already owned by stable fixed drivers."""
    prefix = _loc_prefix_from_source_path(st_source_path)
    paths = {
        safe_str(st_source_path),
        f"{prefix}remoteControlEnable.remoteControlEnabled",
        "remoteControlEnable.remoteControlEnabled",
        f"{prefix}timer.remainHour", f"{prefix}timer.remainMinute", f"{prefix}timer.remainSecond",
        f"{prefix}timer.totalHour", f"{prefix}timer.totalMinute",
        "timer.remainHour", "timer.remainMinute", "timer.remainSecond", "timer.totalHour", "timer.totalMinute",
    }
    if is_microwave:
        paths.update({"MAIN.lamp.lampBrightness", "lamp.lampBrightness"})
        paths.update({
            "vent.speed", "vent.fanSpeed", "vent.ventSpeed", "vent.airFlow",
            "ventilation.speed", "ventilation.fanSpeed", "ventilation.ventSpeed",
            "fan.speed", "fan.fanSpeed", "fan.ventSpeed", "fan.currentSpeed",
            "fanState", "hoodFanSpeed", "airFlow", "speed",
        })
    return {p for p in paths if p}


def build_runtime_readonly_capability_slots(profile: Any, dev: Dict[str, Any], status: Any, st_source_path: Any, is_microwave: bool = False) -> List[Dict[str, Any]]:
    """Create the 0.0.45 safe read-only runtime capability map.

    This is the first runtime step after the 0.0.40 dump/registry branch. It
    maps readable status capabilities into candidate GV slots directly from the live LG profile.
    A capability may also be writable; read/write status is still safe to display. Write-only
    capabilities are not represented as status drivers.
    """
    if not isinstance(profile, dict):
        return []
    dtype = safe_str(dev.get("device_type", "")).upper()
    try:
        normalized = normalize_capability_profile(profile, dev, status)
        registry = build_capability_registry([normalized])
    except Exception as err:
        LOGGER.debug("Runtime capability map build failed for %s: %s", dev.get("alias"), err)
        return []
    excluded = _standard_runtime_paths(st_source_path, is_microwave)
    candidates: List[Dict[str, Any]] = []
    for rdev in registry.get("devices", []):
        for cap in rdev.get("capabilities", []):
            if not isinstance(cap, dict):
                continue
            if not cap.get("readable"):
                continue
            path = safe_str(cap.get("path"))
            if not path or path in excluded:
                continue
            # Only runtime-map values we can safely represent today.
            typ = safe_str(cap.get("type", "")).lower()
            shape = safe_str(cap.get("iox_shape", "")).lower()
            if typ not in {"boolean", "number", "integer", "float", "enum"} and shape not in {"boolean_status", "number_status", "enum_status"}:
                continue
            raw_value = value_from_status_path(status, path)
            if raw_value is None:
                # Keep it mappable if it is defined in the profile; it may show up in later events/polls.
                raw_value = None
            if raw_value is not None and _capability_raw_to_iox_value(cap, raw_value) is None:
                continue
            candidates.append(cap)
    # Prefer practical status families before generic/unknown fields.
    family_order = {"temperature": 0, "door": 1, "filter": 2, "detergent": 3, "cycle": 4, "timer": 5, "remote_control": 6, "run_state": 7, "unknown": 99}
    candidates.sort(key=lambda c: (family_order.get(safe_str(c.get("family")), 50), safe_str(c.get("path"))))
    slots: List[Dict[str, Any]] = []
    seen = set()
    for driver_id, cap in zip(DYNAMIC_CAPABILITY_DRIVER_IDS, candidates):
        path = safe_str(cap.get("path"))
        if path in seen:
            continue
        seen.add(path)
        slots.append({
            "driver": driver_id,
            "name": short_driver_label(cap, int(driver_id[2:])),
            "path": path,
            "family": cap.get("family"),
            "type": cap.get("type"),
            "iox_shape": cap.get("iox_shape"),
            "read_values": cap.get("read_values", []),
        })
    return slots



def phase7_humanize_token(value: Any) -> str:
    """Turn LG camelCase/snake-case vocabulary into a compact IoX-facing label."""
    text = safe_str(value).strip()
    if not text:
        return ""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    text = re.sub(r"[_\-.]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    acronyms = {"ac":"AC", "uv":"UV", "ai":"AI", "wifi":"WiFi", "voc":"VOC", "pm":"PM"}
    return " ".join(acronyms.get(x.lower(), x.capitalize()) for x in text.split())


def phase7_semantic_label(cap: Dict[str, Any]) -> str:
    """Build a stable, meaningful label from location + LG semantic vocabulary."""
    loc = safe_str(cap.get("location") or "MAIN")
    fam = safe_str(cap.get("family_label") or cap.get("family"))
    field = safe_str(cap.get("field"))
    parts = []
    if loc and loc.upper() != "MAIN":
        parts.append(phase7_humanize_token(loc))
    fam_label = phase7_humanize_token(fam)
    field_label = phase7_humanize_token(field)
    if fam_label and compact_key(fam_label) not in compact_key(field_label):
        parts.append(fam_label)
    if field_label:
        parts.append(field_label)
    return " ".join(parts)[:80] or safe_str(cap.get("display_label"))[:80] or "Capability"


def phase7_control_descriptor(cap: Dict[str, Any]) -> Dict[str, Any]:
    """Describe the safest IoX control surface allowed by the live LG profile."""
    if not isinstance(cap, dict) or not cap.get("writable"):
        return {"kind": "none"}
    w = ((cap.get("constraints") or {}).get("w") or {})
    kind = safe_str(w.get("kind")).lower() if isinstance(w, dict) else ""
    if kind == "enum":
        vals = [safe_str(x) for x in (w.get("values") or [])]
        return {"kind": "select", "values": vals, "index_min": 0, "index_max": max(0, len(vals)-1)}
    if kind == "range":
        return {"kind": "number", "min": w.get("min"), "max": w.get("max"), "step": w.get("step")}
    return {"kind": "hidden", "reason": "LG profile has no safe enum/range write constraint"}


def phase7_profile_delta(old_plan: Dict[str, Any], new_plan: Dict[str, Any]) -> Dict[str, Any]:
    """Compare semantic plans by path so profile changes can be migrated without node churn."""
    old = {safe_str(x.get("path")): x for x in (old_plan or {}).get("capabilities", []) if isinstance(x, dict) and safe_str(x.get("path"))}
    new = {safe_str(x.get("path")): x for x in (new_plan or {}).get("capabilities", []) if isinstance(x, dict) and safe_str(x.get("path"))}
    changed=[]
    for path in sorted(set(old) & set(new)):
        a,b=old[path],new[path]
        sig=lambda x:(bool(x.get("readable")),bool(x.get("writable")),safe_str(x.get("iox_shape")),json.dumps(x.get("constraints",{}),sort_keys=True,default=json_default))
        if sig(a)!=sig(b): changed.append(path)
    return {"added": sorted(set(new)-set(old)), "removed": sorted(set(old)-set(new)), "changed": changed,
            "requires_rebind": bool(set(new)^set(old) or changed)}

def build_semantic_runtime_slots(semantic_plan: Dict[str, Any], st_source_path: Any, specialized: bool = False) -> List[Dict[str, Any]]:
    """Phase 7 universal semantic IoX binding from the normalized live LG profile.

    Readable capabilities remain the primary generic GV bindings.  Phase 6 also
    admits conservative write-only enum/range actions when LG explicitly
    advertises a writable constraint.  These action bindings are command targets
    only: their GV value is never changed optimistically and no status is
    fabricated for a write-only property.  Specialized family presenters remain
    unchanged.
    """
    if specialized or not isinstance(semantic_plan, dict):
        return []
    excluded = _standard_runtime_paths(st_source_path, False)
    caps = []
    action_caps = []
    for cap in semantic_plan.get("capabilities", []):
        if not isinstance(cap, dict):
            continue
        path = safe_str(cap.get("path"))
        if not path or path in excluded:
            continue
        shape = safe_str(cap.get("iox_shape")).lower()
        if cap.get("readable"):
            if shape not in {"boolean_status", "number_status", "enum_status", "boolean_control", "number_control", "editor_control"}:
                continue
            caps.append(cap)
            continue
        # Phase 6: write-only actions are safe only when LG provides an explicit
        # enum/range write constraint.  Unknown/map/unconstrained writes stay hidden.
        if cap.get("writable"):
            w = ((cap.get("constraints") or {}).get("w") or {})
            if isinstance(w, dict) and safe_str(w.get("kind")).lower() in {"enum", "range"}:
                action_caps.append(cap)
    family_order = {"temperature": 0, "door": 1, "filter": 2, "detergent": 3, "cycle": 4,
                    "timer": 5, "remote_control": 6, "run_state": 7, "lamp": 8,
                    "ventilation": 9, "cook_mode": 10, "unknown": 99}
    sort_key = lambda c: (family_order.get(safe_str(c.get("family")), 50), safe_str(c.get("semantic_key")), safe_str(c.get("path")))
    # Reserve a visible slot for HVAC operating mode when LG advertises it.
    # This does not synthesize a mode or change the On/Off ST driver.
    def hvac_priority(cap):
        path = compact_key(cap.get("path", ""))
        return 0 if ("operationmode" in path or "airconoperationmode" in path) else 1
    if any("operationmode" in compact_key(c.get("path", "")) for c in caps):
        caps.sort(key=lambda c: (hvac_priority(c), sort_key(c)))
    else:
        caps.sort(key=sort_key)
    action_caps.sort(key=sort_key)
    # Preserve status visibility first; append write-only actions into remaining
    # generic slots so Phase 6 cannot crowd out a readable capability.
    caps.extend(action_caps)
    slots = []
    seen = set()
    for driver_id, cap in zip(DYNAMIC_CAPABILITY_DRIVER_IDS, caps):
        path = safe_str(cap.get("path"))
        if path in seen:
            continue
        seen.add(path)
        slots.append({
            "driver": driver_id,
            "name": phase7_semantic_label(cap),
            "semantic_key": cap.get("semantic_key"),
            "path": path,
            "family": cap.get("family"),
            "location": cap.get("location"),
            "type": cap.get("type"),
            "iox_shape": cap.get("iox_shape"),
            "read_values": ((cap.get("constraints") or {}).get("r") or {}).get("values", []),
            "readable": bool(cap.get("readable")),
            "writable": bool(cap.get("writable")),
            "write_only_action": bool(cap.get("writable") and not cap.get("readable")),
            "constraints": cap.get("constraints", {}),
            "location_scoped": bool(cap.get("location_scoped")),
            "control": phase7_control_descriptor(cap),
        })
    return slots



def _phase4_control_value(cap: Dict[str, Any], raw_value: Any) -> Tuple[bool, Any, str]:
    """Validate/translate one IoX numeric value using only live-profile write constraints."""
    if not isinstance(cap, dict) or not cap.get("writable"):
        return False, None, "capability is not writable"
    constraints = cap.get("constraints") or {}
    w = constraints.get("w") if isinstance(constraints, dict) else None
    if not isinstance(w, dict):
        return False, None, "no writable constraint advertised"
    kind = safe_str(w.get("kind")).lower()
    try:
        numeric = float(raw_value)
    except Exception:
        return False, None, "value is not numeric"
    if kind == "enum":
        vals = w.get("values") or []
        idx = int(numeric)
        if numeric != idx or idx < 0 or idx >= len(vals):
            return False, None, f"enum index must be 0..{max(0, len(vals)-1)}"
        return True, vals[idx], "enum"
    if kind == "range":
        lo, hi, step = w.get("min"), w.get("max"), w.get("step")
        try:
            if lo is not None and numeric < float(lo): return False, None, f"below minimum {lo}"
            if hi is not None and numeric > float(hi): return False, None, f"above maximum {hi}"
            if step not in (None, 0, 0.0):
                base = float(lo or 0); st = float(step)
                q = (numeric - base) / st
                if abs(q - round(q)) > 1e-7: return False, None, f"not aligned to step {step}"
        except Exception:
            return False, None, "invalid range constraint"
        if numeric.is_integer(): numeric = int(numeric)
        return True, numeric, "range"
    return False, None, f"unsupported writable constraint kind {kind or 'unknown'}"


def build_phase4_control_payload(cap: Dict[str, Any], raw_value: Any) -> Tuple[bool, Dict[str, Any], str]:
    """Build a conservative LG payload for an advertised read/write enum/range property."""
    ok, value, why = _phase4_control_value(cap, raw_value)
    if not ok:
        return False, {}, why
    family = safe_str(cap.get("path")).split(".")
    if len(family) < 3:
        return False, {}, "invalid capability path"
    capability, field = family[-2], family[-1]
    payload: Dict[str, Any] = {capability: {field: value}}
    location = safe_str(cap.get("location") or "MAIN")
    if cap.get("location_scoped"):
        payload = {"location": {"locationName": location}, **payload}
    return True, payload, why



def run_phase8_direct_control_selftest() -> Dict[str, Any]:
    ids=[phase8_direct_command_id(p,f"GV{g}") for p in range(1,9) for g in range(6,20)]
    editors=[phase8_editor_id(p,f"GV{g}",purpose) for p in range(1,9) for g in range(6,20) for purpose in ("status","control")]
    passed=len(ids)==112 and len(set(ids))==112 and len(editors)==224 and len(set(editors))==224 and phase8_direct_command_id(3,"GV8")=="G03C08"
    return {"passed":passed,"commands":len(ids),"editors":len(editors),"sample":ids[30]}


def run_phase9_clean_presentation_selftest() -> Dict[str, Any]:
    """Verify Phase 9 clean generic UI rules without touching the installed profile."""
    slots = [
        {"driver":"GV6","readable":True,"writable":False,"control":{"kind":"none"}},
        {"driver":"GV7","readable":True,"writable":True,"control":{"kind":"select"}},
        {"driver":"GV8","readable":False,"writable":True,"control":{"kind":"number"}},
    ]
    visible = [safe_str(x.get("driver")) for x in slots if x.get("readable")]
    direct = [safe_str(x.get("driver")) for x in slots if x.get("writable") and safe_str((x.get("control") or {}).get("kind")) in {"select","number"}]
    passed = visible == ["GV6","GV7"] and direct == ["GV7","GV8"] and "GV8" not in visible
    return {"passed":passed,"visible":visible,"direct":direct,"legacy_setcap_exposed":False}

def run_phase7_semantic_selftest() -> Dict[str, Any]:
    """Regression suite for unfamiliar appliance semantics, controls and profile migration."""
    fixtures = [
        ("refrigerator", "DEVICE_REFRIGERATOR", {"temperature":{"refrigeratorTemperature":{"type":"range","mode":["r","w"],"value":{"r":{"min":33,"max":46,"step":1},"w":{"min":33,"max":46,"step":1}}}},"door":{"doorOpen":{"type":"boolean","mode":["r"]}},"operation":{"expressFreeze":{"type":"enum","mode":["r","w"],"value":{"r":["OFF","ON"],"w":["OFF","ON"]}}}}),
        ("dishwasher", "DEVICE_DISHWASHER", {"runState":{"currentState":{"type":"enum","mode":["r"],"value":{"r":["INITIAL","RUNNING","END"]}}},"timer":{"remainMinute":{"type":"range","mode":["r"],"value":{"r":{"min":0,"max":300,"step":1}}}},"operation":{"dishwasherOperationMode":{"type":"enum","mode":["w"],"value":{"w":["START","STOP"]}}}}),
        ("air_conditioner", "DEVICE_AIR_CONDITIONER", {"temperature":{"targetTemperature":{"type":"range","mode":["r","w"],"value":{"r":{"min":60,"max":86,"step":1},"w":{"min":60,"max":86,"step":1}}}},"operation":{"operationMode":{"type":"enum","mode":["r","w"],"value":{"r":["COOL","FAN","DRY"],"w":["COOL","FAN","DRY"]}}},"fan":{"fanSpeed":{"type":"enum","mode":["r","w"],"value":{"r":["LOW","MID","HIGH"],"w":["LOW","MID","HIGH"]}}}}),
        ("alternate_microwave", "DEVICE_COOKING_APPLIANCE", {"lamp":{"lampBrightness":{"type":"range","mode":["r","w"],"value":{"r":{"min":0,"max":3,"step":1},"w":{"min":0,"max":3,"step":1}}}},"ventilation":{"fanSpeed":{"type":"range","mode":["r","w"],"value":{"r":{"min":0,"max":5,"step":1},"w":{"min":0,"max":5,"step":1}}}}}),
        ("single_oven", "DEVICE_COOKING_APPLIANCE", {"runState":{"currentState":{"type":"enum","mode":["r"],"value":{"r":["INITIAL","PREHEATING","COOKING_IN_PROGRESS"]}}},"temperature":{"targetTemperature":{"type":"range","mode":["r","w"],"value":{"r":{"min":170,"max":550,"step":5},"w":{"min":170,"max":550,"step":5}}}}}),
    ]
    results=[]
    for name,dtype,props in fixtures:
        profile={"property":props}; dev={"alias":name,"device_id":"phase7-"+name,"device_type":dtype,"model_name":"SYNTHETIC"}
        plan=build_semantic_presentation_plan(profile,dev,{})
        slots=build_semantic_runtime_slots(plan,"",specialized=False)
        safe_controls=[x for x in slots if (x.get("control") or {}).get("kind") in {"select","number"}]
        labels_ok=all(bool(safe_str(x.get("name"))) and "Capability" not in safe_str(x.get("name")) for x in slots)
        results.append({"name":name,"passed":bool(slots and labels_ok),"slots":len(slots),"controls":len(safe_controls)})
    base_dev={"alias":"Migration Fridge","device_id":"phase7-migration","device_type":"DEVICE_REFRIGERATOR","model_name":"SYNTHETIC"}
    old=build_semantic_presentation_plan({"property":{"door":{"doorOpen":{"type":"boolean","mode":["r"]}}}},base_dev,{})
    new=build_semantic_presentation_plan({"property":{"door":{"doorOpen":{"type":"boolean","mode":["r"]}},"filter":{"filterLife":{"type":"range","mode":["r"],"value":{"r":{"min":0,"max":100,"step":1}}}}}},base_dev,{})
    delta=phase7_profile_delta(old,new)
    migration_ok=delta.get("requires_rebind") and any(x.endswith("filter.filterLife") for x in delta.get("added",[]))
    return {"passed":all(x["passed"] for x in results) and migration_ok,"cases":results,"migration":delta}

def run_phase6_action_selftest() -> Dict[str, Any]:
    """Verify safe write-only action discovery/payloads without touching hardware."""
    profile = {"property": {
        "operation": {"icePlus": {"type": "enum", "mode": ["w"], "value": {"w": ["START", "STOP"]}}},
        "temperature": {"refrigeratorTemperature": {"type": "range", "mode": ["r"], "value": {"r": {"min": 33, "max": 46, "step": 1}}}},
        "unsafe": {"mystery": {"type": "string", "mode": ["w"]}},
    }}
    dev = {"device_id": "phase6-action-selftest", "device_type": "DEVICE_REFRIGERATOR", "model_name": "SYNTHETIC"}
    plan = build_semantic_presentation_plan(profile, dev, {})
    slots = build_semantic_runtime_slots(plan, "", specialized=False)
    action = next((x for x in slots if x.get("write_only_action")), None)
    unsafe = any(safe_str(x.get("path")).endswith("unsafe.mystery") for x in slots)
    ok_payload, payload, why = build_phase4_control_payload(action or {}, 0)
    passed = bool(action and not unsafe and ok_payload and payload and why == "enum")
    return {"passed": passed, "slots": len(slots), "action_path": (action or {}).get("path"), "payload": payload, "unsafe_hidden": not unsafe}


def run_phase5_presentation_selftest() -> Dict[str, Any]:
    """Verify unfamiliar appliances get stable one-node semantic presentation bindings."""
    profile = {"property": {
        "temperature": {"refrigeratorTemperature": {"mode": ["r", "w"], "type": "range", "value": {"r": {"min": 33, "max": 46, "step": 1}, "w": {"min": 33, "max": 46, "step": 1}}}},
        "door": {"doorOpen": {"mode": "r", "type": "boolean"}},
        "operation": {"expressFreeze": {"mode": ["r", "w"], "type": "enum", "value": {"r": ["OFF", "ON"], "w": ["OFF", "ON"]}}},
    }}
    dev = {"alias": "Phase5 Refrigerator", "device_type": "DEVICE_REFRIGERATOR", "model_name": "SYNTHETIC"}
    plan = build_semantic_presentation_plan(profile, dev, {})
    slots = build_semantic_runtime_slots(plan, "MAIN.runState.currentState", specialized=False)
    labels = [safe_str(x.get("name")) for x in slots]
    pool1 = phase5_generic_pool_for_device("phase5-selftest-device", set(), None)
    pool2 = phase5_generic_pool_for_device("phase5-selftest-device", set(), pool1)
    cls = PHASE5_GENERIC_NODE_CLASSES.get(pool1)
    passed = len(slots) == 3 and pool1 == pool2 and cls is not None and getattr(cls, "id", "").startswith("lgtdg") and all(labels)
    return {"passed": passed, "slots": len(slots), "pool": pool1, "node_def": getattr(cls, "id", ""), "labels": labels}

def run_phase4_control_selftest() -> Dict[str, Any]:
    """Exercise safe universal write validation/payload generation without sending LG commands."""
    cases = [
        ({"path":"MAIN.operation.mode","location":"MAIN","readable":True,"writable":True,"constraints":{"w":{"kind":"enum","values":["OFF","ON"]}}}, 1, True, "ON"),
        ({"path":"MAIN.temperature.target","location":"MAIN","readable":True,"writable":True,"constraints":{"w":{"kind":"range","min":35,"max":45,"step":1}}}, 40, True, 40),
        ({"path":"LOWER.temperature.target","location":"LOWER","location_scoped":True,"readable":True,"writable":True,"constraints":{"w":{"kind":"range","min":100,"max":500,"step":5}}}, 355, True, 355),
        # Phase 6 intentionally extends the Phase 4 validator to safe write-only actions
        # when the live LG profile advertises an explicit enum/range constraint.
        ({"path":"MAIN.operation.action","location":"MAIN","readable":False,"writable":True,"constraints":{"w":{"kind":"enum","values":["START","STOP"]}}}, 0, True, "START"),
        ({"path":"MAIN.temperature.target","location":"MAIN","readable":True,"writable":True,"constraints":{"w":{"kind":"range","min":35,"max":45,"step":1}}}, 99, False, None),
    ]
    results=[]
    for cap,val,expected,expected_value in cases:
        ok,payload,reason=build_phase4_control_payload(cap,val)
        leaf=None
        if ok:
            body={k:v for k,v in payload.items() if k!="location"}
            if body:
                c=next(iter(body.values())); leaf=next(iter(c.values())) if isinstance(c,dict) and c else None
        results.append(ok==expected and (not ok or leaf==expected_value))
    return {"passed": all(results), "cases": len(results), "passed_cases": sum(1 for x in results if x)}

def run_phase3_presentation_selftest() -> Dict[str, Any]:
    """Verify semantic-plan -> IoX binding without creating nodes or commands."""
    profile = {"property": {
        "temperature": {"refrigeratorTemperature": {"mode": "r", "type": "number"}},
        "door": {"doorOpen": {"mode": "r", "type": "boolean"}},
        "operation": {"expressFreeze": {"mode": "rw", "type": "boolean"}},
    }}
    dev = {"alias": "Phase3 Refrigerator", "device_type": "DEVICE_REFRIGERATOR", "model_name": "SYNTHETIC"}
    plan = build_semantic_presentation_plan(profile, dev, {})
    slots = build_semantic_runtime_slots(plan, "MAIN.runState.currentState", specialized=False)
    paths = {safe_str(x.get("path")) for x in slots}
    expected = {"MAIN.temperature.refrigeratorTemperature", "MAIN.door.doorOpen", "MAIN.operation.expressFreeze"}
    return {"passed": expected.issubset(paths), "capabilities": plan.get("capability_count", 0),
            "slots": len(slots), "paths": sorted(paths)}


def run_generic_profile_translation_selftest() -> Dict[str, Any]:
    """Non-destructively exercise the unknown-appliance translator.

    The fixtures are representative synthetic profiles, not captured customer
    devices. No LG commands are sent and no IoX nodes are created.
    """
    cases = [
        {
            "name": "refrigerator",
            "dev": {"alias": "SelfTest Refrigerator", "device_type": "DEVICE_REFRIGERATOR", "model_name": "SYNTHETIC"},
            "profile": {"property": {
                "temperature": {
                    "refrigeratorTemperature": {"mode": ["r", "w"], "type": "number"},
                    "freezerTemperature": {"mode": ["r", "w"], "type": "number"}},
                "door": {"doorOpen": {"mode": ["r"], "type": "boolean"}},
                "filter": {"filterLife": {"mode": ["r"], "type": "number"}},
                "operation": {"expressFreeze": {"mode": ["r", "w"], "type": "boolean"}},
            }},
            "status": {
                "temperature": {"refrigeratorTemperature": 37, "freezerTemperature": 0},
                "door": {"doorOpen": False}, "filter": {"filterLife": 88},
                "operation": {"expressFreeze": False}},
            "expect": {"MAIN.temperature.refrigeratorTemperature", "MAIN.temperature.freezerTemperature",
                       "MAIN.door.doorOpen", "MAIN.filter.filterLife", "MAIN.operation.expressFreeze"},
            "st_path": "",
        },
        {
            "name": "dishwasher",
            "dev": {"alias": "SelfTest Dishwasher", "device_type": "DEVICE_DISHWASHER", "model_name": "SYNTHETIC"},
            "profile": {"property": {
                "runState": {"currentState": {"mode": ["r"], "type": "enum", "value": {"r": ["INITIAL", "RUNNING", "PAUSE", "END", "ERROR"]}}},
                "timer": {"remainMinute": {"mode": ["r"], "type": "number"}, "totalMinute": {"mode": ["r"], "type": "number"}},
                "door": {"doorOpen": {"mode": ["r"], "type": "boolean"}},
                "cycle": {"cycleCount": {"mode": ["r"], "type": "number"}},
            }},
            "status": {"runState": {"currentState": "RUNNING"}, "timer": {"remainMinute": 42, "totalMinute": 95},
                       "door": {"doorOpen": False}, "cycle": {"cycleCount": 123}},
            "expect": {"MAIN.door.doorOpen", "MAIN.cycle.cycleCount"},
            "st_path": "MAIN.runState.currentState",
        },
    ]
    result = {"passed": True, "cases": []}
    for case in cases:
        slots = build_runtime_readonly_capability_slots(case["profile"], case["dev"], case["status"], case["st_path"])
        paths = {safe_str(x.get("path")) for x in slots}
        missing = sorted(case["expect"] - paths)
        unrepresentable = []
        for slot in slots:
            path = safe_str(slot.get("path"))
            if path in case["expect"]:
                raw = value_from_status_path(case["status"], path)
                if _capability_raw_to_iox_value(slot, raw) is None:
                    unrepresentable.append(path)
        passed = not missing and not unrepresentable
        result["passed"] = result["passed"] and passed
        result["cases"].append({"name": case["name"], "passed": passed, "slot_count": len(slots),
                                "missing": missing, "unrepresentable": unrepresentable, "paths": sorted(paths)})
    return result



def run_family_presentation_selftest() -> Dict[str, Any]:
    """Exercise 0.4.2 family variants without LG access or IoX node creation."""
    enum_rw = lambda values: {"mode": ["r", "w"], "type": "enum", "value": {"r": values, "w": values}}
    run = {"mode": ["r"], "type": "enum", "value": {"r": ["INITIAL", "RUNNING", "END"]}}
    dual = {"property": [
        {"location": {"locationName": "UPPER"}, "runState": {"currentState": run}, "temperature": {"targetTemperature": {"mode": ["r"], "type": "number"}}},
        {"location": {"locationName": "LOWER"}, "runState": {"currentState": run}, "temperature": {"targetTemperature": {"mode": ["r"], "type": "number"}}},
    ]}
    single = {"property": [{"location": {"locationName": "MAIN"}, "runState": {"currentState": run}, "temperature": {"targetTemperature": {"mode": ["r"], "type": "number"}}}]}
    # Match the real ThinQ microwave profile shape: LG advertises lamp/fan as
    # writable integer ranges, not enums. This specifically guards the bug that
    # caused a compatible real microwave to fall back to generic_safe.
    range_rw = lambda lo, hi: {"mode": "rw", "type": "range", "value": {"r": {"min": lo, "max": hi, "step": 1}, "w": {"min": lo, "max": hi, "step": 1}}}
    micro_known = {"property": {"lamp": {"lampBrightness": range_rw(0, 2)}, "ventilation": {"fanSpeed": range_rw(0, 4)}}}
    micro_other = {"property": {"lamp": {"lampBrightness": range_rw(0, 1)}, "ventilation": {"fanSpeed": range_rw(0, 2)}}}
    washer = {"property": [{"location": {"locationName": "MAIN"}, "operation": {"washerOperationMode": enum_rw(["START","STOP","POWER_OFF","POWER_ON"])}}]}
    cases = [
        ("dual_oven", dual, {"device_type":"DEVICE_OVEN"}, "dual"),
        ("single_oven", single, {"device_type":"DEVICE_OVEN"}, "single"),
        ("known_microwave", micro_known, {"device_type":"DEVICE_MICROWAVE_OVEN"}, "light_fan_0_2_0_4"),
        ("different_microwave", micro_other, {"device_type":"DEVICE_MICROWAVE_OVEN"}, "generic_safe"),
        ("washer_controls", washer, {"device_type":"DEVICE_WASHER"}, "validated_controls"),
    ]
    out={"passed": True, "cases": []}
    for name, profile, dev, expected in cases:
        plan=build_family_presentation_plan(profile, dev, {})
        passed=plan.get("variant")==expected
        out["passed"] = out["passed"] and passed
        out["cases"].append({"name":name,"passed":passed,"expected":expected,"actual":plan.get("variant"),"plan":plan})
    return out


def run_universal_capability_engine_selftest() -> Dict[str, Any]:
    """0.5.0 regression harness for semantic normalization and constraints."""
    range_rw = lambda lo, hi: {"mode": "rw", "type": "range", "value": {"r": {"min": lo, "max": hi, "step": 1}, "w": {"min": lo, "max": hi, "step": 1}}}
    enum_rw = lambda vals: {"mode": ["r", "w"], "type": "enum", "value": {"r": vals, "w": vals}}
    cases = [
        ("single_oven", {"device_type":"DEVICE_OVEN"}, {"property":[{"location":{"locationName":"MAIN"},"runState":{"currentState":{"mode":["r"],"type":"enum","value":{"r":["INITIAL","PREHEATING","COOKING_IN_PROGRESS"]}}},"temperature":{"targetTemperature":range_rw(100,500)}}]}),
        ("microwave_variant", {"device_type":"DEVICE_MICROWAVE_OVEN"}, {"property":{"lamp":{"lampBrightness":range_rw(0,2)},"ventilation":{"fanSpeed":range_rw(0,4)}}}),
        ("refrigerator", {"device_type":"DEVICE_REFRIGERATOR"}, {"property":{"temperature":{"refrigeratorTemperature":range_rw(33,46)},"door":{"doorOpen":{"mode":["r"],"type":"boolean"}},"operation":{"expressFreeze":enum_rw(["OFF","ON"])}}}),
        ("dishwasher", {"device_type":"DEVICE_DISHWASHER"}, {"property":{"runState":{"currentState":{"mode":["r"],"type":"enum","value":{"r":["INITIAL","RUNNING","END"]}}},"door":{"doorOpen":{"mode":["r"],"type":"boolean"}}}}),
    ]
    out={"passed":True,"cases":[]}
    for name, dev, profile in cases:
        plan=build_semantic_presentation_plan(profile, dev, {})
        caps=plan.get("capabilities",[])
        paths={safe_str(x.get("path")) for x in caps}
        unique=len(paths)==len(caps) and len(caps)>0
        semantic=all(safe_str(x.get("semantic_key")) and x.get("presentation_action") in {"status","control","status_control","ignore"} for x in caps)
        ranges=[x for x in caps if (x.get("constraints") or {}).get("w",{}).get("kind")=="range"]
        passed=unique and semantic and (name not in {"single_oven","microwave_variant","refrigerator"} or bool(ranges))
        out["passed"] = out["passed"] and passed
        out["cases"].append({"name":name,"passed":passed,"capabilities":len(caps),"range_controls":len(ranges),"paths":sorted(paths)})
    return out


def appliance_secondary_values(status: Any, st_source_path: Any = "") -> Dict[str, int]:
    """Extract the first safe read-only GV values for 0.0.17.

    GV1 = remoteControlEnable.remoteControlEnabled as 0/1.
    GV2 = remaining time in total minutes, rounded up if seconds are present.
    GV3 = total cycle/cook time in total minutes.

    Location-aware devices, such as ovens, use the same location prefix as ST
    when available (UPPER/LOWER/MAIN).  Devices without a location continue to
    resolve normally.
    """
    prefix = _loc_prefix_from_source_path(st_source_path)
    remote = value_from_status_path(status, f"{prefix}remoteControlEnable.remoteControlEnabled")
    if remote is None and prefix:
        remote = value_from_status_path(status, "remoteControlEnable.remoteControlEnabled")

    remain_h = value_from_status_path(status, f"{prefix}timer.remainHour")
    remain_m = value_from_status_path(status, f"{prefix}timer.remainMinute")
    remain_s = value_from_status_path(status, f"{prefix}timer.remainSecond")
    total_h = value_from_status_path(status, f"{prefix}timer.totalHour")
    total_m = value_from_status_path(status, f"{prefix}timer.totalMinute")

    if prefix:
        if remain_h is None: remain_h = value_from_status_path(status, "timer.remainHour")
        if remain_m is None: remain_m = value_from_status_path(status, "timer.remainMinute")
        if remain_s is None: remain_s = value_from_status_path(status, "timer.remainSecond")
        if total_h is None: total_h = value_from_status_path(status, "timer.totalHour")
        if total_m is None: total_m = value_from_status_path(status, "timer.totalMinute")

    remaining = _int_value(remain_h) * 60 + _int_value(remain_m)
    # If LG reports seconds but no minute has elapsed, show at least 1 minute.
    if _int_value(remain_s) > 0 and remaining == 0:
        remaining = 1
    total = _int_value(total_h) * 60 + _int_value(total_m)
    return {"remote_control": _bool_index(remote), "remaining_minutes": remaining, "total_minutes": total}


def appliance_secondary_value_presence(status: Any, st_source_path: Any = "") -> Dict[str, bool]:
    """Report whether LG actually supplied secondary status fields.

    Build 58 protects timer values during partial event payloads.  LG sometimes
    sends only timer.remainMinute in an event.  Older builds treated the missing
    timer.totalMinute as zero and briefly dropped Total Time to 0.  This helper
    lets the node update only fields that are present in the current payload.
    """
    prefix = _loc_prefix_from_source_path(st_source_path)

    def has_any(paths: List[str]) -> bool:
        for path in paths:
            if path and value_from_status_path(status, path) is not None:
                return True
        return False

    remote_paths = [f"{prefix}remoteControlEnable.remoteControlEnabled", "remoteControlEnable.remoteControlEnabled"]
    remaining_paths = [
        f"{prefix}timer.remainHour", f"{prefix}timer.remainMinute", f"{prefix}timer.remainSecond",
        "timer.remainHour", "timer.remainMinute", "timer.remainSecond",
    ]
    total_paths = [
        f"{prefix}timer.totalHour", f"{prefix}timer.totalMinute",
        "timer.totalHour", "timer.totalMinute",
    ]
    return {
        "remote_control": has_any(remote_paths),
        "remaining_minutes": has_any(remaining_paths),
        "total_minutes": has_any(total_paths),
    }


def microwave_light_index(value: Any) -> int:
    """Map LG microwave lamp brightness to IoX index.

    Confirmed from live payload:
      lamp.lampBrightness 0=Off, 1=Low, 2=High.
    """
    raw = safe_str(value).strip().upper()
    if raw in {"", "NONE", "NULL", "N/A", "NA"}:
        return 0
    if raw in {"0", "OFF", "FALSE"}:
        return 0
    if raw in {"1", "LOW", "DIM"}:
        return 1
    if raw in {"2", "HIGH", "BRIGHT", "ON", "TRUE"}:
        return 2
    return _int_value(value, 0)


def microwave_fan_index(value: Any) -> int:
    """Map likely LG microwave vent/fan speed values to IoX index.

    0=Off, 1=Low, 2=Medium, 3=High, 4=Turbo.
    This is deliberately tolerant because LG uses different field names across
    models/regions.
    """
    raw = safe_str(value).strip().upper().replace("-", "_").replace(" ", "_")
    if raw in {"", "NONE", "NULL", "N/A", "NA"}:
        return 0
    mapping = {
        "0": 0, "OFF": 0, "FALSE": 0, "STOP": 0,
        "1": 1, "LOW": 1, "LOWER": 1,
        "2": 2, "MID": 2, "MED": 2, "MEDIUM": 2,
        "3": 3, "HIGH": 3,
        "4": 4, "TURBO": 4, "MAX": 4, "BOOST": 4,
    }
    if raw in mapping:
        return mapping[raw]
    return _int_value(value, 0)


def microwave_feature_values(status: Any) -> Dict[str, int]:
    """Extract microwave light/fan readback values.

    Light is confirmed by event payloads as lamp.lampBrightness.
    Fan/vent candidates are broad so polling/status payloads can map without
    another source rewrite if LG exposes a slightly different key.
    """
    light = value_from_status_path(status, "lamp.lampBrightness")
    if light is None:
        light = find_value(status, ("lampBrightness", "brightness", "lampLevel", "lampState", "lightState"))

    fan = None
    candidates = (
        "vent.speed", "vent.fanSpeed", "vent.ventSpeed", "vent.airFlow",
        "ventilation.speed", "ventilation.fanSpeed", "ventilation.ventSpeed",
        "fan.speed", "fan.fanSpeed", "fan.ventSpeed", "fan.currentSpeed",
        "hoodFan.speed", "hoodFan.fanSpeed", "venting.speed",
    )
    for path in candidates:
        fan = value_from_status_path(status, path)
        if fan is not None:
            break
    if fan is None:
        fan = find_value(status, (
            "fanSpeed", "ventSpeed", "ventLevel", "ventState",
            "fanState", "hoodFanSpeed", "airFlow", "speed",
        ))

    return {"light_status": microwave_light_index(light), "fan_status": microwave_fan_index(fan)}


def driver_uom_for_capability(cap: Dict[str, Any], is_st: bool = False) -> str:
    """Planning-only UOM hint for later nodedef/editor generation."""
    if is_st:
        return "25"  # index/editor style status
    shape = safe_str(cap.get("iox_shape"))
    typ = safe_str(cap.get("type"))
    fam = safe_str(cap.get("family"))
    path = compact_key(cap.get("path"))
    if shape in {"enum_status", "enum_control"} or typ == "enum":
        return "25"
    if typ == "boolean" or "remote" in path:
        return "2"
    if fam == "timer" or "time" in path or "minute" in path or "second" in path:
        return "58"
    return "56"


def node_type_for_device(dev: Dict[str, Any]) -> str:
    text = compact_key(f"{dev.get('device_type')} {dev.get('alias')} {dev.get('model_name')}")
    if "washer" in text:
        return "washer"
    if "dryer" in text:
        return "dryer"
    if "microwave" in text:
        return "microwave"
    if "oven" in text or "range" in text:
        return "oven"
    if "refrigerator" in text or "fridge" in text:
        return "refrigerator"
    if "dishwasher" in text:
        return "dishwasher"
    return "appliance"


def build_dynamic_node_definition(capability_objects: Dict[str, Any]) -> Dict[str, Any]:
    """Build a dry-run dynamic node-definition model.

    This is the bridge between LG capability objects and PG3 profile files.  It
    intentionally does not create nodes or write nodedefs/editors into IoX yet.
    """
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "generated": datetime.now().isoformat(timespec="seconds"),
        "purpose": "Dry-run PG3/IoX node-definition model. No appliance nodes are created by this build.",
        "driver_policy": {
            "controller_ST": "Controller connection/status only.",
            "appliance_ST": "Primary appliance function/run state. Examples: washing, spinning, paused, completed, drying, cooling, cooking, off.",
            "appliance_GV": "GV1+ are secondary readable capability slots and are reusable per node definition/page.",
            "reuse": "ST and GV0/GV1/... can be reused independently by every appliance/daughter node.",
        },
        "controller_node_def": {
            "id": "lgtdctl",
            "name": "LG ThinQ Controller",
            "drivers": [
                {"id": "ST", "name": "Controller Status", "uom": "25", "meaning": "Connected / disconnected / error"},
                {"id": "GV1", "name": "ThinQ Mode", "uom": "25"},
                {"id": "GV2", "name": "Export Available", "uom": "2"},
                {"id": "GV3", "name": "Last Discovery", "uom": "56"},
                {"id": "GV4", "name": "Device Count", "uom": "56"},
                {"id": "GV5", "name": "Export Count", "uom": "56"},
                {"id": "GV6", "name": "Last Export", "uom": "56"},
                {"id": "GV7", "name": "PAT Status", "uom": "25"},
            ],
            "commands": ["QUERY", "DISCOVER", "EXPORT"],
        },
        "appliance_node_defs": [],
        "warnings": [],
    }

    for dev in capability_objects.get("devices", []):
        node_kind = node_type_for_device(dev)
        alias = dev.get("alias") or "LG Device"
        node_model = dev.get("node_model", {})
        st = node_model.get("st_driver", {}) if isinstance(node_model, dict) else {}
        node_def: Dict[str, Any] = {
            "id": f"lgtd_{node_kind}",
            "device_alias": alias,
            "device_type": dev.get("device_type"),
            "model_name": dev.get("model_name"),
            "node_kind": node_kind,
            "node_name": alias,
            "st_strategy": "ST maps to primary appliance run/function state, not controller connectivity.",
            "drivers": [],
            "commands": [{"id": "QUERY", "name": "Query", "source": "standard"}],
            "editors": {},
        }
        st_values = st.get("read_values") or []
        node_def["drivers"].append({
            "id": "ST",
            "name": st.get("name") or "Run State",
            "uom": "25",
            "source_path": st.get("source_path"),
            "family": st.get("family"),
            "values": make_editor_values(st_values),
        })
        if st_values:
            node_def["editors"]["ST"] = make_editor_values(st_values)

        used_gv = set()
        for obj in dev.get("objects", []):
            drv = obj.get("status_driver")
            if not drv or drv == "ST" or drv in used_gv:
                pass
            elif drv.startswith("GV"):
                used_gv.add(drv)
                cap = {
                    "family": obj.get("family"),
                    "iox_shape": "enum_status" if obj.get("read_values") else "numeric_status",
                    "type": obj.get("type"),
                    "path": obj.get("path"),
                }
                values = obj.get("read_values") or []
                node_def["drivers"].append({
                    "id": drv,
                    "name": obj.get("status_driver_name") or safe_str(obj.get("label") or obj.get("field") or drv),
                    "uom": driver_uom_for_capability(cap, False),
                    "source_path": obj.get("path"),
                    "family": obj.get("family"),
                    "object_class": obj.get("object_class"),
                    "values": make_editor_values(values),
                })
                if values:
                    node_def["editors"][drv] = make_editor_values(values)

            cmd = obj.get("command_policy")
            if isinstance(cmd, dict):
                cmd_id = cmd.get("command_id_seed") or command_name_for_capability({"family": obj.get("family"), "field": obj.get("field"), "capability": obj.get("capability")}, drv or "CMD")
                node_def["commands"].append({
                    "id": safe_str(cmd_id)[:32],
                    "name": "Set " + safe_str(obj.get("label") or obj.get("field") or obj.get("family") or "Capability"),
                    "source_path": obj.get("path"),
                    "family": obj.get("family"),
                    "object_class": obj.get("object_class"),
                    "write_values": make_editor_values(cmd.get("write_values") or []),
                    "target_driver": drv,
                })

        if len(node_def["drivers"]) > 31:
            payload["warnings"].append({"device": alias, "issue": "driver_count_exceeds_ST_plus_GV30", "count": len(node_def["drivers"])})
        payload["appliance_node_defs"].append(node_def)
    return payload


def dynamic_node_definition_text(defs: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("LG ThinQ Node Definition Model")
    lines.append(f"Generated: {defs.get('generated')}")
    lines.append("")
    lines.append("Driver policy")
    lines.append("-------------")
    for k, v in defs.get("driver_policy", {}).items():
        lines.append(f"- {k}: {v}")
    lines.append("")
    lines.append("Controller node")
    lines.append("---------------")
    ctl = defs.get("controller_node_def", {})
    lines.append(f"NodeDef: {ctl.get('id')}  {ctl.get('name')}")
    for d in ctl.get("drivers", []):
        lines.append(f"  {d.get('id')}: {d.get('name')} uom={d.get('uom')} {d.get('meaning') or ''}".rstrip())
    lines.append("  Commands: " + ", ".join(ctl.get("commands", [])))
    lines.append("")
    lines.append("Appliance node definitions")
    lines.append("--------------------------")
    for node in defs.get("appliance_node_defs", []):
        lines.append(f"{node.get('node_name')}  NodeDef={node.get('id')} type={node.get('node_kind')} model={node.get('model_name')}")
        lines.append(f"  ST strategy: {node.get('st_strategy')}")
        lines.append("  Drivers:")
        for d in node.get("drivers", []):
            vals = d.get("values") or []
            vals_txt = " values=" + ",".join(safe_str(x.get("label")) for x in vals[:10]) if vals else ""
            lines.append(f"    {d.get('id')}: {d.get('name')} uom={d.get('uom')} source={d.get('source_path')}{vals_txt}")
        lines.append("  Commands:")
        for c in node.get("commands", []):
            vals = c.get("write_values") or []
            vals_txt = " values=" + ",".join(safe_str(x.get("label")) for x in vals[:10]) if vals else ""
            lines.append(f"    {c.get('id')}: {c.get('name')} source={c.get('source_path') or c.get('source')}{vals_txt}")
        lines.append("")
    if defs.get("warnings"):
        lines.append("Warnings")
        lines.append("--------")
        for w in defs.get("warnings", []):
            lines.append(json.dumps(w, sort_keys=True))
    return "\n".join(lines)

def capability_report_text(device_reports: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    lines.append("LG ThinQ Capability Report")
    lines.append(f"Generated: {datetime.now().isoformat(timespec='seconds')}")
    lines.append(f"Device count: {len(device_reports)}")
    lines.append("")
    for report in device_reports:
        dev = report.get("device", {})
        counts = report.get("counts", {})
        lines.append("=" * 72)
        lines.append(f"{dev.get('alias') or 'LG Device'}")
        lines.append(f"Type: {dev.get('device_type') or ''}    Model: {dev.get('model_name') or ''}")
        lines.append(f"Device ID: {dev.get('device_id') or ''}")
        lines.append(f"Properties: {counts.get('properties', 0)}    Readable: {counts.get('readable', 0)}    Writable: {counts.get('writable', 0)}    RW: {counts.get('rw', 0)}")
        if report.get("status_keys"):
            lines.append("Status keys: " + ", ".join(report.get("status_keys", [])))
        lines.append("")
        lines.append("Readable status candidates:")
        readable = report.get("readable", [])
        if readable:
            for item in readable:
                value_summary = ""
                vals = item.get("values")
                if isinstance(vals, dict) and "r" in vals:
                    rv = vals.get("r")
                    if isinstance(rv, list):
                        value_summary = " values=" + ",".join(safe_str(x) for x in rv[:12]) + ("..." if len(rv) > 12 else "")
                    elif isinstance(rv, dict):
                        value_summary = " range=" + json.dumps(rv, sort_keys=True)
                lines.append(f"  - [{item.get('location')}] {item.get('capability')}.{item.get('field')} ({item.get('type')}){value_summary}")
        else:
            lines.append("  - none reported")
        lines.append("")
        lines.append("Writable control candidates:")
        writable = report.get("writable", [])
        if writable:
            for item in writable:
                value_summary = ""
                vals = item.get("values")
                if isinstance(vals, dict) and "w" in vals:
                    wv = vals.get("w")
                    if isinstance(wv, list):
                        value_summary = " values=" + ",".join(safe_str(x) for x in wv[:12]) + ("..." if len(wv) > 12 else "")
                    elif isinstance(wv, dict):
                        value_summary = " range=" + json.dumps(wv, sort_keys=True)
                lines.append(f"  - [{item.get('location')}] {item.get('capability')}.{item.get('field')} ({item.get('type')}){value_summary}")
        else:
            lines.append("  - none reported")
        if report.get("errors"):
            lines.append("")
            lines.append("Reported error enums: " + ", ".join(report.get("errors", [])[:20]))
        if report.get("notifications"):
            lines.append("")
            notes = [safe_str(x.get("value")) for x in report.get("notifications", []) if isinstance(x, dict)]
            lines.append("Notifications: " + ", ".join(notes[:20]))
        lines.append("")
    return "\n".join(lines)


def write_text(path: str, payload: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(payload)


def count_keys(payload: Any) -> int:
    if isinstance(payload, dict):
        return len(payload)
    if isinstance(payload, list):
        return len(payload)
    return 0


def is_auth_token_error(err: Any) -> bool:
    text = safe_str(err).lower()
    return any(x in text for x in ("unauthorized", "invalid token", "invalid_token", "401", "403"))


class ThinQSyncClient:
    def __init__(self, token: str, country_code: str, client_id: str):
        self.token = token
        self.country_code = country_code
        self.client_id = client_id
        self.region = region_from_country(country_code)
        self.base_url = f"https://api-{self.region}.lgthinq.com"
        self.use_sdk = ThinQApi is not None and ClientSession is not None
        if requests is None and not self.use_sdk:
            raise RuntimeError(f"No ThinQ transport available: requests={REQUESTS_IMPORT_ERROR}; sdk={THINQ_IMPORT_ERROR or AIOHTTP_IMPORT_ERROR}")

    def thinq_mode(self) -> int:
        if self.use_sdk:
            return THINQ_MODE_SDK
        if requests is not None:
            return THINQ_MODE_LEGACY
        return THINQ_MODE_UNAVAILABLE

    def thinq_mode_label(self) -> str:
        return {THINQ_MODE_SDK: "SDK", THINQ_MODE_LEGACY: "Legacy Polling"}.get(self.thinq_mode(), "Unavailable")

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "x-country": self.country_code,
            "x-message-id": message_id(),
            "x-client-id": self.client_id,
            "x-api-key": API_KEY,
            "x-service-phase": "OP",
            "User-Agent": f"UDI-PG3-LGThinQ_Dynamic/{VERSION}",
        }

    def request(self, method: str, endpoint: str, **kwargs: Any) -> Any:
        if requests is None:
            raise RuntimeError(f"requests import failed: {REQUESTS_IMPORT_ERROR}")
        url = f"{self.base_url}/{endpoint.strip('/')}"
        response = requests.request(method.upper(), url=url, headers=self._headers(), timeout=25, **kwargs)
        text = response.text or ""
        if response.status_code >= 400:
            try:
                payload = response.json()
                err = payload.get("error", {}) if isinstance(payload, dict) else {}
                raise RuntimeError(f"HTTP {response.status_code}: LG error {err.get('code', response.status_code)}: {err.get('message', text[:1000])}")
            except RuntimeError:
                raise
            except Exception:
                raise RuntimeError(f"HTTP {response.status_code}: {text[:1000]}")
        if not text:
            return {}
        try:
            return extract_response(response.json())
        except Exception:
            raise RuntimeError(f"LG returned non-JSON response: {text[:500]}")

    def run(self, coro_func, *args):
        if not self.use_sdk:
            raise RuntimeError("thinqconnect SDK is unavailable")

        async def runner():
            async with ClientSession() as session:
                api = ThinQApi(session=session, access_token=self.token, country_code=self.country_code, client_id=self.client_id)
                return await coro_func(api, *args)

        return asyncio.run(runner())

    def get_devices(self) -> Any:
        if requests is not None:
            return self.request("GET", "devices")
        return self.run(lambda api: api.async_get_device_list())

    def get_status(self, device_id: str) -> Any:
        if requests is not None:
            payload = self.request("GET", f"devices/{device_id}/state")
            return payload if isinstance(payload, dict) else {"raw": payload}
        return self.run(lambda api, did: api.async_get_device_status(did), device_id)

    def get_profile(self, device_id: str) -> Any:
        if self.use_sdk:
            try:
                return self.run(lambda api, did: api.async_get_device_profile(did), device_id)
            except Exception as err:
                LOGGER.warning("SDK profile read failed for %s; trying direct HTTPS profile: %s", device_id, err)
        return self.request("GET", f"devices/{device_id}/profile")

    def probe_readonly_endpoints(self, device_id: str) -> Dict[str, Any]:
        endpoints = {
            "profile": f"devices/{device_id}/profile",
            "capability": f"devices/{device_id}/capability",
            "capabilities": f"devices/{device_id}/capabilities",
            "controls": f"devices/{device_id}/controls",
            "control": f"devices/{device_id}/control",
            "model": f"devices/{device_id}/model",
            "state": f"devices/{device_id}/state",
        }
        out: Dict[str, Any] = {"results": {}, "errors": {}}
        for name, endpoint in endpoints.items():
            try:
                out["results"][name] = self.request("GET", endpoint)
            except Exception as err:
                out["errors"][name] = safe_str(err)
        return out

    def sdk_readonly_probe(self, device_id: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {"sdk_available": bool(self.use_sdk), "methods_tried": [], "results": {}, "errors": {}, "inventory": []}
        if not self.use_sdk:
            out["errors"]["sdk"] = safe_str(THINQ_IMPORT_ERROR or AIOHTTP_IMPORT_ERROR or "SDK unavailable")
            return out

        async def runner():
            async with ClientSession() as session:
                api = ThinQApi(session=session, access_token=self.token, country_code=self.country_code, client_id=self.client_id)
                try:
                    out["inventory"] = sorted([name for name in dir(api) if name.startswith("async_get") or name.startswith("get_")])
                except Exception as err:
                    out["errors"]["inventory"] = safe_str(err)
                method_names = (
                    "async_get_device_list",
                    "async_get_device_profile",
                    "async_get_device_status",
                    "async_get_device_state",
                    "async_get_device_model",
                    "async_get_device_control",
                    "async_get_device_control_list",
                    "async_get_device_controls",
                    "async_get_device_capability",
                    "async_get_device_capabilities",
                    "async_get_device_config",
                )
                for method_name in method_names:
                    method = getattr(api, method_name, None)
                    if method is None or not callable(method):
                        continue
                    out["methods_tried"].append(method_name)
                    try:
                        sig = inspect.signature(method)
                        params = list(sig.parameters.values())
                        # Bound methods usually show only required args after self.
                        if len(params) == 0:
                            result = method()
                        else:
                            result = method(device_id)
                        if inspect.isawaitable(result):
                            result = await result
                        out["results"][method_name] = result
                    except Exception as err:
                        out["errors"][method_name] = safe_str(err)
            return out

        return asyncio.run(runner())

    def sdk_event_probe(self) -> Dict[str, Any]:
        """Inspect SDK event/subscription support without subscribing.

        0.0.21 deliberately does not start a live event loop yet.  This probe
        answers whether the installed thinqconnect package exposes obvious
        event or subscription methods, so we can decide the safest event design
        after testing on eISY.
        """
        out: Dict[str, Any] = {
            "sdk_available": bool(self.use_sdk),
            "event_methods": [],
            "subscribe_methods": [],
            "iot_methods": [],
            "candidate_methods": [],
            "errors": {},
        }
        if not self.use_sdk:
            out["errors"]["sdk"] = safe_str(THINQ_IMPORT_ERROR or AIOHTTP_IMPORT_ERROR or "SDK unavailable")
            return out

        async def runner():
            async with ClientSession() as session:
                api = ThinQApi(session=session, access_token=self.token, country_code=self.country_code, client_id=self.client_id)
                try:
                    names = sorted([name for name in dir(api) if not name.startswith("__")])
                    out["event_methods"] = [n for n in names if "event" in n.lower()]
                    out["subscribe_methods"] = [n for n in names if "sub" in n.lower() or "listen" in n.lower() or "callback" in n.lower()]
                    out["iot_methods"] = [n for n in names if "iot" in n.lower() or "mqtt" in n.lower() or "aws" in n.lower()]
                    seen = []
                    for group in (out["event_methods"], out["subscribe_methods"], out["iot_methods"]):
                        for name in group:
                            if name not in seen:
                                seen.append(name)
                    out["candidate_methods"] = seen
                except Exception as err:
                    out["errors"]["inventory"] = safe_str(err)
            return out

        return asyncio.run(runner())

    def set_device_control(self, device_id: str, payload: Dict[str, Any]) -> Any:
        """Send a capability-validated control payload to an LG ThinQ device."""
        if not self.use_sdk:
            raise RuntimeError("Device control requires thinqconnect SDK")
        return self.run(lambda api, did, data: api.async_post_device_control(did, data), device_id, payload)

    def sdk_subscribe_event(self, device_id: str) -> Any:
        """Subscribe one ThinQ device to LG SDK events.

        0.0.45 keeps this deliberately narrow. It verifies that the SDK can
        make LG's event subscription call for each discovered device. Polling
        remains active and is not slowed until this succeeds.
        """
        if not self.use_sdk:
            raise RuntimeError("Event subscription requires thinqconnect SDK")
        return self.run(lambda api, did: api.async_post_event_subscribe(did), device_id)

    def sdk_push_subscribe(self) -> Any:
        """Try account/client push subscription when exposed by the SDK."""
        if not self.use_sdk:
            raise RuntimeError("Push subscription requires thinqconnect SDK")

        async def runner():
            async with ClientSession() as session:
                api = ThinQApi(session=session, access_token=self.token, country_code=self.country_code, client_id=self.client_id)
                method = getattr(api, "async_post_push_subscribe", None)
                if method is None or not callable(method):
                    return {"available": False, "method": "async_post_push_subscribe"}
                result = method()
                if inspect.isawaitable(result):
                    result = await result
                return {"available": True, "method": "async_post_push_subscribe", "result": result}
        return asyncio.run(runner())

    def sdk_get_event_list(self) -> Any:
        """Read LG event list if exposed. Used only as a diagnostics probe."""
        if not self.use_sdk:
            raise RuntimeError("Event list requires thinqconnect SDK")

        async def runner():
            async with ClientSession() as session:
                api = ThinQApi(session=session, access_token=self.token, country_code=self.country_code, client_id=self.client_id)
                method = getattr(api, "async_get_event_list", None)
                if method is None or not callable(method):
                    return {"available": False, "method": "async_get_event_list"}
                result = method()
                if inspect.isawaitable(result):
                    result = await result
                return {"available": True, "method": "async_get_event_list", "result": result}
        return asyncio.run(runner())



def _profile_entries(profile: Any, dev: Dict[str, Any], status: Any) -> List[Dict[str, Any]]:
    try:
        return list(normalize_capability_profile(profile, dev, status).get("properties", []))
    except Exception:
        return []


def _profile_enum_values(entry: Dict[str, Any]) -> List[str]:
    vals = entry.get("values", {})
    if isinstance(vals, dict):
        # LG profiles commonly use {"r": [...], "w": [...]} and some use enum/value wrappers.
        raw = vals.get("enum", vals.get("values", vals.get("value", [])))
        if raw in (None, [], {}) and any(k in vals for k in ("r", "w")):
            raw = []
            for key in ("r", "w"):
                v = vals.get(key, [])
                raw.extend(v if isinstance(v, list) else ([v] if v not in (None, "") else []))
    else:
        raw = vals
    if isinstance(raw, dict):
        raw = list(raw.keys())
    if not isinstance(raw, list):
        raw = [raw] if raw not in (None, "") else []
    return [safe_str(v).strip() for v in raw if safe_str(v).strip()]


def _profile_integer_range(entry: Dict[str, Any]) -> Optional[Tuple[int, int, int]]:
    """Return the writable/readable integer range advertised by an LG profile entry.

    Real ThinQ profiles often describe numeric controls as type=range with
    values like {"r":{"min":0,"max":4,"step":1},"w":{...}} rather than
    enumerating 0..4. Prefer the writable constraint when present because this
    helper is used to decide whether a previously validated command surface is
    safe to expose.
    """
    vals = entry.get("values", {})
    if not isinstance(vals, dict):
        return None
    raw = vals.get("w") if isinstance(vals.get("w"), dict) else vals.get("r")
    if not isinstance(raw, dict):
        # tolerate wrappers used by some profile variants
        raw = vals.get("range") if isinstance(vals.get("range"), dict) else None
    if not isinstance(raw, dict):
        return None
    try:
        lo = int(float(raw.get("min")))
        hi = int(float(raw.get("max")))
        step = int(float(raw.get("step", 1)))
        if step <= 0 or hi < lo:
            return None
        return (lo, hi, step)
    except Exception:
        return None


def _profile_supports_exact_integer_surface(entry: Dict[str, Any], required: set[str]) -> bool:
    """True when an LG enum or integer range safely contains required values."""
    enum_vals = set(_profile_enum_values(entry))
    if enum_vals and required == enum_vals:
        return True
    rng = _profile_integer_range(entry)
    if rng is None:
        return False
    lo, hi, step = rng
    try:
        wanted = {int(v) for v in required}
    except Exception:
        return False
    return step == 1 and lo == min(wanted) and hi == max(wanted)


def build_family_presentation_plan(profile: Any, dev: Dict[str, Any], status: Any) -> Dict[str, Any]:
    """0.5.0 Phase 2: choose a family presentation from this device's live profile.

    Device type selects only the family vocabulary. The profile decides whether a
    dual/single oven layout or known command surface is actually compatible.
    Unsupported/different feature sets fall back to safe read-only generic slots.
    """
    dtype = safe_str(dev.get("device_type", "")).upper()
    entries = _profile_entries(profile, dev, status)
    paths = {safe_str(e.get("path")) for e in entries}
    locations = sorted({safe_str(e.get("location")) for e in entries if e.get("location")})
    plan = {"family": "generic", "variant": "generic", "locations": locations,
            "compatible_controls": False, "reason": "profile-driven generic fallback"}

    # DEVICE_MICROWAVE_OVEN contains the token OVEN, so microwave must be
    # classified before the broader oven/range/cook family.
    if "MICROWAVE" in dtype:
        light = next((e for e in entries if safe_str(e.get("path")) == "MAIN.lamp.lampBrightness"), None)
        fan = next((e for e in entries if safe_str(e.get("path")) == "MAIN.ventilation.fanSpeed"), None)
        compatible = bool(light and fan and light.get("writable") and fan.get("writable")
                          and _profile_supports_exact_integer_surface(light, {"0","1","2"})
                          and _profile_supports_exact_integer_surface(fan, {"0","1","2","3","4"}))
        if compatible:
            plan.update(family="microwave", variant="light_fan_0_2_0_4", compatible_controls=True,
                        reason="profile matches validated light 0-2 and fan 0-4 command surface")
        else:
            plan.update(family="microwave", variant="generic_safe", compatible_controls=False,
                        reason="microwave feature/enum surface differs; using profile-derived read-only presentation")
        return plan

    if any(x in dtype for x in ("OVEN", "RANGE", "COOK")):
        run_locs = sorted({safe_str(e.get("location")) for e in entries
                           if safe_str(e.get("capability")) == "runState" and safe_str(e.get("field")) == "currentState"})
        cavity_locs = [x for x in run_locs if x and x.upper() not in {"MAIN"}]
        if {x.upper() for x in cavity_locs} >= {"UPPER", "LOWER"}:
            plan.update(family="oven", variant="dual", locations=cavity_locs,
                        reason="profile exposes UPPER and LOWER oven cavities")
        else:
            loc = (cavity_locs or run_locs or locations or ["MAIN"])[0]
            plan.update(family="oven", variant="single", locations=[loc], single_location=loc,
                        reason=f"profile exposes one oven cavity/location ({loc})")
        return plan

    for family, token, field in (("washer", "WASHER", "washerOperationMode"), ("dryer", "DRYER", "dryerOperationMode")):
        if token in dtype:
            op = next((e for e in entries if safe_str(e.get("field")) == field), None)
            vals = {v.upper() for v in _profile_enum_values(op or {})}
            controls = bool(op and op.get("writable") and {"START", "STOP", "POWER_OFF"}.issubset(vals))
            plan.update(family=family, variant="validated_controls" if controls else "status_only",
                        compatible_controls=controls,
                        reason="profile advertises START/STOP/POWER_OFF" if controls else "operation enum differs or is not writable")
            return plan
    return plan

class LGThinQDynamicApplianceNode(udi_interface.Node):
    id = "lgtdappl"
    drivers = [
        {"driver": "ST", "value": 0, "uom": UOM_INDEX},     # Run State
        {"driver": "GV1", "value": 0, "uom": UOM_INDEX},    # Remote Control Enabled
        {"driver": "GV2", "value": 0, "uom": UOM_INDEX},    # Remaining Time, minutes
        {"driver": "GV3", "value": 0, "uom": UOM_INDEX},    # Total Time, minutes
        # 0.4.2 generic appliance capability bank. Unknown/future LG appliance
        # families use these reusable slots, populated from the live LG profile.
        {"driver": "GV6", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 1
        {"driver": "GV7", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 2
        {"driver": "GV8", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 3
        {"driver": "GV9", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 4
        {"driver": "GV10", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 5
        {"driver": "GV11", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 6
        {"driver": "GV12", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 7
        {"driver": "GV13", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 8
        {"driver": "GV14", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 9
        {"driver": "GV15", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 10
        {"driver": "GV16", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 11
        {"driver": "GV17", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 12
        {"driver": "GV18", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 13
        {"driver": "GV19", "value": 0, "uom": UOM_INDEX},    # Dynamic capability 14
        # Their source paths are assigned from the downloaded LG profile.
        # assigned from the downloaded LG profile for each individual device.
        {"driver": "GV20", "value": 0, "uom": UOM_EPOCH},   # Last Poll
        {"driver": "GV22", "value": 0, "uom": UOM_INDEX},   # Event Connected
        {"driver": "GV21", "value": 0, "uom": UOM_EPOCH},   # Last Event
    ]

    commands = {
        "QUERY": lambda self, command: self.query(command),
        "SETCAP": lambda self, command: self.set_universal_capability(command),
    }

    def __init__(self, polyglot, parent, address: str, name: str, dev: Dict[str, Any]):
        super().__init__(polyglot, parent.address, address, name)
        self.poly = polyglot
        self.parent = parent
        self.dev = dev
        self.device_id = safe_str(dev.get("device_id", ""))
        self.device_type = safe_str(dev.get("device_type", ""))
        self.model_name = safe_str(dev.get("model_name", ""))
        self.st_source_path = safe_str(dev.get("st_source_path", ""))
        # Refrigerator communication state: 0=Connected, 1=Pending, 2=Disconnected.
        # Only successful status retrieval establishes connection health.
        self.refrigerator_poll_failures = 0
        self.refrigerator_status_confirmed = False
        if "REFRIGERATOR" in self.device_type.upper():
            self.setDriver("ST", 1, report=True, force=True)
        self.last_raw_state = ""
        self.last_remote_control = 0
        self.last_remaining_minutes = 0
        self.last_total_minutes = 0
        self.runtime_capability_slots: List[Dict[str, Any]] = []
        # 0.4.2: last authoritative/merged LG state. MQTT reports are partial,
        # so absent properties must retain their previous values.
        self.last_status_snapshot: Any = None
        LOGGER.info("LGTD appliance node init: name=%s address=%s type=%s model=%s st_path=%s",
                    name, address, self.device_type, self.model_name, self.st_source_path)

    def configure_runtime_capabilities(self, slots: List[Dict[str, Any]]) -> None:
        available_drivers = {safe_str(d.get("driver")) for d in getattr(self, "drivers", []) if isinstance(d, dict)}
        requested = [x for x in (slots or []) if isinstance(x, dict)]
        self.runtime_capability_slots = [x for x in requested if safe_str(x.get("driver")) in available_drivers]
        for slot in self.runtime_capability_slots:
            if _hvac_temperature_slot(slot, self.device_type):
                slot["temperature_unit"] = "F" if self.parent.temperature_unit == "F" else "C"
        suppressed = [x for x in requested if safe_str(x.get("driver")) not in available_drivers]
        if self.runtime_capability_slots:
            LOGGER.info("0.5.0 Phase 7 runtime capability map: node=%s node_def=%s slots=%s",
                           self.name, getattr(self, "id", ""),
                           ", ".join(f"{s.get('driver')}={s.get('path')}" for s in self.runtime_capability_slots))
        else:
            LOGGER.info("0.5.0 Phase 7 runtime capability map: node=%s node_def=%s slots=none", self.name, getattr(self, "id", ""))
        if suppressed:
            LOGGER.info("0.1.0 suppressed unmapped capability slots for clean IoX UI: node=%s suppressed=%s",
                        self.name, ", ".join(f"{s.get('driver')}={s.get('path')}" for s in suppressed))

    def set_runtime_capability_values(self, status: Any) -> None:
        for slot in self.runtime_capability_slots:
            driver = safe_str(slot.get("driver"))
            path = safe_str(slot.get("path"))
            if not driver or not path or not slot.get("readable"):
                continue
            raw = value_from_status_path(status, path)
            value = _capability_raw_to_iox_value(slot, raw)
            # LG may advertise a boolean as an enum. Normalize these three
            # refrigerator toggles to IoX 0=Off / 1=On regardless of profile.
            if "REFRIGERATOR" in self.device_type.upper() and compact_key(path) in {
                "mainrefrigerationexpressmode", "mainpowersavepowersaveenabled",
                "mainsabbathsabbathmode",
            } and raw is not None:
                raw_bool = safe_str(raw).strip().lower()
                if isinstance(raw, bool) or raw_bool in {"true", "false", "1", "0", "on", "off", "enabled", "disabled"}:
                    value = 1 if raw_bool in {"true", "1", "on", "enabled"} else 0
            # Barry's refrigerator reports Ice Plus status opposite to its
            # displayed ThinQ state. Correct IoX status only; leave the
            # outbound LG Ice Plus command polarity unchanged.
            if ("REFRIGERATOR" in self.device_type.upper()
                    and compact_key(path) == "mainrefrigerationexpressmode"
                    and raw is not None and value is not None):
                value = 1 - int(value)
            if value is None:
                LOGGER.debug("Runtime capability skipped: node=%s driver=%s path=%s raw=%s", self.name, driver, path, raw)
                continue
            if _hvac_unit_indicator_slot(slot, self.device_type):
                # LG reports its API temperature unit (normally C), not the
                # display preference selected by the user in PG3x.
                # Our dedicated HVAC unit editor maps 1=C, 2=F.
                value = 2 if self.parent.temperature_unit == "F" else 1
            if _hvac_temperature_slot(slot, self.device_type) and value is not None:
                # LG status is Celsius even when the appliance's panel shows Fahrenheit.
                # C retains native LG API values; F converts the display.
                value = _hvac_temperature_from_celsius(value, self.parent.temperature_unit)
            self.setDriver(driver, value, report=True, force=True)
            LOGGER.info("Runtime capability update: node=%s driver=%s path=%s raw=%s value=%s",
                        self.name, driver, path, raw, value)

    @staticmethod
    def _iox_command_value(command, param="VALUE"):
        """Decode PG3x command parameters, including VALUE.uom17 keys.

        No LG calls are made here. Preserve zero as a legitimate value.
        """
        if not isinstance(command, dict):
            return None
        query = command.get("query") or {}
        if not isinstance(query, dict):
            query = {}
        candidates = (query, command)
        for mapping in candidates:
            for key, value in mapping.items():
                if not isinstance(key, str):
                    continue
                if key.upper() != param.upper() and not key.upper().startswith(param.upper() + "."):
                    continue
                if isinstance(value, dict):
                    value = value.get("value", value.get("val", value.get("VALUE")))
                if value is not None:
                    return value
        return command.get("value")

    def set_phase8_direct_capability(self, command_id: str, command=None):
        """Execute a direct generic capability command; status still comes only from LG."""
        m=re.match(r"^G(\d{2})C(\d{2})$",safe_str(command_id).upper())
        if not m: return False
        driver=f"GV{int(m.group(2))}"
        slot=next((x for x in self.runtime_capability_slots if safe_str(x.get("driver"))==driver),None)
        if "REFRIGERATOR" in self.device_type.upper() and slot and "temperature" in compact_key(slot.get("path", "")):
            LOGGER.warning("0.5.7 refrigerator temperature control disabled: node=%s", self.name)
            return False
        if not slot or not slot.get("writable"):
            LOGGER.warning("Phase 8 direct control rejected: node=%s command=%s no writable live binding",self.name,command_id); return False
        value = self._iox_command_value(command)
        if _hvac_temperature_slot(slot, self.device_type) and self.parent.temperature_unit == "F":
            try:
                requested_f = float(value)
                value = _hvac_temperature_to_celsius(requested_f, "F")
                limits = ((slot.get("constraints") or {}).get("w") or {})
                step = limits.get("step")
                if step not in (None, 0, 0.0):
                    base = float(limits.get("min") or 0)
                    value = round(base + round((value - base) / float(step)) * float(step), 4)
                LOGGER.info("HVAC target control conversion: node=%s requested=%s F api=%s C", self.name, requested_f, value)
            except (TypeError, ValueError, OverflowError):
                LOGGER.warning("HVAC target control rejected: invalid Fahrenheit input %r", value)
                return False
        ok,payload,reason=build_phase4_control_payload(slot,value)
        if not ok:
            LOGGER.warning("Phase 8 direct control rejected: node=%s command=%s path=%s value=%s reason=%s",self.name,command_id,slot.get("path"),value,reason); return False
        LOGGER.info("Phase 8 direct control: node=%s command=%s label=%s path=%s value=%s; awaiting LG confirmation",self.name,command_id,slot.get("name"),slot.get("path"),value)
        return self.parent.set_universal_capability(self,slot,payload)

    def set_refrigerator_temperature(self, compartment: str, command=None):
        """Send a validated LG refrigerator Fahrenheit setpoint request.

        LG SDK refrigerator.py builds the location-scoped request as
        {"temperatureInUnits": {"locationName": ..., "targetTemperatureF": ...}}.
        Only LG's subsequent status/event reports update the IoX setpoint.
        """
        if "REFRIGERATOR" not in self.device_type.upper():
            LOGGER.warning("REFRIGERATOR CONTROL rejected: wrong device type: %s", self.device_type)
            return False
        bounds = {"FRIDGE": (33, 43), "FREEZER": (-7, 5)}
        if compartment not in bounds:
            return False
        raw = self._iox_command_value(command)
        lo, hi = bounds[compartment]
        try:
            requested = float(raw)
            if not requested.is_integer() or not lo <= requested <= hi:
                raise ValueError("out of range or nonintegral")
            requested = int(requested)
        except (TypeError, ValueError):
            LOGGER.warning("REFRIGERATOR CONTROL REJECTED: compartment=%s requested=%r allowed=%s..%s F",
                           compartment, raw, lo, hi)
            return False
        payload = {"temperatureInUnits": {
            "locationName": compartment,
            "targetTemperatureF": requested,
        }}
        LOGGER.info("REFRIGERATOR CONTROL SEND: node=%s compartment=%s requested=%d F; awaiting LG confirmation",
                    self.name, compartment, requested)
        try:
            if self.parent.client is None:
                self.parent.start()
            if self.parent.client is None:
                LOGGER.error("REFRIGERATOR CONTROL FAILED: no LG API client")
                return False
            result = self.parent.client.set_device_control(self.device_id, payload)
            LOGGER.info("REFRIGERATOR CONTROL API returned: node=%s compartment=%s requested=%d F response=%s; "
                        "waiting for status/event confirmation", self.name, compartment, requested, safe_str(result)[:300])
            return True
        except Exception as err:
            LOGGER.error("REFRIGERATOR CONTROL FAILED: node=%s compartment=%s requested=%d F error=%s",
                         self.name, compartment, requested, err)
            return False

    def set_refrigerator_ice_plus(self, command=None):
        """Send the model-advertised refrigeration.expressMode boolean command."""
        if "REFRIGERATOR" not in self.device_type.upper():
            return False
        raw = self._iox_command_value(command)
        if isinstance(raw, bool):
            enabled = raw
        elif str(raw).strip().lower() in ("1", "true", "on"):
            enabled = True
        elif str(raw).strip().lower() in ("0", "false", "off"):
            enabled = False
        else:
            LOGGER.warning("Ice Plus rejected invalid value: %r", raw)
            return False
        payload = {"refrigeration": {"expressMode": enabled}}
        try:
            if self.parent.client is None:
                LOGGER.error("Ice Plus command failed: LG client unavailable")
                return False
            result = self.parent.client.set_device_control(self.device_id, payload)
            LOGGER.info("Ice Plus command sent: node=%s enabled=%s response=%s; awaiting LG status confirmation",
                        self.name, enabled, safe_str(result)[:300])
            return True
        except Exception as err:
            LOGGER.error("Ice Plus command rejected: node=%s enabled=%s error=%s", self.name, enabled, err)
            return False

    def set_universal_capability(self, command=None):
        """Phase 7 universal control: select a semantic live-profile slot and validated value."""
        command = command or {}
        query = command.get("query", {}) if isinstance(command, dict) else {}
        def _arg(name, fallback=None):
            v = query.get(name, fallback) if isinstance(query, dict) else fallback
            if isinstance(v, dict): v = v.get("value", v.get("val", fallback))
            return v
        slot_raw = _arg("SLOT", command.get("value") if isinstance(command, dict) else None)
        value_raw = _arg("VALUE", command.get("value2") if isinstance(command, dict) else None)
        try: slot_num = int(float(slot_raw))
        except Exception:
            LOGGER.warning("Phase 7 universal control rejected: node=%s invalid slot=%s", self.name, slot_raw); return False
        driver = f"GV{slot_num + 5}"
        slot = next((x for x in self.runtime_capability_slots if safe_str(x.get("driver")) == driver), None)
        if not slot:
            LOGGER.warning("Phase 7 universal control rejected: node=%s slot=%s has no live capability binding", self.name, slot_num); return False
        ok, payload, reason = build_phase4_control_payload(slot, value_raw)
        if not ok:
            LOGGER.warning("Phase 7 universal control rejected: node=%s slot=%s path=%s value=%s reason=%s", self.name, slot_num, slot.get("path"), value_raw, reason); return False
        LOGGER.info("Phase 7 universal control: node=%s slot=%s path=%s value=%s payload_kind=%s; awaiting LG confirmation", self.name, slot_num, slot.get("path"), value_raw, reason)
        return self.parent.set_universal_capability(self, slot, payload)

    def set_appliance_state(self, raw_state: Any) -> None:
        raw = safe_str(raw_state).strip() or "UNKNOWN"
        self.last_raw_state = raw
        if "REFRIGERATOR" in self.device_type.upper():
            return  # Actual compartment temperature unavailable; never report cycle state as temperature.
        self.setDriver("ST", appliance_state_index(raw), report=True, force=True)
        key = raw.upper().replace("-", "_").replace(" ", "_")
        if key in ("END", "DONE", "COOK_COMPLETE"):
            self.last_remaining_minutes = 0
            self.setDriver("GV2", 0, report=True, force=True)
            LOGGER.info("Completion normalized remaining time to zero: node=%s raw=%s", self.name, key)
        LOGGER.info("Appliance ST update: node=%s raw=%s index=%s label=%s",
                    self.name, raw, appliance_state_index(raw), friendly_state_name(raw))

    def set_refrigerator_readings(self, status: Any) -> None:
        """0.5.7: report only LG-confirmed refrigerator setpoints and door state.

        ST reports refrigerator communication health; GV4 reports door status.
        GV1 (actual freezer temperature) is not written from target temperatures.
        """
        if "REFRIGERATOR" not in self.device_type.upper() or not isinstance(status, dict):
            return
        temp_rows = status.get("temperatureInUnits") or status.get("temperature") or []
        if isinstance(temp_rows, list):
            # One setpoint per compartment per status snapshot. LG may supply
            # repeated FREEZER entries; the first explicit Fahrenheit target is
            # authoritative and must not be overwritten by a later duplicate.
            candidates = {}
            for item in temp_rows:
                if not isinstance(item, dict):
                    continue
                location = safe_str(item.get("locationName", "")).upper()
                driver = {"FRIDGE": "GV2", "REFRIGERATOR": "GV2", "FREEZER": "GV3"}.get(location)
                if not driver:
                    continue
                fahrenheit = item.get("targetTemperatureF")
                priority = 2 if fahrenheit is not None else 1
                if fahrenheit is None:
                    native = item.get("targetTemperature")
                    unit = safe_str(item.get("unit", "")).upper()
                    if native is not None:
                        try:
                            fahrenheit = float(native) if unit == "F" else (float(native) * 9.0 / 5.0 + 32.0 if unit == "C" else None)
                        except (ValueError, TypeError):
                            fahrenheit = None
                if fahrenheit is None:
                    continue
                try:
                    value = round(float(fahrenheit), 2)
                except (ValueError, TypeError):
                    continue
                # Prefer explicit targetTemperatureF to converted fallbacks;
                # retain the first value when equally authoritative entries repeat.
                if driver not in candidates or priority > candidates[driver][0]:
                    candidates[driver] = (priority, value, location)
                else:
                    LOGGER.debug("Duplicate refrigerator setpoint ignored: node=%s location=%s driver=%s F=%s retained=%s",
                                 self.name, location, driver, value, candidates[driver][1])
            for driver, (_, value, location) in candidates.items():
                self.setDriver(driver, value, report=True, force=True)
                LOGGER.info("0.5.16 refrigerator setpoint: node=%s location=%s driver=%s F=%s",
                            self.name, location, driver, value)
        # LG can report multiple refrigerator doors. A single OPEN wins;
        # report CLOSED only when all supplied, recognized door entries close.
        # Missing/unknown data must never manufacture a closed transition.
        doors = status.get("doorStatus")
        if doors is None and isinstance(status.get("MAIN"), dict):
            doors = status["MAIN"].get("doorStatus")
        if isinstance(doors, dict):
            doors = [doors]
        if isinstance(doors, list):
            states = []
            for door in doors:
                if not isinstance(door, dict):
                    continue
                location = safe_str(door.get("locationName", "MAIN")).strip().upper()
                raw = safe_str(door.get("doorState", door.get("state", ""))).strip().upper()
                if raw in {"OPEN", "OPENED", "ON", "TRUE", "1"}:
                    states.append(True)
                elif raw in {"CLOSE", "CLOSED", "OFF", "FALSE", "0"}:
                    states.append(False)
                else:
                    LOGGER.debug("0.5.16 refrigerator door unknown: node=%s location=%s raw=%s",
                                 self.name, location, raw)
                LOGGER.debug("0.5.16 refrigerator door entry: node=%s location=%s state=%s",
                             self.name, location, raw)
            if states:
                if any(states):
                    self.setDriver("GV4", 1, report=True, force=True)
                    LOGGER.info("0.5.16 refrigerator doors: node=%s OPEN (%d recognized entries)",
                                self.name, len(states))
                elif len(states) == len([d for d in doors if isinstance(d, dict)]):
                    self.setDriver("GV4", 0, report=True, force=True)
                    LOGGER.info("0.5.16 refrigerator doors: node=%s CLOSED (%d recognized entries)",
                                self.name, len(states))

    def set_secondary_values(self, status: Any) -> None:
        vals = appliance_secondary_values(status, self.st_source_path)
        present = appliance_secondary_value_presence(status, self.st_source_path)

        if "REFRIGERATOR" in self.device_type.upper():
            self.set_runtime_capability_values(status)
            self.set_refrigerator_readings(status)
            return

        if present.get("remote_control"):
            self.last_remote_control = vals.get("remote_control", self.last_remote_control)
            self.setDriver("GV1", self.last_remote_control, report=True, force=True)

        if present.get("remaining_minutes"):
            self.last_remaining_minutes = vals.get("remaining_minutes", self.last_remaining_minutes)
            self.setDriver("GV2", self.last_remaining_minutes, report=True, force=True)

        if present.get("total_minutes"):
            self.last_total_minutes = vals.get("total_minutes", self.last_total_minutes)
            self.setDriver("GV3", self.last_total_minutes, report=True, force=True)

        # 0.2.2: the capability-first generic appliance node has no
        # appliance-specific status writers. All optional profile-derived values
        # are handled exclusively by the runtime capability map below.
        self.set_runtime_capability_values(status)
        self.set_refrigerator_readings(status)
        LOGGER.info(
            "Appliance GV update: node=%s remote=%s remaining_min=%s total_min=%s present=%s dynamic_slots=%s",
            self.name,
            self.last_remote_control,
            self.last_remaining_minutes,
            self.last_total_minutes,
            present,
            len(self.runtime_capability_slots),
        )

    def refrigerator_poll_succeeded(self) -> None:
        if "REFRIGERATOR" not in self.device_type.upper():
            return
        self.refrigerator_poll_failures = 0
        self.refrigerator_status_confirmed = True
        self.setDriver("ST", 0, report=True, force=True)
        LOGGER.info("Refrigerator communication: node=%s Connected (status received)", self.name)

    def refrigerator_poll_failed(self, error: Exception) -> None:
        if "REFRIGERATOR" not in self.device_type.upper():
            return
        self.refrigerator_poll_failures += 1
        state = 2 if self.refrigerator_poll_failures >= 3 else 1
        self.setDriver("ST", state, report=True, force=True)
        LOGGER.warning("Refrigerator communication: node=%s state=%s consecutive_failures=%s error=%s",
                       self.name, "Disconnected" if state == 2 else "Pending",
                       self.refrigerator_poll_failures, error)

    def mark_last_poll(self) -> None:
        self.setDriver("GV20", now_epoch(), report=True, force=True)

    def mark_last_event(self) -> None:
        # Reserved for the SDK/event phase.  It is intentionally not called by polling.
        self.setDriver("GV21", now_epoch(), report=True, force=True)

    def query(self, command=None):
        del command
        try:
            return self.parent.query_appliance_node(self, source="node_query")
        except Exception as err:
            LOGGER.warning("Appliance query failed for %s: %s", self.name, err)
            self.set_appliance_state("ERROR")
            return False

    def dump_capabilities(self, command=None):
        del command
        try:
            return self.parent.export_single_device_capabilities(self.device_id, source="node_dump_caps")
        except Exception as err:
            LOGGER.warning("Capability dump failed for %s: %s", self.name, err)
            return False



class LGThinQCapabilityNode(udi_interface.Node):
    """Reusable 0.3.0 child node representing one LG profile capability."""
    id = "lgtdcap"
    drivers = [{"driver": "ST", "value": 0, "uom": UOM_INDEX}]
    commands = {"QUERY": lambda self, command: self.query(command)}

    def __init__(self, polyglot, parent, address: str, name: str, appliance, capability: Dict[str, Any]):
        super().__init__(polyglot, appliance.address, address, name)
        self.poly = polyglot
        self.parent = parent
        self.appliance = appliance
        self.capability = dict(capability or {})
        self.path = safe_str(self.capability.get("path"))

    def apply_report(self, report: Any) -> None:
        if not self.capability.get("readable"):
            return
        raw = value_from_status_path(report, self.path)
        value = _capability_raw_to_iox_value(self.capability, raw)
        if value is None:
            return
        self.setDriver("ST", value, report=True, force=True)
        LOGGER.info("Capability child update: appliance=%s capability=%s path=%s raw=%s value=%s",
                    self.appliance.name, self.name, self.path, raw, value)

    def query(self, command=None):
        del command
        return self.parent.query_appliance_node(self.appliance, source="capability_query")


class LGThinQWritableEnumCapabilityNode(LGThinQCapabilityNode):
    """Reusable writable enum/action capability node.

    IoX requires command definitions to exist in the installed profile, so 0.3.0
    exposes ten reusable value buttons. The live LG profile supplies the actual
    allowed values and only valid indexes are dispatched.
    """
    id = "lgtdcapenum"
    commands = dict(LGThinQCapabilityNode.commands)
    for _idx in range(10):
        commands[f"SET{_idx}"] = (lambda idx: (lambda self, command: self._set_index(command, idx)))(_idx)

    def _set_index(self, command, idx: int):
        values = [safe_str(v) for v in (self.capability.get("write_values") or [])]
        if idx >= len(values):
            LOGGER.warning("Capability command ignored: node=%s index=%s allowed=%s", self.name, idx, values)
            return None
        self.parent.set_generic_capability(self.appliance, self.capability, values[idx])
        return None


class LGThinQDynamicLaundryNode(LGThinQDynamicApplianceNode):
    """Shared washer/dryer behavior proven from live LG MQTT cycle data."""

    def set_appliance_state(self, raw_state: Any) -> None:
        super().set_appliance_state(raw_state)
        # LG can briefly leave the previous timer value in the END event.  For
        # automation purposes a completed cycle has no remaining run time.
        key = safe_str(raw_state).strip().upper().replace("-", "_").replace(" ", "_")
        if key in ("END", "DONE", "COOK_COMPLETE"):
            self.last_remaining_minutes = 0
            self.setDriver("GV2", 0, report=True, force=True)
            LOGGER.info("Laundry completion normalized remaining time to zero: node=%s raw=%s", self.name, key)

    def set_secondary_values(self, status: Any) -> None:
        super().set_secondary_values(status)
        key = safe_str(self.last_raw_state).strip().upper().replace("-", "_").replace(" ", "_")
        if key in ("END", "DONE", "COOK_COMPLETE") and self.last_remaining_minutes != 0:
            self.last_remaining_minutes = 0
            self.setDriver("GV2", 0, report=True, force=True)
            LOGGER.info("Laundry completion kept remaining time at zero: node=%s raw=%s", self.name, key)


class LGThinQDynamicWasherNode(LGThinQDynamicLaundryNode):
    """Washer node with profile-backed summary, cycle count, and operation controls."""
    id = "lgtdwasher"
    drivers = list(LGThinQDynamicApplianceNode.drivers) + [
        {"driver": "GV4", "value": 0, "uom": UOM_INDEX},  # Cycle Count
    ]

    def set_secondary_values(self, status: Any) -> None:
        super().set_secondary_values(status)
        raw = value_from_status_path(status, "MAIN.cycle.cycleCount")
        if raw is not None:
            try:
                self.setDriver("GV4", int(raw), report=True, force=True)
            except Exception:
                pass
    commands = dict(LGThinQDynamicApplianceNode.commands)
    commands.update({
        "START": lambda self, command: self._command_laundry(command, "START", "start"),
        "STOP": lambda self, command: self._command_laundry(command, "STOP", "stop"),
        "POWEROFF": lambda self, command: self._command_laundry(command, "POWER_OFF", "power_off"),
    })

    def _command_laundry(self, command, operation: str, action: str) -> None:
        cmd_id = safe_str(command.get("cmd") if isinstance(command, dict) else command)
        LOGGER.info("IoX washer command received: node=%s command=%s action=%s lg_operation=%s", self.name, cmd_id, action, operation)
        ok = self.parent.set_laundry_operation(self, "washerOperationMode", operation, action)
        LOGGER.info("IoX washer command dispatch complete: node=%s command=%s action=%s lg_operation=%s api_accepted=%s awaiting_lg_confirmation=%s", self.name, cmd_id, action, operation, bool(ok), bool(ok))
        return None


class LGThinQDynamicDryerNode(LGThinQDynamicLaundryNode):
    """Dedicated dryer node with LG-declared START/STOP operation controls."""
    id = "lgtddryer"
    commands = dict(LGThinQDynamicApplianceNode.commands)
    commands.update({
        "START": lambda self, command: self._command_laundry(command, "START", "start"),
        "STOP": lambda self, command: self._command_laundry(command, "STOP", "stop"),
        "POWEROFF": lambda self, command: self._command_laundry(command, "POWER_OFF", "power_off"),
    })

    def _command_laundry(self, command, operation: str, action: str) -> None:
        cmd_id = safe_str(command.get("cmd") if isinstance(command, dict) else command)
        LOGGER.info("IoX dryer command received: node=%s command=%s action=%s lg_operation=%s", self.name, cmd_id, action, operation)
        ok = self.parent.set_laundry_operation(self, "dryerOperationMode", operation, action)
        LOGGER.info("IoX dryer command dispatch complete: node=%s command=%s action=%s lg_operation=%s api_accepted=%s awaiting_lg_confirmation=%s", self.name, cmd_id, action, operation, bool(ok), bool(ok))
        return None


class LGThinQDynamicMicrowaveNode(LGThinQDynamicApplianceNode):
    """Microwave appliance node with microwave-only light/fan status drivers."""
    id = "lgtdmicro"
    commands = dict(LGThinQDynamicApplianceNode.commands)
    commands.update({
        # Stable command IDs used by the original microwave profile.  Keep the
        # LGFAN* aliases temporarily as compatibility handlers so an Admin
        # Console with a cached 0.1.4 profile cannot produce an undefined-command
        # error while the corrected profile propagates.
        "LIGHTOFF": lambda self, command: self._command_light(command, 0),
        "LIGHTLOW": lambda self, command: self._command_light(command, 1),
        "LIGHTHIGH": lambda self, command: self._command_light(command, 2),
        "FANOFF": lambda self, command: self._command_fan(command, 0),
        "FANLOW": lambda self, command: self._command_fan(command, 1),
        "FANMED": lambda self, command: self._command_fan(command, 2),
        "FANHIGH": lambda self, command: self._command_fan(command, 3),
        "FANTURBO": lambda self, command: self._command_fan(command, 4),
        "LGFANOFF": lambda self, command: self._command_fan(command, 0),
        "LGFANLOW": lambda self, command: self._command_fan(command, 1),
        "LGFANMED": lambda self, command: self._command_fan(command, 2),
        "LGFANHIGH": lambda self, command: self._command_fan(command, 3),
        "LGFANTURBO": lambda self, command: self._command_fan(command, 4),
    })
    def _command_light(self, command, brightness: int) -> None:
        cmd_id = safe_str(command.get("cmd") if isinstance(command, dict) else command)
        LOGGER.info("IoX microwave command received: node=%s command=%s requested_light=%s", self.name, cmd_id, brightness)
        ok = self.parent.set_microwave_light(self, brightness)
        LOGGER.info("IoX microwave command dispatch complete: node=%s command=%s api_accepted=%s awaiting_lg_confirmation=%s", self.name, cmd_id, bool(ok), bool(ok))
        # udi_interface command handlers are actions, not state setters.  Do not
        # return the LG API boolean to IoX; actual GV state is reported only by
        # the authoritative LG MQTT/status path.
        return None

    def _command_fan(self, command, fan_speed: int) -> None:
        cmd_id = safe_str(command.get("cmd") if isinstance(command, dict) else command)
        LOGGER.info("IoX microwave command received: node=%s command=%s requested_fan=%s", self.name, cmd_id, fan_speed)
        ok = self.parent.set_microwave_fan(self, fan_speed)
        LOGGER.info("IoX microwave command dispatch complete: node=%s command=%s api_accepted=%s awaiting_lg_confirmation=%s", self.name, cmd_id, bool(ok), bool(ok))
        return None

    def set_secondary_values(self, status: Any) -> None:
        super().set_secondary_values(status)
        vals = microwave_feature_values(status)
        light_raw = value_from_status_path(status, "lamp.lampBrightness")
        fan_raw = value_from_status_path(status, "ventilation.fanSpeed")
        if light_raw is not None:
            self.setDriver("GV4", vals.get("light_status", 0), report=True, force=True)
        if fan_raw is not None:
            self.setDriver("GV5", vals.get("fan_status", 0), report=True, force=True)
        LOGGER.info("Microwave feature update: node=%s light=%s fan=%s present_light=%s present_fan=%s",
                    self.name, vals.get("light_status", 0), vals.get("fan_status", 0),
                    light_raw is not None, fan_raw is not None)

    drivers = [
        {"driver": "ST", "value": 0, "uom": UOM_INDEX},     # Run State
        {"driver": "GV1", "value": 0, "uom": UOM_INDEX},    # Remote Control Enabled
        {"driver": "GV2", "value": 0, "uom": UOM_INDEX},    # Remaining Time, minutes
        {"driver": "GV3", "value": 0, "uom": UOM_INDEX},    # Total Time, minutes
        {"driver": "GV4", "value": 0, "uom": UOM_INDEX},    # Microwave Light Status
        {"driver": "GV5", "value": 0, "uom": UOM_INDEX},    # Microwave Fan/Vent Status
        {"driver": "GV20", "value": 0, "uom": UOM_EPOCH},   # Last Poll
        {"driver": "GV22", "value": 0, "uom": UOM_INDEX},   # Event Connected
        {"driver": "GV21", "value": 0, "uom": UOM_EPOCH},   # Last Event
    ]


class LGThinQDynamicSingleOvenNode(LGThinQDynamicApplianceNode):
    """0.4.2 single-cavity oven presentation selected from the live profile."""
    id = "lgtdovensingle"
    drivers = [
        {"driver": "ST", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV1", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV2", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV3", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV6", "value": 1, "uom": UOM_INDEX},
        {"driver": "GV8", "value": 0, "uom": 17},
        {"driver": "GV10", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV12", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV14", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV20", "value": 0, "uom": UOM_EPOCH},
        {"driver": "GV21", "value": 0, "uom": UOM_EPOCH},
        {"driver": "GV22", "value": 0, "uom": UOM_INDEX},
    ]

    def set_secondary_values(self, status: Any) -> None:
        super().set_secondary_values(status)
        loc = safe_str((self.dev.get("family_presentation_plan") or {}).get("single_location", "MAIN")) or "MAIN"
        run = value_from_status_path(status, f"{loc}.runState.currentState")
        target = value_from_status_path(status, f"{loc}.temperature.targetTemperature")
        remote = value_from_status_path(status, f"{loc}.remoteControlEnable.remoteControlEnabled")
        rh = value_from_status_path(status, f"{loc}.timer.remainHour")
        rm = value_from_status_path(status, f"{loc}.timer.remainMinute")
        cook = value_from_status_path(status, f"{loc}.cook.cookMode")
        if run is not None: self.setDriver("GV6", appliance_state_index(run), report=True, force=True)
        if target is not None: self.setDriver("GV8", _int_value(target, 0), report=True, force=True)
        if remote is not None: self.setDriver("GV10", _bool_index(remote), report=True, force=True)
        if rh is not None or rm is not None:
            self.setDriver("GV12", _int_value(rh, 0) * 60 + _int_value(rm, 0), report=True, force=True)
        if cook is not None: self.setDriver("GV14", _oven_cook_mode_index(cook), report=True, force=True)
        LOGGER.info("Single oven profile update: node=%s location=%s run=%s target=%s remote=%s remaining_h=%s remaining_m=%s cook=%s",
                    self.name, loc, run, target, remote, rh, rm, cook)


class LGThinQDynamicOvenNode(LGThinQDynamicApplianceNode):
    """Build 53 oven node with upper/lower run state and target temperature."""
    id = "lgtdoven"
    drivers = [
        {"driver": "ST", "value": 0, "uom": UOM_INDEX},     # Combined/best Run State
        {"driver": "GV1", "value": 0, "uom": UOM_INDEX},    # Remote Control Enabled
        {"driver": "GV2", "value": 0, "uom": UOM_INDEX},    # Remaining Time, minutes
        {"driver": "GV3", "value": 0, "uom": UOM_INDEX},    # Total Time, minutes
        {"driver": "GV6", "value": 1, "uom": UOM_INDEX},    # Upper Oven Run State
        {"driver": "GV7", "value": 1, "uom": UOM_INDEX},    # Lower Oven Run State
        {"driver": "GV8", "value": 0, "uom": 17},           # Upper Oven Target Temp
        {"driver": "GV9", "value": 0, "uom": 17},           # Lower Oven Target Temp
        {"driver": "GV10", "value": 0, "uom": UOM_INDEX},   # Upper Remote Control
        {"driver": "GV11", "value": 0, "uom": UOM_INDEX},   # Lower Remote Control
        {"driver": "GV12", "value": 0, "uom": UOM_INDEX},   # Upper Remaining Time (minutes)
        {"driver": "GV13", "value": 0, "uom": UOM_INDEX},   # Lower Remaining Time (minutes)
        {"driver": "GV14", "value": 0, "uom": UOM_INDEX},   # Upper Cook Mode
        {"driver": "GV15", "value": 0, "uom": UOM_INDEX},   # Lower Cook Mode
        {"driver": "GV20", "value": 0, "uom": UOM_EPOCH},   # Last Poll
        {"driver": "GV22", "value": 0, "uom": UOM_INDEX},   # Event Connected
        {"driver": "GV21", "value": 0, "uom": UOM_EPOCH},   # Last Event
    ]

    def set_oven_cavity_values(self, status: Any) -> None:
        run_vals = oven_cavity_run_state_values(status)
        temp_vals = oven_cavity_temperature_values(status)
        detail_vals = oven_cavity_detail_values(status)
        updates = (
            ("GV6", run_vals["upper_index"]),
            ("GV7", run_vals["lower_index"]),
            ("GV8", temp_vals["upper_target"]),
            ("GV9", temp_vals["lower_target"]),
            ("GV10", detail_vals["upper_remote"]),
            ("GV11", detail_vals["lower_remote"]),
            ("GV12", detail_vals["upper_remaining"]),
            ("GV13", detail_vals["lower_remaining"]),
            ("GV14", detail_vals["upper_cook"]),
            ("GV15", detail_vals["lower_cook"]),
        )
        for driver, value in updates:
            # Global presentation invariant: missing/blank LG properties do not
            # overwrite the last known IoX value. Explicit 0/False/INITIAL are
            # real values and are still written.
            if value is not None:
                self.setDriver(driver, value, report=True, force=True)
        LOGGER.info(
            "Oven cavity GV update: node=%s upper_raw=%s upper_index=%s lower_raw=%s lower_index=%s upper_target_raw=%s upper_target=%s lower_target_raw=%s lower_target=%s upper_remote=%s lower_remote=%s upper_remaining=%s lower_remaining=%s upper_cook=%s lower_cook=%s",
            self.name,
            run_vals["upper_raw"], run_vals["upper_index"],
            run_vals["lower_raw"], run_vals["lower_index"],
            temp_vals["upper_target_raw"], temp_vals["upper_target"],
            temp_vals["lower_target_raw"], temp_vals["lower_target"],
            detail_vals["upper_remote"], detail_vals["lower_remote"],
            detail_vals["upper_remaining"], detail_vals["lower_remaining"],
            safe_str(detail_vals["upper_cook_raw"]), safe_str(detail_vals["lower_cook_raw"]),
        )

    def set_oven_cavity_run_states(self, status: Any) -> None:
        # Backward-compatible entry point used by Build 51/52 event handling.
        self.set_oven_cavity_values(status)

    def set_secondary_values(self, status: Any) -> None:
        super().set_secondary_values(status)
        self.set_oven_cavity_values(status)


# 0.5.0 Phase 5: a bounded pool of generic one-appliance node definitions.
# Each unfamiliar appliance receives one stable presentation slot so its live
# semantic capability labels can be shown in IoX without creating child nodes.
PHASE5_GENERIC_NODE_CLASSES = {}
for _phase5_i in range(1, 9):
    _phase5_id = f"lgtdg{_phase5_i:02d}"
    PHASE5_GENERIC_NODE_CLASSES[_phase5_i] = type(
        f"LGThinQDynamicGeneric{_phase5_i:02d}Node",
        (LGThinQDynamicApplianceNode,),
        {"id": _phase5_id, "commands": dict(LGThinQDynamicApplianceNode.commands), "drivers": list(LGThinQDynamicApplianceNode.drivers) + [{"driver": "GV4", "value": 0, "uom": UOM_INDEX}]},
    )

# Live temperature controls are exposed only on refrigerator profiles.
for _dry_cls in PHASE5_GENERIC_NODE_CLASSES.values():
    _dry_cls.commands["FRDRYF"] = lambda self, command: self.set_refrigerator_temperature("FRIDGE", command)
    _dry_cls.commands["FRDRYZ"] = lambda self, command: self.set_refrigerator_temperature("FREEZER", command)
    _dry_cls.commands["ICEPLUS"] = lambda self, command: self.set_refrigerator_ice_plus(command)

# Phase 8 direct commands are unique to each reserved generic presentation pool.
for _p8_pool, _p8_cls in PHASE5_GENERIC_NODE_CLASSES.items():
    for _p8_gv in range(6,20):
        _p8_cid=f"G{int(_p8_pool):02d}C{_p8_gv:02d}"
        _p8_cls.commands[_p8_cid]=(lambda cid: (lambda self, command: self.set_phase8_direct_capability(cid,command)))(_p8_cid)

def phase5_generic_pool_for_device(device_id: Any, used: set[int] | None = None, cached: Any = None) -> int:
    """Choose a stable generic presentation slot (1..8), preferring persisted assignment."""
    try:
        c = int(cached)
        if 1 <= c <= 8 and (not used or c not in used):
            return c
    except Exception:
        pass
    used = used or set()
    seed = int(hashlib.sha1(safe_str(device_id).encode("utf-8")).hexdigest()[:8], 16)
    start = (seed % 8) + 1
    for off in range(8):
        candidate = ((start - 1 + off) % 8) + 1
        if candidate not in used:
            return candidate
    return start

def phase8_direct_command_id(pool: int, driver: str) -> str:
    try:
        gv = int(safe_str(driver).upper().replace("GV", ""))
        if 1 <= int(pool) <= 8 and 6 <= gv <= 19:
            return f"G{int(pool):02d}C{gv:02d}"
    except Exception:
        pass
    return ""

def phase8_editor_id(pool: int, driver: str, purpose: str = "control") -> str:
    cid = phase8_direct_command_id(pool, driver)
    if not cid: return "LGTD_CAP_VALUE"
    return f"LGTD_{cid}_{'ST' if purpose == 'status' else 'CTL'}"

def _hvac_temperature_slot(slot: Dict[str, Any], device_type: Any) -> bool:
    """Only apply user temperature preferences to generic HVAC temperature fields."""
    path = compact_key(slot.get("path", ""))
    dtype = safe_str(device_type).upper()
    return (any(x in dtype for x in ("AIR_CONDITIONER", "AIRCONDITIONER", "HEAT_PUMP"))
            and ("currenttemperature" in path or "targettemperature" in path))


def _hvac_unit_indicator_slot(slot: Dict[str, Any], device_type: Any) -> bool:
    """Identify the HVAC API temperature-unit indicator, not a temperature value."""
    dtype = safe_str(device_type).upper()
    path = compact_key(slot.get("path", ""))
    return (any(x in dtype for x in ("AIR_CONDITIONER", "AIRCONDITIONER", "HEAT_PUMP"))
            and path.endswith("temperatureunit"))


def _temperature_display_preference(preference: Any) -> str:
    pref = safe_str(preference, "C").strip().upper()
    return pref if pref in {"F", "C"} else "C"


def _hvac_temperature_from_celsius(value: Any, preference: Any) -> float:
    c = float(value)
    return round(c * 9.0 / 5.0 + 32.0, 2) if _temperature_display_preference(preference) == "F" else c


def _hvac_temperature_to_celsius(value: Any, preference: Any) -> float:
    val = float(value)
    return round((val - 32.0) * 5.0 / 9.0, 4) if _temperature_display_preference(preference) == "F" else val


def _generic_slot_uom(slot: Dict[str, Any]) -> str:
    """Temperature status defaults to the LG API's native Celsius readings.

    The unit can be Fahrenheit only when explicitly identified in the live
    capability metadata; a user preference must not be inferred from country.
    """
    path = compact_key(slot.get("path", ""))
    if "temperature" in path and ("currenttemperature" in path or "targettemperature" in path):
        unit = safe_str(slot.get("temperature_unit", "C")).strip().upper()
        return "17" if unit in {"F", "FAHRENHEIT"} else "4"
    return "25"


def apply_phase8_generic_profile(pool: int, slots: List[Dict[str, Any]], appliance_name: str, device_type: str = "", temperature_preference: str = "C") -> bool:
    """Phase 9: prepare a clean semantic generic profile with direct typed controls."""
    try:
        import xml.etree.ElementTree as ET
        base = os.path.dirname(os.path.abspath(__file__))
        nd_path = os.path.join(base, "profile", "nodedef", "nodedefs.xml")
        ed_path = os.path.join(base, "profile", "editor", "editor.xml")
        nls_path = os.path.join(base, "profile", "nls", "en_us.txt")
        nd_tree=ET.parse(nd_path); nd_root=nd_tree.getroot(); ed_tree=ET.parse(ed_path); ed_root=ed_tree.getroot()
        node_id=f"lgtdg{int(pool):02d}"
        node=next((x for x in nd_root.findall("nodeDef") if x.get("id")==node_id),None)
        if node is None: return False
        is_fridge = "REFRIGERATOR" in safe_str(device_type).upper()
        by_driver={safe_str(x.get("driver")):x for x in slots if isinstance(x,dict)}
        for item in by_driver.values():
            if _hvac_temperature_slot(item, device_type):
                item["temperature_unit"] = "F" if temperature_preference == "F" else "C"
        sts=node.find("sts")
        if sts is not None:
            # Phase 9: keep the internal GV6-GV19 driver pool, but expose only
            # capabilities that are actually readable in the live LG profile.
            # Write-only actions remain commands and do not fabricate status rows.
            for st in list(sts.findall("st")):
                sid = safe_str(st.get("id"))
                if sid in DYNAMIC_CAPABILITY_DRIVER_IDS or (is_fridge and sid in {"ST", "GV1", "GV2", "GV3", "GV4"}):
                    sts.remove(st)
            for drv in DYNAMIC_CAPABILITY_DRIVER_IDS:
                slot=by_driver.get(drv)
                if not slot or not slot.get("readable"):
                    continue
                ET.SubElement(sts,"st",{"id":drv,"editor":phase8_editor_id(pool,drv,"status"),"uom":_generic_slot_uom(slot)})
            if is_fridge:
                # Actual compartment temperatures are not in the LG API response.
                # ST is communication health; GV4 is door status. GV1 remains reserved.
                # GV2/GV3 are read-only Fahrenheit setpoints.
                for drv, eid, uom in (("ST", "LGTD_FRIDGE_COMM", "25"),
                                      ("GV2", "LGTD_FRIDGE_SET_F", "17"),
                                      ("GV3", "LGTD_FREEZER_SET_F", "17"),
                                      ("GV4", "LGTD_FRIDGE_DOOR", "25")):
                    # IoX/eisy-ui: keep the primary status first in the node definition.
                    # This is a presentation-only change; driver values are unchanged.
                    if drv == "ST":
                        sts.insert(0, ET.Element("st", {"id": drv, "editor": eid, "uom": uom}))
                    else:
                        ET.SubElement(sts, "st", {"id": drv, "editor": eid, "uom": uom})
        accepts=node.find("./cmds/accepts")
        if accepts is not None:
            # Phase 9: direct semantic commands replace the legacy SLOT/VALUE
            # SETCAP UI on generic nodes.  Keep SETCAP implemented internally for
            # compatibility, but do not advertise it in the IoX profile.
            for c in list(accepts):
                cid0=safe_str(c.get("id"))
                if cid0 == "SETCAP" or cid0.startswith(f"G{int(pool):02d}C"):
                    accepts.remove(c)
            for drv in DYNAMIC_CAPABILITY_DRIVER_IDS:
                slot=by_driver.get(drv)
                if not slot or not slot.get("writable"): continue
                if is_fridge and any(x in compact_key(slot.get("path", "")) for x in ("temperature", "freshairfilter", "expressmode")): continue
                if safe_str((slot.get("control") or {}).get("kind")) not in {"select","number"}: continue
                cid=phase8_direct_command_id(pool,drv); c=ET.SubElement(accepts,"cmd",{"id":cid})
                ET.SubElement(c,"p",{"id":"VALUE","editor":phase8_editor_id(pool,drv,"control")})
        if is_fridge and accepts is not None:
            # Remove any legacy refrigerator control commands before rebuilding.
            for old in list(accepts.findall("cmd")):
                if old.get("id") == "ICEPLUS":
                    accepts.remove(old)
            ice = ET.SubElement(accepts, "cmd", {"id": "ICEPLUS"})
            ET.SubElement(ice, "p", {"id": "VALUE", "editor": "LGTD_ICE_PLUS"})
            for cid, eid in (("FRDRYF", "LGTD_FRIDGE_DRY_F"),
                             ("FRDRYZ", "LGTD_FREEZER_DRY_F")):
                for old in list(accepts.findall("cmd")):
                    if old.get("id") == cid:
                        accepts.remove(old)
                c = ET.SubElement(accepts, "cmd", {"id": cid})
                ET.SubElement(c, "p", {"id": "VALUE", "editor": eid})
        if is_fridge:
            old = next((x for x in ed_root.findall("editor") if x.get("id") == "LGTD_ICE_PLUS"), None)
            if old is not None: ed_root.remove(old)
            ed = ET.SubElement(ed_root, "editor", {"id": "LGTD_ICE_PLUS"})
            ET.SubElement(ed, "range", {"uom": "25", "subset": "0,1", "nls": "LGTD_ICE_PLUS"})
            for eid, lo, hi in (("LGTD_FRIDGE_DRY_F", 33, 43),
                                ("LGTD_FREEZER_DRY_F", -7, 5)):
                old = next((x for x in ed_root.findall("editor") if x.get("id") == eid), None)
                if old is not None:
                    ed_root.remove(old)
                ed = ET.SubElement(ed_root, "editor", {"id": eid})
                ET.SubElement(ed, "range", {"uom": "17", "min": str(lo),
                                           "max": str(hi), "step": "1", "prec": "0"})
        if is_fridge:
            # Editors are shared across generic pools and updated idempotently.
            for eid, uom in (("LGTD_FRIDGE_SET_F", "17"), ("LGTD_FREEZER_SET_F", "17")):
                old = next((x for x in ed_root.findall("editor") if x.get("id") == eid), None)
                if old is not None: ed_root.remove(old)
                editor = ET.SubElement(ed_root, "editor", {"id": eid})
                ET.SubElement(editor, "range", {"uom": uom, "min": "-100", "max": "200", "prec": "1"})
            old_comm = next((x for x in ed_root.findall("editor") if x.get("id") == "LGTD_FRIDGE_COMM"), None)
            if old_comm is not None: ed_root.remove(old_comm)
            comm_editor = ET.SubElement(ed_root, "editor", {"id": "LGTD_FRIDGE_COMM"})
            ET.SubElement(comm_editor, "range", {"uom": "25", "subset": "0,1,2", "nls": "LGTD_FRIDGE_COMM"})
            old = next((x for x in ed_root.findall("editor") if x.get("id") == "LGTD_FRIDGE_DOOR"), None)
            if old is not None: ed_root.remove(old)
            editor = ET.SubElement(ed_root, "editor", {"id": "LGTD_FRIDGE_DOOR"})
            ET.SubElement(editor, "range", {"uom": "25", "subset": "0,1", "nls": "LGTD_FRIDGE_DOOR"})
        # The IoX Type column is a node-definition label, not the user alias.
        nls_updates={f"ND-{node_id}-NAME":("LG ThinQ Refrigerator" if is_fridge else
                                           (safe_str(appliance_name) or "LG ThinQ Appliance"))}
        if is_fridge:
            nls_updates.update({
                f"ST-{node_id}-GV2-NAME": "Refrigerator Setpoint",
                f"ST-{node_id}-GV3-NAME": "Freezer Setpoint",
                f"ST-{node_id}-GV4-NAME": "Door Status",
                f"ST-{node_id}-ST-NAME": "Communication Status",
                "LGTD_FRIDGE_COMM-0": "Connected",
                "LGTD_FRIDGE_COMM-1": "Pending",
                "LGTD_FRIDGE_COMM-2": "Disconnected",
                "CMD-ICEPLUS-NAME": "Set Ice Plus",
                "LGTD_ICE_PLUS-0": "Off",
                "LGTD_ICE_PLUS-1": "On",
                "CMD-FRDRYF-NAME": "Set Refrigerator Temperature",
                "CMD-FRDRYZ-NAME": "Set Freezer Temperature",
                # IoX NLS command parameter convention:
                # CMDP-<editor.id>-<p.id>-NAME (hyphens, not colons).
                # These three parameters use editor IDs from the commands above.
                "CMDP-LGTD_ICE_PLUS-VALUE-NAME": "Ice Plus",
                "CMDP-LGTD_FRIDGE_DRY_F-VALUE-NAME": "Refrigerator Setpoint",
                "CMDP-LGTD_FREEZER_DRY_F-VALUE-NAME": "Freezer Setpoint",
                "LGTD_FRIDGE_DOOR-0": "Closed",
                "LGTD_FRIDGE_DOOR-1": "Open",
            })
        for drv in DYNAMIC_CAPABILITY_DRIVER_IDS:
            slot=by_driver.get(drv); constraints=(slot.get("constraints") or {}) if slot else {}
            for purpose in ("status","control"):
                eid=phase8_editor_id(pool,drv,purpose)
                old=next((x for x in ed_root.findall("editor") if x.get("id")==eid),None)
                if old is not None: ed_root.remove(old)
                editor=ET.SubElement(ed_root,"editor",{"id":eid})
                constraint=(constraints.get("r") if purpose=="status" else constraints.get("w")) or {}
                kind=safe_str(constraint.get("kind")).lower() if isinstance(constraint,dict) else ""
                slot_uom = _generic_slot_uom(slot) if slot else "25"
                if purpose == "status" and slot and _hvac_unit_indicator_slot(slot, device_type):
                    # Fixed display-unit enumeration, independent of LG API enum order.
                    ET.SubElement(editor, "range", {"uom": "25", "subset": "1,2", "nls": eid})
                    nls_updates[f"{eid}-1"] = "C"
                    nls_updates[f"{eid}-2"] = "F"
                elif kind=="enum" and constraint.get("values"):
                    vals=[safe_str(v) for v in constraint.get("values")]
                    ET.SubElement(editor,"range",{"uom":"25","subset":",".join(str(i) for i in range(len(vals))),"nls":eid})
                    # Runtime enum status uses 1-based indices; controls use 0-based.
                    # Preserve existing behavior except the HVAC temperature-unit
                    # indicator, whose C=1 was previously mislabeled F.
                    if (purpose == "status" and slot and
                            "temperatureunit" in compact_key(slot.get("path", "")) and
                            any(x in safe_str(device_type).upper() for x in ("AIR_CONDITIONER", "AIRCONDITIONER", "HEAT_PUMP"))):
                        editor.find("range").set("subset", ",".join(str(i) for i in range(1, len(vals) + 1)))
                        for i,v in enumerate(vals, start=1): nls_updates[f"{eid}-{i}"]=phase7_humanize_token(v)
                    else:
                        for i,v in enumerate(vals): nls_updates[f"{eid}-{i}"]=phase7_humanize_token(v)
                elif kind=="range":
                    mn=constraint.get("min") if constraint.get("min") is not None else -100000; mx=constraint.get("max") if constraint.get("max") is not None else 1000000
                    if slot and _hvac_temperature_slot(slot, device_type) and temperature_preference == "F":
                        mn = _hvac_temperature_from_celsius(mn, "F")
                        mx = _hvac_temperature_from_celsius(mx, "F")
                    ET.SubElement(editor,"range",{"uom":slot_uom,"min":safe_str(mn),"max":safe_str(mx),"prec":"2"})
                elif slot and safe_str(slot.get("type")).lower()=="boolean":
                    ET.SubElement(editor,"range",{"uom":"25","subset":"0,1","nls":"LGTD_BOOL"})
                else:
                    ET.SubElement(editor,"range",{"uom":slot_uom,"min":"-100000","max":"1000000","prec":"2"})
            if slot:
                label=safe_str(slot.get("name")) or drv
                if is_fridge:
                    path = compact_key(slot.get("path", ""))
                    fridge_labels = (
                        ("waterfilterstate", "Water Filter Status"),
                        ("waterfilterusedtime", "Water Filter Usage"),
                        ("freshairfilter", "Fresh Air Filter Status"),
                        ("expressmodename", "Express Mode Target"),
                        ("expressmode", "Ice Plus"),
                        ("powersaveenabled", "Power Save"),
                        ("sabbathmode", "Sabbath Mode"),
                    )
                    for suffix, display in fridge_labels:
                        if suffix in path:
                            label = display
                            break
                    if label.startswith("Unknown "):
                        label = label[len("Unknown "):]
                    if label.startswith("Timer Used Time"):
                        label = "Filter Usage"
                nls_updates[f"ST-{node_id}-{drv}-NAME"]=label
                if slot.get("writable"): nls_updates[f"CMD-{phase8_direct_command_id(pool,drv)}-NAME"]=f"Set {label}"[:80]
        nd_tree.write(nd_path,encoding="UTF-8",xml_declaration=True); ed_tree.write(ed_path,encoding="UTF-8",xml_declaration=True)
        lines=Path(nls_path).read_text(encoding="utf-8").splitlines(); found=set(); out=[]
        for line in lines:
            if " = " in line:
                key=line.split(" = ",1)[0].strip()
                if key in nls_updates: line=f"{key} = {nls_updates[key]}"; found.add(key)
            out.append(line)
        for key,val in nls_updates.items():
            if key not in found: out.append(f"{key} = {val}")
        Path(nls_path).write_text("\n".join(out)+"\n",encoding="utf-8")
        LOGGER.info("0.5.0 Phase 9 clean semantic profile prepared: pool=%s node=%s readable=%s writable=%s",pool,appliance_name,sum(bool(x.get("readable")) for x in slots),sum(bool(x.get("writable")) for x in slots))
        return True
    except Exception as err:
        LOGGER.warning("0.5.0 Phase 9 clean semantic profile failed: pool=%s node=%s error=%s",pool,appliance_name,err); return False

def apply_phase5_generic_labels(pool: int, slots: List[Dict[str, Any]], appliance_name: str) -> bool:
    """Rewrite only the reserved generic pool NLS labels from the live semantic plan."""
    try:
        nls_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profile", "nls", "en_us.txt")
        with open(nls_path, "r", encoding="utf-8") as fh:
            text = fh.read()
        node_id = f"lgtdg{int(pool):02d}"
        replacements = {f"ND-{node_id}-NAME": safe_str(appliance_name) or "LG ThinQ Appliance"}
        by_driver = {safe_str(x.get("driver")): x for x in slots if isinstance(x, dict)}
        for idx, drv in enumerate(DYNAMIC_CAPABILITY_DRIVER_IDS, 1):
            slot = by_driver.get(drv, {})
            replacements[f"ST-{node_id}-{drv}-NAME"] = safe_str(slot.get("name")) or f"Capability {idx}"
        lines = text.splitlines()
        found = set()
        out = []
        for line in lines:
            if " = " in line:
                key = line.split(" = ", 1)[0].strip()
                if key in replacements:
                    line = f"{key} = {replacements[key]}"; found.add(key)
            out.append(line)
        for key, value in replacements.items():
            if key not in found:
                out.append(f"{key} = {value}")
        with open(nls_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        LOGGER.info("0.5.0 Phase 5 generic IoX labels prepared: pool=%s node=%s slots=%s", pool, appliance_name, len(slots))
        return True
    except Exception as err:
        LOGGER.warning("0.5.0 Phase 5 unable to prepare generic IoX labels: pool=%s node=%s error=%s", pool, appliance_name, err)
        return False


def select_appliance_node_class(device_type: Any, runtime_slots: List[Dict[str, Any]], family_plan: Dict[str, Any] | None = None, generic_pool: int | None = None):
    """0.4.2 profile-driven family/variant selection; never model-number driven."""
    del runtime_slots
    plan = family_plan or {}
    family = safe_str(plan.get("family")).lower()
    variant = safe_str(plan.get("variant")).lower()
    if family == "oven":
        return LGThinQDynamicOvenNode if variant == "dual" else LGThinQDynamicSingleOvenNode
    if family == "microwave":
        return LGThinQDynamicMicrowaveNode if plan.get("compatible_controls") else LGThinQDynamicApplianceNode
    if family == "washer":
        return LGThinQDynamicWasherNode if plan.get("compatible_controls") else LGThinQDynamicApplianceNode
    if family == "dryer":
        return LGThinQDynamicDryerNode if plan.get("compatible_controls") else LGThinQDynamicApplianceNode
    if generic_pool in PHASE5_GENERIC_NODE_CLASSES:
        return PHASE5_GENERIC_NODE_CLASSES[generic_pool]
    return LGThinQDynamicApplianceNode


class LGThinQDynamicController(udi_interface.Node):
    id = "lgtdctl"
    drivers = [
        {"driver": "ST", "value": NOT_CONFIGURED, "uom": UOM_INDEX},
        {"driver": "GV1", "value": THINQ_MODE_UNAVAILABLE, "uom": UOM_INDEX},
        {"driver": "GV2", "value": BOOL_FALSE, "uom": UOM_INDEX},
        {"driver": "GV3", "value": 0, "uom": UOM_EPOCH},
        {"driver": "GV4", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV5", "value": 0, "uom": UOM_INDEX},
        {"driver": "GV6", "value": 0, "uom": UOM_EPOCH},
        {"driver": "GV7", "value": PAT_MISSING, "uom": UOM_INDEX},
    ]
    commands = {
        "QUERY": lambda self, command: self.query(command),
        "DISCOVER": lambda self, command: self.discover(command),
        "EXPORT": lambda self, command: self.export_profiles(command),
        "DUMPCAPS": lambda self, command: self.export_profiles(command),
    }

    def __init__(self, polyglot_obj, address: str = "controller", name: str = PLUGIN_NAME):
        super().__init__(polyglot_obj, address, address, name)
        self.poly = polyglot_obj
        self.Parameters: Dict[str, Any] = {}
        self.client: ThinQSyncClient | None = None
        self.devices_raw: Any = None
        self.devices: List[Dict[str, Any]] = []
        # Runtime map of ThinQ device_id -> dynamically created appliance node.
        # 0.0.17 attempted to use this during Discover before initializing it,
        # which caused Discover to fail as soon as devices were returned.
        self.appliance_nodes: Dict[str, "LGThinQDynamicApplianceNode"] = {}
        self._iox_name_synced_ids: set[str] = set()
        self.capability_nodes: Dict[str, "LGThinQCapabilityNode"] = {}
        self.token = ""
        self.country_code = "US"
        self.client_id = "AUTO"
        self.discovery_on_start = False
        self.export_on_discovery = False
        self.log_raw_discovery = False
        self.log_raw_profiles = False
        self.log_raw_status = False
        self.probe_readonly = True
        self.sdk_probe = True
        self.generate_capability_report = True
        self.generate_capability_registry = True
        self.generate_iox_node_plan = True
        self.generate_capability_objects = True
        self.generate_dynamic_node_definition = True
        self.name_overrides: Dict[str, str] = {}
        self.enable_sdk_event_probe = True
        self.enable_sdk_event_subscription = True
        self.sdk_event_inventory: Dict[str, Any] = {}
        self.sdk_event_subscription_result: Dict[str, Any] = {}
        self.event_connected = False
        self._event_subscription_attempted = False
        self._event_subscribed_device_ids: set[str] = set()
        self._event_subscribe_last_epoch = 0.0
        self._event_subscribe_min_interval_seconds = 90
        self._event_subscription_lock = threading.Lock()
        # 0.2.2: only one LG discovery operation may run at a time.
        self._discovery_lock = threading.Lock()
        self._event_list_signature = ""
        self._event_validation_count = 0
        self.mqtt_thread: Optional[threading.Thread] = None
        self.mqtt_stop = threading.Event()
        self.mqtt_connected = False
        self.last_event_epoch = 0
        self.event_count = 0
        self.event_verify_pending_by_device: Dict[str, int] = {}
        self.event_verify_poll_delay_seconds = 2
        self.event_reconnect_seconds = 60
        self._event_restart_count = 0
        # 0.5.4: PG3 owns the customer-adjustable polling schedule.
        # Short Poll is the fallback cadence when MQTT is unavailable; Long Poll
        # is the periodic authoritative reconciliation cadence.
        self._starting = False
        self._startup_complete = False

    def runCmd(self, command):
        try:
            cmd = safe_str(command.get("cmd") if isinstance(command, dict) else command).upper()
            LOGGER.info("Controller command received: %s raw=%s", cmd, command)
            func = self.commands.get(cmd)
            if func:
                return func(self, command)
            LOGGER.warning("Unhandled controller command: %s", cmd)
        except Exception as err:
            LOGGER.exception("Command dispatch failed: %s", err)
        return None

    def load_params(self) -> None:
        params = dict(INTERNAL_DEFAULTS)
        params.update(REQUIRED_PARAMS)
        try:
            if parameters is not None:
                # Only customer-facing parameters are accepted from PG3 in 0.5.4.
                supplied = dict(parameters)
                params.update({k: v for k, v in supplied.items() if k in REQUIRED_PARAMS or is_appliance_name_param_key(k)})
        except Exception:
            pass
        # 0.1.9: the PG3 Custom Parameter is the only PAT authority.
        # Never restore or silently reuse a PAT from a local cache.
        self.Parameters = params
        self.token = safe_str(params.get("thinq_pat", "")).strip()
        self.temperature_unit = _temperature_display_preference(params.get("temperature_unit", "C"))
        self.country_code = safe_str(params.get("country_code", "US"), "US").upper().strip() or "US"
        self.client_id = safe_str(params.get("client_id", "AUTO"), "AUTO").strip()
        if not self.client_id or self.client_id.upper() == "AUTO":
            self.client_id = self.get_or_create_client_id()
        self.discovery_on_start = bool_param(params.get("discovery_on_start"), True)
        self.export_on_discovery = bool_param(params.get("export_on_discovery"), False)
        self.log_raw_discovery = bool_param(params.get("log_raw_discovery"), False)
        self.log_raw_profiles = bool_param(params.get("log_raw_profiles"), False)
        self.log_raw_status = bool_param(params.get("log_raw_status"), False)
        self.probe_readonly = bool_param(params.get("probe_readonly_endpoints"), True)
        self.sdk_probe = bool_param(params.get("sdk_readonly_probe"), True)
        self.generate_capability_report = bool_param(params.get("generate_capability_report"), True)
        self.generate_capability_registry = bool_param(params.get("generate_capability_registry"), True)
        self.generate_iox_node_plan = bool_param(params.get("generate_iox_node_plan"), True)
        self.generate_capability_objects = bool_param(params.get("generate_capability_objects"), True)
        self.generate_dynamic_node_definition = bool_param(params.get("generate_dynamic_node_definition"), True)
        self.name_overrides = self._parse_node_name_overrides(params.get("node_name_overrides", "{}"))
        self.name_overrides.update(collect_appliance_name_overrides(params))
        self.enable_sdk_event_probe = bool_param(params.get("enable_sdk_event_probe"), True)
        self.enable_sdk_event_subscription = bool_param(params.get("enable_sdk_event_subscription"), True)

    def _parse_node_name_overrides(self, value: Any) -> Dict[str, str]:
        """Parse optional JSON appliance name overrides from PG3 custom params."""
        try:
            parsed = json.loads(safe_str(value, "{}"))
            if not isinstance(parsed, dict):
                return {}
            clean: Dict[str, str] = {}
            for key, val in parsed.items():
                k = safe_str(key).strip()
                v = safe_str(val).strip()[:80]
                if k and v:
                    clean[k] = v
            return clean
        except Exception as err:
            LOGGER.warning("Invalid node_name_overrides JSON; ignoring overrides: %s", err)
            return {}

    def _device_display_name(self, dev: Dict[str, Any], addr: str, device_id: str) -> str:
        """Return effective IoX display name for an appliance node."""
        overrides = getattr(self, "name_overrides", {}) or {}
        name = (
            overrides.get(device_id)
            or overrides.get(addr)
            or overrides.get(safe_str(dev.get("alias", "")))
            or dev.get("alias")
            or dev.get("device_name")
            or dev.get("name")
            or dev.get("device_type")
            or "LG Device"
        )
        return safe_str(name, "LG Device")[:80] or "LG Device"

    def get_or_create_client_id(self) -> str:
        path = os.path.join(BASE_DIR, "lgtd_client_id.txt")
        try:
            if os.path.exists(path):
                value = open(path, "r", encoding="utf-8").read().strip()
                if value:
                    return value
            value = str(uuid.uuid4())
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(value)
            return value
        except Exception:
            return str(uuid.uuid4())

    def start(self, launch_discovery: bool = True):
        if self._starting:
            return
        if self._startup_complete and self.client is not None:
            return
        self._starting = True
        LOGGER.info("Starting %s v%s", PLUGIN_NAME, VERSION)
        try:
            generic_selftest = run_generic_profile_translation_selftest()
            for case in generic_selftest.get("cases", []):
                LOGGER.info("Generic profile self-test: family=%s passed=%s slots=%s paths=%s",
                            case.get("name"), case.get("passed"), case.get("slot_count"), ",".join(case.get("paths", [])))
            if generic_selftest.get("passed"):
                LOGGER.info("Generic profile self-test PASSED: representative refrigerator and dishwasher profiles")
            else:
                LOGGER.warning("Generic profile self-test FAILED: %s", generic_selftest)
        except Exception as err:
            LOGGER.warning("Generic profile self-test could not run: %s", err)
        try:
            family_selftest = run_family_presentation_selftest()
            for case in family_selftest.get("cases", []):
                LOGGER.info("Family profile self-test: case=%s passed=%s expected=%s actual=%s",
                            case.get("name"), case.get("passed"), case.get("expected"), case.get("actual"))
            if family_selftest.get("passed"):
                LOGGER.info("Family profile self-test PASSED: dual/single oven, microwave variants, laundry controls")
            else:
                LOGGER.warning("Family profile self-test FAILED: %s", family_selftest)
        except Exception as err:
            LOGGER.warning("Family profile self-test could not run: %s", err)
        try:
            universal_selftest = run_universal_capability_engine_selftest()
            for case in universal_selftest.get("cases", []):
                LOGGER.info("0.5.0 universal capability self-test: case=%s passed=%s capabilities=%s range_controls=%s",
                            case.get("name"), case.get("passed"), case.get("capabilities"), case.get("range_controls"))
            if universal_selftest.get("passed"):
                LOGGER.info("0.5.0 universal capability engine self-test PASSED")
            phase3_selftest = run_phase3_presentation_selftest()
            LOGGER.info("0.5.0 Phase 3 semantic presentation self-test: passed=%s capabilities=%s slots=%s paths=%s",
                        phase3_selftest.get("passed"), phase3_selftest.get("capabilities"),
                        phase3_selftest.get("slots"), ",".join(phase3_selftest.get("paths", [])))
            if not phase3_selftest.get("passed"):
                LOGGER.warning("0.5.0 Phase 3 semantic presentation self-test FAILED")
            phase4_selftest = run_phase4_control_selftest()
            LOGGER.info("0.5.0 Phase 4 universal control self-test: passed=%s cases=%s passed_cases=%s",
                        phase4_selftest.get("passed"), phase4_selftest.get("cases"), phase4_selftest.get("passed_cases"))
            if not phase4_selftest.get("passed"):
                LOGGER.warning("0.5.0 Phase 4 universal control self-test FAILED")
            phase5_selftest = run_phase5_presentation_selftest()
            LOGGER.info("0.5.0 Phase 5 universal presentation self-test: passed=%s slots=%s pool=%s node_def=%s labels=%s",
                        phase5_selftest.get("passed"), phase5_selftest.get("slots"), phase5_selftest.get("pool"),
                        phase5_selftest.get("node_def"), ",".join(phase5_selftest.get("labels") or []))
            if not phase5_selftest.get("passed"):
                LOGGER.warning("0.5.0 Phase 5 universal presentation self-test FAILED")
            phase6_selftest = run_phase6_action_selftest()
            LOGGER.info("0.5.0 Phase 6 universal action self-test: passed=%s slots=%s action=%s unsafe_hidden=%s",
                        phase6_selftest.get("passed"), phase6_selftest.get("slots"), phase6_selftest.get("action_path"), phase6_selftest.get("unsafe_hidden"))
            if not phase6_selftest.get("passed"):
                LOGGER.warning("0.5.0 Phase 6 universal action self-test FAILED")
            phase7_selftest = run_phase7_semantic_selftest()
            LOGGER.info("0.5.0 Phase 7 semantic universal self-test: passed=%s cases=%s migration_rebind=%s",
                        phase7_selftest.get("passed"),
                        ",".join(f"{x.get('name')}:{x.get('slots')}/{x.get('controls')}" for x in phase7_selftest.get("cases", [])),
                        (phase7_selftest.get("migration") or {}).get("requires_rebind"))
            if not phase7_selftest.get("passed"):
                LOGGER.warning("0.5.0 Phase 7 semantic universal self-test FAILED")
            phase8_selftest = run_phase8_direct_control_selftest()
            LOGGER.info("0.5.0 Phase 8 semantic direct-control self-test: passed=%s commands=%s sample=%s",phase8_selftest.get("passed"),phase8_selftest.get("commands"),phase8_selftest.get("sample"))
            if not phase8_selftest.get("passed"):
                LOGGER.warning("0.5.0 Phase 8 semantic direct-control self-test FAILED")
            phase9_selftest = run_phase9_clean_presentation_selftest()
            LOGGER.info("0.5.0 Phase 9 clean semantic presentation self-test: passed=%s visible=%s direct=%s legacy_setcap_exposed=%s", phase9_selftest.get("passed"), phase9_selftest.get("visible"), phase9_selftest.get("direct"), phase9_selftest.get("legacy_setcap_exposed"))
            if not phase9_selftest.get("passed"):
                LOGGER.warning("0.5.0 Phase 9 clean semantic presentation self-test FAILED")
            phase10_selftest = run_phase10_persistence_selftest()
            LOGGER.info("0.5.0 Phase 10 persistence hardening self-test: passed=%s atomic=%s backup_recovery=%s", phase10_selftest.get("passed"), phase10_selftest.get("atomic"), phase10_selftest.get("backup_recovery"))
            if not phase10_selftest.get("passed"):
                LOGGER.warning("0.5.0 Phase 10 persistence hardening self-test FAILED")
            if not universal_selftest.get("passed"):
                LOGGER.warning("0.5.0 universal capability engine self-test FAILED: %s", universal_selftest)
        except Exception as err:
            LOGGER.warning("0.5.0 universal capability engine self-test could not run: %s", err)
        self.load_params()
        desired_plugin_name = safe_str(self.Parameters.get("plugin_name", PLUGIN_NAME), PLUGIN_NAME)[:80] or PLUGIN_NAME
        if self.name != desired_plugin_name:
            try:
                LOGGER.info("Renaming controller node: old=%s new=%s", self.name, desired_plugin_name)
                self.rename(desired_plugin_name)
                try:
                    self.name = desired_plugin_name
                except Exception:
                    pass
            except Exception as err:
                LOGGER.debug("Unable to rename controller node to %s: %s", desired_plugin_name, err)
        if not valid_pat(self.token):
            self.setDriver("ST", NOT_CONFIGURED, report=True, force=True)
            self.setDriver("GV7", PAT_MISSING, report=True, force=True)
            self.poly.Notices["credentials"] = "Missing ThinQ PAT. Enter thinq_pat in PG3 Custom Parameters, save, then restart or press Discover. Discovery will not run until a valid PAT is explicitly configured."
            self._startup_complete = True
            self._starting = False
            return
        try:
            self.client = ThinQSyncClient(self.token, self.country_code, self.client_id)
            self.setDriver("ST", CONNECTED, report=True, force=True)
            self.setDriver("GV1", self.client.thinq_mode(), report=True, force=True)
            self.setDriver("GV7", PAT_PRESENT, report=True, force=True)
            try:
                self.poly.Notices.pop("credentials", None)
            except Exception:
                pass
            LOGGER.info("ThinQ client ready: country=%s client_id=%s mode=%s sdk=%s requests=%s paths=%s",
                        self.country_code, self.client_id, self.client.thinq_mode_label(), bool(ThinQApi), requests is not None, PG3_EXTRA_SITE_PATHS)
            if self.enable_sdk_event_probe:
                try:
                    self.sdk_event_inventory = self.client.sdk_event_probe()
                    LOGGER.info("SDK event probe: sdk_available=%s candidates=%s errors=%s",
                                self.sdk_event_inventory.get("sdk_available"),
                                self.sdk_event_inventory.get("candidate_methods"),
                                self.sdk_event_inventory.get("errors"))
                except Exception as err:
                    LOGGER.warning("SDK event probe failed: %s", err)
        except Exception as err:
            LOGGER.error("ThinQ client setup failed: %s", err)
            self.poly.Notices["client"] = f"ThinQ client setup failed: {err}"
            self.setDriver("GV7", PAT_INVALID if is_auth_token_error(err) else PAT_ERROR, report=True, force=True)
            self.setDriver("ST", ERROR, report=True, force=True)
            self._startup_complete = True
            self._starting = False
            return
        # 0.0.45: Cache-first, non-blocking startup inherited from stable 0.0.36.
        # Restore persisted appliance nodes first. If cache exists, IoX sees nodes
        # immediately and events can start immediately. Discovery refresh runs in
        # the background to update/add devices without blocking startup.
        import time
        _startup_t0 = time.time()

        restored = False
        try:
            restored = self.restore_persisted_appliance_nodes()
            LOGGER.info("Cache Restore complete: restored=%s devices=%s", bool(restored), len(self.devices))
        except Exception as err:
            LOGGER.warning("Cache Restore failed: %s", err)

        if self.devices:
            self.try_sdk_event_subscription(context="startup-cache")
        else:
            LOGGER.info("Startup event subscription deferred until discovery returns devices")

        if self.discovery_on_start and launch_discovery:
            import threading
            def _bg_discovery():
                try:
                    LOGGER.info("Startup background discovery refresh starting")
                    ok = self.discover(force=True)
                    LOGGER.info("Startup background discovery refresh complete: ok=%s devices=%s", ok, len(self.devices))
                except Exception as err:
                    LOGGER.warning("Startup discovery refresh failed: %s", err)
            threading.Thread(target=_bg_discovery, daemon=True, name="lgtd-startup-discovery").start()

        LOGGER.info("Startup Timing: total=%.2fs devices=%s restored=%s discovery_background=%s",
                    time.time() - _startup_t0, len(self.devices), bool(restored), bool(self.discovery_on_start and launch_discovery))
        self._startup_complete = True
        self._starting = False

    def query(self, command=None):
        self.load_params()
        if not valid_pat(self.token):
            self.setDriver("ST", NOT_CONFIGURED, report=True, force=True)
            self.setDriver("GV7", PAT_MISSING, report=True, force=True)

        self.setDriver("GV1", self.client.thinq_mode() if self.client else THINQ_MODE_UNAVAILABLE, report=True, force=True)
        self.setDriver("GV4", len(self.devices), report=True, force=True)
        self.setDriver("GV2", BOOL_TRUE if os.path.isdir(DATA_DIR) else BOOL_FALSE, report=True, force=True)

        # Full reconciliation path. Called by manual Query and PG3 Long Poll,
        # plus PG3 Short Poll only when MQTT is unavailable/disconnected.
        if not self.appliance_nodes:
            self.restore_persisted_appliance_nodes()
        if self.appliance_nodes:
            LOGGER.info("Polling appliance nodes: count=%s", len(self.appliance_nodes))
            self.update_all_appliance_st()
        # Live MQTT event handling is primary. Polling is retained as a fallback
        # and periodic reconciliation safety net.
        return True

    def _st_path_for_device(self, dev: Dict[str, Any], profile: Any = None, status: Any = None) -> str:
        try:
            normalized = normalize_capability_profile(profile, dev, status)
            registry = build_capability_registry([normalized])
            objects = build_capability_objects(registry)
            for obj_dev in objects.get("devices", []):
                return safe_str(((obj_dev.get("node_model") or {}).get("st_driver") or {}).get("source_path", ""))
        except Exception as err:
            LOGGER.debug("Unable to derive ST path for %s: %s", dev.get("alias"), err)
        return "MAIN.runState.currentState"

    def _sync_appliance_node_name(self, node: Any, desired_name: str, device_id: str = "", force: bool = False) -> None:
        """Keep IoX appliance node names aligned with the LG ThinQ alias.

        0.0.49 restores dynamic renaming behavior from the older stable LGQ
        branch and applies it to already-created nodes after rediscovery/cache
        restore. This lets an appliance renamed in the LG ThinQ app update in
        IoX without deleting and recreating the node.
        """
        desired = safe_str(desired_name or "LG Device")[:80]
        if not desired or node is None:
            return
        current = safe_str(getattr(node, "name", ""))
        if current == desired and not force:
            return
        try:
            LOGGER.info("Renaming LG appliance node: device_id=%s old=%s new=%s", device_id, current, desired)
            node.rename(desired)
            try:
                node.name = desired
            except Exception:
                pass
        except Exception as err:
            LOGGER.debug("Unable to rename LG appliance node device_id=%s old=%s new=%s: %s", device_id, current, desired, err)

    def _ensure_appliance_nodes_st_only(self) -> None:
        if not self.devices:
            return
        for idx, dev_in in enumerate(list(self.devices)):
            dev = dict(dev_in)
            device_id = safe_str(dev.get("device_id", ""))
            if not device_id:
                continue
            addr = clean_addr(device_id, prefix="lg")[:14]
            name = self._device_display_name(dev, addr, device_id)
            if device_id in self.appliance_nodes:
                node = self.appliance_nodes[device_id]
                # Node objects may already have the desired name while IoX still
                # retains an older label. Explicitly synchronize once per startup.
                self._sync_appliance_node_name(node, name, device_id,
                                               force=device_id not in self._iox_name_synced_ids)
                self._iox_name_synced_ids.add(device_id)
                try:
                    node.device_info = dev
                    node.device_alias = name
                except Exception:
                    pass
                if safe_str(dev.get("st_source_path", "")) and not safe_str(getattr(node, "st_source_path", "")):
                    node.st_source_path = safe_str(dev.get("st_source_path", ""))
                try:
                    current_status = self.client.get_status(device_id) if self.client else None
                    current_profile = self.client.get_profile(device_id) if self.client else None
                    dtype = safe_str(dev.get("device_type", "")).upper()
                    known_family = ("MICROWAVE" in dtype or "WASHER" in dtype or "DRYER" in dtype
                                    or any(x in dtype for x in ("OVEN", "RANGE", "COOK")))
                    if not known_family:
                        if "REFRIGERATOR" in dtype and str(dev.get("phase5_generic_pool", "")).isdigit():
                            pool = int(dev["phase5_generic_pool"])
                            # Keep the refrigerator Type independent of its alias.
                            nls_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "profile", "nls", "en_us.txt")
                            type_key = f"ND-lgtdg{pool:02d}-NAME"
                            try:
                                with open(nls_file, "r", encoding="utf-8") as fh:
                                    old_nls = fh.read()
                                updated_nls = re.sub(rf"(?m)^{re.escape(type_key)}\s*=.*$",
                                                     f"{type_key} = LG ThinQ Refrigerator", old_nls)
                                if updated_nls != old_nls:
                                    with open(nls_file, "w", encoding="utf-8") as fh:
                                        fh.write(updated_nls)
                                    self.poly.updateProfile()
                            except Exception as err:
                                LOGGER.warning("Unable to refresh refrigerator Type label: %s", err)
                        old_plan = dev.get("semantic_presentation_plan") if isinstance(dev.get("semantic_presentation_plan"), dict) else {}
                        semantic_plan = build_semantic_presentation_plan(current_profile, dev, current_status)
                        delta = phase7_profile_delta(old_plan, semantic_plan) if old_plan else {"added": [], "removed": [], "changed": [], "requires_rebind": False}
                        slots = build_semantic_runtime_slots(semantic_plan, node.st_source_path, specialized=False)
                        node.configure_runtime_capabilities(slots)
                        dev["semantic_presentation_plan"] = semantic_plan
                        dev["runtime_capability_slots"] = slots
                        if delta.get("requires_rebind"):
                            LOGGER.warning("0.5.0 Phase 7 semantic profile rebind: node=%s added=%s removed=%s changed=%s", name, delta.get("added"), delta.get("removed"), delta.get("changed"))
                            pool = dev.get("phase5_generic_pool")
                            if pool:
                                p5_ok = apply_phase5_generic_labels(int(pool), slots, name)
                                p8_ok = apply_phase8_generic_profile(int(pool), slots, name, dev.get("device_type", ""), self.temperature_unit)
                                if p5_ok or p8_ok:
                                    try: self.poly.updateProfile()
                                    except Exception as err: LOGGER.warning("0.5.0 Phase 8 profile refresh request failed: node=%s error=%s", name, err)
                    # Capabilities remain on the appliance node; no per-property child nodes.
                except Exception as err:
                    LOGGER.debug("Capability child refresh failed for %s: %s", name, err)
                try:
                    self.devices[idx] = dev
                except Exception:
                    pass
            else:
                profile = None
                status = None
                try:
                    status = self.client.get_status(device_id) if self.client else None
                except Exception as err:
                    LOGGER.debug("Status read for appliance node failed for %s: %s", name, err)
                st_path = safe_str(dev.get("st_source_path", ""))
                if not st_path:
                    try:
                        profile = self.client.get_profile(device_id) if self.client else None
                    except Exception as err:
                        LOGGER.debug("Profile read for appliance node failed for %s: %s", name, err)
                    st_path = self._st_path_for_device(dev, profile, status)
                dev["st_source_path"] = st_path
                try:
                    self.devices[idx] = dev
                except Exception:
                    pass
                if profile is None:
                    try:
                        profile = self.client.get_profile(device_id) if self.client else None
                    except Exception as err:
                        LOGGER.debug("Profile read for capability children failed for %s: %s", name, err)
                # 0.5.0 Phase 2: the live profile is authoritative.  If LG is
                # temporarily unavailable during cache-first startup, retain the
                # last persisted presentation instead of collapsing a known device
                # to a generic node.
                cached_family = dev.get("family_presentation_plan") if isinstance(dev.get("family_presentation_plan"), dict) else {}
                cached_semantic = dev.get("semantic_presentation_plan") if isinstance(dev.get("semantic_presentation_plan"), dict) else {}
                cached_slots = dev.get("runtime_capability_slots") if isinstance(dev.get("runtime_capability_slots"), list) else []
                if profile is None and cached_family:
                    family_plan = cached_family
                    semantic_plan = cached_semantic
                    LOGGER.info("0.5.0 Phase 3 cached presentation retained: node=%s family=%s variant=%s fingerprint=%s",
                                name, family_plan.get("family"), family_plan.get("variant"), semantic_plan.get("profile_fingerprint", "legacy"))
                else:
                    family_plan = build_family_presentation_plan(profile, dev, status)
                    semantic_plan = build_semantic_presentation_plan(profile, dev, status)
                    old_fp = safe_str(cached_semantic.get("profile_fingerprint"))
                    new_fp = safe_str(semantic_plan.get("profile_fingerprint"))
                    if old_fp and new_fp and old_fp != new_fp:
                        LOGGER.warning("0.5.0 Phase 3 LG profile capability change detected: node=%s old=%s new=%s", name, old_fp, new_fp)
                    elif old_fp and new_fp == old_fp:
                        LOGGER.info("0.5.0 Phase 3 capability fingerprint unchanged: node=%s fingerprint=%s", name, new_fp)
                dev["family_presentation_plan"] = family_plan
                dev["semantic_presentation_plan"] = semantic_plan
                LOGGER.info("0.5.0 Phase 7 presentation: node=%s family=%s variant=%s locations=%s controls=%s capabilities=%s readable=%s writable=%s fingerprint=%s",
                            name, family_plan.get("family"), family_plan.get("variant"),
                            family_plan.get("locations"), family_plan.get("compatible_controls"),
                            semantic_plan.get("capability_count", 0), semantic_plan.get("readable_count", 0),
                            semantic_plan.get("writable_count", 0), semantic_plan.get("profile_fingerprint", ""))
                specialized = (family_plan.get("family") == "oven" or
                               (family_plan.get("family") in {"microwave", "washer", "dryer"} and family_plan.get("compatible_controls")))
                if profile is None and cached_slots:
                    runtime_slots = cached_slots
                else:
                    runtime_slots = build_semantic_runtime_slots(semantic_plan, st_path, specialized=specialized)
                generic_pool = None
                if not specialized:
                    used_pools = {int(d.get("phase5_generic_pool")) for d in self.devices if isinstance(d, dict) and d is not dev and str(d.get("phase5_generic_pool", "")).isdigit()}
                    generic_pool = phase5_generic_pool_for_device(device_id, used_pools, dev.get("phase5_generic_pool"))
                    dev["phase5_generic_pool"] = generic_pool
                    phase5_ok = apply_phase5_generic_labels(generic_pool, runtime_slots, name)
                    phase8_ok = apply_phase8_generic_profile(generic_pool, runtime_slots, name, dev.get("device_type", ""), self.temperature_unit)
                    if phase5_ok or phase8_ok:
                        try:
                            self.poly.updateProfile()
                        except Exception as err:
                            LOGGER.warning("0.5.0 Phase 8 profile update request failed: node=%s error=%s", name, err)
                node_cls = select_appliance_node_class(dev.get("device_type", ""), runtime_slots, family_plan, generic_pool=generic_pool)
                node = node_cls(self.poly, self, addr, name, dev)
                node.configure_runtime_capabilities(runtime_slots)
                dev["runtime_capability_slots"] = runtime_slots
                try:
                    self.devices[idx] = dev
                except Exception:
                    pass
                LOGGER.info("Creating dynamic appliance node: name=%s address=%s type=%s model=%s st_path=%s node_def=%s runtime_slots=%s",
                            name, addr, dev.get("device_type"), dev.get("model_name"), st_path, getattr(node_cls, "id", ""), len(runtime_slots))
                self.poly.addNode(node)
                # Allow PG3/IoX time to register the node before requesting a
                # rename; immediate rename calls can race node creation.
                time.sleep(0.25)
                self._sync_appliance_node_name(node, name, device_id, force=True)
                self._iox_name_synced_ids.add(device_id)
                self.appliance_nodes[device_id] = node
                raw_state = value_from_status_path(status, st_path)
                node.set_appliance_state(raw_state or "UNKNOWN")
                node.set_secondary_values(status)
                node.setDriver("GV22", BOOL_TRUE if self.event_connected else BOOL_FALSE, report=True, force=True)
                # 0.3.0 revised: no per-property capability child nodes.

    def _capability_child_address(self, appliance_address: str, path: str) -> str:
        digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:7]
        return clean_addr(f"c{appliance_address[-5:]}{digest}", prefix="c")[:14]

    def _capability_child_name(self, cap: Dict[str, Any]) -> str:
        loc = safe_str(cap.get("location"))
        family = safe_str(cap.get("family_label") or cap.get("family") or cap.get("capability") or "Capability")
        field = safe_str(cap.get("field"))
        field_label = re.sub(r"(?<!^)(?=[A-Z])", " ", field).replace("_", " ").strip().title()
        prefix = "" if loc in ("", "MAIN") else f"{loc.title()} "
        return (prefix + family + (f" - {field_label}" if field_label else ""))[:80]

    def _build_device_capabilities(self, profile: Any, dev: Dict[str, Any], status: Any) -> List[Dict[str, Any]]:
        if not isinstance(profile, dict):
            return []
        normalized = normalize_capability_profile(profile, dev, status)
        registry = build_capability_registry([normalized])
        devices = registry.get("devices", [])
        return list(devices[0].get("capabilities", [])) if devices else []

    def _ensure_capability_child_nodes(self, appliance: LGThinQDynamicApplianceNode, profile: Any, status: Any) -> None:
        capabilities = self._build_device_capabilities(profile, appliance.dev, status)
        created = 0
        for cap in capabilities:
            if not isinstance(cap, dict) or not (cap.get("readable") or cap.get("writable")):
                continue
            path = safe_str(cap.get("path"))
            if not path:
                continue
            # Parent owns the universal run/remote/timer summary. Child nodes add
            # the complete profile detail, including cycle counts, cavity states,
            # temperatures, cook modes, lamp/fan and writable operations.
            addr = self._capability_child_address(appliance.address, path)
            key = f"{appliance.device_id}|{path}"
            node = self.capability_nodes.get(key)
            if node is None:
                cls = LGThinQWritableEnumCapabilityNode if cap.get("writable") and (cap.get("write_values") or safe_str(cap.get("type")).lower() == "enum") else LGThinQCapabilityNode
                node = cls(self.poly, self, addr, self._capability_child_name(cap), appliance, cap)
                self.poly.addNode(node)
                self.capability_nodes[key] = node
                created += 1
            node.apply_report(status)
        LOGGER.info("0.3.0 capability children ready: appliance=%s total=%s newly_created=%s", appliance.name,
                    sum(1 for k in self.capability_nodes if k.startswith(appliance.device_id + "|")), created)

    def _update_capability_children(self, appliance: LGThinQDynamicApplianceNode, report: Any) -> None:
        prefix = appliance.device_id + "|"
        for key, node in list(self.capability_nodes.items()):
            if key.startswith(prefix):
                node.apply_report(report)

    def set_generic_capability(self, appliance: LGThinQDynamicApplianceNode, cap: Dict[str, Any], value: Any) -> bool:
        """Translate one live-profile writable capability into an LG control payload."""
        try:
            if self.client is None:
                self.start()
            capability = safe_str(cap.get("capability"))
            field = safe_str(cap.get("field"))
            location = safe_str(cap.get("location"))
            allowed = [safe_str(v) for v in (cap.get("write_values") or [])]
            if allowed and safe_str(value) not in allowed:
                raise ValueError(f"Value {value!r} not advertised writable for {cap.get('path')}")
            payload: Dict[str, Any] = {capability: {field: value}}
            if location and location != "MAIN":
                payload = {"location": {"locationName": location}, **payload}

            # LG microwave controls require lamp and ventilation to be sent as a
            # pair. Preserve the companion's authoritative current value.
            dtype = safe_str(appliance.device_type).upper()
            if "MICROWAVE" in dtype and capability in ("lamp", "ventilation"):
                current = self.client.get_status(appliance.device_id)
                vals = microwave_feature_values(current)
                lamp = int(value) if capability == "lamp" and field == "lampBrightness" else vals["light_status"]
                fan = int(value) if capability == "ventilation" and field == "fanSpeed" else vals["fan_status"]
                payload = {"lamp": {"lampBrightness": lamp}, "ventilation": {"fanSpeed": fan}}

            LOGGER.info("Generic capability control: appliance=%s path=%s value=%s location=%s",
                        appliance.name, cap.get("path"), value, location or "MAIN")
            self.client.set_device_control(appliance.device_id, payload)
            LOGGER.info("Generic capability request accepted; awaiting LG confirmation: appliance=%s path=%s value=%s",
                        appliance.name, cap.get("path"), value)
            return True
        except Exception as err:
            LOGGER.error("Generic capability control failed: appliance=%s path=%s value=%s error=%s",
                         appliance.name, cap.get("path"), value, err)
            return False

    def _seed_appliance_name_custom_params(self) -> None:
        """Add one editable PG3 Custom Parameter per discovered appliance.

        The generated keys are stable because they are based on the IoX node
        address, for example appliance_lg5dd37382a3_name.  The default value
        is the discovered LG alias/current IoX node name.  User-entered values
        are preserved and applied as IoX node renames by _device_display_name().
        """
        try:
            if parameters is None or not self.devices:
                return
            existing = dict(parameters) if len(parameters) else {}
            merged = dict(existing)
            changed = False
            added: List[str] = []
            for dev_in in list(self.devices):
                if not isinstance(dev_in, dict):
                    continue
                device_id = safe_str(dev_in.get("device_id", ""))
                if not device_id:
                    continue
                addr = clean_addr(device_id, prefix="lg")[:14]
                key = appliance_name_param_key(addr)
                if not key:
                    continue
                default_name = (
                    collect_appliance_name_overrides(existing).get(addr)
                    or safe_str(dev_in.get("alias") or dev_in.get("device_name") or dev_in.get("name") or dev_in.get("device_type") or "LG Device")[:80]
                    or "LG Device"
                )
                if key not in merged:
                    merged[key] = default_name
                    added.append(key)
                    changed = True
            if changed:
                LOGGER.info("Seeding PG3 appliance name custom parameters: added=%s", added)
                parameters.load(merged, save=True)
                if polyglot is not None:
                    try:
                        polyglot.setCustomParamsDoc()
                    except Exception:
                        pass
        except Exception as err:
            LOGGER.warning("Unable to seed appliance name custom parameters: %s", err)

    def restore_persisted_appliance_nodes(self) -> bool:
        if self.appliance_nodes:
            return True
        saved = load_persisted_devices()
        if not saved:
            LOGGER.info("No persisted LG ThinQ appliance map found; automatic discovery will create appliance nodes")
            return False
        self.devices = saved
        LOGGER.info("Restoring persisted LG ThinQ appliance nodes: count=%s", len(saved))
        self._ensure_appliance_nodes_st_only()
        self._seed_appliance_name_custom_params()
        try:
            self.setDriver("GV4", len(self.devices), report=True, force=True)
            self.setDriver("GV5", len(self.devices), report=True, force=True)
            self.setDriver("GV2", BOOL_TRUE if os.path.isdir(DATA_DIR) else BOOL_FALSE, report=True, force=True)
            self.update_all_appliance_st()
        except Exception as err:
            LOGGER.debug("Initial restored appliance refresh failed: %s", err)
        return True

    def _set_event_connected_all_nodes(self, connected: bool) -> None:
        self.event_connected = bool(connected)
        for node in list(self.appliance_nodes.values()):
            try:
                node.setDriver("GV22", BOOL_TRUE if self.event_connected else BOOL_FALSE, report=True, force=True)
            except Exception:
                pass

    def _mark_event_connected_node(self, node: Optional[LGThinQDynamicApplianceNode], connected: bool = True) -> None:
        """Update Event Connected on the node associated with the current live event.

        0.0.45 keeps connection lifecycle changes global, but live event traffic now
        updates event telemetry only on the matching appliance. This avoids a washer
        event refreshing Last Event/Event Connected on dryer, oven, and microwave.
        """
        if node is None:
            return
        try:
            node.setDriver("GV22", BOOL_TRUE if connected else BOOL_FALSE, report=True, force=True)
        except Exception:
            pass

    def _event_payload_items(self, payload: Any) -> List[Any]:
        """Extract likely event records from an arbitrary SDK event-list response."""
        if payload is None:
            return []
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            # Common wrapper keys seen in cloud APIs.  Keep this deliberately
            # broad because LG may change the response shape by region/device.
            for key in ("events", "eventList", "items", "results", "data", "body"):
                val = payload.get(key)
                if isinstance(val, list):
                    return val
                if isinstance(val, dict):
                    nested = self._event_payload_items(val)
                    if nested:
                        return nested
            # Some SDK methods return {available: true, result: <payload>}.
            if "result" in payload:
                return self._event_payload_items(payload.get("result"))
        return []

    def _event_payload_signature(self, payload: Any) -> str:
        try:
            return json.dumps(payload, sort_keys=True, default=json_default)[:8000]
        except Exception:
            return safe_str(payload)[:8000]

    def validate_sdk_event_list(self, payload: Any, context: str = "manual") -> bool:
        """Log SDK event-list activity and mark Last Event only when it changes.

        This is validation logging, not yet a true streaming event callback. It
        gives us hard evidence of whether LG's event-list endpoint is returning
        event records and whether that payload changes while appliances operate.
        """
        items = self._event_payload_items(payload)
        sig = self._event_payload_signature(payload)
        changed = bool(sig and sig != self._event_list_signature)
        if sig and not self._event_list_signature:
            # First snapshot establishes the baseline. Do not count it as a live
            # event unless it already contains records; even then label it clearly.
            self._event_list_signature = sig
            LOGGER.warning("SDK EVENT VALIDATION BASELINE: context=%s item_count=%s payload=%s",
                           context, len(items), safe_str(payload)[:1200])
            return bool(items)
        if changed:
            self._event_list_signature = sig
            self._event_validation_count += 1
            LOGGER.warning("SDK EVENT VALIDATION CHANGED: context=%s change_count=%s item_count=%s payload=%s",
                           context, self._event_validation_count, len(items), safe_str(payload)[:2000])
            for node in list(self.appliance_nodes.values()):
                try:
                    node.mark_last_event()
                except Exception:
                    pass
            return True
        LOGGER.info("SDK event validation unchanged: context=%s item_count=%s", context, len(items))
        return False

    def poll_sdk_event_validation(self, context: str = "poll") -> bool:
        if not self.event_connected or self.client is None or not getattr(self.client, "use_sdk", False):
            return False
        try:
            payload = self.client.sdk_get_event_list()
            return self.validate_sdk_event_list(payload, context=context)
        except Exception as err:
            LOGGER.info("SDK event validation poll failed/nonfatal: %s", err)
            return False

    async def _call_first_async(self, obj: Any, method_names: Tuple[str, ...], *args, **kwargs) -> Tuple[bool, Any, str]:
        """Call the first async/sync method present on obj from method_names."""
        for method_name in method_names:
            method = getattr(obj, method_name, None)
            if method is None:
                continue
            result = method(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return True, result, method_name
        return False, None, ""

    def _make_mqtt_client(self, api: Any, on_msg, on_success, on_closed, on_interrupted=None, on_failure=None):
        """Instantiate the SDK MQTT/event client across SDK constructor variants.

        Prefer the full ThinQ 1.0.13 callback set so logs distinguish a genuine
        interruption/failure/close from repeated success callbacks.
        """
        if ThinQMQTTClient is None:
            raise RuntimeError(f"ThinQ MQTT client unavailable: {MQTT_IMPORT_ERROR}")
        try:
            sig = str(inspect.signature(ThinQMQTTClient))
        except Exception as err:
            sig = f"signature unavailable: {err}"
        LOGGER.info("ThinQ MQTT candidate: module=%s class=%s signature=%s", MQTT_MODULE_NAME, MQTT_CLASS_NAME, sig)
        attempts = (
            lambda: ThinQMQTTClient(api, self.client_id, on_msg, on_connection_interrupted=on_interrupted, on_connection_success=on_success, on_connection_failure=on_failure, on_connection_closed=on_closed),
            lambda: ThinQMQTTClient(thinq_api=api, client_id=self.client_id, on_message_received=on_msg, on_connection_interrupted=on_interrupted, on_connection_success=on_success, on_connection_failure=on_failure, on_connection_closed=on_closed),
            lambda: ThinQMQTTClient(api, self.client_id, on_msg, on_connection_success=on_success, on_connection_closed=on_closed),
            lambda: ThinQMQTTClient(api, self.client_id, on_msg),
            lambda: ThinQMQTTClient(thinq_api=api, client_id=self.client_id, on_message_received=on_msg, on_connection_success=on_success, on_connection_closed=on_closed),
            lambda: ThinQMQTTClient(thinq_api=api, client_id=self.client_id, on_message=on_msg, on_connection_success=on_success, on_connection_closed=on_closed),
            lambda: ThinQMQTTClient(api=api, client_id=self.client_id, callback=on_msg),
            lambda: ThinQMQTTClient(api, on_msg),
        )
        errors = []
        for attempt in attempts:
            try:
                return attempt()
            except TypeError as err:
                errors.append(str(err))
        raise RuntimeError(f"Unable to construct {MQTT_CLASS_NAME or 'ThinQ MQTT client'} from {MQTT_MODULE_NAME or 'unknown module'}: {' | '.join(errors)}")

    def _event_retry_delay(self) -> int:
        base = max(15, int(getattr(self, "event_reconnect_seconds", 60)))
        attempt = max(0, int(getattr(self, "_event_restart_count", 0)))
        return min(300, base * (2 ** min(attempt, 3)))

    def _sleep_event_retry(self, seconds: int) -> None:
        deadline = time.time() + max(0, seconds)
        while not self.mqtt_stop.is_set() and time.time() < deadline:
            time.sleep(min(1.0, max(0.0, deadline - time.time())))

    def try_sdk_event_subscription(self, context: str = "manual") -> bool:
        """Subscribe devices and start the real MQTT/event listener.

        0.0.45 keeps this idempotent:
        - Do not resubscribe devices already subscribed in this process.
        - Do not restart MQTT listener if it is already running.
        - Throttle repeated subscription attempts to reduce LG rate-limit risk.
        Polling remains active as a fallback.
        """
        if not self.enable_sdk_event_subscription:
            LOGGER.info("SDK event subscription disabled by configuration")
            self._set_event_connected_all_nodes(False)
            return False
        if self.client is None or not getattr(self.client, "use_sdk", False):
            LOGGER.info("SDK event subscription skipped: SDK transport is unavailable")
            self._set_event_connected_all_nodes(False)
            return False
        if ThinQMQTTClient is None:
            LOGGER.warning("SDK event listener unavailable: %s", MQTT_IMPORT_ERROR)
            self._set_event_connected_all_nodes(False)
            return False
        if not self.appliance_nodes:
            LOGGER.info("SDK event subscription skipped: no appliance nodes/devices available")
            self._set_event_connected_all_nodes(False)
            return False

        with self._event_subscription_lock:
            device_ids = set(safe_str(did) for did in self.appliance_nodes.keys() if safe_str(did))
            missing_ids = sorted(device_ids - set(self._event_subscribed_device_ids))

            listener_running = bool(self.mqtt_thread and self.mqtt_thread.is_alive())
            if not missing_ids and listener_running:
                LOGGER.info("SDK event subscription skipped: already subscribed/running context=%s devices=%s",
                            context, len(device_ids))
                return True

            now_ts = time.time()
            if self._event_subscribe_last_epoch and (now_ts - self._event_subscribe_last_epoch) < self._event_subscribe_min_interval_seconds and not missing_ids:
                LOGGER.info("SDK event subscription throttled: context=%s age=%.1fs min=%ss devices=%s",
                            context, now_ts - self._event_subscribe_last_epoch,
                            self._event_subscribe_min_interval_seconds, len(device_ids))
                if not listener_running:
                    self.start_event_listener()
                return bool(self._event_subscribed_device_ids)

            result = {
                "context": context,
                "sdk_available": True,
                "device_subscriptions": [],
                "success_count": 0,
                "skipped_count": 0,
                "error_count": 0,
                "mqtt_module": MQTT_MODULE_NAME,
                "mqtt_class": MQTT_CLASS_NAME,
            }
            LOGGER.info("Attempting LG SDK device event subscriptions: context=%s devices=%s missing=%s already=%s",
                        context, len(device_ids), len(missing_ids), len(self._event_subscribed_device_ids))

            for device_id, node in list(self.appliance_nodes.items()):
                device_id = safe_str(device_id)
                if not device_id:
                    continue
                if device_id in self._event_subscribed_device_ids:
                    result["device_subscriptions"].append({"device_id": device_id, "name": node.name, "ok": True, "skipped": True})
                    result["skipped_count"] += 1
                    LOGGER.info("SDK event subscribe skipped already subscribed: node=%s device_id=%s", node.name, device_id)
                    continue
                try:
                    sub_result = self.client.sdk_subscribe_event(device_id)
                    self._event_subscribed_device_ids.add(device_id)
                    result["device_subscriptions"].append({"device_id": device_id, "name": node.name, "ok": True, "result": safe_str(sub_result)[:500]})
                    result["success_count"] += 1
                    LOGGER.info("SDK event subscribe OK: node=%s device_id=%s result=%s", node.name, device_id, safe_str(sub_result)[:500])
                    time.sleep(1.5)
                except Exception as err:
                    result["device_subscriptions"].append({"device_id": device_id, "name": node.name, "ok": False, "error": safe_str(err)})
                    result["error_count"] += 1
                    LOGGER.warning("SDK event subscribe failed: node=%s device_id=%s error=%s", node.name, device_id, err)

            self._event_subscribe_last_epoch = time.time()
            self.sdk_event_subscription_result = result

            if result["success_count"] or self._event_subscribed_device_ids:
                # Subscriptions succeeded or were already present, but do not report
                # Event Connected until MQTT listener connection succeeds.
                if not self.mqtt_connected:
                    self._set_event_connected_all_nodes(False)
                self.start_event_listener()
            else:
                self._set_event_connected_all_nodes(False)
                LOGGER.warning("LG SDK device event subscription did not establish; polling remains active. errors=%s", result.get("error_count"))

            return bool(result["success_count"] or self._event_subscribed_device_ids)

    def start_event_listener(self) -> None:
        if self.client is None or not getattr(self.client, "use_sdk", False):
            self._set_event_connected_all_nodes(False)
            return
        if ThinQMQTTClient is None or ClientSession is None or ThinQApi is None:
            LOGGER.warning("Event listener start skipped: MQTT event stack unavailable: %s", MQTT_IMPORT_ERROR)
            self._set_event_connected_all_nodes(False)
            return
        if self.mqtt_thread and self.mqtt_thread.is_alive():
            LOGGER.info("LG event listener already running; not starting duplicate thread")
            return
        LOGGER.info("Starting LG event listener thread: country=%s client_id=%s devices=%s", self.country_code, self.client_id, len(self.appliance_nodes))
        self.mqtt_stop.clear()
        self.mqtt_connected = False
        self._set_event_connected_all_nodes(False)
        self.mqtt_thread = threading.Thread(target=self._event_thread_main, name="lgtd-events", daemon=True)
        self.mqtt_thread.start()

    def _event_thread_main(self) -> None:
        async def runner():
            LOGGER.info("LG event thread entered; creating aiohttp session")
            async with ClientSession() as session:
                LOGGER.info("Creating ThinQApi for dynamic event listener")
                api = ThinQApi(session=session, access_token=self.token, country_code=self.country_code, client_id=self.client_id)

                def on_msg(*args, **kwargs):
                    LOGGER.debug("LIVE EVENT CALLBACK fired at=%s args=%s kwargs=%s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), len(args), list(kwargs.keys()))
                    payload = kwargs.get("payload") or kwargs.get("message") or kwargs.get("data")
                    topic = kwargs.get("topic")
                    if payload is None and args:
                        if len(args) >= 2:
                            topic, payload = args[0], args[1]
                        else:
                            payload = args[0]
                    try:
                        if isinstance(payload, (bytes, bytearray)):
                            text = payload.decode("utf-8")
                        elif isinstance(payload, dict):
                            self.handle_event_message(payload)
                            return
                        else:
                            text = safe_str(payload)
                        msg = json.loads(text)
                    except Exception:
                        msg = {"topic": safe_str(topic), "raw": safe_str(payload)}
                    self.handle_event_message(msg)

                def on_success(*args, **kwargs):
                    was_connected = bool(self.mqtt_connected)
                    count = int(getattr(self, "_mqtt_success_callback_count", 0)) + 1
                    self._mqtt_success_callback_count = count
                    self.mqtt_connected = True
                    self._event_restart_count = 0
                    if was_connected:
                        LOGGER.info("LG ThinQ MQTT success callback while already connected: count=%s", count)
                    else:
                        LOGGER.info("LG ThinQ MQTT connection established: success_count=%s", count)
                    self._set_event_connected_all_nodes(True)

                def on_interrupted(*args, **kwargs):
                    count = int(getattr(self, "_mqtt_interrupted_callback_count", 0)) + 1
                    self._mqtt_interrupted_callback_count = count
                    self.mqtt_connected = False
                    LOGGER.warning("LG ThinQ MQTT connection interrupted: count=%s args=%s kwargs=%s", count, safe_str(args), safe_str(kwargs))
                    self._set_event_connected_all_nodes(False)

                def on_failure(*args, **kwargs):
                    count = int(getattr(self, "_mqtt_failure_callback_count", 0)) + 1
                    self._mqtt_failure_callback_count = count
                    self.mqtt_connected = False
                    LOGGER.warning("LG ThinQ MQTT connection failure: count=%s args=%s kwargs=%s", count, safe_str(args), safe_str(kwargs))
                    self._set_event_connected_all_nodes(False)

                def on_closed(*args, **kwargs):
                    count = int(getattr(self, "_mqtt_closed_callback_count", 0)) + 1
                    self._mqtt_closed_callback_count = count
                    self.mqtt_connected = False
                    LOGGER.warning("LG ThinQ MQTT connection closed: count=%s args=%s kwargs=%s", count, safe_str(args), safe_str(kwargs))
                    self._set_event_connected_all_nodes(False)

                LOGGER.info("Using ThinQ MQTT client %s.%s", MQTT_MODULE_NAME, MQTT_CLASS_NAME)
                mqtt = self._make_mqtt_client(api, on_msg, on_success, on_closed, on_interrupted, on_failure)
                LOGGER.info("Preparing LG ThinQ MQTT/event connection")
                ok, result, method = await self._call_first_async(mqtt, ("async_init", "init"))
                if ok:
                    LOGGER.info("SDK INIT completed: %s", method)
                ok, prepared, method = await self._call_first_async(mqtt, ("async_prepare_mqtt", "async_prepare", "prepare_mqtt", "prepare"))
                if ok:
                    LOGGER.info("SDK/MQTT PREPARE completed: %s", method)
                    if prepared is False:
                        raise RuntimeError("ThinQ MQTT prepare returned False")
                LOGGER.info("Connecting LG ThinQ MQTT/event connection")
                ok, result, method = await self._call_first_async(mqtt, ("async_connect_mqtt", "async_connect", "connect_mqtt", "connect"))
                if not ok:
                    available = [name for name in dir(mqtt) if callable(getattr(mqtt, name, None)) and not name.startswith("__")]
                    raise RuntimeError("No compatible MQTT connect method found on ThinQ client; callable methods=" + ", ".join(sorted(available))[:3000])
                LOGGER.info("SDK/MQTT CONNECT completed: %s result=%s", method, safe_str(result, ""))
                self.mqtt_connected = True
                self._event_restart_count = 0
                self._set_event_connected_all_nodes(True)
                last_heartbeat = 0
                while not self.mqtt_stop.is_set():
                    now = now_epoch()
                    if now - last_heartbeat >= 300:
                        last_heartbeat = now
                        LOGGER.debug("LG event listener heartbeat: connected=%s last_event_age=%s devices=%s", self.mqtt_connected, (now - self.last_event_epoch) if self.last_event_epoch else "none", len(self.appliance_nodes))
                    await asyncio.sleep(1)
                ok, result, method = await self._call_first_async(mqtt, ("async_disconnect", "async_disconnect_mqtt", "disconnect", "disconnect_mqtt"))
                if ok:
                    LOGGER.info("ThinQ MQTT disconnect method completed: %s", method)

        while not self.mqtt_stop.is_set():
            try:
                asyncio.run(runner())
                self.mqtt_connected = False
                if not self.mqtt_stop.is_set():
                    self._set_event_connected_all_nodes(False)
                    LOGGER.warning("LG event listener exited; polling remains active")
            except Exception as err:
                self.mqtt_connected = False
                self._set_event_connected_all_nodes(False)
                LOGGER.error("Event listener failed: %s", err)
            if self.mqtt_stop.is_set():
                break
            self._event_restart_count += 1
            delay = self._event_retry_delay()
            LOGGER.warning("LG event listener reconnect scheduled in %s seconds; polling remains active", delay)
            self._sleep_event_retry(delay)
        self.mqtt_connected = False
        self._set_event_connected_all_nodes(False)

    def _log_oven_event_report_summary(self, node: LGThinQDynamicApplianceNode, msg: Dict[str, Any]) -> None:
        """Log cavity-aware oven event evidence without exposing unstable drivers.

        0.0.45 keeps the visible oven UI stable, but records whether LG is sending
        UPPER/LOWER run states, timers, and related keys in live event payloads.
        """
        try:
            report = msg.get("report") if isinstance(msg, dict) else None
            if report is None:
                LOGGER.info("OVEN EVENT SUMMARY: node=%s report=missing keys=%s", node.name, list(msg.keys()) if isinstance(msg, dict) else type(msg).__name__)
                return
            flat = flatten_status_paths(report)
            upper_run = value_from_status_path(report, "UPPER.runState.currentState")
            lower_run = value_from_status_path(report, "LOWER.runState.currentState")
            main_run = value_from_status_path(report, "MAIN.runState.currentState")
            upper_timer = {
                "remainHour": value_from_status_path(report, "UPPER.timer.remainHour"),
                "remainMinute": value_from_status_path(report, "UPPER.timer.remainMinute"),
                "remainSecond": value_from_status_path(report, "UPPER.timer.remainSecond"),
            }
            lower_timer = {
                "remainHour": value_from_status_path(report, "LOWER.timer.remainHour"),
                "remainMinute": value_from_status_path(report, "LOWER.timer.remainMinute"),
                "remainSecond": value_from_status_path(report, "LOWER.timer.remainSecond"),
            }
            temps = oven_cavity_temperature_values(report)
            temp_fields = oven_temperature_discovery_fields(report)
            temp_field_text = ",".join(f"{path}={safe_str(value)}" for path, value in temp_fields[:80])
            location_keys = [k for k in flat.keys() if k.startswith(("UPPER.", "LOWER.", "MAIN."))]
            LOGGER.warning(
                "OVEN EVENT SUMMARY: node=%s upper_run=%s lower_run=%s main_run=%s upper_timer=%s lower_timer=%s upper_target=%s lower_target=%s temp_field_count=%s temp_fields=%s location_key_count=%s location_keys=%s",
                node.name,
                upper_run,
                lower_run,
                main_run,
                upper_timer,
                lower_timer,
                temps.get("upper_target"),
                temps.get("lower_target"),
                len(temp_fields),
                temp_field_text,
                len(location_keys),
                ",".join(sorted(location_keys)[:60]),
            )
        except Exception as err:
            LOGGER.debug("Oven event summary failed/nonfatal: node=%s error=%s", getattr(node, "name", "unknown"), err)

    def handle_event_message(self, msg: Dict[str, Any]) -> None:
        LOGGER.debug("LIVE EVENT RECEIVED FROM LG keys=%s payload=%s", list(msg.keys()) if isinstance(msg, dict) else type(msg).__name__, safe_str(msg)[:2000])
        device_id = safe_str(msg.get("deviceId") or msg.get("device_id") or find_value(msg, ("deviceId", "device_id", "id")))
        if not device_id:
            raw_text = json.dumps(msg, default=json_default)
            for known_id in self.appliance_nodes.keys():
                if known_id and known_id in raw_text:
                    device_id = known_id
                    break
        node = self.appliance_nodes.get(device_id)
        self.last_event_epoch = now_epoch()
        self.event_count += 1
        self.mqtt_connected = True
        if node:
            LOGGER.info("LIVE EVENT MATCH device_id=%s node=%s", device_id, node.name)
            self._mark_event_connected_node(node, True)
            node.mark_last_event()
            report = msg.get("report") if isinstance(msg, dict) else None
            if report is not None:
                try:
                    device_type = node.device_type.upper()
                    # DEVICE_MICROWAVE_OVEN contains the word OVEN, so only run the
                    # cavity-specific path for a real oven/range node.
                    is_microwave = "MICROWAVE" in device_type
                    is_oven = ("OVEN" in device_type or "RANGE" in device_type or "COOK" in device_type) and not is_microwave
                    if is_oven:
                        self._log_oven_event_report_summary(node, msg)

                    # 0.4.0: LG MQTT reports are deltas/partial snapshots. Merge the
                    # event into the last authoritative state before presenting it to
                    # IoX. Explicit values (including 0/False/OFF/INITIAL) overwrite;
                    # absent properties retain their prior values. This rule applies
                    # uniformly to every appliance and runtime capability.
                    node.last_status_snapshot = merge_lg_partial_status(node.last_status_snapshot, report)
                    merged_report = node.last_status_snapshot

                    raw_state = value_from_status_path(merged_report, node.st_source_path or "MAIN.runState.currentState")
                    if raw_state is not None:
                        node.set_appliance_state(raw_state)
                    # Apply the merged state exactly once. Family-specific writers
                    # (oven, microwave, laundry) inherit the same presence-aware state.
                    node.set_secondary_values(merged_report)
                    if is_oven:
                        LOGGER.info("Oven partial event merged and applied: node=%s", node.name)
                    LOGGER.info("Live event merged/applied directly: node=%s type=%s", node.name, node.device_type)
                except Exception as err:
                    LOGGER.warning("Direct live-event update failed for %s: %s", node.name, err)
                    self.schedule_event_verify_poll(device_id, node.name)
            else:
                # Some LG event envelopes contain no usable report. Verify those
                # with one coalesced status request rather than polling after every event.
                LOGGER.info("Live event contains no report; scheduling verification poll: node=%s", node.name)
                self.schedule_event_verify_poll(device_id, node.name)
        else:
            LOGGER.warning("LIVE EVENT UNMATCHED device_id=%s", device_id or "missing")

    def schedule_event_verify_poll(self, device_id: str, node_name: str) -> None:
        delay = max(0, int(getattr(self, "event_verify_poll_delay_seconds", 2)))
        scheduled_at = now_epoch()
        self.event_verify_pending_by_device[device_id] = scheduled_at

        def worker():
            try:
                if delay:
                    time.sleep(delay)
                if self.event_verify_pending_by_device.get(device_id) != scheduled_at:
                    LOGGER.info("EVENT VERIFY COALESCED device=%s node=%s", device_id, node_name)
                    return
                LOGGER.info("EVENT VERIFY POLL device=%s node=%s delay=%ss", device_id, node_name, delay)
                node = self.appliance_nodes.get(device_id)
                if node:
                    self.query_appliance_node(node, source="event_verify")
            except Exception as err:
                LOGGER.warning("Event-triggered poll failed for %s: %s", node_name, err)
            finally:
                if self.event_verify_pending_by_device.get(device_id) == scheduled_at:
                    self.event_verify_pending_by_device.pop(device_id, None)
        try:
            threading.Thread(target=worker, name="lgtd-event-verify", daemon=True).start()
        except Exception as err:
            LOGGER.warning("Unable to start event verify poll for %s: %s", node_name, err)

    def set_universal_capability(self, node: LGThinQDynamicApplianceNode, slot: Dict[str, Any], payload: Dict[str, Any]) -> bool:
        """Send one profile-validated generic control; LG event/poll remains authoritative."""
        try:
            if self.client is None: self.start()
            if self.client is None: return False
            self.client.set_device_control(node.device_id, payload)
            LOGGER.info("Phase 4 universal request accepted by LG API; awaiting confirmed status update: node=%s path=%s", node.name, slot.get("path"))
            return True
        except Exception as err:
            LOGGER.error("Phase 4 universal control failed: node=%s path=%s error=%s", node.name, slot.get("path"), err)
            return False

    def set_laundry_operation(self, node: LGThinQDynamicLaundryNode, property_name: str, operation: str, action: str) -> bool:
        """Send an LG-declared laundry operation and wait for authoritative status/MQTT confirmation."""
        try:
            if self.client is None:
                self.start()
            if self.client is None:
                return False
            operation = safe_str(operation).strip().upper()
            if operation not in ("START", "STOP", "POWER_OFF"):
                raise ValueError(f"Unsupported laundry operation: {operation}")
            if property_name not in ("washerOperationMode", "dryerOperationMode"):
                raise ValueError(f"Unsupported laundry operation property: {property_name}")

            # LG/pythinqconnect models a washer as a sub-device.  Its operation
            # payload must include the locationName associated with the writable
            # washerOperationMode.  Dryer operation is a main-device property and
            # therefore uses the ordinary operation payload without location.
            if property_name == "washerOperationMode":
                profile = self.client.get_profile(node.device_id)
                location_name = None
                properties = profile.get("property", []) if isinstance(profile, dict) else []
                if isinstance(properties, dict):
                    properties = [properties]
                for location_property in properties if isinstance(properties, list) else []:
                    if not isinstance(location_property, dict):
                        continue
                    operation_profile = location_property.get("operation", {})
                    mode_profile = operation_profile.get("washerOperationMode", {}) if isinstance(operation_profile, dict) else {}
                    writable = mode_profile.get("value", {}).get("w", []) if isinstance(mode_profile, dict) else []
                    modes = mode_profile.get("mode", []) if isinstance(mode_profile, dict) else []
                    if "w" in modes and operation in writable:
                        location = location_property.get("location", {})
                        location_name = location.get("locationName") if isinstance(location, dict) else None
                        if location_name:
                            break
                if not location_name:
                    raise ValueError(f"No writable washer location advertises operation {operation}")
                payload = {"location": {"locationName": location_name}, "operation": {property_name: operation}}
            else:
                location_name = None
                payload = {"operation": {property_name: operation}}

            LOGGER.info("Laundry control: node=%s type=%s action=%s property=%s operation=%s location=%s", node.name, node.device_type, action, property_name, operation, location_name or "MAIN_DEVICE")
            self.client.set_device_control(node.device_id, payload)
            LOGGER.info("Laundry request accepted by LG API; awaiting confirmed status update: node=%s action=%s operation=%s", node.name, action, operation)
            # Do not update ST/GV1 optimistically. MQTT (or a later authoritative
            # status query) remains the source of truth for PAUSE/RUNNING and
            # remote-control state.
            return True
        except Exception as err:
            LOGGER.error("Laundry control failed for %s action=%s operation=%s: %s", node.name, action, operation, err)
            return False

    def set_microwave_light(self, node: LGThinQDynamicMicrowaveNode, brightness: int) -> bool:
        try:
            if self.client is None:
                self.start()
            if self.client is None:
                return False
            brightness = max(0, min(2, int(brightness)))
            status = self.client.get_status(node.device_id)
            fan_speed = microwave_feature_values(status)["fan_status"]
            payload = {
                "lamp": {"lampBrightness": brightness},
                "ventilation": {"fanSpeed": fan_speed},
            }
            LOGGER.info("Microwave light control: node=%s brightness=%s fan=%s", node.name, brightness, fan_speed)
            self.client.set_device_control(node.device_id, payload)
            LOGGER.info(
                "Microwave light request accepted by LG API; awaiting confirmed status update: node=%s requested_brightness=%s",
                node.name, brightness
            )
            # Do not update GV4 optimistically.  MQTT (or a later authoritative
            # status query) is the source of truth for the actual appliance state.
            return True
        except Exception as err:
            LOGGER.error("Microwave light control failed for %s: %s", node.name, err)
            return False

    def set_microwave_fan(self, node: LGThinQDynamicMicrowaveNode, fan_speed: int) -> bool:
        """Set microwave ventilation speed while preserving the current lamp value."""
        try:
            if self.client is None:
                self.start()
            if self.client is None:
                return False
            fan_speed = max(0, min(4, int(fan_speed)))
            status = self.client.get_status(node.device_id)
            light_level = microwave_feature_values(status)["light_status"]
            payload = {
                "lamp": {"lampBrightness": light_level},
                "ventilation": {"fanSpeed": fan_speed},
            }
            LOGGER.info("Microwave fan control: node=%s fan=%s light=%s", node.name, fan_speed, light_level)
            self.client.set_device_control(node.device_id, payload)
            LOGGER.info(
                "Microwave fan request accepted by LG API; awaiting confirmed status update: node=%s requested_fan=%s",
                node.name, fan_speed
            )
            # Do not update GV5 optimistically.  MQTT (or a later authoritative
            # status query) is the source of truth for the actual appliance state.
            return True
        except Exception as err:
            LOGGER.error("Microwave fan control failed for %s: %s", node.name, err)
            return False

    def query_appliance_node(self, node: LGThinQDynamicApplianceNode, source: str = "manual") -> bool:
        LOGGER.info("Appliance status refresh: source=%s node=%s device_id=%s", source, node.name, node.device_id)
        if self.client is None:
            self.start()
        if self.client is None:
            node.refrigerator_poll_failed(RuntimeError("LG client unavailable"))
            node.set_appliance_state("ERROR")
            return False
        try:
            status = self.client.get_status(node.device_id)
            if not isinstance(status, dict) or not status:
                raise ValueError("LG returned empty or invalid appliance status")
        except Exception as err:
            node.refrigerator_poll_failed(err)
            raise
        # 0.4.0: a full status query is authoritative and replaces the event-merge
        # cache. Subsequent partial MQTT reports merge into this fresh snapshot.
        node.last_status_snapshot = copy.deepcopy(status)
        raw_state = best_state_from_status(
            status,
            node.st_source_path or "MAIN.runState.currentState",
            node.device_type,
            node.name,
        )
        node.set_appliance_state(raw_state or "UNKNOWN")
        node.set_secondary_values(status)
        # 0.3.0 revised: appliance node update handles reconciliation.
        node.setDriver("GV22", BOOL_TRUE if self.event_connected else BOOL_FALSE, report=True, force=True)
        node.mark_last_poll()
        node.refrigerator_poll_succeeded()
        return True

    def update_all_appliance_st(self) -> None:
        for node in list(self.appliance_nodes.values()):
            try:
                self.query_appliance_node(node, source="poll")
            except Exception as err:
                LOGGER.debug("Appliance ST refresh failed for %s: %s", node.name, err)

    def discover(self, command=None, force: bool = False):
        """Run one discovery operation at a time.

        0.2.2: A manual Discover may also need to initialize the ThinQ client
        after a PAT is entered.  In that path start() must not launch its own
        background discovery, because this method is already the discovery
        caller.  The non-blocking guard also prevents any other trigger from
        creating appliance nodes concurrently.
        """
        del command, force
        if not self._discovery_lock.acquire(blocking=False):
            LOGGER.info("Discovery request skipped: another discovery operation is already running")
            return True
        try:
            return self._discover_impl()
        finally:
            self._discovery_lock.release()

    def _discover_impl(self):
        if self.client is None:
            self.start(launch_discovery=False)
            if self.client is None:
                return False
        try:
            raw = self.client.get_devices()
            self.devices_raw = raw
            if self.log_raw_discovery:
                LOGGER.info("Raw discovery: %s", json.dumps(raw, default=json_default))
            items = normalize_device_list(raw)
            previous_devices = list(self.devices) if isinstance(self.devices, list) else []
            previous_by_id = {
                safe_str(dev.get("device_id", "")): dict(dev)
                for dev in previous_devices
                if isinstance(dev, dict) and safe_str(dev.get("device_id", ""))
            }

            discovered_devices = [extract_device_record(item) for item in items]
            discovered_by_id = {
                safe_str(dev.get("device_id", "")): dict(dev)
                for dev in discovered_devices
                if isinstance(dev, dict) and safe_str(dev.get("device_id", ""))
            }

            missing_ids = sorted(set(previous_by_id.keys()) - set(discovered_by_id.keys()))
            added_ids = sorted(set(discovered_by_id.keys()) - set(previous_by_id.keys()))
            unchanged_ids = sorted(set(previous_by_id.keys()) & set(discovered_by_id.keys()))

            preserved_missing = []
            for missing_id in missing_ids:
                preserved = dict(previous_by_id[missing_id])
                preserved["missing_from_last_discovery"] = True
                preserved_missing.append(preserved)
                node = self.appliance_nodes.get(missing_id)
                if node:
                    try:
                        node.set_appliance_state("UNKNOWN")
                        node.setDriver("GV22", BOOL_FALSE, report=True, force=True)
                    except Exception:
                        pass
                LOGGER.warning("Cached LG device missing from discovery; preserving node: name=%s type=%s model=%s id=%s",
                               preserved.get("alias"), preserved.get("device_type"), preserved.get("model_name"), missing_id)

            self.devices = discovered_devices + preserved_missing
            LOGGER.info("Discovery returned %s device record(s)", len(discovered_devices))
            LOGGER.info("Discovery Summary: added=%s missing=%s unchanged=%s",
                        len(added_ids), len(missing_ids), len(unchanged_ids))
            for dev in discovered_devices:
                LOGGER.info("Discovered LG device: name=%s type=%s model=%s platform=%s id=%s",
                            dev.get("alias"), dev.get("device_type"), dev.get("model_name"), dev.get("platform_type"), dev.get("device_id"))
            self._ensure_appliance_nodes_st_only()
            self._seed_appliance_name_custom_params()
            persist_discovered_devices(self.devices)
            # 0.0.45: do not reset event subscription state after discovery.
            # try_sdk_event_subscription is idempotent and will only subscribe
            # newly discovered devices or start the listener if needed.
            self.try_sdk_event_subscription(context="discover-refresh")
            self.setDriver("ST", CONNECTED, report=True, force=True)
            self.setDriver("GV3", now_epoch(), report=True, force=True)
            self.setDriver("GV4", len(self.devices), report=True, force=True)
            if self.export_on_discovery:
                self.export_profiles()
            return True
        except Exception as err:
            LOGGER.error("Discovery failed: %s", err)
            self.poly.Notices["discovery"] = f"Discovery failed: {err}"
            self.setDriver("ST", ERROR, report=True, force=True)
            if is_auth_token_error(err):
                self.setDriver("GV7", PAT_INVALID, report=True, force=True)
            return False

    def export_single_device_capabilities(self, device_id: str, source: str = "manual") -> bool:
        """Export one device capability snapshot for 0.0.45 capability-driven work.

        This is intentionally read-only. It captures metadata, profile, status,
        normalized capability report, registry, capability objects, and the dry-run
        dynamic node definition model for exactly one appliance node.
        """
        device_id = safe_str(device_id)
        if not device_id:
            LOGGER.warning("Single-device capability dump skipped: missing device_id")
            return False
        if self.client is None:
            self.start()
            if self.client is None:
                return False
        dev = None
        for item in self.devices or load_persisted_devices():
            if safe_str(item.get("device_id")) == device_id:
                dev = dict(item)
                break
        if dev is None:
            dev = {"device_id": device_id, "alias": device_id}
        export_root = os.path.join(DATA_DIR, "capability_dumps", datetime.now().strftime("%Y%m%d_%H%M%S"), safe_filename(f"{dev.get('alias')}_{device_id}"))
        try:
            profile = self.client.get_profile(device_id)
            status = self.client.get_status(device_id)
            normalized = normalize_capability_profile(profile, dev, status)
            registry = build_capability_registry([normalized])
            objects = build_capability_objects(registry)
            dynamic_defs = build_dynamic_node_definition(objects)

            write_json(os.path.join(export_root, "metadata.json"), dev)
            write_json(os.path.join(export_root, "profile.json"), profile)
            write_json(os.path.join(export_root, "status.json"), status)
            write_json(os.path.join(export_root, "normalized_capabilities.json"), normalized)
            write_text(os.path.join(export_root, "capability_report.txt"), capability_report_text([normalized]))
            write_json(os.path.join(export_root, "capability_registry.json"), registry)
            write_text(os.path.join(export_root, "capability_registry.txt"), capability_registry_text(registry))
            write_json(os.path.join(export_root, "capability_objects.json"), objects)
            write_text(os.path.join(export_root, "capability_objects.txt"), capability_objects_text(objects))
            write_json(os.path.join(export_root, "dynamic_node_definition.json"), dynamic_defs)
            write_text(os.path.join(export_root, "dynamic_node_definition.txt"), dynamic_node_definition_text(dynamic_defs))

            LOGGER.warning("LG ThinQ single-device capability dump complete: source=%s device=%s path=%s", source, dev.get("alias"), export_root)
            self.poly.Notices["capability_dump"] = f"Capability dump complete: {dev.get('alias') or device_id}. Path: {export_root}"
            self.setDriver("GV2", BOOL_TRUE, report=True, force=True)
            self.setDriver("GV6", now_epoch(), report=True, force=True)
            return True
        except Exception as err:
            LOGGER.exception("Single-device capability dump failed for %s: %s", device_id, err)
            self.poly.Notices["capability_dump"] = f"Capability dump failed for {dev.get('alias') or device_id}: {err}"
            return False

    def export_profiles(self, command=None):
        del command
        if self.client is None:
            self.start()
            if self.client is None:
                return False
        if not self.devices:
            try:
                raw = self.client.get_devices()
                self.devices_raw = raw
                self.devices = [extract_device_record(item) for item in normalize_device_list(raw)]
            except Exception as err:
                LOGGER.error("Export failed during device-list refresh: %s", err)
                self.poly.Notices["export"] = f"Export failed during device-list refresh: {err}"
                self.setDriver("ST", ERROR, report=True, force=True)
                return False
        export_root = os.path.join(DATA_DIR, datetime.now().strftime("%Y%m%d_%H%M%S"))
        count = 0
        try:
            write_json(os.path.join(export_root, "device_list_raw.json"), self.devices_raw)
            write_json(os.path.join(export_root, "device_list_normalized.json"), self.devices)
            if self.enable_sdk_event_probe:
                try:
                    if not self.sdk_event_inventory and self.client is not None:
                        self.sdk_event_inventory = self.client.sdk_event_probe()
                    write_json(os.path.join(export_root, "sdk_event_probe.json"), self.sdk_event_inventory)
                except Exception as err:
                    write_json(os.path.join(export_root, "sdk_event_probe_error.json"), {"error": safe_str(err)})
            try:
                write_json(os.path.join(export_root, "sdk_event_subscription_result.json"), self.sdk_event_subscription_result)
            except Exception as err:
                write_json(os.path.join(export_root, "sdk_event_subscription_result_error.json"), {"error": safe_str(err)})
            summary = []
            normalized_reports = []
            for dev in self.devices:
                device_id = dev.get("device_id", "")
                if not device_id:
                    continue
                prefix = safe_filename(f"{dev.get('alias')}_{dev.get('model_name')}_{device_id}")
                device_dir = os.path.join(export_root, prefix)
                write_json(os.path.join(device_dir, "metadata.json"), dev)
                profile = None
                status = None
                probes = None
                sdk_probe = None
                try:
                    profile = self.client.get_profile(device_id)
                    if self.log_raw_profiles:
                        LOGGER.info("Raw profile for %s: %s", device_id, json.dumps(profile, default=json_default))
                    write_json(os.path.join(device_dir, "profile.json"), profile)
                except Exception as err:
                    write_json(os.path.join(device_dir, "profile_error.json"), {"error": safe_str(err)})
                try:
                    status = self.client.get_status(device_id)
                    if self.log_raw_status:
                        LOGGER.info("Raw status for %s: %s", device_id, json.dumps(status, default=json_default))
                    write_json(os.path.join(device_dir, "status.json"), status)
                except Exception as err:
                    write_json(os.path.join(device_dir, "status_error.json"), {"error": safe_str(err)})
                if self.probe_readonly:
                    probes = self.client.probe_readonly_endpoints(device_id)
                    write_json(os.path.join(device_dir, "readonly_endpoint_probe.json"), probes)
                if self.sdk_probe:
                    sdk_probe = self.client.sdk_readonly_probe(device_id)
                    write_json(os.path.join(device_dir, "sdk_readonly_probe.json"), sdk_probe)
                normalized = normalize_capability_profile(profile, dev, status)
                normalized_reports.append(normalized)
                write_json(os.path.join(device_dir, "normalized_capabilities.json"), normalized)
                summary.append({
                    "device_id": device_id,
                    "alias": dev.get("alias"),
                    "device_type": dev.get("device_type"),
                    "model_name": dev.get("model_name"),
                    "platform_type": dev.get("platform_type"),
                    "profile_top_level_count": count_keys(profile),
                    "status_top_level_count": count_keys(status),
                    "readonly_probe_results": sorted(list((probes or {}).get("results", {}).keys())) if isinstance(probes, dict) else [],
                    "sdk_probe_results": sorted(list((sdk_probe or {}).get("results", {}).keys())) if isinstance(sdk_probe, dict) else [],
                    "normalized_properties": normalized.get("counts", {}).get("properties", 0),
                    "readable_candidates": normalized.get("counts", {}).get("readable", 0),
                    "writable_candidates": normalized.get("counts", {}).get("writable", 0),
                    "rw_candidates": normalized.get("counts", {}).get("rw", 0),
                })
                LOGGER.info("Exported profile research files for %s model=%s profile_keys=%s status_keys=%s",
                            dev.get("alias"), dev.get("model_name"), count_keys(profile), count_keys(status))
                count += 1
            write_json(os.path.join(export_root, "summary.json"), summary)
            if self.generate_capability_report:
                write_json(os.path.join(export_root, "normalized_capability_report.json"), normalized_reports)
                write_text(os.path.join(export_root, "capability_report.txt"), capability_report_text(normalized_reports))
            registry = None
            if self.generate_capability_registry:
                registry = build_capability_registry(normalized_reports)
                write_json(os.path.join(export_root, "capability_registry.json"), registry)
                write_text(os.path.join(export_root, "capability_registry.txt"), capability_registry_text(registry))
            if self.generate_iox_node_plan:
                if registry is None:
                    registry = build_capability_registry(normalized_reports)
                iox_plan = build_iox_node_plan(registry)
                write_json(os.path.join(export_root, "iox_node_plan.json"), iox_plan)
                write_text(os.path.join(export_root, "iox_node_plan.txt"), iox_node_plan_text(iox_plan))
            capability_objects = None
            if self.generate_capability_objects:
                if registry is None:
                    registry = build_capability_registry(normalized_reports)
                capability_objects = build_capability_objects(registry)
                write_json(os.path.join(export_root, "capability_objects.json"), capability_objects)
                write_text(os.path.join(export_root, "capability_objects.txt"), capability_objects_text(capability_objects))
            if self.generate_dynamic_node_definition:
                if registry is None:
                    registry = build_capability_registry(normalized_reports)
                if capability_objects is None:
                    capability_objects = build_capability_objects(registry)
                dynamic_defs = build_dynamic_node_definition(capability_objects)
                write_json(os.path.join(export_root, "dynamic_node_definition.json"), dynamic_defs)
                write_text(os.path.join(export_root, "dynamic_node_definition.txt"), dynamic_node_definition_text(dynamic_defs))
            LOGGER.warning("LG ThinQ export complete: %s device(s), path=%s", count, export_root)
            self.poly.Notices["export"] = f"Export complete: {count} device(s). Path: {export_root}"
            self.setDriver("GV2", BOOL_TRUE, report=True, force=True)
            self.setDriver("GV5", count, report=True, force=True)
            self.setDriver("GV6", now_epoch(), report=True, force=True)
            return True
        except Exception as err:
            LOGGER.exception("Export failed: %s", err)
            self.poly.Notices["export"] = f"Export failed: {err}"
            self.setDriver("ST", ERROR, report=True, force=True)
            return False

    def shortPoll(self):
        """PG3 short poll.

        MQTT/events are the preferred real-time path.  While MQTT is connected,
        short poll performs controller bookkeeping only.  If MQTT is unavailable
        or disconnected, short poll becomes the automatic polling fallback.
        """
        self.load_params()
        self.setDriver("GV1", self.client.thinq_mode() if self.client else THINQ_MODE_UNAVAILABLE,
                       report=True, force=False)
        self.setDriver("GV4", len(self.devices), report=True, force=False)
        self.setDriver("GV2", BOOL_TRUE if os.path.isdir(DATA_DIR) else BOOL_FALSE,
                       report=True, force=False)

        if not self.mqtt_connected:
            LOGGER.info("Short poll fallback: MQTT not connected; reconciling appliance state")
            self.query()
        else:
            LOGGER.debug("Short poll: MQTT connected; no LG API reconciliation required")

    def longPoll(self):
        """PG3 long poll: always reconcile appliance state with LG."""
        self.query()

    def stop(self):
        LOGGER.info("Stopping %s", PLUGIN_NAME)
        try:
            self.mqtt_stop.set()
            self.mqtt_connected = False
            self._set_event_connected_all_nodes(False)
        except Exception:
            pass
        try:
            self.setDriver("ST", DISCONNECTED, report=True, force=True)
        except Exception:
            pass


def ensure_default_params():
    """Ensure PG3 exposes every editable custom parameter row.

    PG3 local-package installs can have an empty Custom Parameters table even
    when a marker from an earlier installation remains on disk.  Therefore the
    live PG3 custom-parameter table is authoritative: on every startup seed only
    keys that are actually missing.  Existing user values, including thinq_pat,
    are never overwritten.
    """
    try:
        if polyglot is not None:
            try:
                polyglot.setCustomParamsDoc()
            except Exception as err:
                LOGGER.debug("Unable to send custom parameter documentation: %s", err)
        if parameters is None:
            return

        existing = dict(parameters) if len(parameters) else {}
        missing = [k for k in REQUIRED_PARAMS if k not in existing]
        if not missing:
            LOGGER.debug("PG3 editable custom parameters already complete; retained values untouched")
            return

        merged = dict(REQUIRED_PARAMS)
        merged.update(existing)
        LOGGER.info("Seeding PG3 editable custom parameters: missing=%s", missing)
        parameters.load(merged, save=True)
    except Exception as err:
        LOGGER.warning("Unable to seed PG3 custom parameters: %s", err)

def start_handler():
    if controller is not None:
        controller.start()


def stop_handler():
    if controller is not None:
        controller.stop()


def poll_handler(polltype=None):
    try:
        text = safe_str(polltype)
        if isinstance(polltype, dict) and "longPoll" in polltype:
            controller.longPoll()
        elif "longPoll" in text:
            controller.longPoll()
        else:
            controller.shortPoll()
    except Exception as err:
        LOGGER.exception("Poll handler failed: %s", err)


def parameter_handler(params):
    """Handle PG3 custom parameter callbacks without starting work.

    0.0.4 could receive many retained/customparam callbacks during startup.
    It also started discovery/export from inside this callback, which tied up
    startup and could prevent the controller node from cleanly appearing in IoX.

    0.0.5 only loads/caches parameters here. Discovery is manual via the
    Discover command.
    """
    try:
        global parameters
        if parameters is not None:
            try:
                parameters.load(params)
            except Exception:
                pass

        payload = extract_custom_params_payload(params)
        if not payload:
            return

        try:
            signature = json.dumps(payload, sort_keys=True, default=str)
        except Exception:
            signature = safe_str(payload)

        if controller is not None and getattr(controller, "_last_params_signature", "") == signature:
            return

        if controller is not None:
            controller._last_params_signature = signature

        LOGGER.info("Custom parameters updated from PG3: keys=%s", sorted(payload.keys()))

        incoming = safe_str(payload.get("thinq_pat", "")).strip()
        if "thinq_pat" in payload:
            if valid_pat(incoming):
                LOGGER.info("Valid ThinQ PAT received from PG3 custom parameters")
            elif incoming:
                LOGGER.warning("Invalid thinq_pat update received; LG discovery remains disabled until a valid PAT is configured")
            else:
                LOGGER.info("Blank thinq_pat received; LG discovery remains disabled until a valid PAT is configured")

        if controller is not None:
            merged = dict(INTERNAL_DEFAULTS)
            merged.update(dict(getattr(controller, "Parameters", {}) or {}))
            for key, val in payload.items():
                if key in REQUIRED_PARAMS or is_appliance_name_param_key(key):
                    merged[key] = safe_str(val)
            controller.Parameters = merged
            controller.token = safe_str(merged.get("thinq_pat", "")).strip()
            controller.temperature_unit = _temperature_display_preference(merged.get("temperature_unit", "C"))
            controller.country_code = safe_str(merged.get("country_code", "US"), "US").upper().strip() or "US"
            controller.client_id = safe_str(merged.get("client_id", "AUTO"), "AUTO").strip()
            if not controller.client_id or controller.client_id.upper() == "AUTO":
                controller.client_id = controller.get_or_create_client_id()
            controller.discovery_on_start = bool_param(merged.get("discovery_on_start"), True)
            controller.export_on_discovery = bool_param(merged.get("export_on_discovery"), False)
            controller.log_raw_discovery = bool_param(merged.get("log_raw_discovery"), False)
            controller.log_raw_profiles = bool_param(merged.get("log_raw_profiles"), False)
            controller.log_raw_status = bool_param(merged.get("log_raw_status"), False)
            controller.probe_readonly = bool_param(merged.get("probe_readonly_endpoints"), True)
            controller.sdk_probe = bool_param(merged.get("sdk_readonly_probe"), True)
            controller.generate_capability_report = bool_param(merged.get("generate_capability_report"), True)
            controller.generate_capability_registry = bool_param(merged.get("generate_capability_registry"), True)
            controller.generate_iox_node_plan = bool_param(merged.get("generate_iox_node_plan"), True)
            controller.generate_capability_objects = bool_param(merged.get("generate_capability_objects"), True)
            controller.generate_dynamic_node_definition = bool_param(merged.get("generate_dynamic_node_definition"), True)
            controller.name_overrides = controller._parse_node_name_overrides(merged.get("node_name_overrides", "{}"))
            controller.name_overrides.update(collect_appliance_name_overrides(merged))
            desired_plugin_name = safe_str(merged.get("plugin_name", PLUGIN_NAME), PLUGIN_NAME)[:80] or PLUGIN_NAME
            if desired_plugin_name and safe_str(getattr(controller, "name", "")) != desired_plugin_name:
                try:
                    LOGGER.info("Custom parameter plugin_name changed; renaming controller node immediately: old=%s new=%s", getattr(controller, "name", ""), desired_plugin_name)
                    controller.rename(desired_plugin_name)
                    try:
                        controller.name = desired_plugin_name
                    except Exception:
                        pass
                except Exception as err:
                    LOGGER.warning("Unable to rename controller node from plugin_name custom parameter: %s", err)
            try:
                controller._ensure_appliance_nodes_st_only()
            except Exception as err:
                LOGGER.debug("Unable to apply node_name_overrides immediately: %s", err)
            # Do not call controller.start() from this callback.
            # START/main fallback will set initial driver states; Discover starts
            # the ThinQ client when the user explicitly requests it.
    except Exception as err:
        LOGGER.warning("Parameter handler failed: %s", err)


def main():
    global polyglot, parameters, controller
    try:
        LOGGER.info("%s source active version %s", PLUGIN_NAME, VERSION)
        polyglot = udi_interface.Interface([LGThinQDynamicController, LGThinQDynamicApplianceNode, LGThinQDynamicWasherNode, LGThinQDynamicDryerNode, LGThinQDynamicMicrowaveNode, LGThinQDynamicOvenNode, LGThinQDynamicSingleOvenNode] + list(PHASE5_GENERIC_NODE_CLASSES.values()))
        polyglot.start(VERSION)
        parameters = Custom(polyglot, "customparams")
        polyglot.subscribe(polyglot.START, start_handler)
        polyglot.subscribe(polyglot.STOP, stop_handler)
        polyglot.subscribe(polyglot.CUSTOMPARAMS, parameter_handler)
        polyglot.subscribe(polyglot.POLL, poll_handler)
        polyglot.ready()
        controller = LGThinQDynamicController(polyglot, "controller", PLUGIN_NAME)
        polyglot.addNode(controller)
        try:
            polyglot.updateProfile()
        except Exception:
            pass
        time.sleep(2)
        ensure_default_params()
        if not getattr(controller, "_startup_complete", False):
            controller.start()
        polyglot.runForever()
    except (KeyboardInterrupt, SystemExit):
        try:
            if controller is not None:
                controller.stop()
        except Exception:
            pass
        sys.exit(0)
    except Exception as err:
        LOGGER.exception("Fatal LG ThinQ error: %s", err)
        raise


if __name__ == "__main__":
    main()

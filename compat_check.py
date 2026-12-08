#!/usr/bin/env python3
"""LG ThinQ non-destructive runtime compatibility check."""
from __future__ import annotations
import importlib
import importlib.metadata
import os
import site
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LIB_DIR = os.path.join(BASE_DIR, "lib")
if os.path.isdir(LIB_DIR) and LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)
try:
    site.addsitedir(LIB_DIR)
except Exception:
    pass

checks = [
    ("udi_interface", "udi_interface"),
    ("thinqconnect", "thinqconnect"),
    ("awsiot", "awsiotsdk"),
    ("awscrt", "awscrt"),
    ("aiohttp", "aiohttp"),
    ("OpenSSL", "pyOpenSSL"),
]

print("LG ThinQ runtime compatibility check")
print("Python:", sys.version.replace("\n", " "))
print("Executable:", sys.executable)
failed = False
for module_name, dist_name in checks:
    try:
        module = importlib.import_module(module_name)
        try:
            version = importlib.metadata.version(dist_name)
        except Exception:
            version = getattr(module, "__version__", "unknown")
        print(f"{module_name:14} OK   {version}")
    except Exception as err:
        failed = True
        print(f"{module_name:14} FAIL {err}")

try:
    from thinqconnect.thinq_api import ThinQApi
    from thinqconnect.mqtt_client import ThinQMQTTClient
    print("ThinQApi       OK")
    print("ThinQMQTTClient OK")
except Exception as err:
    failed = True
    print("ThinQ SDK API/MQTT FAIL", err)

if failed:
    print("RESULT: NOT READY")
    raise SystemExit(1)
print("RESULT: READY")

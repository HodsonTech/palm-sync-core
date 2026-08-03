"""
paths.py — per-device state file locations.

Multiple PDAs can sync on one machine (e.g. an M505 and a Vx). Each needs its
OWN state files (id-map, signatures, backups, config.toml) or they'd stomp
each other. We namespace every state file by a device id.

Resolution order:
  1. The PALM365_DEVICE environment variable, if set -- this is what the
     jpilot plugin passes, derived at runtime from jpilot's own per-device
     base_dir (see palm365plugin.c's derive_device_id()), or an explicit
     override from config's optional [palm].device_id.
  2. Otherwise, derive the SAME way the plugin does, from $JPILOT_HOME (or
     ~/.jpilot by default) -- so a manual run (setup.py, or sync_to_palm.py
     invoked directly with no plugin involved) lands on the exact same
     device id the plugin would use, and never writes state the plugin
     later can't find. Confirmed live: without this, running setup.py by
     hand wrote config.toml to .../default/ while the plugin went looking
     in .../<derived-from-base_dir>/ -- two different, mismatched paths.

All state lives under:  ~/.palm365/<device_id>/
"""

from __future__ import annotations

import os


def _derive_from_base_dir(base_dir: str) -> str:
    """Mirrors palm365plugin.c's derive_device_id() exactly: alphanumeric
    characters kept as-is, everything else (slashes, dots, spaces, ...)
    becomes '_'. Doesn't need to be pretty, just stable and unique per
    distinct JPILOT_HOME, and identical to what the C side computes."""
    out = "".join(c if c.isalnum() else "_" for c in base_dir)
    return out or "default"


def device_id() -> str:
    env = os.environ.get("PALM365_DEVICE", "").strip()
    if env:
        return env
    base_dir = os.environ.get("JPILOT_HOME") or os.path.join(
        os.path.expanduser("~"), ".jpilot")
    return _derive_from_base_dir(base_dir)


def state_dir() -> str:
    d = os.path.join(os.path.expanduser("~"), ".palm365", device_id())
    os.makedirs(d, exist_ok=True)
    return d


def state_file(name: str) -> str:
    """Full path to a per-device state file, e.g. state_file('idmap.sqlite')."""
    return os.path.join(state_dir(), name)

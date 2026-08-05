"""
sync_state.py — tiny JSON store remembering the last successful sync's counts.

Used by two safety features:
  * fetch-guard: compare this run's 365 fetch counts to last run; refuse to
    wipe-and-write if the fetch collapsed (zero, or < half of last time),
    which usually means an auth/network failure rather than real deletions.
  * conduit-drift detector: remember how many rows we WROTE to each desktop
    .db; on the next run, before reset, read the current row counts. If the
    file grew back above what we wrote, the HotSync conduit likely restored
    records from the handheld (i.e. it's in "Synchronize" mode, not
    "Desktop overwrites Handheld"), so deletions aren't sticking.
"""

from __future__ import annotations

import json
import os
import paths

def _STATE_PATH_(): return paths.state_file("sync_state.json")


def load() -> dict:
    if not os.path.exists(_STATE_PATH_()):
        return {}
    try:
        with open(_STATE_PATH_()) as f:
            return json.load(f)
    except Exception:
        return {}


def save(state: dict) -> None:
    tmp = _STATE_PATH_() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, _STATE_PATH_())


# --- event signatures written from 365 (so push-up can tell them apart) ---
def _SIG_PATH_(): return paths.state_file("event_sigs.json")


def save_event_signatures(sigs) -> None:
    """Persist the set of event content-signatures written from 365 in the
    most recent down-sync."""
    tmp = _SIG_PATH_() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(sorted(sigs), f)
    os.replace(tmp, _SIG_PATH_())


def load_event_signatures() -> set:
    if not os.path.exists(_SIG_PATH_()):
        return set()
    try:
        with open(_SIG_PATH_()) as f:
            return set(json.load(f))
    except Exception:
        return set()


def has_event_signatures() -> bool:
    """Whether a down-sync has EVER recorded event signatures -- distinct
    from load_event_signatures() being non-empty. A genuinely empty cloud
    calendar also loads as an empty set, and confusing the two blocked
    event push-up forever once the cloud calendar had zero events, even
    for a single new device-created event (confirmed live)."""
    return os.path.exists(_SIG_PATH_())


# --- contact signatures written from 365 (same idea as events) ---
def _CSIG_PATH_(): return paths.state_file("contact_sigs.json")


def save_contact_signatures(sigs) -> None:
    tmp = _CSIG_PATH_() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(sorted(sigs), f)
    os.replace(tmp, _CSIG_PATH_())


def load_contact_signatures() -> set:
    if not os.path.exists(_CSIG_PATH_()):
        return set()
    try:
        with open(_CSIG_PATH_()) as f:
            return set(json.load(f))
    except Exception:
        return set()


def has_contact_signatures() -> bool:
    """See has_event_signatures() -- same reasoning, same fix."""
    return os.path.exists(_CSIG_PATH_())


# --- signature -> 365 graph_id maps, for signature-based deletion detection ---
def _CMAP_PATH_(): return paths.state_file("contact_sigmap.json")
def _EMAP_PATH_(): return paths.state_file("event_sigmap.json")


def save_contact_sigmap(m) -> None:
    tmp = _CMAP_PATH_() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(m, f)
    os.replace(tmp, _CMAP_PATH_())


def load_contact_sigmap() -> dict:
    if not os.path.exists(_CMAP_PATH_()):
        return {}
    try:
        with open(_CMAP_PATH_()) as f:
            return dict(json.load(f))
    except Exception:
        return {}

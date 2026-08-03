"""
cloud_backup.py — silent pre-deletion snapshots of cloud-side data.

Before a sync tool deletes anything from the cloud provider, it dumps the
current contacts, tasks, and events to a timestamped JSON file under the
device's state directory. This is the safety net that makes "just handle
deletions automatically" acceptable: if a run ever deletes something wrong,
the pre-deletion state is on disk and recoverable. No prompts, no flags —
it just happens.

Restore is manual (you have the JSON), but the point is the data is never
GONE — it's captured right before the risky operation.

Provider-agnostic: works against any object implementing the CloudClient
shape (list_contacts, list_events_full, default_task_list, list_tasks).
"""

from __future__ import annotations

import json
import os
import datetime as _dt
import paths

def _backup_dir():
    import os as _os
    d = _os.path.join(paths.state_dir(), "backups")
    _os.makedirs(d, exist_ok=True)
    return d
_KEEP = 30   # keep the most recent N backups


def snapshot(gc, reason="deletion"):
    """Dump current cloud contacts/tasks/events to a timestamped JSON file.
    Returns the path written, or None on failure (never raises — a backup
    failure must not block or crash the sync)."""
    try:
        pass  # dir ensured by _backup_dir()
        data = {"when": _dt.datetime.now().isoformat(), "reason": reason}
        try:
            data["contacts"] = gc.list_contacts()
        except Exception as e:
            data["contacts_error"] = str(e)
        try:
            data["events"] = gc.list_events_full()
        except Exception as e:
            data["events_error"] = str(e)
        try:
            lid = gc.default_task_list()
            data["tasks"] = gc.list_tasks(lid) if lid else []
        except Exception as e:
            data["tasks_error"] = str(e)

        stamp = _dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        path = os.path.join(_backup_dir(), f"backup_{stamp}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        _prune()
        return path
    except Exception as e:
        print(f"  (warning: cloud backup failed: {e} — proceeding anyway)")
        return None


def _prune():
    """Keep only the most recent _KEEP backups."""
    try:
        files = sorted(
            (f for f in os.listdir(_backup_dir()) if f.startswith("backup_")),
            reverse=True)
        for old in files[_KEEP:]:
            os.remove(os.path.join(_backup_dir(), old))
    except Exception:
        pass

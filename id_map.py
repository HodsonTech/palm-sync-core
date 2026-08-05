"""
id_map.py — persistent mapping from 365 item id -> stable Palm record id,
AND whether that id has actually been confirmed present on the device yet.

The whole point (original): a contact must keep the SAME Palm record id
across every sync, so HotSync's Synchronize mode can recognize it as the
same entity run to run instead of "restoring" a stale handheld copy.

Extended (2026-07-30) with `confirmed`: jpilot's HotSync push only pushes
records tracked in a database's .pc3 delta file (NEW_PC_REC entries),
and for a plain NEW_PC_REC, jpilot always lets the DEVICE assign the real
record id (ignores whatever id we put in the .pc3 header) -- see
sync.c's fast_sync_local_recs/slow_sync_application. So a brand-new 365
item has NO real Palm id until a HotSync actually pushes it and we
reconcile the result. Writing our own placeholder id into the .pdb file
for such an item would create a duplicate once jpilot appends the
device-assigned copy (pdb_file_modify_record only replaces-in-place when
it finds a matching existing id -- otherwise it appends). So:

  confirmed=0  ->  item has never been pushed to this device. Its palm_id
                   here is a placeholder only (used for OUR bookkeeping),
                   NOT written into the main .pdb -- only a NEW_PC_REC in
                   .pc3, letting jpilot's own append be the only copy.
  confirmed=1  ->  palm_id is the REAL device-confirmed id. Safe to write
                   directly into the .pdb; content CHANGES from here on
                   get pushed via a REPLACEMENT_PALM_REC .pc3 entry
                   (which DOES pass our known id to dlp_WriteRecord),
                   never a plain NEW_PC_REC again.

Schema (one row per synced item):
  kind          'contact' | 'event' | 'task'
  graph_id      the 365/Graph item id (stable, provided by Microsoft)
  palm_id       placeholder (confirmed=0) or real device id (confirmed=1)
  confirmed     0 or 1, see above
  content_hash  last-synced content fingerprint (to detect 365-side changes)
  origin        'graph' (came from 365) | 'device' (created on the Palm)

palm_id allocation stays within Palm's 3-byte limit (1..16,777,215).
"""

from __future__ import annotations

import sqlite3
import os
import paths

# per-device id-map path resolved at construction time
PALM_MAX_ID = 0xFFFFFF
PALM_ID_START = 1000

SCHEMA = """
CREATE TABLE IF NOT EXISTS idmap (
    kind           TEXT NOT NULL,
    graph_id       TEXT,
    palm_id        INTEGER NOT NULL,
    confirmed      INTEGER NOT NULL DEFAULT 0,
    content_hash   TEXT,
    origin         TEXT NOT NULL DEFAULT 'graph',
    pending_delete INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, palm_id)
);
CREATE INDEX IF NOT EXISTS idx_graph ON idmap(kind, graph_id);
"""


class IdMap:
    def __init__(self, path=None):
        if path is None:
            path = paths.state_file("idmap.sqlite")
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self):
        """Add `confirmed` to a pre-existing idmap.sqlite from before this
        column existed. Rows with no history of the new .pc3 flow are
        assumed already confirmed (they predate this whole mechanism)."""
        cols = {r["name"] for r in
                self.db.execute("PRAGMA table_info(idmap)").fetchall()}
        if "confirmed" not in cols:
            self.db.execute(
                "ALTER TABLE idmap ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 1")
            self.db.commit()
        if "pending_delete" not in cols:
            self.db.execute(
                "ALTER TABLE idmap ADD COLUMN pending_delete INTEGER NOT NULL DEFAULT 0")
            self.db.commit()

    def by_graph(self, kind, graph_id):
        return self.db.execute(
            "SELECT * FROM idmap WHERE kind=? AND graph_id=?",
            (kind, graph_id)).fetchone()

    def by_palm(self, kind, palm_id):
        return self.db.execute(
            "SELECT * FROM idmap WHERE kind=? AND palm_id=?",
            (kind, palm_id)).fetchone()

    def all_for(self, kind):
        return self.db.execute(
            "SELECT * FROM idmap WHERE kind=?", (kind,)).fetchall()

    def pending_for(self, kind):
        """Rows never yet confirmed pushed to the device (origin='graph'
        only -- device-originated rows are confirmed by construction)."""
        return self.db.execute(
            "SELECT * FROM idmap WHERE kind=? AND confirmed=0",
            (kind,)).fetchall()

    def next_palm_id(self, kind):
        """Lowest unused palm_id for this kind, starting at PALM_ID_START."""
        rows = self.db.execute(
            "SELECT palm_id FROM idmap WHERE kind=?", (kind,)).fetchall()
        used = {r["palm_id"] for r in rows}
        pid = PALM_ID_START
        while pid in used:
            pid += 1
        if pid > PALM_MAX_ID:
            raise RuntimeError("Ran out of Palm record ids (3-byte limit).")
        return pid

    def assign(self, kind, graph_id, content_hash, origin="graph"):
        """Return (palm_id, confirmed, is_new_row) for this graph_id,
        allocating a new placeholder row (confirmed=0) if never seen
        before. Updates the content hash on every call, since that's how
        we detect 365-side edits regardless of confirmation state.

        is_new_row matters because confirmed=False is ambiguous on its
        own: it's true both for "never queued before" (needs a fresh
        NEW_PC_REC) and "already queued last run, still waiting for a
        HotSync to process it" (must NOT queue again, or jpilot ends up
        pushing duplicate copies once it finally does process the
        backlog -- this was caught empirically: plugin_startup running
        `sync` again before any HotSync happened doubled every .pc3
        file's entries)."""
        row = self.by_graph(kind, graph_id)
        if row:
            self.db.execute(
                "UPDATE idmap SET content_hash=?, pending_delete=0 "
                "WHERE kind=? AND graph_id=?",
                (content_hash, kind, graph_id))
            self.db.commit()
            return row["palm_id"], bool(row["confirmed"]), False
        pid = self.next_palm_id(kind)
        self.db.execute(
            "INSERT INTO idmap (kind, graph_id, palm_id, confirmed, content_hash, origin) "
            "VALUES (?,?,?,0,?,?)", (kind, graph_id, pid, content_hash, origin))
        self.db.commit()
        return pid, False, True

    def mark_confirmed(self, kind, graph_id, real_palm_id):
        """Record that a previously-pending item has now actually been
        pushed to the device under real_palm_id (discovered via
        reconciliation after a HotSync)."""
        self.db.execute(
            "UPDATE idmap SET palm_id=?, confirmed=1, pending_delete=0 "
            "WHERE kind=? AND graph_id=?",
            (real_palm_id, kind, graph_id))
        self.db.commit()

    def link_device_record(self, kind, graph_id, palm_id, content_hash):
        """Link an EXISTING device-created Palm record (whose id the device
        assigned) to its newly-created 365 graph id. Marked origin='device',
        confirmed=1 (it's a real id, already on the device by construction).
        This prevents the next down-sync from treating it as new and making
        a duplicate."""
        self.db.execute(
            "INSERT OR REPLACE INTO idmap "
            "(kind, graph_id, palm_id, confirmed, content_hash, origin) "
            "VALUES (?,?,?,1,?,'device')",
            (kind, graph_id, palm_id, content_hash))
        self.db.commit()

    def forget(self, kind, palm_id):
        self.db.execute("DELETE FROM idmap WHERE kind=? AND palm_id=?",
                        (kind, palm_id))
        self.db.commit()

    def mark_pending_delete(self, kind, palm_id):
        """A cloud-side deletion was detected and a DELETED_PALM_REC was
        queued, but NOT yet confirmed applied to the physical device --
        confirmed live: jpilot's fast_sync_local_recs (the actual sync
        path used after the very first HotSync) decides whether to call
        dlp_DeleteRecord by reading the record back from jpilot's OWN
        local .pdb file, not the live device. If our own down-sync
        rebuild had already dropped the record from that file (which
        forget() + a normal write_list rebuild would do), jpilot finds
        'no local record', wrongly concludes it's already gone from the
        Palm, and skips the actual device delete -- the .pc3 entry gets
        marked processed either way, so the record silently never
        actually leaves the device. Keeping the row (instead of calling
        forget() immediately) is what lets _stable_downsync_kind keep
        writing the record's preserved bytes back into the rebuilt .pdb
        on every pass until a REAL HotSync has actually removed it (at
        which point jpilot's own pdb_file_delete_record_by_id will have
        already deleted it locally, and the next down-sync's presence
        check finds it genuinely gone and calls forget() for real)."""
        self.db.execute(
            "UPDATE idmap SET pending_delete=1 WHERE kind=? AND palm_id=?",
            (kind, palm_id))
        self.db.commit()

    def pending_deletes_for(self, kind):
        return self.db.execute(
            "SELECT * FROM idmap WHERE kind=? AND pending_delete=1",
            (kind,)).fetchall()

    def graph_ids_for(self, kind):
        return {r["graph_id"] for r in self.all_for(kind) if r["graph_id"]}

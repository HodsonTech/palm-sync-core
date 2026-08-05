"""
engine.py — provider-agnostic Palm <-> cloud reconciliation engine.

Extracted from palm365-mac's sync_to_palm.py (2026-08-03) so the same
hardened logic can back more than one cloud provider (Microsoft 365,
Google, ...) without duplicating ~2000 lines of already-hard-won
correctness across separate codebases.

Every function here takes an already-authenticated `gc` (a "CloudClient")
and, where field-shape matters, a `field_mapper` module as PARAMETERS,
rather than constructing a specific provider's client or calling a
specific provider's payload-shaping functions by name. A provider package
(palm365-mac, palmgoogle-mac, ...) supplies both and is the only place
that knows about that provider's actual API.

CloudClient shape required of `gc`:
    authenticate()
    list_contacts() -> [raw contact dict, ...]
    list_calendar_view(months_back, months_forward) -> [raw event dict, ...]
    list_events_full() -> [raw event dict, ...]   (richer fields, for backups)
    list_tasks(list_id) -> [raw task dict, ...]
    default_task_list() -> list_id
    create_contact(payload) / create_event(payload) / create_task(list_id, payload)
    delete_contact(id) / delete_event(id) / delete_task(list_id, id)
    contact_exists(id) / event_exists(id) / task_exists(list_id, id)

field_mapper shape required (a provider-specific module, e.g. graph_field_mapper.py):
    build_contact(raw) -> PalmContact      build_event(raw) -> PalmEvent
    build_task(raw) -> PalmTask
    contact_to_payload(row) -> dict         event_to_payload(row) -> dict
    task_to_payload(row) -> dict
    contact_sig_from_raw(raw) -> str        event_sig_from_raw(raw) -> str
    (identity-signature hashes computed from a RAW cloud item, using the
    same _contact_signature/_event_signature hash functions below --
    needed once per down-sync to build the "this came from the cloud"
    signature set, independent of the per-record build/compare done by
    _stable_downsync_kind)

One-provider-at-a-time by design: this engine has no notion of "multiple
cloud sources for the same data type" and doesn't need one -- provider
packages declare a MacPorts `conflicts` against each other, so two
independent full-rebuild engines never race to write the same .pdb file.
"""

from __future__ import annotations

import os
import sys
import hashlib

try:
    import tomllib as _toml
except ModuleNotFoundError:
    import tomli as _toml

import palm_writer as pw
import sync_state as st
import id_map
import cloud_backup
import paths


def load_config(path=None):
    """Real per-user config -- never lives in the (often shared, read-only
    once packaged) code directory. Checked in order: an explicit path,
    ~/.palm365/<device>/config.toml (paths.state_file, same place id_map.py
    keeps its own state -- device id comes from $PALM365_DEVICE, which a
    provider's jpilot plugin already sets before invoking its script),
    then finally ./config.toml for a bare dev checkout with no plugin/env
    var involved. Schema (which top-level sections exist, e.g. [graph] vs
    [google]) is entirely up to the provider package -- this just finds
    and parses the file."""
    if path is None:
        state_path = paths.state_file("config.toml")
        path = state_path if os.path.exists(state_path) else "config.toml"
    if not os.path.exists(path):
        sys.exit(f"Missing config.toml (expected at {path!r} -- copy "
                  f"config.example.toml there, or run setup.py).")
    with open(path, "rb") as f:
        return _toml.load(f)


# ---------------------------------------------------------------------------
# Identity signatures -- stable across Palm record-id churn (the mirror
# rewrites ids every run), used to tell "came from the cloud" content apart
# from "created on the device" content without relying on ids at all.
# ---------------------------------------------------------------------------
def _contact_signature(first, last, company):
    key = f"{(first or '').strip()}|{(last or '').strip()}|" \
          f"{(company or '').strip()}".lower()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _event_signature(summary, start_iso):
    """start_iso normalized to 'YYYY-MM-DDTHH:MM' (minute precision) so tiny
    formatting differences between the cloud value and the Palm round-trip
    don't break the match."""
    s = (start_iso or "")[:16]
    key = f"{(summary or '').strip()}|{s}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _task_signature(description):
    """Description only -- coarser than a full field hash (won't catch e.g.
    a due-date-only edit) but simple to compute identically from both a
    PalmTask and a read_tasks() row, which is what reconciliation needs."""
    key = (description or "").strip().lower()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _contact_sig_from_rec(c):
    return _contact_signature(c.first_name, c.last_name, c.company)


def _contact_sig_from_row(row):
    return _contact_signature(row.get("First Name"), row.get("Last Name"),
                              row.get("Company"))


def _event_sig_from_rec(e):
    start_iso = e.start.strftime("%Y-%m-%dT%H:%M:%S") if e.start else ""
    return _event_signature(e.summary, start_iso)


def _event_sig_from_row(row):
    """Untimed (all-day) events store LOCAL wall-clock midnight in their
    epoch (see palm_writer.py's _tm_to_epoch docstring -- Palm records have
    no timezone concept at all), matching the LOCAL-tzinfo datetime a
    field-mapper's build_event() now produces for an all-day cloud item
    (see e.g. google_field_mapper.py's _parse_google_dt). So the signature
    must read the epoch back as LOCAL time for these, not UTC -- reading
    it as UTC re-derives the wrong wall-clock date whenever the system's
    local timezone is west of Greenwich (confirmed live: a Google all-day
    event stored via UTC-midnight rounded to the PREVIOUS local day, and
    the row-side signature, forced through UTC, then never matched the
    build-side one -- the event stayed 'pending' forever and got
    re-pushed as a duplicate on the next full sync). Timed events keep
    the existing UTC interpretation, already validated against real
    hardware -- only the untimed branch is new."""
    try:
        if row.get("Untimed"):
            import datetime as _dt
            dt = _dt.datetime.fromtimestamp(int(row.get("Start Time") or 0))
            iso = dt.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            iso, _ = _palm_epoch_to_iso(row.get("Start Time") or "")
    except Exception:
        iso = ""
    return _event_signature(row.get("Summary"), iso)


def _task_sig_from_rec(t):
    return _task_signature(t.description)


def _task_sig_from_row(row):
    return _task_signature(row.get("Description"))


def _palm_epoch_to_iso(text):
    """Palm Unix-epoch text -> ('YYYY-MM-DDTHH:MM:SS', datetime)."""
    import datetime as _dt
    dt = _dt.datetime.fromtimestamp(int(text), _dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S"), dt


# ---------------------------------------------------------------------------
# Stable-id down-sync: a device's own HotSync push mechanism only pushes
# records tracked in a .pc3 delta file (NEW_PC_REC/REPLACEMENT_PALM_REC/
# DELETED_PALM_REC entries), never a raw .pdb rewrite -- and blindly writing
# a NEW_PC_REC for EVERY record on EVERY down-sync would push already-on-
# the-device items again as brand new records each time (the device always
# auto-assigns a fresh id for a plain NEW_PC_REC). The fix: track, per
# cloud item (by its id) and per device (via id_map.sqlite), whether it has
# ever been CONFIRMED present on the device under a real id. Only
# genuinely-new-to-the-device items get a NEW_PC_REC; confirmed items are
# written straight into the rebuilt .pdb under their known real id, with a
# REPLACEMENT_PALM_REC only if their content actually changed, and a
# DELETED_PALM_REC if the cloud no longer has them. See id_map.py's module
# docstring for the full design.
# ---------------------------------------------------------------------------
def _reconcile_pending(imap, kind, db_path, read_fn, sig_from_row_fn):
    """Match pending (never-yet-confirmed) id_map rows against the CURRENT
    local .pdb, which may have just been updated by the device processing a
    previous down-sync's .pc3 NEW_PC_REC entries during a HotSync. A
    pending row's stored identity signature that now matches a record in
    the .pdb reveals that record's real (device-assigned) id. Returns the
    number resolved."""
    pending = imap.pending_for(kind)
    if not pending:
        return 0
    try:
        rows = read_fn(db_path)
    except Exception:
        return 0
    claimed = {r["palm_id"] for r in imap.all_for(kind) if r["confirmed"]}
    resolved = 0
    for prow in pending:
        target_sig = prow["content_hash"]
        for row in rows:
            rid = row["Record ID"]
            if rid in claimed:
                continue
            try:
                matched = sig_from_row_fn(row) == target_sig
            except Exception:
                matched = False
            if matched:
                imap.mark_confirmed(kind, prow["graph_id"], rid)
                claimed.add(rid)
                resolved += 1
                break
    return resolved


def _pc3_delete_raw(kind, raw):
    """Bytes to put in a DELETED_PALM_REC's .pc3 body -- NOT necessarily
    identical to the record's real raw bytes. Confirmed live via jpilot's
    own sync.c: match_records() has a DatebookDB-specific 'gapfill byte'
    hack that zeros byte offset 7 of the REMOTE record (read from the
    device or jpilot's own local .pdb, depending on sync mode) before
    comparing -- but does NOT touch our supplied .pc3 bytes. If our
    bytes have anything nonzero there (which a device's own native
    encoding often does), the comparison fails every time regardless of
    how faithfully we preserved everything else, and the delete never
    happens. Contacts/tasks have no such hack (a plain memcmp), so this
    only applies to events."""
    if kind == "event" and len(raw) > 7:
        raw = raw[:7] + b"\x00" + raw[8:]
    return raw


class _SimpleRecStub:
    """Duck-typed stand-in for a PalmEvent/PalmContact/PalmTask, used ONLY
    for a pending-delete entry kept alive in the rebuilt .pdb (see
    _stable_downsync_kind's deletion handling). insert_events/insert_tasks/
    insert_contacts only ever read .category/.record_id off these entries
    -- the real pack function is never called, since raw_override is
    always supplied for them -- so nothing else needs to be real."""
    def __init__(self, category, record_id):
        self.category = category
        self.record_id = record_id


def _stable_downsync_kind(imap, kind, cloud_items, build_fn, sig_from_rec_fn,
                          pack_fn, db_path, gc=None, list_id=None):
    """Core of the fix: partition this kind's cloud items into confirmed
    (write straight into the rebuilt .pdb, optionally with a
    REPLACEMENT_PALM_REC if changed) vs pending (skip the .pdb write
    entirely, queue a NEW_PC_REC only -- letting the device's own push be
    the ONLY copy that ever lands locally, avoiding the duplication a
    placeholder local copy would cause). Also emits DELETED_PALM_REC for
    confirmed items the cloud no longer returns. Returns (write_list,
    pc3_entries, stats), where write_list holds (rec, raw_override) pairs
    -- see the UNCHANGED branch below for what raw_override is and why.
    """
    write_list = []
    pc3_entries = []
    seen_graph = set()
    stats = {"new": 0, "pending": 0, "changed": 0, "unchanged": 0, "deleted": 0}

    # Read once, used both to preserve unchanged records' original bytes
    # below and for deletion pc3 entries further down. Category is kept
    # alongside raw bytes -- a DELETED_PALM_REC's category must match the
    # device's real category or match_records() (jpilot's sync.c) refuses
    # the delete just as surely as a byte mismatch would.
    current_raw = {}
    current_category = {}
    if os.path.exists(db_path):
        for _, uid, cat, raw in pw._iter_raw_records(db_path):
            current_raw[uid] = raw
            current_category[uid] = cat

    for item in cloud_items:
        gid = item.get("id")
        if not gid:
            continue
        seen_graph.add(gid)
        rec = build_fn(item)
        sig = sig_from_rec_fn(rec)
        row = imap.by_graph(kind, gid)
        old_sig = row["content_hash"] if row else None
        pid, confirmed, is_new_row = imap.assign(kind, gid, sig)
        rec.record_id = pid

        if not confirmed:
            if is_new_row:
                # Genuinely never queued before -- queue it now.
                pc3_entries.append((pw.NEW_PC_REC, 0, 0, pack_fn(rec)))
                stats["new"] += 1
            else:
                # Already queued from an earlier run, still awaiting a
                # HotSync to process it -- do NOT queue again, or the
                # device ends up pushing duplicate copies once it finally
                # does.
                stats["pending"] += 1
            continue

        if old_sig is not None and old_sig != sig:
            write_list.append((rec, None))  # content changed -- must repack
            pc3_entries.append((pw.REPLACEMENT_PALM_REC, pid, 0, pack_fn(rec)))
            stats["changed"] += 1
        else:
            # UNCHANGED: carry the EXISTING raw bytes forward verbatim
            # instead of repacking from our own field-mapper reconstruction.
            # Two real problems otherwise, both confirmed live: (1) our
            # pack_fn hard-codes fields it doesn't round-trip (alarm,
            # repeatType, etc. all get flattened to "none" on _every_
            # rebuild), silently wiping a device-set alarm/repeat off an
            # otherwise-untouched appointment; (2) jpilot's own HotSync
            # deletion handling (sync.c's match_records()) requires a
            # DELETED_PALM_REC's raw bytes to byte-for-byte match what's
            # STILL PHYSICALLY on the device before it will actually
            # delete anything -- our repacked bytes never matched the
            # device's original encoding, so every deletion of a
            # previously-synced record silently no-op'd (the .pc3 entry
            # got consumed, but nothing was ever removed from the Palm).
            # Falls back to a fresh pack only if this record's raw bytes
            # genuinely aren't in the current .pdb yet (shouldn't normally
            # happen for something already confirmed, but safe either way).
            write_list.append((rec, current_raw.get(pid)))
            stats["unchanged"] += 1

    # Deletions: previously-confirmed graph_ids the cloud no longer returns.
    #
    # This is a TWO-PHASE process, not immediate -- confirmed live via
    # jpilot's own sync.c: fast_sync_local_recs (the sync path actually
    # used after the first HotSync) decides whether to call
    # dlp_DeleteRecord by reading the record back from jpilot's OWN LOCAL
    # .pdb file, NOT the live device. If we forget the row and let the
    # very same rebuild drop the record from write_list immediately, by
    # the time a real HotSync runs, jpilot finds "no local record",
    # wrongly concludes it's already gone from the Palm, and skips the
    # actual device delete entirely -- the .pc3 entry still gets marked
    # processed either way, so the record silently never leaves the
    # device (confirmed live: a deletion that "succeeded" by every signal
    # we could see -- .pc3 consumed, no errors -- left the record fully
    # intact on the physical Palm, indefinitely).
    #
    # So: mark_pending_delete() instead of forget() on first detection,
    # and KEEP writing the record's preserved bytes into the rebuilt .pdb
    # (so jpilot's own local-file check still finds it) until a
    # subsequent pass finds it genuinely gone from the .pdb -- which only
    # happens once jpilot's own pdb_file_delete_record_by_id has actually
    # removed it, meaning dlp_DeleteRecord actually ran against the
    # device. Only then do we forget() for real.
    known = imap.graph_ids_for(kind)
    gone = known - seen_graph
    if gone:
        for gid in gone:
            row = imap.by_graph(kind, gid)
            if not row:
                continue
            pid = row["palm_id"]

            if row["pending_delete"]:
                if current_raw.get(pid) is None:
                    # Genuinely gone from the local .pdb now -- jpilot's
                    # own HotSync actually removed it. Done.
                    imap.forget(kind, pid)
                else:
                    # Still physically present. Keep it in the rebuild
                    # and re-queue the same deletion -- either no real
                    # HotSync has happened since, or the last one hit a
                    # genuine conflict (device-side edit) and skipped the
                    # delete, in which case retrying is the right call.
                    cat = current_category.get(pid, 0)
                    write_list.append(
                        (_SimpleRecStub(cat, pid), current_raw[pid]))
                    pc3_entries.append(
                        (pw.DELETED_PALM_REC, pid, cat,
                         _pc3_delete_raw(kind, current_raw[pid])))
                continue

            if not row["confirmed"]:
                continue

            # First time seeing this deletion.
            # Safety net: "missing from this fetch" isn't proof of a real
            # cloud-side deletion -- a windowed/paginated fetch can miss
            # something that's still genuinely there. Confirm with a
            # direct per-item GET before acting; on any doubt, do nothing
            # this round rather than risk a false DELETED_PALM_REC.
            still_there = None
            if gc is not None:
                try:
                    if kind == "event":
                        still_there = gc.event_exists(gid)
                    elif kind == "contact":
                        still_there = gc.contact_exists(gid)
                    elif kind == "task" and list_id:
                        still_there = gc.task_exists(list_id, gid)
                except Exception:
                    still_there = None
            if still_there:
                continue
            raw = current_raw.get(pid)
            if raw is None:
                # Nothing to preserve/compare against -- can't queue a
                # meaningful deletion at all, just drop our own tracking.
                imap.forget(kind, pid)
                stats["deleted"] += 1
                continue
            cat = current_category.get(pid, 0)
            pc3_entries.append(
                (pw.DELETED_PALM_REC, pid, cat, _pc3_delete_raw(kind, raw)))
            write_list.append((_SimpleRecStub(cat, pid), raw))
            imap.mark_pending_delete(kind, pid)
            stats["deleted"] += 1

    return write_list, pc3_entries, stats


def reconcile_all_pending(cfg, quiet=False):
    """Reconcile pending id_map rows for all three kinds against the
    current local .pdb files -- picking up device-confirmed ids from
    whatever HotSync happened since they were queued.

    MUST run before push-up in any full cycle, not just at the top of
    cmd_sync's own down-sync: push-up decides "mapped vs device-created"
    by looking up a record's real Palm id in id_map, and a still-pending
    row's placeholder id never matches that real id. Idempotent:
    already-reconciled rows just return 0."""
    imap = id_map.IdMap()
    d = cfg["palm"]["databases"]
    n_c = _reconcile_pending(imap, "contact", d["contacts"], pw.read_contacts,
                             _contact_sig_from_row)
    n_e = _reconcile_pending(imap, "event", d["calendar"], pw.read_events,
                             _event_sig_from_row)
    n_t = _reconcile_pending(imap, "task", d["tasks"], pw.read_tasks,
                             _task_sig_from_row)
    if not quiet and (n_c or n_e or n_t):
        print(f"Reconciled with device: {n_c} contact(s), {n_e} event(s), "
              f"{n_t} task(s) confirmed present since the last HotSync.")
    return n_c, n_e, n_t


# ---------------------------------------------------------------------------
# Palm-side-only maintenance commands
# ---------------------------------------------------------------------------
def cmd_status(cfg):
    print("Palm Desktop .db files:")
    for label, path in cfg["palm"]["databases"].items():
        print(f"  {label:9s} {'FOUND' if os.path.exists(path) else 'MISSING'}"
              f"  {path}")


def cmd_cleanup_baks(cfg, keep=5):
    """Prune old .bak files next to each Palm .db, keeping the most recent
    `keep` per database. Useful to clear a backlog accumulated before auto-
    pruning existed. Auto-pruning also runs on every write now."""
    import glob
    total_removed = 0
    for label, path in cfg["palm"]["databases"].items():
        baks = sorted(glob.glob(f"{path}.*.bak"), reverse=True)
        removed = 0
        for old in baks[keep:]:
            try:
                os.remove(old); removed += 1
            except OSError:
                pass
        total_removed += removed
        print(f"  {label:9s} had {len(baks)} .bak files, removed {removed}, "
              f"kept {min(len(baks), keep)}")
    print(f"Done. Removed {total_removed} old backup files.")


def cmd_reset(cfg):
    """Clear the Main tables so a re-sync starts clean. Keeps the built-in
    Palm contacts (Record IDs 2 and 3) in the address book."""
    d = cfg["palm"]["databases"]
    print("Clearing PIM records (timestamped backup first)...")
    n1 = pw.clear_main(d["contacts"], keep_record_ids=[2, 3])
    print(f"  contacts cleared: {n1} (kept built-in Palm entries)")
    n2 = pw.clear_main(d["calendar"])
    print(f"  events cleared:   {n2}")
    n3 = pw.clear_main(d["tasks"])
    print(f"  tasks cleared:    {n3}")
    print("Now run: sync")


# ---------------------------------------------------------------------------
# Orchestration commands. Each takes an already-authenticated `gc` and a
# `field_mapper` (see module docstring) as parameters instead of
# constructing a specific provider's client or calling provider-specific
# payload functions by name.
# ---------------------------------------------------------------------------
def cmd_pushup_contacts(cfg, gc, field_mapper, dry_run):
    """Push device-created CONTACTS up to the cloud. A device-created
    contact is 'device-created' only if BOTH:
      * its Palm record id isn't already in id_map (imap.by_palm) -- stable
        and safe because down-sync writes confirmed records back with
        their OWN known id, never a renumber-everything rebuild, AND
      * its content signature (name + company) is NOT in the set of
        signatures written from the cloud in the last down-sync.
    The id_map check is what makes this robust regardless of a stale/aged-out
    signature set; the signature check is what catches genuinely new device
    content in the first place, before it's ever linked in id_map.

    SAFETY GUARD: if we have NO stored cloud-origin signatures (meaning a
    mapping-aware down-sync hasn't run yet), refuse unless --i-understand,
    so we never repeat a mass-duplication.
    """
    imap = id_map.IdMap()
    d = cfg["palm"]["databases"]

    rows = pw.read_contacts(d["contacts"])
    origin_sigs = st.load_contact_signatures()
    real_rows = [r for r in rows if r["Record ID"] not in (2, 3)]
    if (not st.has_contact_signatures() and len(real_rows) > 5
            and "--i-understand" not in sys.argv):
        sys.exit(
            f"REFUSING contact push-up: no cloud-origin contact signatures "
            f"on record, but {len(real_rows)} contacts in the .db. Run "
            f"`sync` first to record signatures, then push-up. (Prevents "
            f"duplicating every contact in the cloud.) Override with "
            f"--i-understand only if the cloud contact list is genuinely "
            f"empty.")

    device_rows = []
    for r in rows:
        pid = r["Record ID"]
        if pid in (2, 3):
            continue
        if imap.by_palm("contact", pid) is not None:
            continue          # already linked -- not a new device creation
        sig = _contact_signature(r.get("First Name"), r.get("Last Name"),
                                 r.get("Company"))
        if sig in origin_sigs:
            continue          # came from the cloud
        device_rows.append(r)

    print(f"Device-created contacts found (unmapped): {len(device_rows)}")
    for r in device_rows:
        name = f"{r.get('First Name','')} {r.get('Last Name','')}".strip()
        phones_str = ", ".join(f"{lbl}:{val}" for lbl, val in r.get("phones", []))
        print(f"  palm_id={r['Record ID']}  {name}  "
              f"| {r.get('Job Title','')} | {phones_str}")

    if dry_run:
        print("\n(dry run — nothing pushed to the cloud)")
        return
    if not device_rows:
        print("Nothing to push up.")
        return

    print("\nPushing to the cloud...")
    pushed = 0
    for r in device_rows:
        payload = field_mapper.contact_to_payload(r)
        created = gc.create_contact(payload)
        gid = created.get("id")
        # Link this device record's Palm id to its new cloud id, marked as
        # device-origin, so the next down-sync recognizes it and does NOT
        # create a duplicate. Hash MUST match what down-sync recomputes
        # (_contact_sig_from_rec) for this SAME item, or the very next
        # down-sync sees a false "changed".
        h = _contact_sig_from_row(r)
        imap.link_device_record("contact", gid, r["Record ID"], h)
        name = f"{r.get('First Name','')} {r.get('Last Name','')}".strip()
        print(f"  pushed: {name}  ->  cloud id {gid[:20]}...")
        pushed += 1
    print(f"\nPushed {pushed} device contacts up to the cloud. Already mapped "
          f"now, so the next down-sync won't duplicate them.")


def cmd_pushup_tasks(cfg, gc, field_mapper, dry_run):
    """Detect tasks created ON THE DEVICE (unmapped Palm ids) and push them
    UP to the cloud's default task list. Mirrors the contacts push-up."""
    imap = id_map.IdMap()
    d = cfg["palm"]["databases"]

    rows = pw.read_tasks(d["tasks"])
    # SAFETY GUARD: empty map + many .db tasks = map was cleared; pushing
    # would duplicate all tasks in the cloud. Refuse unless --i-understand.
    mapped_count = len(imap.all_for("task"))
    real_rows = [r for r in rows if r["Record ID"] not in (2, 3)]
    if (mapped_count == 0 and len(real_rows) > 5
            and "--i-understand" not in sys.argv):
        sys.exit(
            f"REFUSING task push-up: {len(real_rows)} tasks in the .db but 0 "
            f"in the id-map — the map was likely cleared. Run `sync` first "
            f"to rebuild mappings. Override with --i-understand if truly "
            f"all-new.")

    # Built-in Palm sample tasks use low ids (2,3); skip them.
    device_rows = []
    for r in rows:
        pid = r["Record ID"]
        if pid in (2, 3):
            continue
        if imap.by_palm("task", pid) is None:
            device_rows.append(r)

    print(f"Device-created tasks found (unmapped): {len(device_rows)}")
    for r in device_rows:
        due = r.get("Due Date")
        due_str = ""
        if due and due != pw.NO_DATE:
            try:
                import datetime as _dt
                due_str = _dt.datetime.fromtimestamp(
                    int(due), _dt.timezone.utc).strftime("%Y-%m-%d")
            except Exception:
                pass
        print(f"  palm_id={r['Record ID']}  {r['Description']}  "
              f"| pri={r['Priority']} | done={r['Completed']} | due={due_str}")

    if dry_run:
        print("\n(dry run — nothing pushed to the cloud)")
        return
    if not device_rows:
        print("Nothing to push up.")
        return

    list_id = gc.default_task_list()
    if not list_id:
        sys.exit("No default task list found in the cloud account.")

    print("\nPushing to the cloud...")
    pushed = 0
    for r in device_rows:
        payload = field_mapper.task_to_payload(r)
        created = gc.create_task(list_id, payload)
        gid = created.get("id")
        h = _task_sig_from_row(r)
        imap.link_device_record("task", gid, r["Record ID"], h)
        print(f"  pushed: {r['Description']}  ->  cloud id {gid[:20]}...")
        pushed += 1
    print(f"\nPushed {pushed} device tasks up to the cloud. Already mapped "
          f"now, so the next down-sync won't duplicate them.")


def cmd_pushup_events(cfg, gc, field_mapper, dry_run):
    """Push device-created CALENDAR events up to the cloud.

    An event is 'device-created' only if ALL of:
      * its Palm record id isn't already in id_map (imap.by_palm) -- stable
        regardless of any date window a provider's calendar fetch uses,
      * its content signature (subject + start) is NOT in the set of
        signatures written from the cloud in the last down-sync, AND
      * it is not a recurring-series instance (Repeated flag).
    The signature check remains as the way genuinely-new device content
    gets caught in the first place, before it's ever linked in id_map.

    SAFETY GUARD: if we have NO stored cloud-origin signatures (meaning a
    mapping-aware down-sync hasn't run yet), refuse unless --i-understand,
    so we never repeat a mass-duplication.
    """
    imap = id_map.IdMap()
    d = cfg["palm"]["databases"]
    origin_sigs = st.load_event_signatures()

    rows = pw.read_events(d["calendar"])
    # has_event_signatures() (file existence), NOT origin_sigs being
    # non-empty -- a genuinely empty cloud calendar also loads as an empty
    # set, and confusing the two refused ALL event push-up forever once an
    # account had zero cloud events (confirmed live). The >5 threshold
    # mirrors cmd_pushup_contacts' same-purpose guard.
    if (not st.has_event_signatures() and len(rows) > 5
            and "--i-understand" not in sys.argv):
        sys.exit(
            "REFUSING: no cloud-origin event signatures on record. Run a "
            "normal `sync` first (it now records them), THEN push-up. "
            "Running now would treat every event as device-created and "
            "duplicate your calendar. Override with --i-understand only if "
            "you know the calendar is genuinely empty of cloud events.")

    device_rows = []
    for r in rows:
        if r["Repeated"]:
            continue          # recurring instance — never a device creation
        if imap.by_palm("event", r["Record ID"]) is not None:
            continue          # already linked -- not a new device creation
        sig = _event_sig_from_row(r)
        if sig in origin_sigs:
            continue          # this event came from the cloud — leave it
        device_rows.append(r)

    print(f"Device-created events found (not from cloud, non-recurring): "
          f"{len(device_rows)}")
    for r in device_rows:
        try:
            s, _ = _palm_epoch_to_iso(r["Start Time"])
        except Exception:
            s = "?"
        print(f"  palm_id={r['Record ID']}  {r['Summary']}  "
              f"| {s} | allday={r['Untimed']} | loc={r['Location']}")

    if dry_run:
        print("\n(dry run — nothing pushed to the cloud)")
        return
    if not device_rows:
        print("Nothing to push up.")
        return

    print("\nPushing to the cloud...")
    pushed = 0
    for r in device_rows:
        payload = field_mapper.event_to_payload(r)
        created = gc.create_event(payload)
        gid = created.get("id")
        h = _event_sig_from_row(r)
        imap.link_device_record("event", gid, r["Record ID"], h)
        print(f"  pushed: {r['Summary']}  ->  cloud id {gid[:20]}...")
        pushed += 1
    print(f"\nPushed {pushed} device events up to the cloud.")
    print("Tip: run `sync` again afterward so the new events get "
          "cloud-origin signatures and won't be seen as device-created "
          "next time.")


DELETE_CAP_DEFAULT = 10


def cmd_deletions(cfg, gc, dry_run, confirm, force=False):
    """Detect records deleted on the device and delete them from the cloud.

    Default (what `full` uses): AUTO-ACT. Takes a silent timestamped cloud
    backup first, then deletes whatever was genuinely removed on the
    device -- any normal number, no prompts. Only a catastrophe signature
    (a run deleting most of a whole category = scrambled id-map) pauses
    for --force.
    """
    imap = id_map.IdMap()
    d = cfg["palm"]["databases"]

    # Contacts: deliberately no origin filter here, matching tasks -- ANY
    # confirmed contact missing from the device (cloud-origin or
    # device-origin) is treated as a real deletion and propagated to the
    # cloud. This is the riskier of two options (a device-side removal of
    # a cloud-origin contact really deletes it from the cloud, not just
    # the local mirror) -- chosen deliberately, by design, not an oversight.
    contact_ids = pw.existing_record_ids(d["contacts"])
    c_del = [(r["palm_id"], r["graph_id"]) for r in imap.all_for("contact")
             if r["confirmed"] and r["palm_id"] not in contact_ids and r["graph_id"]]
    task_ids = pw.existing_record_ids(d["tasks"])
    # confirmed-gate: a pending task's palm_id is a placeholder never
    # written to the .pdb (see id_map.py) -- without this it would look
    # "deleted on the device" before its first HotSync ever happened.
    t_del = [(r["palm_id"], r["graph_id"]) for r in imap.all_for("task")
             if r["confirmed"] and r["palm_id"] not in task_ids and r["graph_id"]]
    event_ids = pw.existing_record_ids(d["calendar"])
    e_del = [(r["palm_id"], r["graph_id"]) for r in imap.all_for("event")
             if r["origin"] == "device"
             and r["palm_id"] not in event_ids and r["graph_id"]]

    total = len(c_del) + len(t_del) + len(e_del)
    print(f"Detected as deleted on device:  {len(c_del)} contacts, "
          f"{len(t_del)} tasks, {len(e_del)} events  (total {total})")
    if total == 0:
        print("Nothing to delete.")
        return {}

    catastrophe = False
    _cmap_size = len(st.load_contact_sigmap())
    for kind, dels in (("contact", c_del), ("task", t_del), ("event", e_del)):
        if kind == "contact" and _cmap_size:
            mc = _cmap_size
        else:
            mc = sum(1 for _ in imap.all_for(kind))
        if mc >= 20 and len(dels) >= 25 and len(dels) >= 0.75 * mc:
            catastrophe = True
            print(f"  WARNING: {len(dels)} of {mc} {kind}s would be deleted "
                  f"({100*len(dels)//mc}% of the category).")
    if catastrophe and not force:
        sys.exit(
            "\nPAUSED: would delete most of a whole category - the "
            "fingerprint of a scrambled id-map, not normal deletions. "
            "Nothing deleted. If truly intentional, re-run with --force.")

    if dry_run:
        for pid, gid in c_del + t_del + e_del:
            print(f"  would delete {gid[:28]}...")
        print("\n(dry run - nothing deleted)")
        return {}

    path = cloud_backup.snapshot(gc, reason=f"pre-deletion ({total} records)")
    if path:
        print(f"  cloud backup saved: {path}")

    print("Deleting from the cloud...")
    list_id = gc.default_task_list()
    deleted = 0
    deleted_contact_gids = []
    deleted_task_gids = []
    deleted_event_gids = []
    for pid, gid in c_del:
        try:
            gc.delete_contact(gid)
            if pid is not None:
                imap.forget("contact", pid)
            deleted_contact_gids.append(gid)
            deleted += 1
        except Exception as ex:
            print(f"  (skip contact {gid[:16]}: {ex})")
    # Prune deleted contacts from the persisted sigmap so they aren't
    # re-detected as deletions on the next run.
    if deleted_contact_gids:
        sm = st.load_contact_sigmap()
        sm = {s: g for s, g in sm.items() if g not in deleted_contact_gids}
        st.save_contact_sigmap(sm)
    for pid, gid in t_del:
        try:
            if list_id:
                gc.delete_task(list_id, gid)
            imap.forget("task", pid)
            deleted_task_gids.append(gid)
            deleted += 1
        except Exception as ex:
            print(f"  (skip task {gid[:16]}: {ex})")
    for pid, gid in e_del:
        try:
            gc.delete_event(gid)
            imap.forget("event", pid)
            deleted_event_gids.append(gid)
            deleted += 1
        except Exception as ex:
            print(f"  (skip event {gid[:16]}: {ex})")
    print(f"Deleted {deleted} records from the cloud (backup on disk if needed).")
    # Returned to cmd_full so the SAME cycle's down-sync can exclude these --
    # cloud APIs don't always reflect a delete on the very next GET, and by
    # then id_map.forget() has already dropped the mapping, so an
    # un-excluded stale re-fetch looks like a brand-new item and gets
    # pushed right back onto the device (a resurrection loop).
    return {"contact": deleted_contact_gids, "task": deleted_task_gids,
            "event": deleted_event_gids}


def cmd_sync(cfg, gc, field_mapper, dry_run, force=False, exclude_gids=None):
    """Down-sync cloud -> Palm using STABLE per-device ids (id_map.sqlite)
    and selective .pc3 writes, instead of a wipe-and-renumber-everything
    approach. A device's HotSync push only pushes records tracked in .pc3,
    which a raw .pdb rewrite never touches, and naively .pc3-tracking
    EVERY record on EVERY run would duplicate already-on-the-device items
    indefinitely.

    exclude_gids: optional {"contact"/"task"/"event": [id, ...]} of items
    JUST deleted from the cloud earlier in this same cmd_full cycle (see
    cmd_deletions). Cloud APIs don't reliably reflect a delete on the very
    next GET, so without this a stale re-fetch would look like a brand-new
    item (its id_map row was already forgotten) and get pushed right back
    onto the device."""
    imap = id_map.IdMap()
    d = cfg["palm"]["databases"]

    # Reconciliation FIRST: pick up device-confirmed ids from whatever
    # HotSync happened since the last down-sync. Idempotent if cmd_full
    # already called reconcile_all_pending() earlier in this same cycle.
    reconcile_all_pending(cfg)

    raw_contacts = gc.list_contacts()
    raw_events = gc.list_calendar_view(months_back=6, months_forward=12)
    task_list = gc.default_task_list()
    raw_tasks = gc.list_tasks(task_list) if task_list else []

    fetched = {"contacts": len(raw_contacts), "events": len(raw_events),
               "tasks": len(raw_tasks)}
    print(f"Fetched from the cloud:  {fetched['contacts']} contacts, "
          f"{fetched['events']} events, {fetched['tasks']} tasks")

    # Drop anything just deleted from the cloud earlier in this same
    # cmd_full cycle (see the exclude_gids docstring above) before it's
    # treated as content.
    ex = exclude_gids or {}
    ex_contacts = set(ex.get("contact", []))
    ex_events = set(ex.get("event", []))
    ex_tasks = set(ex.get("task", []))
    if ex_contacts:
        raw_contacts = [c for c in raw_contacts if c.get("id") not in ex_contacts]
    if ex_events:
        raw_events = [e for e in raw_events if e.get("id") not in ex_events]
    if ex_tasks:
        raw_tasks = [t for t in raw_tasks if t.get("id") not in ex_tasks]

    state = st.load()
    last = state.get("last_run", {})

    if dry_run:
        print("\n--- DRY RUN: no changes made ---")
        for c in raw_contacts[:5]:
            print(f"  CONTACT  {c!r}")
        for e in raw_events[:5]:
            print(f"  EVENT    {e!r}")
        for t in raw_tasks[:5]:
            print(f"  TASK     {t!r}")
        print("\n(nothing written; remove --dry-run to write)")
        return

    # ---- fetch-guard: refuse to wipe-and-write on a collapsed fetch ----
    if last.get("fetched") and not force:
        for label in ("contacts", "events", "tasks"):
            prev = last["fetched"].get(label, 0)
            now = fetched[label]
            if prev >= 10 and (now == 0 or now < prev * 0.5):
                sys.exit(
                    f"\nABORT: {label} fetch is {now}, but last run had "
                    f"{prev}. This looks like a failed/partial cloud fetch, "
                    f"and writing now could wipe your device on HotSync. "
                    f"Nothing was changed. If this drop is real (you "
                    f"deleted a lot in the cloud), re-run with `sync --force`.")

    # Collect content-signatures of everything from the cloud, independent
    # of confirmation state -- push-up's existing dedup logic relies on
    # this set to distinguish cloud-origin content from device-created.
    contact_sigs = {field_mapper.contact_sig_from_raw(c) for c in raw_contacts}
    contact_sigmap = {field_mapper.contact_sig_from_raw(c): c.get("id")
                      for c in raw_contacts if c.get("id")}
    event_sigs = {field_mapper.event_sig_from_raw(e) for e in raw_events}

    contacts, c_pc3, c_stats = _stable_downsync_kind(
        imap, "contact", raw_contacts, field_mapper.build_contact,
        _contact_sig_from_rec, pw._pack_address_record, d["contacts"], gc=gc)
    events, e_pc3, e_stats = _stable_downsync_kind(
        imap, "event", raw_events, field_mapper.build_event,
        _event_sig_from_rec, pw._pack_appointment_record, d["calendar"], gc=gc)
    tasks, t_pc3, t_stats = _stable_downsync_kind(
        imap, "task", raw_tasks, field_mapper.build_task,
        _task_sig_from_rec, pw._pack_todo_record, d["tasks"], gc=gc,
        list_id=task_list)

    print("\nReconciling with device (stable ids, selective push)...")
    for label, s in (("contacts", c_stats), ("events", e_stats), ("tasks", t_stats)):
        print(f"  {label:9s} {s['unchanged']} unchanged, {s['changed']} changed, "
              f"{s['new']} new-to-device, {s['pending']} still-pending "
              f"(awaiting HotSync), {s['deleted']} deleted")

    pw.backup_db(d["contacts"])
    pw.backup_db(d["calendar"])
    pw.backup_db(d["tasks"])

    nc = pw.insert_contacts(d["contacts"], contacts, make_backup=False)
    ne = pw.insert_events(d["calendar"], events, make_backup=False)
    nt = pw.insert_tasks(d["tasks"], tasks, make_backup=False)

    pw.write_pc3_entries(d["contacts"][:-4] + ".pc3", c_pc3)
    pw.write_pc3_entries(d["calendar"][:-4] + ".pc3", e_pc3)
    pw.write_pc3_entries(d["tasks"][:-4] + ".pc3", t_pc3)

    # Persist the cloud-origin signatures so push-up can tell these apart
    # from device-created records on the next run.
    st.save_event_signatures(event_sigs)
    st.save_contact_signatures(contact_sigs)
    st.save_contact_sigmap(contact_sigmap)

    st.save({"last_run": {"fetched": fetched}})

    total_new = c_stats["new"] + e_stats["new"] + t_stats["new"]
    if total_new:
        print(f"\n{total_new} record(s) new to this device, queued via .pc3 "
              f"for first-time push. HotSync now, then run `sync` again "
              f"afterward so they get reconciled and confirmed (won't be "
              f"re-pushed as duplicates from then on).")
    print("\nNext: HotSync (conduit = 'Synchronize', for two-way sync).")


def cmd_full(cfg, gc, field_mapper, confirm_deletes=False, force=False):
    """One-shot full bidirectional sync.

    Rhythm:  HotSync -> full -> HotSync.
    Steps: push device-created records up; detect device deletions (auto,
    cap override with --force); down-sync cloud -> Palm.
    """
    print("Reminder: you should have HotSynced BEFORE running this, so device")
    print("changes are in the .db. This ends by asking you to HotSync again.\n")

    # MUST run before push-up: otherwise records just pushed to the device
    # by a previous down-sync's .pc3 entries look "unmapped" (their real
    # device id isn't reconciled into id_map yet) and push-up duplicates
    # them right back up to the cloud. See reconcile_all_pending()'s
    # docstring.
    reconcile_all_pending(cfg)

    print("=" * 60)
    print("STEP 1/3 — Pushing device-created records UP to the cloud")
    print("=" * 60)
    # Contact/event push-up ONLY once a down-sync has EVER recorded
    # cloud-origin signatures -- without that, every record looks
    # device-created and we'd duplicate everything. Checked via
    # has_*_signatures() (file existence), NOT load_*_signatures() being
    # non-empty -- a genuinely empty cloud contact/event list also loads
    # as an empty set, and confusing the two blocked push-up forever once
    # an account had zero contacts (confirmed live).
    if st.has_contact_signatures():
        try:
            cmd_pushup_contacts(cfg, gc, field_mapper, dry_run=False)
        except SystemExit as e:
            if str(e):
                print(str(e))
    else:
        print("Skipping contact push-up: no cloud-origin signatures yet. "
              "Run `sync` first, then `pushup` if you have new device "
              "contacts. (This prevents contact-list duplication.)")
    print()
    try:
        cmd_pushup_tasks(cfg, gc, field_mapper, dry_run=False)
    except SystemExit as e:
        if str(e):
            print(str(e))
    print()
    if st.has_event_signatures():
        try:
            cmd_pushup_events(cfg, gc, field_mapper, dry_run=False)
        except SystemExit as e:
            if str(e):
                print(str(e))
    else:
        print("Skipping event push-up: no cloud-origin signatures yet. Run "
              "`sync` first, then `pushup-events` if you have new device "
              "events. (This prevents calendar duplication.)")
    print()

    print("=" * 60)
    print("STEP 2/3 — Device deletions -> cloud")
    print("=" * 60)
    # Auto-act: cmd_deletions backs up the cloud first and only pauses on
    # the catastrophe signature (mass-wipe). Normal deletions just happen.
    just_deleted = cmd_deletions(cfg, gc, dry_run=False, confirm=True,
                                 force=force)

    print("\n" + "=" * 60)
    print("STEP 3/3 — Down-sync cloud -> Palm (mirror)")
    print("=" * 60)
    # Pass along what Step 2 just deleted so this same-cycle down-sync
    # doesn't resurrect it if the cloud API hasn't caught up yet.
    cmd_sync(cfg, gc, field_mapper, dry_run=False, exclude_gids=just_deleted)

    print("\n" + "=" * 60)
    print("Done. Now press HotSync on the cradle to push the refresh down.")
    print("=" * 60)

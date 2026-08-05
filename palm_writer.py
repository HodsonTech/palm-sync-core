"""
palm_writer.py (macOS) -- read/write jpilot's native .pdb files directly via
pilot-link's libpisock, in place of the Windows version's pyodbc/Access
Database Engine calls against Palm Desktop's .db files.

Same interface as the original Windows palm_writer.py so sync_to_palm.py
needs no changes: PalmContact/PalmEvent/PalmTask dataclasses, insert_*,
read_*, existing_record_ids, clear_main, count_main, backup_db,
next_record_id_base, NO_DATE, PALM_MAX_UNIQUE_ID.

Key facts learned getting this working (see project_palm365_macos_port.md):
  * The real on-device AddressDB format is the CLASSIC pi-address.h
    "struct Address" / address_v1 wire format (9-byte header, 19 possible
    entries, one 32-bit "contents" bitmask) -- NOT the newer pi-contact.h
    "struct Contact" jpilot itself uses internally in its own GUI/storage.
    jp-contact.c's jp_unpack_Contact is a pure passthrough to pilot-link's
    unpack_Contact(..., contacts_v10) and is NOT what real HotSynced device
    data is encoded as.
  * struct DBInfo's `type` and `creator` fields are `unsigned long` (8 bytes
    on arm64), not a 4-byte code as their PDB on-disk representation might
    suggest -- get this wrong and every field after it silently misaligns.
  * Palm/jpilot store event times as LOCAL wall-clock time, not UTC --
    confirmed empirically after a real HotSync shifted a 15:00 UTC event to
    09:00 (exactly US Central, UTC-6) on read-back. struct tm fields are
    filled/read via naive datetime.fromtimestamp()/time.mktime() (local),
    NOT calendar.timegm()/datetime.fromtimestamp(..., utc) (UTC) -- getting
    this wrong is self-consistent in an isolated write-then-read test (which
    is why it wasn't caught immediately) but breaks the instant a record
    round-trips through a real device HotSync, silently shifting every
    event's signature and causing push-up to treat the entire calendar as
    device-created (this happened once -- see project memory for the
    incident and the ~65-event cleanup it took).
"""
from __future__ import annotations

import ctypes as C
import datetime as _dt
import os
import shutil
import struct
from dataclasses import dataclass

lib = C.CDLL("/opt/local/lib/libpisock.dylib")

NO_DATE = "1956556799"
PALM_MAX_UNIQUE_ID = 0xFFFFFF  # 3-byte limit: 16,777,215
RECORD_ID_START = 1000

PHONE_LABELS = {"work": 0, "home": 1, "fax": 2, "other": 3,
                "email": 4, "main": 5, "pager": 6, "mobile": 7}


# ---------------------------------------------------------------------------
# ctypes structures mirroring pilot-link's C structs exactly (verified
# byte-for-byte against `__builtin_offsetof` on this arm64 build)
# ---------------------------------------------------------------------------
class pi_buffer_t(C.Structure):
    _fields_ = [("data", C.POINTER(C.c_ubyte)), ("allocated", C.c_size_t),
                ("used", C.c_size_t)]


class tm(C.Structure):
    _fields_ = [
        ("tm_sec", C.c_int), ("tm_min", C.c_int), ("tm_hour", C.c_int),
        ("tm_mday", C.c_int), ("tm_mon", C.c_int), ("tm_year", C.c_int),
        ("tm_wday", C.c_int), ("tm_yday", C.c_int), ("tm_isdst", C.c_int),
        ("tm_gmtoff", C.c_long), ("tm_zone", C.c_char_p),
    ]


class Appointment(C.Structure):
    _fields_ = [
        ("event", C.c_int), ("begin", tm), ("end", tm),
        ("alarm", C.c_int), ("advance", C.c_int), ("advanceUnits", C.c_int),
        ("repeatType", C.c_int), ("repeatForever", C.c_int),
        ("repeatEnd", tm), ("repeatFrequency", C.c_int),
        ("repeatDay", C.c_int), ("repeatDays", C.c_int * 7),
        ("repeatWeekstart", C.c_int), ("exceptions", C.c_int),
        ("exception", C.POINTER(tm)),
        ("description", C.c_char_p), ("note", C.c_char_p),
    ]


class ToDo(C.Structure):
    _fields_ = [
        ("indefinite", C.c_int), ("due", tm), ("priority", C.c_int),
        ("complete", C.c_int), ("description", C.c_char_p),
        ("note", C.c_char_p),
    ]


class Address(C.Structure):
    _fields_ = [("phoneLabel", C.c_int * 5), ("showPhone", C.c_int),
                ("entry", C.POINTER(C.c_char) * 19)]


class DBInfo(C.Structure):
    _fields_ = [
        ("more", C.c_int), ("name", C.c_char * 34),
        ("flags", C.c_uint), ("miscFlags", C.c_uint),
        ("version", C.c_uint), ("type", C.c_ulong),
        ("creator", C.c_ulong), ("modnum", C.c_ulong),
        ("index", C.c_uint), ("createDate", C.c_long),
        ("modifyDate", C.c_long), ("backupDate", C.c_long),
    ]


# entry-field indices, from pi-address.h's anonymous enum
(entryLastname, entryFirstname, entryCompany, entryPhone1, entryPhone2,
 entryPhone3, entryPhone4, entryPhone5, entryAddress, entryCity,
 entryState, entryZip, entryCountry, entryTitle, entryCustom1,
 entryCustom2, entryCustom3, entryCustom4, entryNote) = range(19)

PHONE_ENTRY_SLOTS = [entryPhone1, entryPhone2, entryPhone3, entryPhone4,
                     entryPhone5]

lib.pi_file_open.restype = C.c_void_p
lib.pi_file_open.argtypes = [C.c_char_p]
lib.pi_file_create.restype = C.c_void_p
lib.pi_file_create.argtypes = [C.c_char_p, C.POINTER(DBInfo)]
lib.pi_file_close.restype = C.c_int
lib.pi_file_close.argtypes = [C.c_void_p]
lib.pi_file_get_entries.restype = None
lib.pi_file_get_entries.argtypes = [C.c_void_p, C.POINTER(C.c_int)]
lib.pi_file_get_info.restype = None
lib.pi_file_get_info.argtypes = [C.c_void_p, C.POINTER(DBInfo)]
lib.pi_file_get_app_info.restype = None
lib.pi_file_get_app_info.argtypes = [C.c_void_p, C.POINTER(C.c_void_p), C.POINTER(C.c_size_t)]
lib.pi_file_set_app_info.restype = C.c_int
lib.pi_file_set_app_info.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t]

libc = C.CDLL(None)
libc.malloc.restype = C.c_void_p
libc.malloc.argtypes = [C.c_size_t]
lib.pi_file_read_record.restype = C.c_int
lib.pi_file_read_record.argtypes = [
    C.c_void_p, C.c_int, C.POINTER(C.c_void_p), C.POINTER(C.c_size_t),
    C.POINTER(C.c_int), C.POINTER(C.c_int), C.POINTER(C.c_uint32)]
lib.pi_file_append_record.restype = C.c_int
lib.pi_file_append_record.argtypes = [
    C.c_void_p, C.c_void_p, C.c_size_t, C.c_int, C.c_int, C.c_uint32]

lib.pi_buffer_new.restype = C.POINTER(pi_buffer_t)
lib.pi_buffer_new.argtypes = [C.c_size_t]
lib.pi_buffer_free.restype = None
lib.pi_buffer_free.argtypes = [C.POINTER(pi_buffer_t)]

lib.pack_Appointment.restype = C.c_int
lib.pack_Appointment.argtypes = [C.POINTER(Appointment), C.POINTER(pi_buffer_t), C.c_int]
lib.unpack_Appointment.restype = C.c_int
lib.unpack_Appointment.argtypes = [C.POINTER(Appointment), C.POINTER(pi_buffer_t), C.c_int]
lib.free_Appointment.restype = None
lib.free_Appointment.argtypes = [C.POINTER(Appointment)]

lib.pack_ToDo.restype = C.c_int
lib.pack_ToDo.argtypes = [C.POINTER(ToDo), C.POINTER(pi_buffer_t), C.c_int]
lib.unpack_ToDo.restype = C.c_int
lib.unpack_ToDo.argtypes = [C.POINTER(ToDo), C.POINTER(pi_buffer_t), C.c_int]
lib.free_ToDo.restype = None
lib.free_ToDo.argtypes = [C.POINTER(ToDo)]

lib.pack_Address.restype = C.c_int
lib.pack_Address.argtypes = [C.POINTER(Address), C.POINTER(pi_buffer_t), C.c_int]
lib.unpack_Address.restype = C.c_int
lib.unpack_Address.argtypes = [C.POINTER(Address), C.POINTER(pi_buffer_t), C.c_int]
lib.free_Address.restype = None
lib.free_Address.argtypes = [C.POINTER(Address)]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def to_palm_date(dt):
    if dt is None:
        return NO_DATE
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return str(int(dt.timestamp()))


def _epoch_to_tm(epoch_str, out_tm):
    """Fill a ctypes `tm` in place from Palm epoch-seconds text.

    Palm records (and jpilot/pilot-link's handling of them) store wall-clock
    LOCAL time with no timezone concept at all -- confirmed empirically: a
    365 event at 15:00 UTC round-tripped through a real HotSync and came
    back as 09:00, exactly matching US Central (UTC-6). So broken-down
    fields must be the system's local time, not UTC, or every event that
    touches a real device round-trip silently shifts by the local offset --
    which breaks content-signature matching and causes mass duplication on
    push-up (this shipped once; see project memory for the incident)."""
    if not epoch_str or epoch_str == NO_DATE:
        return
    dt = _dt.datetime.fromtimestamp(int(epoch_str))  # local time, naive
    out_tm.tm_year = dt.year - 1900
    out_tm.tm_mon = dt.month - 1
    out_tm.tm_mday = dt.day
    out_tm.tm_hour = dt.hour
    out_tm.tm_min = dt.minute
    out_tm.tm_sec = dt.second


def _tm_to_epoch(t, indefinite_or_no_date=False):
    """Inverse of _epoch_to_tm: broken-down fields are local wall-clock time
    (see _epoch_to_tm's docstring), so use mktime (local) not timegm (UTC).
    tm_isdst=-1 lets the system figure out DST for that date itself."""
    if indefinite_or_no_date:
        return NO_DATE
    import time as _time
    ts = _time.mktime((t.tm_year + 1900, t.tm_mon + 1, t.tm_mday,
                       t.tm_hour, t.tm_min, t.tm_sec, 0, 0, -1))
    return str(int(ts))


def _wrap_raw(raw: bytes) -> tuple[pi_buffer_t, C.Array]:
    """Build a pi_buffer_t over raw bytes. Returns (buf, keepalive) -- the
    caller MUST keep `keepalive` referenced until done with `buf`."""
    strbuf = C.create_string_buffer(raw, len(raw))
    buf = pi_buffer_t()
    buf.data = C.cast(strbuf, C.POINTER(C.c_ubyte))
    buf.allocated = len(raw)
    buf.used = len(raw)
    return buf, strbuf


def _dbinfo(name, creator):
    info = DBInfo()
    info.name = name.encode()
    info.flags = 0x8
    info.type = int.from_bytes(b"DATA", "big")
    info.creator = int.from_bytes(creator.encode(), "big")
    return info


def _open_or_raise(path):
    pf = lib.pi_file_open(path.encode())
    if not pf:
        raise RuntimeError(f"pi_file_open failed: {path}")
    return pf


def _read_appinfo(path):
    """Return the raw AppInfo block bytes from an existing .pdb (category
    names, sort settings, etc.), or None if there isn't one / file doesn't
    exist yet. Every rebuild-the-whole-file path MUST carry this forward --
    pi_file_create() starts a file with no AppInfo block at all, and losing
    it wipes the device's category names on the next HotSync (caught via
    jpilot's own "Error getting app info" log lines after the first
    automated plugin rebuild -- see project memory for the incident)."""
    if not os.path.exists(path):
        return None
    pf = _open_or_raise(path)
    try:
        datap = C.c_void_p()
        sizep = C.c_size_t()
        lib.pi_file_get_app_info(pf, C.byref(datap), C.byref(sizep))
        if not datap.value or sizep.value == 0:
            return None
        return C.string_at(datap, sizep.value)
    finally:
        lib.pi_file_close(pf)


def _write_appinfo(pf, appinfo_bytes):
    """Set a freshly pi_file_create()'d file's AppInfo block. Must be a
    malloc'd buffer, not Python/ctypes-managed memory -- pi_file_set_app_info
    takes ownership and frees it itself when the pi_file_t is torn down."""
    if not appinfo_bytes:
        return
    buf = libc.malloc(len(appinfo_bytes))
    C.memmove(buf, appinfo_bytes, len(appinfo_bytes))
    lib.pi_file_set_app_info(pf, buf, len(appinfo_bytes))


def _iter_raw_records(path):
    """Yield (index, uid, category, raw_bytes) for every record in a .pdb."""
    pf = _open_or_raise(path)
    try:
        n = C.c_int(0)
        lib.pi_file_get_entries(pf, C.byref(n))
        for i in range(n.value):
            bufp = C.c_void_p(); sizep = C.c_size_t()
            attrs = C.c_int(); category = C.c_int(); uid = C.c_uint32()
            rv = lib.pi_file_read_record(
                pf, i, C.byref(bufp), C.byref(sizep),
                C.byref(attrs), C.byref(category), C.byref(uid))
            if rv != 0:
                continue
            raw = C.string_at(bufp, sizep.value)
            yield i, uid.value, category.value, raw
    finally:
        lib.pi_file_close(pf)


# PCRecType values from libplugin.h's enum, used in .pc3 delta files.
NEW_PC_REC = 103
MODIFIED_PALM_REC = 101
DELETED_PALM_REC = 102
REPLACEMENT_PALM_REC = 106


def write_pc3_entries(pc3_path, entries):
    """Append entries to a jpilot .pc3 delta file, in the exact binary
    format libplugin.c's pack_header()/PC3RecordHeader uses (verified
    against read_header()/unpack_header() by inspection, not guessed):
    5 big-endian uint32s (header_len=21, header_version=2, rec_len,
    unique_id, rt) + 1 attrib byte, followed by rec_len bytes of the SAME
    packed record format already used in the .pdb (e.g.
    _pack_address_record's output). No text/version preamble -- that's
    a different file (.next_id) entirely, confirmed by inspection.

    entries: list of (rt, unique_id, category, raw_bytes) tuples.
    unique_id only matters for REPLACEMENT_PALM_REC/DELETED_PALM_REC --
    for a plain NEW_PC_REC, jpilot's sync.c always passes recID=0 (auto
    assign) to dlp_WriteRecord regardless of what's in the header, so 0
    is fine there.

    Appends rather than overwrites: jpilot may not have processed a
    previous down-sync's entries yet (no HotSync happened since), and
    clobbering those would silently lose pending pushes.
    """
    if not entries:
        return
    with open(pc3_path, "ab") as f:
        for rt, unique_id, category, raw in entries:
            header = struct.pack(">IIIIIB", 21, 2, len(raw), unique_id, rt,
                                 category & 0x0F)
            f.write(header)
            f.write(raw)


def _check_jpilot_not_running():
    """Refuse to write while jpilot itself might have the .pdb files open.
    Mirrors jpilot's own pidfile.c check_for_jpilot(): a pidfile whose PID is
    no longer alive is stale (jpilot itself would have cleaned it up on next
    launch) and doesn't block us.

    Skipped when PALM_SYNC_FROM_JPILOT_PLUGIN (or the original
    PALM365_FROM_JPILOT_PLUGIN, kept for already-installed palm365-mac
    plugin binaries) is set: a jpilot plugin's plugin_startup/
    plugin_post_sync hooks are BY DEFINITION invoked while jpilot is
    running (jpilot itself called us), so the "jpilot might have it open"
    premise doesn't apply the same way there -- see the plugin's own
    comments for why writing at those specific moments is still safe
    (our writes are atomic tmp-file-then-rename, so no torn reads even if
    jpilot's GUI re-reads mid-write; worst case is briefly stale GUI data,
    not corruption)."""
    if (os.environ.get("PALM_SYNC_FROM_JPILOT_PLUGIN")
            or os.environ.get("PALM365_FROM_JPILOT_PLUGIN")):
        return
    pidfile = os.path.expanduser("~/.jpilot/jpilot.pid")
    if not os.path.exists(pidfile):
        return
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
    except (ValueError, OSError):
        return
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return  # stale pidfile, jpilot isn't actually running
    except PermissionError:
        pass  # process exists and we can't signal it -- treat as running
    raise RuntimeError(
        f"jpilot is currently running (pid {pid}). Quit jpilot before "
        "syncing -- writing to its .pdb files while it's open can corrupt "
        "them.")


BACKUP_KEEP = 5


def backup_db(db_path):
    if not os.path.exists(db_path):
        return None
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = f"{db_path}.{stamp}.bak"
    shutil.copy2(db_path, bak)
    _prune_backups(db_path)
    return bak


def _prune_backups(db_path, keep=BACKUP_KEEP):
    import glob
    try:
        baks = sorted(glob.glob(f"{db_path}.*.bak"), reverse=True)
        for old in baks[keep:]:
            try:
                os.remove(old)
            except OSError:
                pass
    except Exception:
        pass


def next_record_id_base():
    return RECORD_ID_START


def count_main(db_path):
    pf = _open_or_raise(db_path)
    try:
        n = C.c_int(0)
        lib.pi_file_get_entries(pf, C.byref(n))
        return n.value
    finally:
        lib.pi_file_close(pf)


def existing_record_ids(db_path):
    return {uid for _, uid, _, _ in _iter_raw_records(db_path)}


def clear_main(db_path, keep_record_ids=None, make_backup=True):
    """Rewrite the .pdb keeping only `keep_record_ids` (or none). Returns the
    number of records removed. jpilot/pilot-link have no in-place delete on a
    closed file, so -- same strategy as the Windows tool -- this rebuilds the
    file from scratch."""
    _check_jpilot_not_running()
    if not os.path.exists(db_path):
        return 0
    if make_backup:
        backup_db(db_path)
    keep = set(keep_record_ids or [])
    kept, removed = [], 0
    for _, uid, category, raw in _iter_raw_records(db_path):
        if uid in keep:
            kept.append((uid, category, raw))
        else:
            removed += 1

    pf_old = _open_or_raise(db_path)
    info = DBInfo()
    lib.pi_file_get_info(pf_old, C.byref(info))
    lib.pi_file_close(pf_old)
    appinfo = _read_appinfo(db_path)

    tmp_path = db_path + ".rebuild.tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    pf = lib.pi_file_create(tmp_path.encode(), C.byref(info))
    if not pf:
        raise RuntimeError(f"pi_file_create failed rebuilding {db_path}")
    _write_appinfo(pf, appinfo)
    for uid, category, raw in kept:
        lib.pi_file_append_record(pf, raw, len(raw), 0, category, uid)
    lib.pi_file_close(pf)
    os.replace(tmp_path, db_path)
    return removed


def delete_by_ids(db_path, record_ids, make_backup=True):
    if not record_ids:
        return 0
    before = existing_record_ids(db_path)
    keep = before - set(record_ids)
    removed_target = before & set(record_ids)
    clear_main(db_path, keep_record_ids=keep, make_backup=make_backup)
    return len(removed_target)


# ---------------------------------------------------------------------------
# Dataclasses (identical shape to the Windows version)
# ---------------------------------------------------------------------------
@dataclass
class PalmContact:
    record_id: int
    first_name: str = ""
    last_name: str = ""
    company: str = ""
    job_title: str = ""
    work_phone: str = ""
    home_phone: str = ""
    work_mobile: str = ""
    email1: str = ""
    note: str = ""
    category: str = "0"


@dataclass
class PalmEvent:
    record_id: int
    summary: str
    start: object
    end: object
    untimed: bool = False
    location: str = ""
    note: str = ""
    category: str = "0"


@dataclass
class PalmTask:
    record_id: int
    description: str
    due: object = None
    completed: bool = False
    priority: int = 1
    note: str = ""
    category: str = "0"


# ---------------------------------------------------------------------------
# Appointment (Datebook)
# ---------------------------------------------------------------------------
def _pack_appointment_record(e: PalmEvent) -> bytes:
    appt = Appointment()
    appt.event = 1 if e.untimed else 0
    _epoch_to_tm(to_palm_date(e.start), appt.begin)
    _epoch_to_tm(to_palm_date(e.end) if e.end else to_palm_date(e.start), appt.end)
    appt.alarm = 0
    appt.repeatType = 0  # repeatNone
    appt.repeatForever = 0
    appt.exceptions = 0
    desc = C.create_string_buffer((e.summary or "").encode("utf-8"))
    note = C.create_string_buffer((e.note or "").encode("utf-8"))
    appt.description = C.cast(desc, C.c_char_p)
    appt.note = C.cast(note, C.c_char_p)

    buf = lib.pi_buffer_new(256)
    lib.pack_Appointment(C.byref(appt), buf, 0)
    raw = C.string_at(buf.contents.data, buf.contents.used)
    lib.pi_buffer_free(buf)
    return raw


def insert_events(db_path, events, make_backup=True):
    """events: list of (PalmEvent, raw_override) pairs -- raw_override, if
    not None, is written verbatim instead of repacking from the PalmEvent
    (see engine.py's _stable_downsync_kind for why unchanged records carry
    their existing raw bytes forward instead of always repacking)."""
    _check_jpilot_not_running()
    if make_backup:
        backup_db(db_path)
    info = _dbinfo(os.path.splitext(os.path.basename(db_path))[0], "date")
    if os.path.exists(db_path):
        pf_old = _open_or_raise(db_path)
        lib.pi_file_get_info(pf_old, C.byref(info))
        lib.pi_file_close(pf_old)
    appinfo = _read_appinfo(db_path)
    tmp_path = db_path + ".rebuild.tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    pf = lib.pi_file_create(tmp_path.encode(), C.byref(info))
    _write_appinfo(pf, appinfo)
    n = 0
    for e, raw_override in events:
        raw = raw_override if raw_override is not None else _pack_appointment_record(e)
        lib.pi_file_append_record(pf, raw, len(raw), 0,
                                  int(e.category or 0), e.record_id)
        n += 1
    lib.pi_file_close(pf)
    os.replace(tmp_path, db_path)
    return n


def read_events(db_path):
    out = []
    for _, uid, category, raw in _iter_raw_records(db_path):
        buf, keepalive = _wrap_raw(raw)
        appt = Appointment()
        rv = lib.unpack_Appointment(C.byref(appt), C.byref(buf), 0)
        if rv < 0:
            continue
        b, en = appt.begin, appt.end
        out.append({
            "Record ID": uid,
            "Summary": appt.description.decode("utf-8", "replace") if appt.description else "",
            "Location": "",
            "Start Time": _tm_to_epoch(b),
            "End Time": _tm_to_epoch(en),
            "Untimed": bool(appt.event),
            "Repeated": bool(appt.repeatType),
        })
        lib.free_Appointment(C.byref(appt))
    return out


# ---------------------------------------------------------------------------
# ToDo
# ---------------------------------------------------------------------------
def _pack_todo_record(t: PalmTask) -> bytes:
    todo = ToDo()
    if t.due:
        todo.indefinite = 0
        _epoch_to_tm(to_palm_date(t.due), todo.due)
    else:
        todo.indefinite = 1
    todo.priority = int(t.priority or 1)
    todo.complete = 1 if t.completed else 0
    desc = C.create_string_buffer((t.description or "").encode("utf-8"))
    note = C.create_string_buffer((t.note or "").encode("utf-8"))
    todo.description = C.cast(desc, C.c_char_p)
    todo.note = C.cast(note, C.c_char_p)

    buf = lib.pi_buffer_new(256)
    lib.pack_ToDo(C.byref(todo), buf, 0)
    raw = C.string_at(buf.contents.data, buf.contents.used)
    lib.pi_buffer_free(buf)
    return raw


def insert_tasks(db_path, tasks, make_backup=True):
    """tasks: list of (PalmTask, raw_override) pairs -- see insert_events."""
    _check_jpilot_not_running()
    if make_backup:
        backup_db(db_path)
    info = _dbinfo(os.path.splitext(os.path.basename(db_path))[0], "todo")
    if os.path.exists(db_path):
        pf_old = _open_or_raise(db_path)
        lib.pi_file_get_info(pf_old, C.byref(info))
        lib.pi_file_close(pf_old)
    appinfo = _read_appinfo(db_path)
    tmp_path = db_path + ".rebuild.tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    pf = lib.pi_file_create(tmp_path.encode(), C.byref(info))
    _write_appinfo(pf, appinfo)
    n = 0
    for t, raw_override in tasks:
        raw = raw_override if raw_override is not None else _pack_todo_record(t)
        lib.pi_file_append_record(pf, raw, len(raw), 0,
                                  int(t.category or 0), t.record_id)
        n += 1
    lib.pi_file_close(pf)
    os.replace(tmp_path, db_path)
    return n


def read_tasks(db_path):
    out = []
    for _, uid, category, raw in _iter_raw_records(db_path):
        buf, keepalive = _wrap_raw(raw)
        todo = ToDo()
        rv = lib.unpack_ToDo(C.byref(todo), C.byref(buf), 0)
        if rv < 0:
            continue
        out.append({
            "Record ID": uid,
            "Description": todo.description.decode("utf-8", "replace") if todo.description else "",
            "Note": todo.note.decode("utf-8", "replace") if todo.note else "",
            "Priority": todo.priority,
            "Completed": bool(todo.complete),
            "Due Date": _tm_to_epoch(todo.due, indefinite_or_no_date=bool(todo.indefinite)),
        })
        lib.free_ToDo(C.byref(todo))
    return out


# ---------------------------------------------------------------------------
# Address (Contacts) -- classic address_v1 wire format, see module docstring
# ---------------------------------------------------------------------------
def _pack_address_record(c: PalmContact) -> bytes:
    addr = Address()
    addr.showPhone = 0
    keepalive = []

    def set_entry(idx, value):
        if not value:
            return
        sb = C.create_string_buffer(value.encode("utf-8"))
        keepalive.append(sb)
        addr.entry[idx] = C.cast(sb, C.POINTER(C.c_char))

    set_entry(entryLastname, c.last_name)
    set_entry(entryFirstname, c.first_name)
    set_entry(entryCompany, c.company)
    set_entry(entryTitle, c.job_title)
    set_entry(entryPhone1, c.work_phone)
    set_entry(entryPhone2, c.home_phone)
    set_entry(entryPhone3, c.work_mobile)
    set_entry(entryPhone4, c.email1)
    set_entry(entryNote, c.note)
    addr.phoneLabel[0] = PHONE_LABELS["work"]
    addr.phoneLabel[1] = PHONE_LABELS["home"]
    addr.phoneLabel[2] = PHONE_LABELS["mobile"]
    addr.phoneLabel[3] = PHONE_LABELS["email"]

    buf = lib.pi_buffer_new(256)
    lib.pack_Address(C.byref(addr), buf, 0)
    raw = C.string_at(buf.contents.data, buf.contents.used)
    lib.pi_buffer_free(buf)
    return raw


def insert_contacts(db_path, contacts, make_backup=True):
    """contacts: list of (PalmContact, raw_override) pairs -- see insert_events."""
    _check_jpilot_not_running()
    if make_backup:
        backup_db(db_path)
    info = _dbinfo(os.path.splitext(os.path.basename(db_path))[0], "addr")
    if os.path.exists(db_path):
        pf_old = _open_or_raise(db_path)
        lib.pi_file_get_info(pf_old, C.byref(info))
        lib.pi_file_close(pf_old)
    appinfo = _read_appinfo(db_path)
    tmp_path = db_path + ".rebuild.tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    pf = lib.pi_file_create(tmp_path.encode(), C.byref(info))
    _write_appinfo(pf, appinfo)
    n = 0
    for c, raw_override in contacts:
        raw = raw_override if raw_override is not None else _pack_address_record(c)
        lib.pi_file_append_record(pf, raw, len(raw), 0,
                                  int(c.category or 0), c.record_id)
        n += 1
    lib.pi_file_close(pf)
    os.replace(tmp_path, db_path)
    return n


def sync_contacts_in_place(db_path, contacts, existing_palm_ids,
                           delete_palm_ids, make_backup=True):
    """In-place contact sync (stable IDs, no full wipe): rebuild the file
    keeping untouched records, overwriting updated ones, appending new ones,
    dropping deleted ones. Palm .pdb files have no real in-place update, so
    "in place" here means "by stable record id across the rebuild", matching
    the Windows tool's semantics from the caller's point of view."""
    _check_jpilot_not_running()
    if make_backup:
        backup_db(db_path)
    delete_palm_ids = set(delete_palm_ids or [])
    incoming_ids = {c.record_id for c in contacts}
    ins = upd = 0
    kept_raw = {}
    for _, uid, category, raw in _iter_raw_records(db_path):
        if uid in delete_palm_ids or uid in incoming_ids:
            continue
        kept_raw[uid] = (category, raw)

    info = _dbinfo(os.path.splitext(os.path.basename(db_path))[0], "addr")
    if os.path.exists(db_path):
        pf_old = _open_or_raise(db_path)
        lib.pi_file_get_info(pf_old, C.byref(info))
        lib.pi_file_close(pf_old)
    appinfo = _read_appinfo(db_path)

    tmp_path = db_path + ".rebuild.tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    pf = lib.pi_file_create(tmp_path.encode(), C.byref(info))
    _write_appinfo(pf, appinfo)
    for uid, (category, raw) in kept_raw.items():
        lib.pi_file_append_record(pf, raw, len(raw), 0, category, uid)
    for c in contacts:
        raw = _pack_address_record(c)
        lib.pi_file_append_record(pf, raw, len(raw), 0,
                                  int(c.category or 0), c.record_id)
        if c.record_id in existing_palm_ids:
            upd += 1
        else:
            ins += 1
    lib.pi_file_close(pf)
    os.replace(tmp_path, db_path)

    dele = len(delete_palm_ids & existing_palm_ids)
    return ins, upd, dele


def read_contacts(db_path):
    out = []
    for _, uid, category, raw in _iter_raw_records(db_path):
        buf, keepalive = _wrap_raw(raw)
        addr = Address()
        rv = lib.unpack_Address(C.byref(addr), C.byref(buf), 0)
        if rv < 0:
            continue

        def field(idx):
            p = addr.entry[idx]
            return C.string_at(p).decode("utf-8", "replace") if p else ""

        phones = []
        label_by_int = {v: k for k, v in PHONE_LABELS.items()}
        for slot_i, entry_idx in enumerate(PHONE_ENTRY_SLOTS):
            val = field(entry_idx)
            if val:
                label_int = addr.phoneLabel[slot_i] if slot_i < 5 else 0
                phones.append((label_by_int.get(label_int, "other"), val))

        # Classic Address format has no dedicated email field -- it's just
        # whichever phone slot the device labeled "email" (label int 4).
        email1 = next((v for lbl, v in phones if lbl == "email"), "")

        out.append({
            "Record ID": uid,
            "First Name": field(entryFirstname),
            "Last Name": field(entryLastname),
            "Company": field(entryCompany),
            "Job Title": field(entryTitle),
            "E-mail 1": email1,
            "phones": phones,
        })
        lib.free_Address(C.byref(addr))
    return out

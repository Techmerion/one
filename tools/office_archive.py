"""The office archive.
The office's own copy, on the office's own computer, of every message, office note and client file the server offers
(apps/relay/services.py). The server keeps these 30 days and lets one go only after this tool acknowledged its exact
copy, so the order here never changes: fetch, check the SHA-256, write to the disk, read it back, and only then
acknowledge.

    python -m tools.office_archive init          --root <new archive folder> [--inventory <new file>]
    python -m tools.office_archive sync          --key <key file> --root <archive folder> --hub <the private address>
                                                 [--inventory <file outside the archive folder>]
    python -m tools.office_archive verify        --root <archive folder> [--inventory <file>]
    python -m tools.office_archive status        --root <archive folder> [--key <key file> --hub <the private address>]
    python -m tools.office_archive rebuild-index --root <archive folder> [--force] [--inventory <file>]

The inventory (--inventory) is the archive's list of every copy it ever stored, one line each, kept in a file outside
the archive folder (another disk, inside the computer's backup): a copy is written there before it is acknowledged.
It is what shows that a whole copy is gone when it went together with the index: a scan of the files that are left
cannot. An index rebuilt without it says so, and `verify` is not clean until it has compared the
index with the inventory.

The key file is the one `manage.py issue_service_key --scope relay:archive` writes. The key is read from that file,
never from the command line, and never printed. The archive's routes answer on the server's private listener only,
so --hub (or TECHMERION_ARCHIVE_URL) is that listener's https address, and --ca its certificate authority's file when
that is not a public one.

What is kept, under the archive folder (days and months are UTC):

    <ΑΦΜ> - <Επωνυμία>/Μηνύματα/2026-11/2026-11-10 0932 1a2b3c4d.9f8e7d6c.json
    <ΑΦΜ> - <Επωνυμία>/Σημειώσεις/2026-11/2026-11-10 0940 5e6f7a8b.0c1d2e3f.json
    <ΑΦΜ> - <Επωνυμία>/Αρχεία/2026-11/2026-11-10 1a2b3c4d <όνομα>.pdf                   the file, as it was sent
    <ΑΦΜ> - <Επωνυμία>/Αρχεία/2026-11/2026-11-10 1a2b3c4d <όνομα>.pdf.9f8e7d6c.json     its envelope
    archive-index.sqlite3     every copy: id, kind, hashes, where it is, when it was stored and confirmed
    .incoming/                downloads not finished yet, and nothing else

Each `.json` is an item's envelope, byte for byte as the server built it: UTF-8 JSON that any editor opens, with a
message's or a note's words in "text", and for a file its name, SHA-256, size and a recording's transcript. In a name
the first group of hex digits is the item's id and the second its envelope's SHA-256, so a later envelope of the
same item (a recording whose transcript arrived) is kept beside the earlier one. A web page is kept as `.html.txt`
and a type this tool does not know as `.bin`: a double click runs nothing.

It never deletes, moves or rewrites a file of the archive (only its own unfinished downloads in .incoming), writes
nowhere outside the archive folder, and may be stopped and started again at any point: an item is acknowledged only
once its copy is on the disk, so the worst an interruption leaves is a copy the server does not know of yet, which
the next run confirms.

Exit codes, for a scheduled task:
    0  everything the server offered is archived and confirmed (verify: every copy is there and intact)
    1  something still waits: run again, and look if it repeats
    2  the key, the address or the folder is not accepted: a person must act
    3  a copy is missing or altered, or the index was rebuilt and not yet compared with the inventory: restore what
       is named from the computer's backup, and keep the purge off meanwhile
    4  the server did not answer: nothing is wrong here, the next run goes on
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import ssl
import stat
import sys
import unicodedata
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import httpx
from tools.client_folders import folder_name, load_key, origin

DONE, WAITING, REFUSED, DAMAGED, UNREACHABLE = 0, 1, 2, 3, 4
SCOPE = "relay:archive"
KINDS = {"message": "Μηνύματα", "note": "Σημειώσεις", "file": "Αρχεία"}
INDEX, INCOMING, LOCK = "archive-index.sqlite3", ".incoming", ".lock"
MOST_FILE = 64 * 1024 * 1024  # one file, as the app takes it
MOST_ENVELOPE = 16 * 1024 * 1024  # a message's words, or a recording's transcript
MOST_ANSWER = 1024 * 1024  # a page of the listing, an acknowledgement's answer
MOST_PAGES = 100000
TIMEOUT = 120
HEX = re.compile(r"[0-9a-f]{64}")
ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
STAMP = re.compile(r"(\d{4}-\d{2})-(\d{2})T(\d{2}):(\d{2})")
UNSAFE = re.compile(r'[<>:"/\\|?*]')
# Kept under their own ending; a web page gets `.txt` after it and anything else `.bin`, so nothing opens as a program.
KEPT = {
    "pdf",
    "txt",
    "csv",
    "json",
    "xml",
    "xlsx",
    "docx",
    "png",
    "jpg",
    "jpeg",
    "wav",
    "ogg",
    "webm",
    "mp3",
    "m4a",
    "mp4",
}
PAGES = {"html", "htm"}
_EXT_ALT = "|".join(sorted(KEPT | {"html.txt", "htm.txt", "bin"}, key=len, reverse=True))
FILE_ENVELOPE_RE = re.compile(rf"\.(?:{_EXT_ALT})\.[0-9a-f]{{8}}(?: \(\d+\))?\.json$", re.IGNORECASE)
HOME, STEM = (
    44,
    48,
)  # characters of a client's folder name and of a file's own name: the longest path stays short
MOST_RELATIVE = 160  # the longest path this tool makes under the archive folder
SCHEMA = """
CREATE TABLE IF NOT EXISTS items(business_id TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL,
    envelope_sha256 TEXT NOT NULL, envelope_path TEXT NOT NULL, content_sha256 TEXT NOT NULL DEFAULT '',
    content_path TEXT NOT NULL DEFAULT '', size INTEGER NOT NULL DEFAULT 0, stored_at TEXT NOT NULL,
    acknowledged_at TEXT, state TEXT NOT NULL DEFAULT 'stored',
    PRIMARY KEY (business_id, kind, id, envelope_sha256));
CREATE TABLE IF NOT EXISTS folders(business_id TEXT PRIMARY KEY, folder TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS runs(at TEXT NOT NULL, mode TEXT NOT NULL, code INTEGER NOT NULL, stored INTEGER NOT NULL,
    acknowledged INTEGER NOT NULL, waiting INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS anomalies(path TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (path, reason));
"""
# A copy's state: stored (on the disk; the server has not confirmed it yet), acknowledged (the server recorded it),
# superseded (the item's envelope changed before the server confirmed this one: the newer copy is beside it) and left
# (the item left the server before it confirmed: an office file past its own 30 days). Every one of them is kept.
REASONS = {
    "key": "το κλειδί δεν γίνεται δεκτό (έληξε, ανακλήθηκε ή δεν έχει relay:archive): εκδώστε νέο με "
    "issue_service_key --scope relay:archive",
    "network": "ο διακομιστής δέχεται το αρχείο μόνο από το ιδιωτικό του δίκτυο: ελέγξτε τη σύνδεση WireGuard και "
    "τη διεύθυνση --hub",
    "redirect": "η διεύθυνση --hub ανακατευθύνει αλλού: δώστε την ακριβή διεύθυνση της ιδιωτικής θύρας",
    "listener": "κανένας πελάτης δεν απαντά σε αυτή τη διεύθυνση: το αρχείο απαντά μόνο στην ιδιωτική θύρα του "
    "διακομιστή (--hub), και μόνο για τους πελάτες του κλειδιού",
    "scope": "το αρχείο-κλειδί δεν έχει relay:archive: εκδώστε κλειδί μόνο με αυτό",
    "expired": "το κλειδί έχει λήξει: εκδώστε νέο με issue_service_key --scope relay:archive",
    "outside": "ένας φάκελος του αρχείου οδηγεί έξω από αυτό (σύνδεσμος ή junction): δεν γράφεται τίποτα εκεί",
    "inventory": "ο κατάλογος αναφοράς του αρχείου (--inventory) δεν διαβάζεται ή δεν γράφεται: ελέγξτε τη διαδρομή "
    "του· τίποτα δεν επιβεβαιώθηκε χωρίς να γραφτεί εκεί",
    "inventory_inside": "ο κατάλογος αναφοράς (--inventory) πρέπει να βρίσκεται έξω από τον φάκελο του αρχείου, "
    "κατά προτίμηση σε άλλον δίσκο: μέσα στον φάκελο χάνεται μαζί του",
    "inventory_damaged": "ο κατάλογος αναφοράς του αρχείου (--inventory) έχει γραμμή που δεν διαβάζεται, άρα ίσως "
    "δεν ονομάζει όλα τα αντίγραφα: επαναφέρετέ τον από το αντίγραφο ασφαλείας του. Η πληρότητα του αρχείου δεν "
    "κρίνεται με αυτόν και το RELAY_PURGE μένει κλειστό",
}
# An index rebuilt from the files that were found, with nothing to compare them with: kept in the index as an anomaly
# without a path until `verify` or `rebuild-index` has compared the index with the inventory.
UNVERIFIED = ("", "unverified")
UNKNOWN_COMPLETENESS = (
    "ΠΡΟΣΟΧΗ: το ευρετήριο ξαναχτίστηκε μόνο από όσα βρέθηκαν στον δίσκο. Αν μαζί με το ευρετήριο χάθηκαν και "
    "ολόκληρα αντίγραφα, δεν φαίνεται από εδώ: η πληρότητα του αρχείου είναι άγνωστη. Δώστε τον κατάλογο αναφοράς "
    "(--inventory) στο «verify» ή στο «rebuild-index --force» και κρατήστε κλειστό το RELAY_PURGE μέχρι τότε."
)
# A normal scheduled run must never initialize a new archive over a lost history.
NO_INDEX = (
    "Δεν βρέθηκε ευρετήριο. Για νέο αρχείο εκτελέστε μία φορά «init». Για υπάρχον αρχείο επαναφέρετε "
    "το ευρετήριο ή εκτελέστε «rebuild-index» με τον κατάλογο αναφοράς που υπήρχε πριν από την απώλεια."
)
INVENTORY_FIELDS = (
    "business_id",
    "kind",
    "id",
    "envelope_sha256",
    "envelope_path",
    "content_sha256",
    "content_path",
    "size",
    "stored_at",
)


class Refused(Exception):
    """The key, the address or the folder is not accepted: nothing more happens until a person acts."""


class Unreachable(Exception):
    """The server did not answer, or not as itself: everything waits for the next run."""


class Paused(Exception):
    """This client cannot be read now (read-only, or its downloads are paused): it waits, the others go on."""


class Held(Exception):
    """One item that cannot be archived as it is: said, left unacknowledged, and tried again at the next run."""


class Damaged(Exception):
    """What is on the disk is not what was written."""


class Busy(Exception):
    """Another run holds this archive folder."""


class Hub:
    """The server's private listener with one key: `send(method, path, body, most) -> (status, headers, bytes)`.
    The key goes to the configured address only: no redirect is followed and no proxy is taken from the environment.
    An answer is read no further than `most` bytes."""

    def __init__(self, base, token, ca=None, client=None):
        self.base, self._token = origin(base), token
        self.client = (
            client
            if client is not None
            else httpx.Client(
                timeout=TIMEOUT,
                follow_redirects=False,
                trust_env=False,
                verify=ssl.create_default_context(cafile=ca) if ca else True,
            )
        )

    def send(self, method, path, body=None, most=MOST_ANSWER):
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        try:
            with self.client.stream(method, self.base + path, headers=headers, json=body) as response:
                raw = bytearray()
                for part in response.iter_bytes():
                    raw += part
                    if len(raw) > most:
                        raise Held("oversize")
                return response.status_code, {k.lower(): v for k, v in response.headers.items()}, bytes(raw)
        except (
            httpx.HTTPError
        ) as exc:  # its message may hold the address, never the key; only its kind is said
            raise Unreachable(type(exc).__name__) from None


# The disk ---------------------------------------------------------------------------------------------------------


def _os(path):
    """The path as Windows takes it past 260 characters; elsewhere as it is."""
    path = os.path.abspath(path)
    if os.name == "nt" and not path.startswith("\\\\?\\"):
        return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
    return path


def _real(path):
    """Where a path really leads, links and junctions followed, for comparing."""
    real = os.path.realpath(_os(path))
    if real.startswith("\\\\?\\UNC\\"):
        real = "\\\\" + real[8:]
    elif real.startswith("\\\\?\\"):
        real = real[4:]
    return os.path.normcase(real)


def _full(root, relative):
    """A path of the index under the archive folder; one that names a way out of it is refused, wherever it came
    from."""
    parts = relative.split("/")
    if not relative or any(part in ("", ".", "..") or UNSAFE.search(part) for part in parts):
        raise Refused("outside")
    return _os(os.path.join(root, *parts))


def _inside(root, folder):
    """`folder`, made if missing, only if it really is inside the archive folder: a link or junction that leads out of
    it is refused before anything is created behind it, and again after."""

    def check(path):
        base = _real(root)
        if not (_real(path) + os.sep).startswith(base.rstrip(os.sep) + os.sep):
            raise Refused("outside")

    nearest = folder
    while not os.path.lexists(nearest):
        nearest = os.path.dirname(nearest)
    check(nearest)
    os.makedirs(folder, exist_ok=True)
    check(folder)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for part in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(part)
    return digest.hexdigest()


def _move(source, target):
    """Into its place without ever replacing a file: Windows' rename refuses a name that exists, elsewhere a hard link
    does."""
    if os.name == "nt":
        os.rename(source, target)
    else:
        os.link(source, target)
        os.unlink(source)


def _flush_folder(folder):
    """The new name itself to the disk, where the system lets a folder be flushed (not on Windows)."""
    if os.name != "nt":
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def _free(root, relative, digest):
    """The first of `name`, `name (2)`, … that is free, or that already holds exactly these bytes (then True): nothing
    in the archive is ever replaced, also not a copy somebody altered."""
    head, dot, tail = relative.rpartition(".")
    for number in range(1, 100):
        candidate = relative if number == 1 else f"{head} ({number}){dot}{tail}"
        path = _full(root, candidate)
        if not os.path.lexists(path):
            return candidate, False
        if os.path.isfile(path) and not os.path.islink(path) and _sha256(path) == digest:
            return candidate, True
    raise Held("no_free_name")


def keep(root, relative, raw, digest):
    """`raw` under `relative` for good: written under a temporary name in .incoming, flushed to the disk, moved to its
    place without replacing anything, and set read-only. Returns the path it is kept under. Whether the disk kept
    what was written is read back once, at the one gate before the acknowledgement (acknowledge)."""
    relative, there = _free(root, relative, digest)
    if there:
        return relative
    target, waiting = _full(root, relative), _full(root, f"{INCOMING}/{digest[:32]}.part")
    _inside(root, os.path.dirname(target))
    _inside(root, os.path.dirname(waiting))
    try:
        with open(waiting, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        _move(waiting, target)
    finally:
        if os.path.lexists(waiting):  # this tool's own unfinished download, never a file of the archive
            os.unlink(waiting)
    _flush_folder(os.path.dirname(target))
    os.chmod(target, stat.S_IREAD | stat.S_IRGRP)
    return relative


# Names ------------------------------------------------------------------------------------------------------------


def _clean(value, most):
    """A name as a Windows folder takes it: no separators, no reserved or invisible characters (a right-to-left mark
    would show another ending), no dot or space at its end."""
    value = unicodedata.normalize("NFC", str(value))
    value = "".join(
        " " if UNSAFE.match(char) or unicodedata.category(char)[0] in "CZ" else char for char in value
    )
    return " ".join(value.split())[:most].strip(" .")


def stored_name(name):
    """(name, ending) for a file's copy, from the name the server gives, which is never trusted: its last part only,
    cleaned and cut; an ending this tool knows is kept, a web page gets `.txt` after it, anything else `.bin`."""
    last = str(name).replace("\\", "/").rsplit("/", 1)[-1]
    stem, dot, ending = last.rpartition(".")
    if dot and ending.lower() in KEPT:
        return _clean(stem, STEM) or "αρχείο", "." + ending.lower()
    if dot and ending.lower() in PAGES:
        return _clean(stem, STEM) or "αρχείο", "." + ending.lower() + ".txt"
    return _clean(last, STEM) or "αρχείο", ".bin"


def places(home, kind, body, digest):
    """Where an item goes under the archive folder, "/" between the parts: (the file's own path or "", the envelope's
    path). By the item's kind and the month it was made (UTC, as the envelope says it)."""
    made = STAMP.match(str(body.get("created_at") or ""))
    month, day, clock = (
        (made.group(1), f"{made.group(1)}-{made.group(2)}", made.group(3) + made.group(4))
        if made
        else ("0000-00", "0000-00-00", "0000")
    )
    folder, short = f"{home}/{KINDS[kind]}/{month}", body["id"][:8]
    if kind != "file":
        return "", f"{folder}/{day} {clock} {short}.{digest[:8]}.json"
    stem, ending = stored_name(body.get("name") or "")
    content = f"{folder}/{day} {short} {stem}{ending}"
    return content, f"{content}.{digest[:8]}.json"


# The index --------------------------------------------------------------------------------------------------------


def index(root):
    """The archive's own list of what it holds (SQLite, written to the disk at every change)."""
    os.makedirs(root, exist_ok=True)
    db = sqlite3.connect(os.path.join(root, INDEX), isolation_level=None, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    db.executescript(SCHEMA)
    return db


LOST_INDEX = (
    "ΠΡΟΣΟΧΗ: ο φάκελος έχει αντίγραφα αλλά το ευρετήριό του (archive-index.sqlite3) λείπει: {what}. Επαναφέρετε το "
    "ευρετήριο από το αντίγραφο ασφαλείας του υπολογιστή ή ξαναχτίστε το με «rebuild-index», και τρέξτε ξανά."
)


def lost_index(root):
    """Whether the folder holds a client's copies and no index. The index is made before the first copy, so this is
    an index that was lost (deleted, quarantined, a disk put back). A run that opened a new one there went on with
    an index of one item, its checks were clean over that one, and the client's later copies went to a second
    folder."""
    if os.path.isfile(os.path.join(root, INDEX)) or not os.path.isdir(root):
        return False
    kinds = set(KINDS.values())
    for entry in os.scandir(root):
        if entry.name in (INCOMING, LOCK) or entry.name.startswith(INDEX):
            continue
        if entry.is_dir(follow_symlinks=False) and any(
            inside.name in kinds and inside.is_dir(follow_symlinks=False) for inside in os.scandir(entry.path)
        ):
            return True
    return False


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(db, business_id, kind, item_id, digest):
    return db.execute(
        "SELECT * FROM items WHERE business_id=? AND kind=? AND id=? AND envelope_sha256=?",
        (business_id, kind, item_id, digest),
    ).fetchone()


def _mark(db, row, state):
    db.execute(
        "UPDATE items SET state=?, acknowledged_at=? WHERE business_id=? AND kind=? AND id=? AND "
        "envelope_sha256=?",
        (
            state,
            _now() if state == "acknowledged" else row["acknowledged_at"],
            row["business_id"],
            row["kind"],
            row["id"],
            row["envelope_sha256"],
        ),
    )


def home(db, root, client):
    """The client's folder, «<ΑΦΜ> - <Επωνυμία>» as the office's client folders are named, chosen once and kept: a
    client renamed later stays in one place. A name already on the disk that the index does not know is left alone."""
    row = db.execute("SELECT folder FROM folders WHERE business_id=?", (client["id"],)).fetchone()
    if row:
        return row["folder"]
    name = _clean(folder_name(client), HOME) or client["id"]
    taken = {held["folder"].casefold() for held in db.execute("SELECT folder FROM folders")}
    if name.casefold() in taken or os.path.lexists(_full(root, name)):
        name = f"{name[: HOME - 9].rstrip(' .')} {client['id'][:8]}"
    db.execute("INSERT INTO folders(business_id, folder) VALUES (?, ?)", (client["id"], name))
    return name


def intact(root, row):
    """Whether a copy is on the disk exactly as it was written."""
    try:
        if _sha256(_full(root, row["envelope_path"])) != row["envelope_sha256"]:
            return False
        return not row["content_path"] or _sha256(_full(root, row["content_path"])) == row["content_sha256"]
    except (OSError, Refused):
        return False


# The inventory ----------------------------------------------------------------------------------------------------


def _key(row):
    return (row["business_id"], row["kind"], row["id"], row["envelope_sha256"])


def _journal(inventory, rows):
    """Adds copies to the inventory file (one JSON line each, flushed to the disk) before any of them is
    acknowledged. A run's start takes away a last line that a stopped run left unfinished (`_mend`); one still
    there is closed here and makes the next reading refuse the file."""
    if not inventory or not rows:
        return
    try:
        os.makedirs(os.path.dirname(inventory) or ".", exist_ok=True)
        with open(inventory, "a+b") as out:
            out.seek(0, os.SEEK_END)
            if out.tell():
                out.seek(-1, os.SEEK_END)
                if out.read(1) != b"\n":
                    out.write(b"\n")
            for row in rows:
                line = json.dumps(
                    {name: row[name] for name in INVENTORY_FIELDS}, ensure_ascii=False, sort_keys=True
                )
                out.write(line.encode("utf-8") + b"\n")
            out.flush()
            os.fsync(out.fileno())
    except OSError:
        raise Refused("inventory") from None


def _record(line):
    """One line of the inventory as (key, record), or None when it is not a whole record."""
    try:
        record = json.loads(line.decode("utf-8"))
        key = _key(record)
        if all(isinstance(part, str) and part for part in (*key, record["envelope_path"])):
            return key, record
    except (ValueError, KeyError, TypeError):
        pass
    return None


def _inventory(inventory):
    """Every copy the inventory file names: {(business, kind, id, envelope hash): its line}. A line that is not a
    whole record may have been one, so a file with such a line names nobody knows how many copies: it is refused,
    never read around (a list that had lost a record would vouch for an archive that had lost the same copy)."""
    try:
        with open(inventory, "rb") as handle:
            lines = handle.read().split(b"\n")
    except OSError:
        raise Refused("inventory") from None
    if lines[-1] == b"":
        lines.pop()  # the file ends with a line end, as every finished write leaves it
    found = {}
    for line in lines:
        whole = _record(line)
        if whole is None:
            raise Refused("inventory_damaged")
        found[whole[0]] = whole[1]
    return found


def _mend(inventory):
    """Takes away a last line that a stopped run left unfinished: no line end, and not a whole record. Only for
    an index that is itself trusted: it still names that copy, and its line is written again from it."""
    try:
        with open(inventory, "r+b") as out:
            size = out.seek(0, os.SEEK_END)
            start = max(0, size - 65536)
            out.seek(start)
            tail = out.read()
            cut = tail.rfind(b"\n")
            if not tail or tail.endswith(b"\n") or (cut < 0 and start) or _record(tail[cut + 1 :]):
                return
            out.truncate(start + cut + 1)
            out.flush()
            os.fsync(out.fileno())
    except FileNotFoundError:
        return
    except OSError:
        raise Refused("inventory") from None


def _unverified(db):
    return bool(db.execute("SELECT 1 FROM anomalies WHERE path=? AND reason=?", UNVERIFIED).fetchone())


def _vouches(expected, held):
    """A nonempty independent inventory must cover every surviving copy before recovery can be confirmed."""
    return bool(expected) and set(held) <= set(expected)


def _into_inventory(db, inventory):
    """Backfill the external inventory from a verified index before processing new arrivals."""
    if not inventory:
        return
    _mend(inventory)
    known = set(_inventory(inventory)) if os.path.lexists(inventory) else set()
    _journal(
        inventory, [row for row in db.execute("SELECT * FROM items").fetchall() if _key(row) not in known]
    )


# One item ---------------------------------------------------------------------------------------------------------


def _said(raw):
    """The server's own code for a refusal, when its answer has one."""
    try:
        answer = json.loads(raw.decode("utf-8"))
    except ValueError:
        return ""
    return str(answer.get("error") or "") if isinstance(answer, dict) else ""


def _expect(status, raw):
    """Anything but 200, as what it means here."""
    if status == 200:
        return
    code = _said(raw)
    if status == 401:
        raise Refused("key")
    if status == 403:
        raise Refused("network" if code == "private_worker_network_required" else code or "403")
    if 300 <= status < 400:
        raise Refused("redirect")
    if status == 423:
        raise Paused(code or "423")
    if status in (408, 429) or status >= 500:
        raise Unreachable(str(status))
    raise Held(code or str(status))


def fetch(hub, root, db, client, folder, entry, inventory=None):
    """One listed item, checked and on the disk, then in the index and in the inventory. Nothing is trusted before its
    SHA-256 matches: the envelope's bytes against the hash the server names for them, and a file's bytes against the
    hash and size inside that envelope, which is the one the acknowledgement names. Returns (the index row, whether
    it is a new copy)."""
    business_id, kind, item_id = client["id"], entry["kind"], entry["id"]
    base = f"/b/{business_id}/internal/archive/"
    status, headers, raw = hub.send("GET", f"{base}{kind}/{item_id}/", most=MOST_ENVELOPE)
    _expect(status, raw)
    digest = hashlib.sha256(raw).hexdigest()
    if headers.get("x-envelope-sha256") != digest:
        raise Held("envelope_hash")
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise Held("envelope_unreadable") from None
    if not isinstance(body, dict) or (body.get("kind"), body.get("id"), body.get("business_id")) != (
        kind,
        item_id,
        business_id,
    ):
        raise Held("envelope_of_another_item")
    held = _row(db, business_id, kind, item_id, digest)
    if held and intact(root, held):
        return held, False
    content, content_sha, size = b"", "", 0
    if kind == "file":
        content_sha, size = body.get("sha256"), body.get("size")
        if (
            not isinstance(content_sha, str)
            or not HEX.fullmatch(content_sha)
            or type(size) is not int
            or not 0 <= size <= MOST_FILE
        ):
            raise Held("envelope_unreadable")
        status, _headers, content = hub.send("GET", f"{base}file/{item_id}/bytes/", most=size)
        _expect(status, content)
        if len(content) != size or hashlib.sha256(content).hexdigest() != content_sha:
            raise Held("content_hash")
    content_path, envelope_path = places(folder, kind, body, digest)
    if kind == "file":  # the file first: its envelope beside it says the copy is whole
        content_path = keep(root, content_path, content, content_sha)
        envelope_path = f"{content_path}.{digest[:8]}.json"
    envelope_path = keep(root, envelope_path, raw, digest)
    db.execute(
        "INSERT OR REPLACE INTO items(business_id, kind, id, envelope_sha256, envelope_path, content_sha256, "
        "content_path, size, stored_at, acknowledged_at, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, "
        "'stored')",
        (
            business_id,
            kind,
            item_id,
            digest,
            envelope_path,
            content_sha,
            content_path,
            size if kind == "file" else len(raw),
            _now(),
        ),
    )
    row = _row(db, business_id, kind, item_id, digest)
    _journal(
        inventory, [row]
    )  # before the acknowledgement: what the server lets go of is always in the inventory
    return row, True


def acknowledge(hub, root, db, row):
    """Tell the server the archive holds this envelope: only for a copy that is on the disk now, read back from it
    and found to be exactly what the envelope's hash (and, for a file, the hash inside it) names. Returns what
    became of it: acknowledged, changed (the envelope changed meanwhile: the next run fetches the new one) or
    left (the item is no longer on the server)."""
    if not intact(root, row):
        raise Damaged(row["envelope_path"])
    status, _headers, raw = hub.send(
        "POST",
        f"/b/{row['business_id']}/internal/archive/{row['kind']}/{row['id']}/ack/",
        {"sha256": row["envelope_sha256"]},
    )
    if status == 409 and _said(raw) == "envelope_changed":
        _mark(db, row, "superseded")
        return "changed"
    if status == 410:
        _mark(db, row, "left")
        return "left"
    _expect(status, raw)
    try:
        confirmed = json.loads(raw.decode("utf-8")) == {"archived": True}
    except ValueError:
        confirmed = False
    if not confirmed:
        raise Unreachable("answer")
    _mark(db, row, "acknowledged")
    return "acknowledged"


# The runs ---------------------------------------------------------------------------------------------------------


def _page(hub, business_id, after):
    """One page of what the server still wants archived for this client: (items, more), each item checked for shape."""
    status, _headers, raw = hub.send(
        "GET", f"/b/{business_id}/internal/archive/" + (f"?after={after}" if after else "")
    )
    if status == 404:
        raise Held("not_served")
    _expect(status, raw)
    try:
        page = json.loads(raw.decode("utf-8"))
        items = page["items"]
        if not isinstance(items, list) or not all(
            isinstance(entry, dict)
            and entry.get("kind") in KINDS
            and isinstance(entry.get("id"), str)
            and ID.fullmatch(entry["id"])
            and isinstance(entry.get("sha256"), str)
            and HEX.fullmatch(entry["sha256"])
            for entry in items
        ):
            raise ValueError
        return items, page.get("more") is True
    except (ValueError, KeyError, TypeError):
        raise Unreachable("answer") from None


def _one_client(hub, root, db, client, counts, say, inventory=None):
    folder, after, seen, handled = home(db, root, client), None, set(), set()
    where = f"{client['afm']}"
    for _number in range(MOST_PAGES):
        items, more = _page(hub, client["id"], after)
        for entry in items:
            what = f"{where} {entry['kind']} {entry['id']}"
            handled.add((entry["kind"], entry["id"]))
            try:
                row = _row(db, client["id"], entry["kind"], entry["id"], entry["sha256"])
                if row and not intact(root, row):
                    counts["damaged"] += 1
                    say(
                        f"ΠΡΟΣΟΧΗ: αντίγραφο του αρχείου λείπει ή άλλαξε, κατεβαίνει ξανά: {row['envelope_path']}"
                    )
                    row = None
                if row is None:
                    row, new = fetch(hub, root, db, client, folder, entry, inventory)
                    counts["stored"] += new
                counts[acknowledge(hub, root, db, row)] += 1
            except Held as why:
                counts["held"] += 1
                say(f"Δεν αρχειοθετήθηκε ({why}), ξαναδοκιμάζεται στην επόμενη εκτέλεση: {what}")
            except Damaged as what_path:
                counts["damaged"] += 1
                say(
                    f"ΠΡΟΣΟΧΗ: το αντίγραφο στον δίσκο δεν είναι αυτό που γράφτηκε, δεν επιβεβαιώθηκε: {what_path}"
                )
        if not more or not items or items[-1]["id"] in seen:
            break
        after = items[-1]["id"]
        seen.add(after)
    # Copies the server no longer lists and this index has not seen confirmed: a run that stopped between the server's
    # answer and its note here. Acknowledging again changes nothing there.
    for row in db.execute(
        "SELECT * FROM items WHERE business_id=? AND state='stored'", (client["id"],)
    ).fetchall():
        if (row["kind"], row["id"]) in handled:  # this run already tried it, and said why it waits
            continue
        try:
            counts[acknowledge(hub, root, db, row)] += 1
        except Held as why:
            counts["held"] += 1
            say(f"Δεν επιβεβαιώθηκε ({why}): {where} {row['kind']} {row['id']}")
        except Damaged as what_path:
            counts["damaged"] += 1
            say(f"ΠΡΟΣΟΧΗ: αντίγραφο του αρχείου λείπει ή άλλαξε πριν επιβεβαιωθεί: {what_path}")


def initialize(root, inventory, say):
    """Explicit first setup under the archive lock. Never overwrite an existing archive or inventory."""
    if any(name != LOCK for name in os.listdir(root)):
        say("Ο φάκελος περιέχει ήδη αρχεία. Για ανάκτηση χρησιμοποιήστε «rebuild-index».")
        return REFUSED
    if inventory:
        try:
            os.makedirs(os.path.dirname(inventory) or ".", exist_ok=True)
            with open(inventory, "ab") as handle:
                if handle.tell():
                    say(
                        "Ο κατάλογος αναφοράς έχει ήδη εγγραφές. Για ανάκτηση χρησιμοποιήστε «rebuild-index»."
                    )
                    return REFUSED
        except OSError:
            raise Refused("inventory") from None
    index(root).close()
    say("Το νέο αρχείο γραφείου είναι έτοιμο για συγχρονισμό.")
    return DONE


def sync(root, hub, clients, say=print, inventory=None):
    """Sync a previously initialized archive. Preserve the server queue while the archive history is unknown."""
    if not os.path.isfile(os.path.join(root, INDEX)):
        say(LOST_INDEX.format(what="δεν έγινε συγχρονισμός") if lost_index(root) else NO_INDEX)
        return DAMAGED
    db, counts = index(root), Counter()
    try:
        if _unverified(db):
            if inventory and os.path.lexists(inventory):
                _inventory(inventory)  # report a damaged reference before attempting recovery
            say(UNKNOWN_COMPLETENESS)
            return DAMAGED
        _into_inventory(db, inventory)
        for client in clients:
            try:
                _one_client(hub, root, db, client, counts, say, inventory)
            except Paused as why:
                counts["paused"] += 1
                say(f"Ο πελάτης {client['afm']} είναι σε παύση ({why}): το αρχείο του περιμένει.")
            except Held as why:  # the listing itself was refused for this client
                counts["closed"] += 1
                say(f"Ο διακομιστής δεν δίνει το αρχείο του πελάτη {client['afm']} ({why}).")
        waiting = counts["held"] + counts["paused"] + counts["closed"] + counts["changed"]
        code = DAMAGED if counts["damaged"] else WAITING if waiting else DONE
        if clients and counts["closed"] == len(clients):
            raise Refused("listener")
        say(
            f"Αρχείο γραφείου: {counts['stored']} νέα αντίγραφα, {counts['acknowledged']} επιβεβαιώθηκαν από τον "
            f"διακομιστή, {waiting} περιμένουν · {len(clients)} πελάτες"
        )
        db.execute(
            "INSERT INTO runs VALUES (?, 'sync', ?, ?, ?, ?)",
            (_now(), code, counts["stored"], counts["acknowledged"], waiting),
        )
        return code
    finally:
        db.close()


def verify(root, say=print, inventory=None):
    """Every copy the index names, read again from the disk and compared with its SHA-256. Loud about each one that is
    missing or altered. A copy written down as damaged is read again too: once it is back, whole, it is in the index
    and its note goes. With `inventory`, every copy that file names
    must be in the index: one that is not went together with its index line. An index rebuilt with nothing to compare
    it with becomes complete only here or in `rebuild-index`, and only by an inventory that names every copy the
    index holds (`_vouches`). Never touches a file of the archive."""
    if not os.path.isfile(os.path.join(root, INDEX)):
        say(
            "ΠΡΟΣΟΧΗ: δεν βρέθηκε ευρετήριο (archive-index.sqlite3) σε αυτόν τον φάκελο: δεν ελέγχθηκε τίποτα."
        )
        return DAMAGED
    try:
        db = index(root)
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise sqlite3.DatabaseError("integrity")
        rows = db.execute("SELECT * FROM items ORDER BY stored_at").fetchall()
    except sqlite3.DatabaseError:
        say("ΠΡΟΣΟΧΗ: το ευρετήριο του αρχείου δεν διαβάζεται: επαναφέρετέ το από το αντίγραφο ασφαλείας.")
        return DAMAGED
    try:
        checked, missing, altered = set(), 0, 0
        reported = set()
        held = {_key(row) for row in rows}
        for row in rows:
            for path, digest in (
                (row["envelope_path"], row["envelope_sha256"]),
                (row["content_path"], row["content_sha256"]),
            ):
                if not path or (path, digest) in checked:
                    continue
                checked.add((path, digest))
                try:
                    found = _sha256(_full(root, path))
                except (OSError, Refused):
                    missing += 1
                    reported.add(path)
                    say(f"ΛΕΙΠΕΙ: {path}")
                    continue
                if found != digest:
                    altered += 1
                    reported.add(path)
                    say(f"ΑΛΛΑΓΜΕΝΟ: {path}")
        for anomaly in db.execute("SELECT path, reason FROM anomalies ORDER BY path, reason").fetchall():
            path, reason = anomaly["path"], anomaly["reason"]
            if not path or path in reported:
                continue
            try:
                copy, problems = _read_copy(root, path)
            except Refused:
                copy, problems = None, [(path, "altered")]
            if copy is not None and not problems:
                # Back on the disk, whole: in the index as a rebuild would put it, and the note of its damage goes.
                _index_copy(db, copy)
                db.execute("DELETE FROM anomalies WHERE path=?", (path,))
                held.add(_key(copy))
                checked.add((path, copy["envelope_sha256"]))
                if copy["content_path"]:
                    checked.add((copy["content_path"], copy["content_sha256"]))
                say(f"ΑΠΟΚΑΤΑΣΤΑΘΗΚΕ: {path}")
                continue
            for where, what in problems or [(path, reason)]:
                if where in reported:
                    continue
                reported.add(where)
                if what == "missing":
                    missing += 1
                    say(f"ΛΕΙΠΕΙ: {where}")
                else:
                    altered += 1
                    say(f"ΑΛΛΑΓΜΕΝΟ: {where}")
        unverified = _unverified(db)
        if inventory:
            expected = _inventory(inventory)
            absent = [record for key, record in expected.items() if key not in held]
            for record in absent:
                path = record["envelope_path"]
                db.execute("INSERT OR IGNORE INTO anomalies VALUES (?, 'missing')", (path,))
                if path in reported:
                    continue
                reported.add(path)
                missing += 1
                say(f"ΛΕΙΠΕΙ: {path}")
            if unverified and not absent and _vouches(expected, held):
                # The inventory names every copy of the index and the index every copy of the inventory.
                db.execute("DELETE FROM anomalies WHERE path=? AND reason=?", UNVERIFIED)
                unverified = False
        code = DAMAGED if missing or altered or unverified else DONE
        say(f"Έλεγχος αρχείου: {len(checked)} αντίγραφα διαβάστηκαν, {missing} λείπουν, {altered} αλλαγμένα")
        if missing or altered:
            say(
                "ΠΡΟΣΟΧΗ: ΤΟ ΑΡΧΕΙΟ ΔΕΝ ΕΙΝΑΙ ΑΚΕΡΑΙΟ. Επαναφέρετε τα παραπάνω από το αντίγραφο ασφαλείας του "
                "υπολογιστή και μην ανοίξετε το RELAY_PURGE πριν ο έλεγχος βγει καθαρός."
            )
        if unverified:
            say(UNKNOWN_COMPLETENESS)
        db.execute("INSERT INTO runs VALUES (?, 'verify', ?, 0, 0, ?)", (_now(), code, missing + altered))
        return code
    finally:
        db.close()


def _check_inside(root, path):
    base = _real(root).rstrip(os.sep) + os.sep
    real = _real(path)
    if real != _real(root) and not (real + os.sep).startswith(base):
        raise Refused("outside")


def _is_envelope_name(kind_dir, name, sibling_names):
    """Distinguish archive envelope .json files from ordinary archived .json documents inside Αρχεία."""
    if kind_dir != KINDS["file"]:
        return name.endswith(".json")
    if not FILE_ENVELOPE_RE.search(name):
        return False
    return not any(
        other != name and other.startswith(name + ".") and FILE_ENVELOPE_RE.search(other)
        for other in sibling_names
    )


def _open_db(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    db.executescript(SCHEMA)
    return db


def _remove_sqlite_temp(path):
    for suffix in ("", "-wal", "-shm"):
        target = path + suffix
        if os.path.lexists(target):
            os.unlink(target)


def _read_copy(root, rel_env):
    """One envelope of the archive read from the disk as it stands, with the file it names: (copy, problems). `copy`
    is what the index keeps of it, or None when the envelope itself cannot be trusted (gone, unreadable, not an
    envelope of this place, its name not its hash); `problems` are (path, "missing" or "altered") for the envelope
    or its file. A path that leads out of the archive folder is refused, as everywhere."""
    parts = rel_env.split("/")
    if len(parts) != 4:
        return None, [(rel_env, "altered")]
    kind_dir, name = parts[1], parts[3]
    abs_env = _full(root, rel_env)
    if not os.path.lexists(abs_env):
        return None, [(rel_env, "missing")]
    _check_inside(root, abs_env)
    if os.path.islink(abs_env) or not os.path.isfile(abs_env):
        return None, [(rel_env, "altered")]
    try:
        actual_sha = _sha256(abs_env)
        with open(abs_env, "rb") as handle:
            raw = handle.read(MOST_ENVELOPE + 1)
        if len(raw) > MOST_ENVELOPE:
            raise ValueError("oversize")
        body = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None, [(rel_env, "altered")]
    kind = body.get("kind") if isinstance(body, dict) else None
    item_id = body.get("id") if isinstance(body, dict) else None
    business_id = body.get("business_id") if isinstance(body, dict) else None
    suffix_match = re.search(rf"\.{actual_sha[:8]}(?: \(\d+\))?\.json$", name)
    if (
        kind not in KINDS
        or KINDS[kind] != kind_dir
        or not isinstance(item_id, str)
        or not ID.fullmatch(item_id)
        or not isinstance(business_id, str)
        or not ID.fullmatch(business_id)
        or not suffix_match
    ):
        return None, [(rel_env, "altered")]
    content_rel, content_sha, size, problems = "", "", len(raw), []
    if kind == "file":
        content_sha, size = body.get("sha256"), body.get("size")
        if (
            not isinstance(content_sha, str)
            or not HEX.fullmatch(content_sha)
            or type(size) is not int
            or not 0 <= size <= MOST_FILE
        ):
            return None, [(rel_env, "altered")]
        content_rel = rel_env[: -len(suffix_match.group(0))]
        abs_content = _full(root, content_rel)
        if not os.path.lexists(abs_content):
            problems.append((content_rel, "missing"))
        elif os.path.islink(abs_content) or not os.path.isfile(abs_content):
            _check_inside(root, abs_content)
            problems.append((content_rel, "altered"))
        else:
            _check_inside(root, abs_content)
            try:
                if os.path.getsize(abs_content) != size or _sha256(abs_content) != content_sha:
                    problems.append((content_rel, "altered"))
            except OSError:
                problems.append((content_rel, "altered"))
    copy = {
        "business_id": business_id,
        "kind": kind,
        "id": item_id,
        "envelope_sha256": actual_sha,
        "envelope_path": rel_env,
        "content_sha256": content_sha,
        "content_path": content_rel,
        "size": size,
        "folder": parts[0],
    }
    return copy, problems


def _index_copy(db, copy, replace=False):
    """A copy found on the disk, into the index as stored: the next sync confirms it with the server again."""
    db.execute(
        "INSERT OR IGNORE INTO folders(business_id, folder) VALUES (?, ?)",
        (copy["business_id"], copy["folder"]),
    )
    db.execute(
        f"INSERT OR {'REPLACE' if replace else 'IGNORE'} INTO items(business_id, kind, id, envelope_sha256, "
        "envelope_path, content_sha256, content_path, size, stored_at, acknowledged_at, state) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'stored')",
        (
            copy["business_id"],
            copy["kind"],
            copy["id"],
            copy["envelope_sha256"],
            copy["envelope_path"],
            copy["content_sha256"],
            copy["content_path"],
            copy["size"],
            _now(),
        ),
    )


def rebuild_index(root, force=False, say=print, inventory=None):
    """Reconstruct archive-index.sqlite3 from verified .json envelopes and sibling files on disk.
    Builds into a candidate database first, compares against any readable previous index inventory, preserves
    outstanding damage in verification, and never replaces a readable index with an incomplete candidate.
    Damage the previous index had written down stays outstanding until the copy is found
    whole again (a forced rebuild used to drop it), and a rebuild is complete only against `inventory`, the list
    kept outside the archive folder: what that names and the disk no longer holds is missing. Without it, and
    without a readable previous index, the new index is marked as not compared (UNVERIFIED) and the result is not
    clean, here and in `verify`. The same holds for an inventory that is blank or does not name every copy found: it
    was not there when those copies were stored, so it cannot say what else was."""
    if not os.path.isdir(root):
        say("ΠΡΟΣΟΧΗ: ο φάκελος του αρχείου δεν βρέθηκε.")
        return DAMAGED
    expected = _inventory(inventory) if inventory else None
    index_path = os.path.join(root, INDEX)
    previous_healthy = False
    previous_items = []
    previous_anomalies = []
    if os.path.lexists(index_path):
        probe = None
        try:
            probe = sqlite3.connect(index_path, timeout=10)
            probe.row_factory = sqlite3.Row
            previous_healthy = probe.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            if previous_healthy:
                previous_items = [dict(r) for r in probe.execute("SELECT * FROM items").fetchall()]
                previous_anomalies = [
                    (r["path"], r["reason"])
                    for r in probe.execute("SELECT path, reason FROM anomalies").fetchall()
                ]
        except sqlite3.DatabaseError:
            previous_healthy = False
            previous_items = []
            previous_anomalies = []
        finally:
            if probe is not None:
                probe.close()
        if previous_healthy and not force:
            say(
                "Το ευρετήριο (archive-index.sqlite3) υπάρχει ήδη και είναι έγκυρο. "
                "Χρησιμοποιήστε --force μόνο αν θέλετε να το ξαναχτίσετε από τα αρχεία."
            )
            return REFUSED

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate_path = os.path.join(root, f"{INDEX}.candidate-{stamp}-{os.getpid()}")
    counter = 2
    while os.path.lexists(candidate_path):
        candidate_path = os.path.join(root, f"{INDEX}.candidate-{stamp}-{os.getpid()}-{counter}")
        counter += 1

    kind_dirs = set(KINDS.values())
    restored, missing, damaged = 0, 0, 0
    seen_keys = set()
    reported_paths = set()
    whole_paths = set()
    db = _open_db(candidate_path)
    promoted = False

    def report(path, reason):
        nonlocal missing, damaged
        reported_paths.add(path)
        if reason == "missing":
            missing += 1
            say(f"ΛΕΙΠΕΙ: {path}")
        else:
            damaged += 1
            say(f"ΑΛΛΑΓΜΕΝΟ: {path}")

    try:
        for client_entry in sorted(os.scandir(root), key=lambda e: e.name):
            if client_entry.name in (INCOMING, LOCK) or client_entry.name.startswith(INDEX):
                continue
            _check_inside(root, client_entry.path)
            if not client_entry.is_dir(follow_symlinks=False):
                continue
            folder = client_entry.name
            for kind_entry in sorted(os.scandir(client_entry.path), key=lambda e: e.name):
                if kind_entry.name not in kind_dirs:
                    continue
                if kind_entry.is_symlink() or not kind_entry.is_dir(follow_symlinks=False):
                    _check_inside(root, kind_entry.path)
                    continue
                _check_inside(root, kind_entry.path)
                for month_entry in sorted(os.scandir(kind_entry.path), key=lambda e: e.name):
                    if month_entry.is_symlink() or not month_entry.is_dir(follow_symlinks=False):
                        _check_inside(root, month_entry.path)
                        continue
                    _check_inside(root, month_entry.path)
                    month_entries = sorted(os.scandir(month_entry.path), key=lambda e: e.name)
                    sibling_names = [e.name for e in month_entries]
                    for item_entry in month_entries:
                        if not _is_envelope_name(kind_entry.name, item_entry.name, sibling_names):
                            continue
                        if item_entry.is_symlink() or not item_entry.is_file(follow_symlinks=False):
                            _check_inside(root, item_entry.path)
                            continue
                        _check_inside(root, item_entry.path)
                        rel_env = f"{folder}/{kind_entry.name}/{month_entry.name}/{item_entry.name}"
                        copy, problems = _read_copy(root, rel_env)
                        for path, reason in problems:
                            report(path, reason)
                        if copy is None:
                            db.execute("INSERT OR IGNORE INTO anomalies VALUES (?, 'altered')", (rel_env,))
                            continue
                        seen_keys.add(_key(copy))
                        _index_copy(db, copy, replace=True)
                        if not problems:
                            restored += 1
                            whole_paths.update(path for path in (rel_env, copy["content_path"]) if path)

        if previous_healthy:
            for prev in previous_items:
                if _key(prev) in seen_keys:
                    continue
                env_path = prev["envelope_path"]
                if env_path not in reported_paths:
                    try:
                        _sha256(_full(root, env_path))
                    except (OSError, Refused):
                        report(env_path, "missing")
                    else:
                        report(env_path, "altered")
            # Damage the previous index had written down and this scan did not find repaired stays outstanding.
            for path, _reason in previous_anomalies:
                if not path or path in whole_paths or path in reported_paths:
                    continue
                try:
                    there = os.path.lexists(_full(root, path))
                except Refused:
                    there = True
                report(path, "altered" if there else "missing")

        if expected is not None:
            # What the inventory names and no envelope on the disk is: a whole copy that went with its index line.
            for key, record in expected.items():
                if key in seen_keys:
                    continue
                path = record["envelope_path"]
                db.execute("INSERT OR IGNORE INTO anomalies VALUES (?, 'missing')", (path,))
                if path not in reported_paths:
                    report(path, "missing")
        # Nothing to compare the files with: no inventory that names every copy found (none given, a blank one, one
        # started after the loss), and no readable index (or one itself not compared yet).
        unverified = not (expected is not None and _vouches(expected, seen_keys)) and (
            not previous_healthy or UNVERIFIED in previous_anomalies
        )
        if unverified:
            db.execute("INSERT OR IGNORE INTO anomalies VALUES (?, ?)", UNVERIFIED)

        code = DAMAGED if missing or damaged else DONE
        db.execute(
            "INSERT INTO runs VALUES (?, 'rebuild-index', ?, ?, 0, ?)",
            (_now(), DAMAGED if unverified else code, restored, missing + damaged),
        )
        db.close()
        db = None

        if code != DONE and previous_healthy:
            # Keep the existing readable index active so verification continues to report outstanding damage.
            _remove_sqlite_temp(candidate_path)
            promoted = True
        else:
            if os.path.lexists(index_path):
                backup_name = f"{INDEX}.before-rebuild-{stamp}"
                backup_path = os.path.join(root, backup_name)
                bcount = 2
                while os.path.lexists(backup_path):
                    backup_path = os.path.join(root, f"{backup_name}-{bcount}")
                    bcount += 1
                os.rename(index_path, backup_path)
                for suffix in ("-wal", "-shm"):
                    side = index_path + suffix
                    if os.path.lexists(side):
                        os.rename(side, backup_path + suffix)
            os.rename(candidate_path, index_path)
            for suffix in ("-wal", "-shm"):
                side = candidate_path + suffix
                if os.path.lexists(side):
                    os.rename(side, index_path + suffix)
            promoted = True

        say(
            f"Επανακατασκευή ευρετηρίου: {restored} αντίγραφα καταχωρήθηκαν, {missing} λείπουν, {damaged} αλλαγμένα"
        )
        if code:
            say(
                "ΠΡΟΣΟΧΗ: Βρέθηκαν ελλείψεις ή αλλαγμένα αντίγραφα κατά την επανακατασκευή. "
                "Επαναφέρετέ τα από το αντίγραφο ασφαλείας του υπολογιστή και κρατήστε κλειστό το RELAY_PURGE."
            )
        if unverified:
            say(UNKNOWN_COMPLETENESS)
            return DAMAGED
        return code
    finally:
        if db is not None:
            db.close()
        if not promoted:
            _remove_sqlite_temp(candidate_path)


def status(root, hub=None, clients=(), say=print):
    """Counts only: no client, no name, no id."""
    if lost_index(root):
        say(LOST_INDEX.format(what="τα αντίγραφα δεν μετρήθηκαν"))
        return DAMAGED
    if not os.path.isfile(os.path.join(root, INDEX)):
        say("Αντίγραφα στο αρχείο: 0 (δεν έχει γίνει ακόμη συγχρονισμός εδώ)")
        return WAITING
    db = index(root)
    try:
        held = Counter({kind: 0 for kind in KINDS})
        for kind, count in db.execute("SELECT kind, COUNT(DISTINCT id) FROM items GROUP BY kind"):
            held[kind] = count
        unconfirmed = db.execute("SELECT COUNT(*) FROM items WHERE state='stored'").fetchone()[0]
        size = db.execute("SELECT COALESCE(SUM(size), 0) FROM items").fetchone()[0]
        last = db.execute("SELECT MAX(at) FROM runs WHERE mode='sync' AND code=0").fetchone()[0]
        checked = db.execute("SELECT MAX(at) FROM runs WHERE mode='verify' AND code=0").fetchone()[0]
    finally:
        db.close()
    say(
        f"Αντίγραφα στο αρχείο: {sum(held.values())} (μηνύματα {held['message']}, σημειώσεις {held['note']}, "
        f"αρχεία {held['file']}) · {size / 1048576:.1f} MB"
    )
    say(f"Χωρίς επιβεβαίωση από τον διακομιστή: {unconfirmed}")
    say(
        f"Τελευταίος πλήρης συγχρονισμός: {last or 'κανένας'} · τελευταίος καθαρός έλεγχος: {checked or 'κανένας'}"
    )
    wanted = 0
    if hub is not None:
        for client in clients:
            after, seen = None, set()
            for _number in range(MOST_PAGES):
                try:
                    items, more = _page(hub, client["id"], after)
                except (Held, Paused):
                    wanted += 1  # a client the server does not open now counts as waiting
                    break
                wanted += len(items)
                if not more or not items or items[-1]["id"] in seen:
                    break
                after = items[-1]["id"]
                seen.add(after)
        say(f"Περιμένουν στον διακομιστή: {wanted}")
    return WAITING if unconfirmed or wanted else DONE


@contextmanager
def alone(root):
    """One run at a time on an archive folder (a scheduled start over a run still going), by the system's own file
    lock, which a run that was stopped cannot leave behind."""
    os.makedirs(root, exist_ok=True)
    handle = open(os.path.join(root, LOCK), "a+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Busy() from None
        yield
    finally:
        handle.close()


def open_key(path, hub, ca=None, client=None, say=print, now=None):
    """The key file, as the office's client folders read it, and the server it opens: (hub, clients). Refused before
    any request when the file is not an archive key or has expired; told when it is about to."""
    try:
        data, clients = load_key(path)
        until = datetime.fromisoformat(data["expires_at"])
        token, scopes = data["token"], data.get("scopes")
        if not isinstance(token, str) or not token:
            raise ValueError("no key")
        server = Hub(hub or data.get("hub", ""), token, ca, client)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:  # these messages are this tool's own: never the key
        raise Refused(f"το αρχείο-κλειδί ή η διεύθυνση δεν διαβάζονται: {type(exc).__name__}") from None
    if scopes != [SCOPE]:
        raise Refused("scope")
    left = (until - (now or datetime.now(timezone.utc))).total_seconds() / 86400
    if left <= 0:
        raise Refused("expired")
    if left < 7:
        say(
            f"ΠΡΟΣΟΧΗ: το κλειδί του αρχείου λήγει σε {int(left)} ημέρες ({until.astimezone():%d/%m/%Y}): εκδώστε νέο "
            "πριν λήξει, αλλιώς το αρχείο μένει πίσω."
        )
    return server, clients


def main(argv=None, client=None, say=None):
    parser = argparse.ArgumentParser(
        prog="office_archive",
        description="Το αρχείο του γραφείου: αντίγραφο όσων κρατά ο διακομιστής 30 ημέρες.",
    )
    parser.add_argument("mode", choices=("init", "sync", "verify", "status", "rebuild-index"))
    parser.add_argument("--root", required=True, help="ο φάκελος του αρχείου")
    parser.add_argument("--key", help="το αρχείο-κλειδί (issue_service_key --scope relay:archive)")
    parser.add_argument(
        "--hub",
        default=os.getenv("TECHMERION_ARCHIVE_URL", ""),
        help="η διεύθυνση της ιδιωτικής θύρας του διακομιστή",
    )
    parser.add_argument(
        "--ca", help="αρχείο με την αρχή πιστοποίησης της ιδιωτικής θύρας, αν δεν είναι δημόσια"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="για rebuild-index: ξαναχτίζει το ευρετήριο ακόμη κι αν υπάρχει ήδη έγκυρο",
    )
    parser.add_argument(
        "--inventory",
        help="ο κατάλογος αναφοράς του αρχείου: αρχείο έξω από τον φάκελο του αρχείου, κατά προτίμηση σε άλλον δίσκο",
    )
    args = parser.parse_args(argv)
    if say is None:
        if not sys.stdout.isatty():
            sys.stdout.reconfigure(encoding="utf-8")
        say = lambda line: print(line, flush=True)  # noqa: E731
    if args.mode == "sync" and not args.key:
        parser.error("sync needs --key")
    root = os.path.abspath(args.root)
    inventory = os.path.abspath(args.inventory) if args.inventory else None
    try:
        if inventory and (_real(inventory) + os.sep).startswith(_real(root).rstrip(os.sep) + os.sep):
            raise Refused("inventory_inside")
        if args.mode == "init":
            with alone(root):
                return initialize(root, inventory, say)
        if args.mode == "verify":
            return verify(root, say, inventory)
        if args.mode == "rebuild-index":
            if not os.path.isdir(root):
                say("ΠΡΟΣΟΧΗ: ο φάκελος του αρχείου δεν βρέθηκε.")
                return DAMAGED
            with alone(root):
                return rebuild_index(root, force=args.force, say=say, inventory=inventory)
        hub, clients = open_key(args.key, args.hub, args.ca, client, say) if args.key else (None, ())
        if args.mode == "status":
            return status(root, hub, clients, say)
        if len(root) > 90:
            say(
                "Σημείωση: ο φάκελος του αρχείου έχει μακρύ όνομα· η Εξερεύνηση των Windows ίσως δεν ανοίγει τους πιο "
                "βαθιούς υποφακέλους. Ένας κοντύτερος φάκελος είναι καλύτερος."
            )
        with alone(root):
            return sync(root, hub, clients, say, inventory)
    except Refused as why:
        say(f"Δεν γίνεται δεκτό: {REASONS.get(str(why), str(why))}.")
        return REFUSED
    except Unreachable as why:
        say(f"Ο διακομιστής δεν απάντησε ({why}): το αρχείο συνεχίζει στην επόμενη εκτέλεση.")
        return UNREACHABLE
    except Paused as why:
        say(f"Ο διακομιστής είναι σε παύση ({why}): το αρχείο περιμένει.")
        return WAITING
    except Busy:
        say("Τρέχει ήδη άλλος συγχρονισμός σε αυτόν τον φάκελο.")
        return WAITING
    except sqlite3.DatabaseError:
        say("ΠΡΟΣΟΧΗ: το ευρετήριο του αρχείου δεν διαβάζεται: επαναφέρετέ το από το αντίγραφο ασφαλείας.")
        return DAMAGED
    except (
        OSError
    ) as exc:  # a full disk, a folder that cannot be written: its kind, the path is the office's own
        say(
            f"Ο φάκελος του αρχείου δεν γράφεται ({type(exc).__name__}): τίποτα δεν επιβεβαιώθηκε χωρίς αντίγραφο."
        )
        return REFUSED
    except Exception as exc:  # no key, no content: only what kind of error it was
        say(f"Ο συγχρονισμός σταμάτησε ({type(exc).__name__}): ξαναδοκιμάζει στην επόμενη εκτέλεση.")
        return WAITING


if __name__ == "__main__":
    sys.exit(main())

"""ARCHIVE-04..06 and the restore proof of V2-02: tools/office_archive.py, the office's own copy on the
office's own computer. It trusts nothing before its SHA-256 matches, acknowledges an item only once its copy is on
the disk and read back, may be stopped at any point, writes only inside its folder under names Windows takes, never
replaces or deletes a copy, says loudly when one is missing or altered, and sends its key only to the address it was
given. The tool's requests reach the app through Django's test client, as from the private listener."""

import hashlib
import json
import os
import sqlite3
import stat
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as utc
from types import SimpleNamespace
from urllib.parse import urlsplit
import httpx
import pytest
from django.core.management import call_command
from django.test import Client
from django.utils import timezone
from apps.accounts.models import ServiceCredential
from apps.businesses.models import OfficeAlert
from apps.documents.models import Document
from apps.messaging.models import Message
from apps.relay.models import Delivery
from core.tenancy import tenant_context
from tests.rules.test_archive import deliveries, transcript
from tests.rules.test_relay import client_items, purged, rows, swept
from tests.support.acts import flags, send
from tests.support.content import stored, wav
from tools import office_archive
from tools.office_archive import (
    DAMAGED,
    DONE,
    REFUSED,
    UNREACHABLE,
    WAITING,
    MOST_RELATIVE,
    places,
    stored_name,
)

HUB = "https://archive.invalid:8443"
KEEP = office_archive.keep


class Crash(BaseException):
    """The tool's process ends here, as when the computer is switched off: nothing of its own catches it."""


class Answer:
    def __init__(self, response):
        self.status_code, self.content = response.status_code, response.content
        self.headers = dict(response.items())

    def iter_bytes(self):
        for start in range(0, len(self.content), 4096):
            yield self.content[start : start + 4096]


class Wire:
    """Stands in for the tool's httpx.Client. `before(method, path)` runs before a request is sent and
    `after(method, path, answer)` once the app answered it; either may change things or end the run."""

    def __init__(self, ip="127.0.0.1"):
        self.client, self.calls, self.auth, self.before, self.after = (
            Client(REMOTE_ADDR=ip),
            [],
            set(),
            None,
            None,
        )

    @contextmanager
    def stream(self, method, url, headers, json=None):
        assert url.startswith(HUB + "/b/"), url  # the key goes nowhere else
        path = urlsplit(url).path + ("?" + urlsplit(url).query if urlsplit(url).query else "")
        self.calls.append((method, path))
        self.auth.add(headers["Authorization"])
        if self.before:
            self.before(method, path)
        send = {"authorization": headers["Authorization"]}
        answer = Answer(
            self.client.post(path, json, content_type="application/json", headers=send)
            if method == "POST"
            else self.client.get(path, headers=send)
        )
        if self.after:
            self.after(method, path, answer)
        yield answer


class Desk(SimpleNamespace):
    def __repr__(self):  # a failing test prints its fixtures: never the key
        return "<the office's computer>"


@pytest.fixture
def new_office(cast, tmp_path):
    """The office's computer: a key file for A and B, an archive folder, and what the tool said."""
    desk = tmp_path / "office"
    desk.mkdir()
    key = desk / "archive-key.json"
    call_command(
        "issue_service_key",
        "--business",
        str(cast.A.id),
        "--business",
        str(cast.B.id),
        "--scope",
        "relay:archive",
        "--out",
        str(key),
        "--label",
        "SYNTHETIC archive",
    )
    return Desk(
        key=key,
        root=desk / "Αρχείο",
        wire=Wire(),
        said=[],
        tmp=desk,
        inventory=desk / "κατάλογος" / "archive-inventory.jsonl",  # outside the archive folder
        token=json.loads(key.read_text(encoding="utf-8"))["token"],
    )


def run(office, mode="sync", key=True, hub=HUB, inventory=False, force=False):
    arguments = [mode, "--root", str(office.root)] + (["--key", str(office.key), "--hub", hub] if key else [])
    arguments += ["--inventory", str(office.inventory)] if inventory else []
    arguments += ["--force"] if force else []
    return office_archive.main(arguments, client=office.wire, say=office.said.append)


@pytest.fixture
def office(new_office):
    assert run(new_office, "init", key=False) == DONE
    new_office.said.clear()
    return new_office


def inventory_keys(office):
    return set(office_archive._inventory(str(office.inventory)))


def copies(office):
    """Every file of the archive but its own index: {relative path: bytes}."""
    return {
        path.relative_to(office.root).as_posix(): path.read_bytes()
        for path in office.root.rglob("*")
        if path.is_file() and path.name not in (office_archive.INDEX, office_archive.LOCK)
    }


def index_rows(office):
    db = office_archive.index(str(office.root))
    try:
        return [dict(row) for row in db.execute("SELECT * FROM items ORDER BY stored_at, id")]
    finally:
        db.close()


def held_on_disk(cast, office):
    """ARCHIVE-04's sentence: whatever the server believes the archive holds is on the disk, whole."""
    hashes = (
        {hashlib.sha256(raw).hexdigest() for raw in copies(office).values()}
        if office.root.exists()
        else set()
    )
    for (kind, item_id), digest in deliveries(cast).items():
        assert digest in hashes, (kind, item_id)
        if kind == "file":
            assert rows(cast, [(kind, uuid.UUID(item_id))])[uuid.UUID(item_id)].sha256 in hashes, item_id
    return len(deliveries(cast))


def writable(path):
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    return path


# The restore proof (V2-02 through the real routes and the real tool) ----------------------------------------------


def test_an_item_leaves_the_server_only_once_the_offices_copy_exists_and_was_acknowledged(
    cast, office, settings
):
    settings.RELAY_PURGE = True
    items = client_items(cast)
    swept(cast, 31)  # the archive never ran: past their 30 days, nothing leaves and the office is told
    assert not any(purged(cast, items).values())
    with tenant_context(cast.A.id):
        assert OfficeAlert.objects.filter(kind="archive_behind", resolved_at__isnull=True).count() == 1
    assert run(office) == DONE and office.said[-1].startswith(
        "Αρχείο γραφείου: 3 νέα αντίγραφα, 3 επιβεβαιώθηκαν"
    )
    kept = copies(office)
    assert len(kept) == 5 and held_on_disk(cast, office) == 3  # three envelopes and the two files' own bytes
    assert sorted(raw for name, raw in kept.items() if not name.endswith(".json")) == sorted(
        [b"synthetic text", wav()]
    )
    late = send(cast, "owner_a", "SYNTHETIC later question")  # offered after the run: the archive lacks it
    swept(cast, 31)
    assert all(purged(cast, items).values()) and purged(cast, [("message", uuid.UUID(late))]) == {
        uuid.UUID(late): False
    }
    with tenant_context(cast.A.id):
        assert OfficeAlert.objects.filter(kind="archive_behind", resolved_at__isnull=True).count() == 1
    assert run(office) == DONE
    swept(cast, 32)
    assert purged(cast, [("message", uuid.UUID(late))]) == {uuid.UUID(late): True}
    with tenant_context(cast.A.id):
        assert not OfficeAlert.objects.filter(kind="archive_behind", resolved_at__isnull=True).exists()
    # what left the server is still whole at the office, and opens without the server: plain bytes and plain JSON
    assert run(office, "verify", key=False) == DONE and run(office, "status") == DONE
    assert copies(office).items() >= kept.items()
    words = [json.loads(raw)["text"] for name, raw in copies(office).items() if "/Μηνύματα/" in name]
    assert sorted(words) == ["SYNTHETIC later question", "SYNTHETIC question"]
    assert (
        cast.client("owner_a").get(cast.page(cast.A, f"documents/{items[0][1]}/download/")).status_code == 410
    )


def test_the_folders_a_person_browses(cast, office):
    items = client_items(cast)
    stored(
        cast.B, "SYNTHETIC-beta.pdf", b"%PDF-1.7 SYNTHETIC beta", source="client", uploaded_by=cast.owner_b
    )
    assert run(office) == DONE
    month, day = datetime.now(utc.utc).strftime("%Y-%m"), datetime.now(utc.utc).strftime("%Y-%m-%d")
    names = sorted(copies(office))
    a, b = "094000001 - SYNTHETIC Alpha", "094000002 - SYNTHETIC Beta"
    short = [str(item_id)[:8] for _kind, item_id in items]
    assert f"{a}/Αρχεία/{month}/{day} {short[0]} SYNTHETIC-invoice.txt" in names
    assert f"{a}/Αρχεία/{month}/{day} {short[1]} voice-note.wav" in names
    assert [
        n
        for n in names
        if n.startswith(f"{a}/Μηνύματα/{month}/{day} ") and n.endswith(".json") and f" {short[2]}." in n
    ]
    assert [
        n for n in names if n.startswith(f"{b}/Αρχεία/{month}/{day} ") and n.endswith("SYNTHETIC-beta.pdf")
    ]
    assert len(names) == 7 and all(len(name) <= MOST_RELATIVE for name in names)
    for row in index_rows(office):  # the index: id, kind, hashes, where, when
        assert row["state"] == "acknowledged" and row["acknowledged_at"] >= row["stored_at"]
        assert hashlib.sha256(copies(office)[row["envelope_path"]]).hexdigest() == row["envelope_sha256"]
        assert (
            not row["content_path"]
            or hashlib.sha256(copies(office)[row["content_path"]]).hexdigest() == row["content_sha256"]
        )
    before = copies(office)
    office.wire.calls.clear()
    assert run(office) == DONE and copies(office) == before  # run again: nothing fetched, nothing changed
    assert all(method == "GET" and path.endswith("/internal/archive/") for method, path in office.wire.calls)


# ARCHIVE-04: acknowledged only once the copy is on the disk; safe to stop anywhere --------------------------------


def crash_at(office, monkeypatch, point):
    """End the run at one point of the first file's way to the archive."""
    if point in ("list", "envelope", "bytes", "before_ack"):
        ends = {"list": "/internal/archive/", "envelope": "/", "bytes": "/bytes/", "before_ack": "/ack/"}[
            point
        ]
        seen = []

        def before(method, path):
            seen.append(path)
            if (
                path.endswith(ends)
                and (point != "envelope" or "/file/" in path)
                and (point != "list" or len(seen) == 1)
            ):
                raise Crash

        office.wire.before = before
    elif point == "after_ack":

        def after(method, path, answer):
            if path.endswith("/ack/") and answer.status_code == 200:
                raise Crash

        office.wire.after = after
    else:
        calls, real = [], office_archive.keep

        def keep(*args):
            if point == "before_store":
                raise Crash
            done = real(*args)  # on the disk under its final name, then the end
            calls.append(done)
            if len(calls) == {"between_file_and_envelope": 1, "before_index": 2}[point]:
                raise Crash
            return done

        monkeypatch.setattr(office_archive, "keep", keep)


@pytest.mark.parametrize(
    "point",
    [
        "list",
        "envelope",
        "bytes",
        "before_store",
        "between_file_and_envelope",
        "before_index",
        "before_ack",
        "after_ack",
    ],
)
def test_a_run_stopped_at_any_point_leaves_nothing_acknowledged_without_its_copy(
    cast, office, monkeypatch, point
):
    items = client_items(cast)
    crash_at(office, monkeypatch, point)
    with pytest.raises(Crash):
        run(office)
    assert held_on_disk(cast, office) == (1 if point == "after_ack" else 0)
    office.wire.before = office.wire.after = None
    monkeypatch.setattr(office_archive, "keep", KEEP)
    assert run(office) == DONE  # started again: it goes on from where it was
    assert held_on_disk(cast, office) == len(items) == 3
    assert len(copies(office)) == 5 and not [name for name in copies(office) if name.startswith(".incoming/")]
    assert {row["state"] for row in index_rows(office)} == {"acknowledged"} and len(index_rows(office)) == 3
    assert run(office, "verify", key=False) == DONE


def test_bytes_whose_hash_does_not_match_are_never_stored_or_acknowledged(cast, office):
    items = client_items(cast)
    other = stored(
        cast.A, "SYNTHETIC-other.txt", b"SYNTHETIC other bytes", source="client", uploaded_by=cast.owner_a
    )
    with tenant_context(cast.A.id):
        from apps.relay.services import envelope

        another = envelope("file", Document.objects.get(id=other.id))
        words = envelope("message", Message.objects.get(id=items[2][1]))

    def changed(how):
        def after(method, path, answer):
            file_bytes, file_envelope = (
                path.endswith(f"/file/{items[0][1]}/bytes/"),
                path.endswith(f"/file/{items[0][1]}/"),
            )
            if how == "bytes" and file_bytes:
                answer.content = answer.content[:-1] + b"!"  # the same length, one byte altered
            if how == "longer" and file_bytes:
                answer.content += b"SYNTHETIC extra"
            if how == "shorter" and file_bytes:
                answer.content = answer.content[:-1]
            if how == "envelope" and file_envelope:
                answer.content = answer.content.replace(b"SYNTHETIC-invoice", b"SYNTHETIC-altered")
            if how == "another" and file_envelope:  # a whole, well-hashed envelope of another item
                answer.content, answer.headers["X-Envelope-SHA256"] = another
            if how == "no_hash" and file_envelope:
                del answer.headers["X-Envelope-SHA256"]

        return after

    for how in ("bytes", "longer", "shorter", "envelope", "another", "no_hash"):
        office.wire.after = changed(how)
        assert run(office) == WAITING, how
        assert ("file", str(items[0][1])) not in deliveries(cast), how
        assert not [name for name in copies(office) if str(items[0][1])[:8] in name], how
        assert any(
            line.startswith("Δεν αρχειοθετήθηκε (") and str(items[0][1]) in line for line in office.said
        ), how
    assert held_on_disk(cast, office) == 3  # the other three went through each time
    second = str(send(cast, "owner_a", "SYNTHETIC second question"))

    def swapped(
        method, path, answer
    ):  # the same for a message: a whole, well-hashed envelope, of the first one
        if path.endswith(f"/message/{second}/"):
            answer.content, answer.headers["X-Envelope-SHA256"] = words

    office.wire.after = swapped
    assert run(office) == WAITING and ("message", second) not in deliveries(cast)
    assert any("(envelope_of_another_item)" in line and second in line for line in office.said)
    assert not [row for row in index_rows(office) if row["id"] == second]
    assert len([name for name in copies(office) if "/Μηνύματα/" in name]) == 1  # the first message's, once
    assert held_on_disk(cast, office) == 4  # the file went through meanwhile
    office.wire.after = None
    assert run(office) == DONE and held_on_disk(cast, office) == 5


def test_a_copy_the_disk_did_not_keep_is_never_acknowledged(cast, office, monkeypatch):
    """The gate before the acknowledgement reads the copy back from the disk: what was written is not taken on
    trust."""
    items = client_items(cast)
    move = office_archive._move

    def faulty(source, target):  # a disk that keeps something else than it was given, for the first file
        move(source, target)
        if "SYNTHETIC-invoice.txt" in target and not target.endswith(".json"):
            with open(target, "wb") as handle:
                handle.write(b"SYNTHETIC what the disk kept instead")

    monkeypatch.setattr(office_archive, "_move", faulty)
    assert run(office) == DAMAGED and ("file", str(items[0][1])) not in deliveries(cast)
    assert (
        len(
            [
                line
                for line in office.said
                if line.startswith("ΠΡΟΣΟΧΗ: το αντίγραφο στον δίσκο δεν είναι αυτό")
            ]
        )
        == 1
    )
    assert held_on_disk(cast, office) == 2
    monkeypatch.setattr(office_archive, "_move", move)
    assert (
        run(office) == DAMAGED
    )  # said once more, fetched again beside the bad copy, and only now acknowledged
    assert held_on_disk(cast, office) == 3 and run(office) == DONE
    # and a copy altered after the server confirmed it elsewhere than here (a run stopped just after its answer)
    late = stored(
        cast.A, "SYNTHETIC-late.txt", b"SYNTHETIC late file", source="client", uploaded_by=cast.owner_a
    )
    crash_at(office, monkeypatch, "after_ack")
    with pytest.raises(Crash):
        run(office)
    office.wire.after = None
    row = next(row for row in index_rows(office) if row["id"] == str(late.id))
    assert row["state"] == "stored" and ("file", str(late.id)) in deliveries(cast)
    writable(office.root / row["content_path"]).write_bytes(b"SYNTHETIC altered")
    office.wire.calls.clear()
    assert run(office) == DAMAGED and office.said[-2].startswith(
        "ΠΡΟΣΟΧΗ: αντίγραφο του αρχείου λείπει ή άλλαξε πριν"
    )
    assert not [
        call for call in office.wire.calls if call[0] == "POST"
    ]  # it does not vouch for a copy it cannot read


def test_the_tools_own_client_is_httpx_without_redirects(cast):
    """The stand-in above answers as httpx does: the real client, on a transport that never leaves the process."""
    seen = []

    def app(request):
        seen.append((request.method, str(request.url), request.headers.get("authorization"), request.content))
        if request.url.path.endswith("/moved/"):
            return httpx.Response(302, headers={"Location": "https://elsewhere.invalid/"})
        if request.url.path.endswith("/down/"):
            raise httpx.ConnectError("SYNTHETIC: no route")
        return httpx.Response(200, headers={"X-Envelope-SHA256": "ab" * 32}, content=b"SYNTHETIC" * 1000)

    client = httpx.Client(transport=httpx.MockTransport(app), follow_redirects=False, trust_env=False)
    hub = office_archive.Hub(HUB + "/", "synthetic-token", client=client)
    status, headers, raw = hub.send("POST", "/b/x/internal/archive/message/y/ack/", {"sha256": "cd" * 32})
    assert (status, headers["x-envelope-sha256"], raw) == (200, "ab" * 32, b"SYNTHETIC" * 1000)
    assert seen == [
        (
            "POST",
            HUB + "/b/x/internal/archive/message/y/ack/",
            "Bearer synthetic-token",
            json.dumps({"sha256": "cd" * 32}, separators=(",", ":")).encode(),
        )
    ]
    assert hub.send("GET", "/b/x/moved/")[0] == 302 and len(seen) == 2  # given back as it is, never followed
    with pytest.raises(office_archive.Held, match="oversize"):
        hub.send("GET", "/b/x/internal/archive/", most=8999)  # read no further than it may be
    assert hub.send("GET", "/b/x/internal/archive/", most=9000)[2] == b"SYNTHETIC" * 1000
    with pytest.raises(office_archive.Unreachable, match="ConnectError"):
        hub.send("GET", "/b/x/down/")
    for unsafe in (
        "http://archive.invalid",
        "https://user:secret@archive.invalid",
        "https://archive.invalid/?x=1",
        "ftp://x",
    ):
        with pytest.raises(ValueError):
            office_archive.Hub(unsafe, "synthetic-token", client=client)
    assert (
        office_archive.Hub("http://localhost:8000", "synthetic-token", client=client).base
        == "http://localhost:8000"
    )


def test_an_envelope_that_changes_before_the_acknowledgement_is_fetched_again_and_both_are_kept(cast, office):
    items = client_items(cast)
    voice = items[1][1]

    def before(method, path):
        if path.endswith(f"/file/{voice}/ack/"):
            office.wire.before = None
            transcript(cast, voice)  # the transcript arrives between the copy and its acknowledgement

    office.wire.before = before
    assert run(office) == WAITING and ("file", str(voice)) not in deliveries(cast)
    assert run(office) == DONE and held_on_disk(cast, office) == 3
    mine = [row for row in index_rows(office) if row["id"] == str(voice)]
    assert sorted(row["state"] for row in mine) == ["acknowledged", "superseded"]
    assert (
        len({row["envelope_path"] for row in mine}) == 2 and len({row["content_path"] for row in mine}) == 1
    )
    texts = sorted(json.loads(copies(office)[row["envelope_path"]])["text"] for row in mine)
    assert texts == ["", "SYNTHETIC transcript"] and run(office, "verify", key=False) == DONE


def test_acknowledgements_the_server_lost_are_given_again_from_the_copies_on_the_disk(cast, office):
    """After the server is restored from a backup older than the archive's run, it lists the items again."""
    client_items(cast)
    assert run(office) == DONE
    before = copies(office)
    with tenant_context(cast.A.id):
        Delivery.objects.all().delete()
    office.wire.calls.clear()
    assert run(office) == DONE and held_on_disk(cast, office) == 3 and copies(office) == before
    assert not [
        path for method, path in office.wire.calls if method == "GET" and not path.endswith("/archive/")
    ]
    # and when the copy on the disk is no longer what was written: fetched again beside it, said, nothing replaced
    with tenant_context(cast.A.id):
        Delivery.objects.all().delete()
    row = next(row for row in index_rows(office) if row["kind"] == "file")
    writable(office.root / row["content_path"]).write_bytes(b"SYNTHETIC altered at the office")
    assert run(office) == DAMAGED and any(
        line.startswith("ΠΡΟΣΟΧΗ: αντίγραφο του αρχείου λείπει ή άλλαξε") for line in office.said
    )
    assert copies(office)[row["content_path"]] == b"SYNTHETIC altered at the office"
    again = next(new for new in index_rows(office) if new["id"] == row["id"])
    assert again["content_path"] != row["content_path"] and " (2)." in again["content_path"]
    assert held_on_disk(cast, office) == 3 and run(office) == DONE


def test_an_answer_that_is_not_the_servers_own_confirmation_confirms_nothing(cast, office):
    """Only the server's own {"archived": true} marks a copy confirmed: a page that something on the way answered
    with 200 does not, and the run ends as with a server that did not answer."""
    client_items(cast)
    for body in (b"<html>SYNTHETIC sign-in page</html>", b'{"archived": false}', b"{}"):
        office.wire.after = lambda method, path, answer, body=body: (
            path.endswith("/ack/") and setattr(answer, "content", body)
        )
        assert run(office) == UNREACHABLE, body
        assert {row["state"] for row in index_rows(office)} == {"stored"}, body
    office.wire.after = None
    assert run(office) == DONE and {row["state"] for row in index_rows(office)} == {"acknowledged"}
    assert held_on_disk(cast, office) == 3


def test_a_paused_client_waits_and_the_others_go_on(cast, office):
    client_items(cast)
    stored(cast.B, "SYNTHETIC-beta.txt", b"SYNTHETIC beta", source="client", uploaded_by=cast.owner_b)
    flags(cast, read_only=True)
    assert run(office) == WAITING and deliveries(cast) == {} and len(deliveries(cast, cast.B)) == 1
    assert any("094000001 είναι σε παύση (read_only)" in line for line in office.said)
    flags(cast, read_only=False, downloads_paused=True)
    assert run(office) == WAITING and deliveries(cast) == {}
    flags(cast, downloads_paused=False)
    assert run(office) == DONE and held_on_disk(cast, office) == 3


def test_only_one_run_at_a_time_holds_an_archive_folder(cast, office):
    client_items(cast)
    with office_archive.alone(str(office.root)):
        assert run(office) == WAITING and office.said[-1].startswith("Τρέχει ήδη άλλος συγχρονισμός")
        assert deliveries(cast) == {}
    assert run(office) == DONE


# ARCHIVE-05: only inside its folder, under names Windows takes, never replacing or deleting ------------------------

HOSTILE = [
    "..\\..\\Windows\\evil.exe",
    "../../../etc/passwd",
    "C:\\Users\\Public\\x.pdf",
    "CON.pdf",
    "nul",
    'report<1>:"a"|b?*.pdf',
    "invoice.pdf.",
    "  .hidden  ",
    "..",
    "",
    "a\x00b\r\n.txt",
    "invoice\u202efdp.exe",
    "page.HTML",
    "macro.docm",
    "run.bat",
    "Ισοζύγιο " + "μ" * 300 + ".xlsx",
    "\\\\server\\share\\x.csv",
    "name.pdf/../../y.txt",
]


@pytest.mark.parametrize("name", HOSTILE)
def test_a_name_from_the_server_never_leads_out_of_its_folder(name):
    stem, ending = stored_name(name)
    kept = stem + ending
    assert kept == os.path.basename(kept) and not set(kept) & set('<>:"/\\|?*') and kept.isprintable()
    assert stem and stem == stem.strip(" .") and len(stem) <= 48 and "\u202e" not in kept
    assert ending in {"." + known for known in office_archive.KEPT} | {".html.txt", ".htm.txt", ".bin"}
    body = {"id": str(uuid.UUID(int=7)), "created_at": "2026-11-10T09:32:00+00:00", "name": name}
    content, envelope = places("094000001 - SYNTHETIC", "file", body, "ab" * 32)
    for path in (content, envelope):
        parts = path.split("/")
        assert (
            len(parts) == 4
            and parts[:3] == ["094000001 - SYNTHETIC", "Αρχεία", "2026-11"]
            and len(path) <= MOST_RELATIVE
        )
        assert parts[3].startswith("2026-11-10 00000000 ") and not parts[3].endswith((" ", "."))


def test_names_that_would_run_or_mislead_are_made_plain():
    assert stored_name("page.HTML") == ("page", ".html.txt") and stored_name("run.bat") == ("run.bat", ".bin")
    assert stored_name("..\\..\\Windows\\evil.exe") == ("evil.exe", ".bin") and stored_name("") == (
        "αρχείο",
        ".bin",
    )
    assert stored_name("invoice\u202efdp.exe") == ("invoice fdp.exe", ".bin")
    assert stored_name("Ισοζύγιο 2026-09.XLSX") == ("Ισοζύγιο 2026-09", ".xlsx")
    made = places(
        "h", "message", {"id": "1a2b3c4d-0000-0000-0000-000000000000", "created_at": "not a date"}, "9f" * 32
    )
    assert made == ("", "h/Μηνύματα/0000-00/0000-00-00 0000 1a2b3c4d.9f9f9f9f.json")


def test_hostile_names_from_the_server_stay_inside_the_archive(cast, office):
    made = []
    for number, name in enumerate(HOSTILE):
        document = stored(
            cast.A,
            f"SYNTHETIC-{number}.txt",
            f"SYNTHETIC file {number}".encode(),
            source="client",
            uploaded_by=cast.owner_a,
        )
        made.append(document.id)
        with tenant_context(cast.A.id):
            # as a hostile server would name it (the column takes 180 characters and no NUL)
            Document.objects.filter(id=document.id).update(name=name.replace("\x00", "")[:180])
    assert run(office) == DONE and held_on_disk(cast, office) == len(HOSTILE)
    assert sorted(path.name for path in office.tmp.iterdir()) == [
        "archive-key.json",
        "Αρχείο",
    ]  # nothing beside it
    names = sorted(copies(office))
    assert len(names) == 2 * len(HOSTILE) and all(
        name.startswith("094000001 - SYNTHETIC Alpha/Αρχεία/") for name in names
    )
    assert all(len(name) <= MOST_RELATIVE and len(name.split("/")) == 4 for name in names)
    assert not [name for name in names if name.endswith((".exe", ".bat", ".html", ".docm"))]
    assert run(office, "verify", key=False) == DONE


def test_a_copy_is_never_replaced_or_deleted(cast, office):
    send(cast, "owner_a", "SYNTHETIC question")
    assert run(office) == DONE  # the client's folder exists and is the archive's own
    document = stored(cast.A, "SYNTHETIC-invoice.txt", source="client", uploaded_by=cast.owner_a)
    with tenant_context(cast.A.id):
        from apps.relay.services import envelope

        raw, digest = envelope("file", Document.objects.get(id=document.id))
    content, _envelope = places("094000001 - SYNTHETIC Alpha", "file", json.loads(raw), digest)
    squatter = office.root / content  # something already sits under the very name the copy would take
    squatter.parent.mkdir(parents=True)
    squatter.write_bytes(b"SYNTHETIC something the office put here")
    assert run(office) == DONE and held_on_disk(cast, office) == 2
    assert squatter.read_bytes() == b"SYNTHETIC something the office put here"
    stem, dot, ending = content.rpartition(".")
    assert copies(office)[f"{stem} (2){dot}{ending}"] == b"synthetic text"
    kept = copies(office)
    for path in office.root.rglob(
        "*"
    ):  # what the tool wrote is read-only: an editor cannot save over it by mistake
        if (
            path.is_file()
            and path != squatter
            and path.name not in (office_archive.INDEX, office_archive.LOCK)
        ):
            assert not path.stat().st_mode & stat.S_IWRITE, path.name
    assert run(office) == DONE and run(office, "verify", key=False) == DONE and copies(office) == kept


def test_a_folder_of_the_archive_that_leads_elsewhere_is_refused(cast, office):
    send(cast, "owner_a", "SYNTHETIC question")
    assert run(office) == DONE
    home, outside = office.root / "094000001 - SYNTHETIC Alpha", office.tmp / "elsewhere"
    outside.mkdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(home / "Αρχεία"))
    else:
        os.symlink(outside, home / "Αρχεία", target_is_directory=True)
    document = stored(cast.A, "SYNTHETIC-invoice.txt", source="client", uploaded_by=cast.owner_a)
    assert run(office) == REFUSED and "οδηγεί έξω" in office.said[-1]
    assert list(outside.iterdir()) == [] and ("file", str(document.id)) not in deliveries(cast)


def test_a_path_of_the_index_that_leads_out_of_the_archive_is_never_read(cast, office):
    """The index is a file on the office's disk like any other: a path in it that names a way out is not followed,
    even to the right bytes."""
    client_items(cast)
    assert run(office) == DONE
    row = index_rows(office)[0]
    (office.tmp / "elsewhere.json").write_bytes((office.root / row["envelope_path"]).read_bytes())
    db = sqlite3.connect(office.root / office_archive.INDEX)
    db.execute("UPDATE items SET envelope_path='../elsewhere.json' WHERE id=?", (row["id"],))
    db.commit()
    db.close()
    assert run(office, "verify", key=False) == DAMAGED and "ΛΕΙΠΕΙ: ../elsewhere.json" in office.said
    for path in ("../x", "a/../x", "/x", "a//x", "C:/x", "a/./x", "a\\x", ""):
        with pytest.raises(office_archive.Refused):
            office_archive._full(str(office.root), path)


# ARCHIVE-06: verify is loud; the key goes only where it was told and is never shown --------------------------------


def test_verify_names_every_missing_or_altered_copy_and_changes_nothing(cast, office):
    client_items(cast)
    assert run(office) == DONE and run(office, "verify", key=False) == DONE
    assert office.said[-1] == "Έλεγχος αρχείου: 5 αντίγραφα διαβάστηκαν, 0 λείπουν, 0 αλλαγμένα"
    by_kind = {
        row["kind"] + ("-voice" if "voice-note" in row["content_path"] else ""): row
        for row in index_rows(office)
    }
    lost, altered = by_kind["message"]["envelope_path"], by_kind["file"]["content_path"]
    resized = by_kind["file-voice"]["envelope_path"]
    writable(office.root / lost).unlink()
    writable(office.root / altered).write_bytes(b"SYNTHETIC text")  # the same length, one letter's case
    writable(office.root / resized).write_bytes(copies(office)[resized] + b" ")
    after = copies(office)
    office.said.clear()
    assert run(office, "verify", key=False) == DAMAGED
    assert sorted(office.said[:3]) == sorted(
        [f"ΛΕΙΠΕΙ: {lost}", f"ΑΛΛΑΓΜΕΝΟ: {altered}", f"ΑΛΛΑΓΜΕΝΟ: {resized}"]
    )
    assert office.said[3] == "Έλεγχος αρχείου: 5 αντίγραφα διαβάστηκαν, 1 λείπουν, 2 αλλαγμένα"
    assert (
        office.said[4].startswith("ΠΡΟΣΟΧΗ: ΤΟ ΑΡΧΕΙΟ ΔΕΝ ΕΙΝΑΙ ΑΚΕΡΑΙΟ") and "RELAY_PURGE" in office.said[4]
    )
    assert copies(office) == after  # it repairs nothing and removes nothing
    assert run(office) == DONE and copies(office) == after  # nor does a run the server has nothing new for
    assert run(office, "verify", key=False) == DAMAGED
    (office.root / office_archive.INDEX).rename(office.root / "index.away")
    assert run(office, "verify", key=False) == DAMAGED and "δεν βρέθηκε ευρετήριο" in office.said[-1]
    (office.root / office_archive.INDEX).write_bytes(b"SYNTHETIC not a database at all, " * 40)
    assert (
        run(office, "verify", key=False) == DAMAGED
        and "ευρετήριο του αρχείου δεν διαβάζεται" in office.said[-1]
    )


def test_status_says_counts_only(cast, new_office):
    office = new_office
    items = client_items(cast)
    assert (
        run(office, "status") == WAITING
        and office.said[-1] == "Αντίγραφα στο αρχείο: 0 (δεν έχει γίνει ακόμη συγχρονισμός εδώ)"
    )
    assert run(office, "init", key=False) == DONE
    assert run(office) == DONE
    send(cast, "owner_a", "SYNTHETIC later question")
    office.said.clear()
    assert run(office, "status") == WAITING
    assert office.said[0].startswith("Αντίγραφα στο αρχείο: 3 (μηνύματα 1, σημειώσεις 0, αρχεία 2) · ")
    assert (
        office.said[1] == "Χωρίς επιβεβαίωση από τον διακομιστή: 0"
        and office.said[3] == "Περιμένουν στον διακομιστή: 1"
    )
    said = "\n".join(office.said)
    assert (
        "094000001" not in said
        and "SYNTHETIC" not in said
        and not [i for _k, i in items if str(i)[:8] in said]
    )
    office.said.clear()
    assert (
        run(office, "status", key=False) == DONE and len(office.said) == 3
    )  # without a key: the folder alone
    assert run(office) == DONE and run(office, "status") == DONE


def test_the_key_is_never_shown_and_goes_only_to_the_address_given(cast, office, capsys):
    client_items(cast)
    arguments = ["--root", str(office.root), "--key", str(office.key), "--hub", HUB]
    assert office_archive.main(["sync", *arguments], client=office.wire) == DONE  # printed for real this time
    assert office_archive.main(["status", *arguments], client=office.wire) == DONE
    assert office_archive.main(["verify", "--root", str(office.root)]) == DONE
    printed = capsys.readouterr()
    assert "Αρχείο γραφείου: 3 νέα αντίγραφα" in printed.out and office.token not in printed.out + printed.err
    assert office.wire.auth == {"Bearer " + office.token}
    assert office.token not in "".join(map(repr, copies(office).values()))
    assert office.token.encode() not in (office.root / office_archive.INDEX).read_bytes()
    real = office_archive.Hub(HUB, "synthetic-token")  # the client the tool makes for itself
    assert real.client.follow_redirects is False and real.client.trust_env is False
    assert "synthetic-token" not in repr(real)
    real.client.close()
    with pytest.raises(SystemExit):  # the key is not an argument
        office_archive.main(["sync", "--root", str(office.root), "--token", office.token, "--hub", HUB])
    capsys.readouterr()


def test_what_a_person_must_fix_ends_with_its_own_exit_code(cast, office, monkeypatch):
    client_items(cast)
    assert run(office, hub="http://archive.invalid:8443") == REFUSED and office.wire.calls == []  # not https
    assert run(office, hub="https://user:secret@archive.invalid") == REFUSED and office.wire.calls == []
    data = json.loads(office.key.read_text(encoding="utf-8"))
    for change in (
        {"scopes": ["publish:write"]},
        {"scopes": ["relay:archive", "publish:write"]},
        {"expires_at": (timezone.now() - timedelta(minutes=1)).isoformat()},
        {"token": ""},
    ):
        office.key.write_text(json.dumps({**data, **change}), encoding="utf-8")
        assert run(office) == REFUSED and office.wire.calls == [], change  # before any request leaves
    # Two and a half days, not three to the instant: a clock set back between here and the tool's own reading of the
    # time made it "3 ημέρες" once.
    office.key.write_text(
        json.dumps({**data, "expires_at": (timezone.now() + timedelta(days=2, hours=12)).isoformat()}),
        encoding="utf-8",
    )
    assert run(office) == DONE and any(
        line.startswith("ΠΡΟΣΟΧΗ: το κλειδί του αρχείου λήγει σε 2 ημέρες") for line in office.said
    )
    send(cast, "owner_a", "SYNTHETIC later question")
    office.wire.after = lambda method, path, answer: (
        setattr(answer, "status_code", 302),
        answer.headers.update(Location="https://elsewhere.invalid/"),
    )
    assert run(office) == REFUSED and "ανακατευθύνει" in office.said[-1] and len(deliveries(cast)) == 3
    office.wire.after = None
    office.wire.client = Client(REMOTE_ADDR="198.51.100.7")  # not the private network
    assert run(office) == REFUSED and "ιδιωτικό του δίκτυο" in office.said[-1]
    office.wire.client = Client(REMOTE_ADDR="127.0.0.1")
    ServiceCredential.objects.filter(id=data["id"]).update(revoked_at=timezone.now())
    assert run(office) == REFUSED and "το κλειδί δεν γίνεται δεκτό" in office.said[-1]
    assert len(deliveries(cast)) == 3 and office.token not in "\n".join(office.said)
    ServiceCredential.objects.filter(id=data["id"]).update(revoked_at=None, business_ids=[])
    assert run(office) == REFUSED and "κανένας πελάτης δεν απαντά" in office.said[-1]  # 404 for every client


def test_a_server_that_does_not_answer_is_tried_again_later(cast, office):
    client_items(cast)

    def down(method, path):
        raise httpx.ConnectError("SYNTHETIC: no route")

    office.wire.before = down
    assert (
        run(office) == UNREACHABLE
        and "ConnectError" in office.said[-1]
        and "SYNTHETIC" not in office.said[-1]
    )
    office.wire.before = None
    office.wire.after = lambda method, path, answer: setattr(answer, "status_code", 503)
    assert run(office) == UNREACHABLE and deliveries(cast) == {}
    office.wire.after = lambda method, path, answer: setattr(
        answer, "content", b"<html>SYNTHETIC sign-in page</html>"
    )
    assert run(office) == UNREACHABLE and deliveries(cast) == {} and copies(office) == {}
    office.wire.after = None
    assert run(office) == DONE


def test_rebuild_index_recovers_missing_or_corrupt_index_and_detects_tampering(cast, office):
    """Archive-index.sqlite3 can be rebuilt cleanly from the verified .json envelopes and files on disk."""
    items = client_items(cast)
    assert run(office, inventory=True) == DONE and len(index_rows(office)) == 3
    before = copies(office)

    # Healthy index is never overwritten without --force.
    assert (
        office_archive.main(["rebuild-index", "--root", str(office.root)], say=office.said.append) == REFUSED
    )
    assert "υπάρχει ήδη" in office.said[-1]

    # Lost index: rebuild reconstructs all 3 items (state='stored') and finds every copy the inventory names, verify
    # passes, and next sync re-confirms cleanly.
    (office.root / office_archive.INDEX).unlink()
    assert run(office, "verify", key=False) == DAMAGED
    assert run(office, "rebuild-index", key=False, inventory=True) == DONE
    rebuilt = index_rows(office)
    assert len(rebuilt) == 3 and {row["state"] for row in rebuilt} == {"stored"}
    assert {row["id"] for row in rebuilt} == {str(item_id) for _k, item_id in items}
    assert run(office, "verify", key=False) == DONE
    assert run(office) == DONE and {row["state"] for row in index_rows(office)} == {"acknowledged"}
    assert copies(office) == before

    # Corrupt index: preserved beside the new index (never deleted), rebuilt cleanly.
    (office.root / office_archive.INDEX).write_bytes(b"SYNTHETIC corrupt sqlite bytes" * 20)
    assert run(office, "rebuild-index", key=False, inventory=True) == DONE
    preserved = list(office.root.glob(f"{office_archive.INDEX}.before-rebuild-*"))
    assert len(preserved) == 1 and run(office, "verify", key=False) == DONE

    # Tampered file on disk: rebuild-index flags it loudly and returns DAMAGED, without masking damage from verify.
    file_row = next(row for row in index_rows(office) if row["kind"] == "file")
    writable(office.root / file_row["content_path"]).write_bytes(b"SYNTHETIC tampered content")
    office.said.clear()
    assert (
        office_archive.main(["rebuild-index", "--root", str(office.root), "--force"], say=office.said.append)
        == DAMAGED
    )
    assert any(line == f"ΑΛΛΑΓΜΕΝΟ: {file_row['content_path']}" for line in office.said)
    assert run(office, "verify", key=False) == DAMAGED


def test_a_run_over_copies_whose_index_was_lost_does_nothing_and_says_so(cast, office):
    """With the copies on disk and the index gone, the next sync opened a new
    index without a word; from then on verify and status were clean over the one new item, and the client's later
    copies went to a second folder. The purge of step 8.1 trusts that clean check."""
    client_items(cast)
    assert run(office, inventory=True) == DONE and len(index_rows(office)) == 3
    before = copies(office)
    (office.root / office_archive.INDEX).unlink()
    send(cast, "owner_a", "SYNTHETIC later question")
    office.said.clear()
    assert run(office) == DAMAGED
    assert "(archive-index.sqlite3) λείπει" in office.said[-1] and "rebuild-index" in office.said[-1]
    assert "δεν έγινε συγχρονισμός" in office.said[-1]
    assert not (office.root / office_archive.INDEX).exists() and copies(office) == before
    assert run(office, "status", key=False) == DAMAGED and "(archive-index.sqlite3) λείπει" in office.said[-1]
    assert run(office, "verify", key=False) == DAMAGED
    assert not (office.root / office_archive.INDEX).exists()  # none of the three made a new one
    # The way back: the index from the copies, compared with the inventory, then the run takes the later item into
    # the same client's folder.
    assert run(office, "rebuild-index", key=False, inventory=True) == DONE
    assert run(office) == DONE and len(index_rows(office)) == 4
    assert run(office, "verify", key=False) == DONE
    after = copies(office)
    assert {path.split("/")[0] for path in after} == {path.split("/")[0] for path in before}
    assert all(after[path] == raw for path, raw in before.items())


def test_rebuild_index_handles_archived_json_files_and_never_gives_false_all_clear(cast, office):
    """Archived .json payloads are not mistaken for envelopes; a missing envelope or missing content
    body never yields a clean verify after rebuild-index (whether an index existed before or not)."""
    stored(
        cast.A,
        "SYNTHETIC-report.json",
        b'{"ok": true, "rows": [1, 2, 3]}',
        source="client",
        uploaded_by=cast.owner_a,
    )
    assert run(office) == DONE and len(index_rows(office)) == 1
    assert run(office, "verify", key=False) == DONE

    # Forced rebuild on an intact archive containing a .json document succeeds cleanly.
    office.said.clear()
    assert (
        office_archive.main(["rebuild-index", "--root", str(office.root), "--force"], say=office.said.append)
        == DONE
    )
    assert run(office, "verify", key=False) == DONE and len(index_rows(office)) == 1

    # Case 1: missing envelope with an existing index -> rebuild --force detects missing indexed item, preserves
    # existing index, returns DAMAGED, and verify still reports DAMAGED (never a false all-clear on an empty index).
    row = index_rows(office)[0]
    env_file = office.root / row["envelope_path"]
    saved_env = env_file.read_bytes()
    writable(env_file).unlink()
    assert run(office, "verify", key=False) == DAMAGED
    office.said.clear()
    assert (
        office_archive.main(["rebuild-index", "--root", str(office.root), "--force"], say=office.said.append)
        == DAMAGED
    )
    assert any(line == f"ΛΕΙΠΕΙ: {row['envelope_path']}" for line in office.said)
    assert run(office, "verify", key=False) == DAMAGED and len(index_rows(office)) == 1

    # Restore envelope; now remove the file body and test both with an existing index and from a lost index.
    env_file.write_bytes(saved_env)
    content_file = office.root / row["content_path"]
    writable(content_file).unlink()
    assert (
        office_archive.main(["rebuild-index", "--root", str(office.root), "--force"], say=office.said.append)
        == DAMAGED
    )
    assert run(office, "verify", key=False) == DAMAGED
    (office.root / office_archive.INDEX).unlink()
    assert (
        office_archive.main(["rebuild-index", "--root", str(office.root)], say=office.said.append) == DAMAGED
    )
    assert run(office, "verify", key=False) == DAMAGED


# Repaired damage is read again, damage survives a forced rebuild, and a whole copy that went with
# the index is found by the inventory kept outside the archive folder ------------------------------------------------


def test_a_copy_written_down_as_damaged_is_clean_again_once_it_is_put_back(cast, office):
    """An envelope that could not be read while the index was rebuilt was reported by every later verify, also after
    the file was back: nothing read it again."""
    client_items(cast)
    assert run(office, inventory=True) == DONE
    row = next(row for row in index_rows(office) if row["kind"] == "message")
    envelope = office.root / row["envelope_path"]
    saved = envelope.read_bytes()
    writable(envelope).write_bytes(b"SYNTHETIC unreadable")
    (office.root / office_archive.INDEX).unlink()
    assert run(office, "rebuild-index", key=False, inventory=True) == DAMAGED
    assert len(index_rows(office)) == 2 and run(office, "verify", key=False) == DAMAGED
    envelope.write_bytes(saved)  # restored from the computer's backup, to the same path
    office.said.clear()
    assert run(office, "verify", key=False) == DONE, office.said
    assert f"ΑΠΟΚΑΤΑΣΤΑΘΗΚΕ: {row['envelope_path']}" in office.said
    assert len(index_rows(office)) == 3 and run(office, "verify", key=False) == DONE
    assert run(office) == DONE and {row["state"] for row in index_rows(office)} == {"acknowledged"}


def test_damage_written_down_is_not_dropped_by_a_forced_rebuild_when_the_copy_is_gone(cast, office):
    """A forced rebuild built a new index from what it found and dropped the note of the damaged copy: with that copy
    deleted meanwhile, verify was clean over one copy fewer."""
    client_items(cast)
    assert run(office, inventory=True) == DONE
    row = next(row for row in index_rows(office) if row["kind"] != "file")
    envelope = office.root / row["envelope_path"]
    writable(envelope).write_bytes(b"SYNTHETIC unreadable")
    (office.root / office_archive.INDEX).unlink()
    assert run(office, "rebuild-index", key=False, inventory=True) == DAMAGED
    envelope.unlink()  # the damaged file is cleared away instead of being restored
    office.said.clear()
    assert run(office, "rebuild-index", key=False, force=True) == DAMAGED
    assert f"ΛΕΙΠΕΙ: {row['envelope_path']}" in office.said
    assert run(office, "verify", key=False) == DAMAGED and len(index_rows(office)) == 2


def test_a_whole_copy_that_went_with_the_index_is_named_by_the_inventory(cast, office):
    client_items(cast)
    assert run(office, inventory=True) == DONE
    assert inventory_keys(office) == {office_archive._key(row) for row in index_rows(office)}
    row = next(row for row in index_rows(office) if row["kind"] == "file")
    paths = [office.root / row["envelope_path"], office.root / row["content_path"]]
    saved = [path.read_bytes() for path in paths]
    for path in paths:
        writable(path).unlink()
    (office.root / office_archive.INDEX).unlink()
    office.said.clear()
    assert run(office, "rebuild-index", key=False, inventory=True) == DAMAGED
    assert f"ΛΕΙΠΕΙ: {row['envelope_path']}" in office.said and len(index_rows(office)) == 2
    assert (
        run(office, "verify", key=False) == DAMAGED
    )  # also without the inventory: the rebuild wrote it down
    for path, raw in zip(paths, saved):
        path.write_bytes(raw)
    assert run(office, "verify", key=False, inventory=True) == DONE and len(index_rows(office)) == 3


def test_an_index_rebuilt_without_the_inventory_is_never_called_complete(cast, office):
    """The index lost together with one whole copy: the files that are left are all whole, and only a list kept
    elsewhere knows there was one more. Without it the result is unknown, never clean."""
    client_items(cast)
    assert run(office, inventory=True) == DONE
    row = next(row for row in index_rows(office) if row["kind"] == "message")
    saved = (office.root / row["envelope_path"]).read_bytes()
    writable(office.root / row["envelope_path"]).unlink()
    (office.root / office_archive.INDEX).unlink()
    office.said.clear()
    assert run(office, "rebuild-index", key=False) == DAMAGED
    assert office.said[-1] == office_archive.UNKNOWN_COMPLETENESS and len(index_rows(office)) == 2
    office.said.clear()
    assert (
        run(office, "verify", key=False) == DAMAGED and office.said[-1] == office_archive.UNKNOWN_COMPLETENESS
    )
    assert "0 λείπουν, 0 αλλαγμένα" in office.said[-2]  # every file that is left is whole: that was the trap
    # A forced rebuild without the inventory does not clear it either.
    assert run(office, "rebuild-index", key=False, force=True) == DAMAGED
    # With the inventory the missing copy has a name; once it is back the archive is complete and clean.
    office.said.clear()
    assert run(office, "verify", key=False, inventory=True) == DAMAGED
    assert f"ΛΕΙΠΕΙ: {row['envelope_path']}" in office.said
    (office.root / row["envelope_path"]).write_bytes(saved)
    assert run(office, "verify", key=False, inventory=True) == DONE
    assert run(office, "verify", key=False) == DONE and len(index_rows(office)) == 3


def test_the_inventory_is_filled_before_an_acknowledgement_and_stays_outside_the_archive(cast, office):
    client_items(cast)
    seen = []

    def before(method, path):
        if method == "POST" and path.endswith("/ack/"):
            seen.append(len(inventory_keys(office)))

    office.wire.before = before
    assert run(office, inventory=True) == DONE
    assert seen == [1, 2, 3]  # each copy was in the inventory when its acknowledgement left
    office.wire.before = None
    # An inventory given for the first time takes every copy the index already has.
    office.inventory.unlink()
    assert run(office, inventory=True) == DONE and len(inventory_keys(office)) == 3
    # Inside the archive folder it would be lost with it: refused before anything runs.
    inside = ["sync", "--root", str(office.root), "--key", str(office.key), "--hub", HUB]
    inside += ["--inventory", str(office.root / "inventory.jsonl")]
    office.said.clear()
    assert office_archive.main(inside, client=office.wire, say=office.said.append) == REFUSED
    assert "έξω από τον φάκελο" in office.said[-1] and not (office.root / "inventory.jsonl").exists()


# Only an inventory that was there before the loss can say nothing is missing ----


def lose_a_copy_and_the_index(cast, office):
    """Three copies stored and named by the inventory; then one whole copy goes together with the index."""
    client_items(cast)
    assert run(office, inventory=True) == DONE and len(inventory_keys(office)) == 3
    row = next(row for row in index_rows(office) if row["kind"] == "message")
    writable(office.root / row["envelope_path"]).unlink()
    (office.root / office_archive.INDEX).unlink()
    return row


def test_a_run_after_a_rebuild_without_the_inventory_does_not_make_a_new_inventory_of_what_was_left(
    cast, office
):
    """The index was rebuilt from the copies that were left, the inventory was gone too, and the next scheduled run
    wrote a new inventory from that index: the check after it compared the index with its own copy and was clean,
    one copy short."""
    lose_a_copy_and_the_index(cast, office)
    office.inventory.unlink()
    assert run(office, "rebuild-index", key=False) == DAMAGED and len(index_rows(office)) == 2
    office.said.clear()
    assert run(office, inventory=True) == DAMAGED
    assert office.said[-1] == office_archive.UNKNOWN_COMPLETENESS and not office.inventory.exists()
    assert run(office, "verify", key=False, inventory=True) == REFUSED
    acknowledged = deliveries(cast)
    send(cast, "owner_a", "SYNTHETIC later question")
    assert run(office, inventory=True) == DAMAGED and len(index_rows(office)) == 2
    assert not office.inventory.exists() and deliveries(cast) == acknowledged
    assert run(office, "verify", key=False) == DAMAGED
    assert run(office, "rebuild-index", key=False, force=True) == DAMAGED
    assert office.said[-1] == office_archive.UNKNOWN_COMPLETENESS


def test_total_archive_loss_keeps_new_arrivals_queued_until_recovery(cast, office):
    client_items(cast)
    assert run(office, inventory=True) == DONE
    prior = copies(office)
    assert len(inventory_keys(office)) == 3
    old_root, old_inventory = office.tmp / "saved-root", office.tmp / "saved-inventory"
    office.root.rename(old_root)
    office.inventory.rename(old_inventory)
    acknowledged = deliveries(cast)
    later = send(cast, "owner_a", "SYNTHETIC after recovery")
    # Same configured paths, with the hourly task first and again after an empty rebuild.
    assert run(office, inventory=True) == DAMAGED and not office.inventory.exists()
    assert run(office, "verify", key=False, inventory=True) == DAMAGED
    assert run(office, "rebuild-index", key=False) == DAMAGED
    assert run(office, inventory=True) == DAMAGED and deliveries(cast) == acknowledged
    assert not office.inventory.exists()
    assert run(office, "init", key=False, inventory=True) == REFUSED
    old_inventory.rename(office.inventory)
    assert run(office, "verify", key=False, inventory=True) == DAMAGED
    for relative, data in prior.items():
        target = office.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    assert run(office, "rebuild-index", key=False, inventory=True, force=True) == DONE
    assert run(office, "verify", key=False, inventory=True) == DONE
    assert run(office, inventory=True) == DONE
    assert len(inventory_keys(office)) == 4 and any(key[2] == str(later) for key in inventory_keys(office))
    assert run(office, "verify", key=False, inventory=True) == DONE


def test_first_archive_setup_preserves_existing_data_and_inventory(new_office):
    office = new_office
    office.inventory.parent.mkdir(parents=True)
    office.inventory.write_bytes(b"pre-existing inventory\n")
    assert run(office, "init", key=False, inventory=True) == REFUSED
    assert not (office.root / office_archive.INDEX).exists()
    assert office.inventory.read_bytes() == b"pre-existing inventory\n"
    office.inventory = office.tmp / "fresh-inventory"
    assert run(office, "init", key=False, inventory=True) == DONE
    assert office.inventory.read_bytes() == b""
    assert run(office, "verify", key=False, inventory=True) == DONE
    assert run(office, "init", key=False, inventory=True) == REFUSED


def test_a_blank_inventory_never_says_that_nothing_is_missing(cast, office):
    lose_a_copy_and_the_index(cast, office)
    office.inventory.write_bytes(b"")
    office.said.clear()
    assert run(office, "rebuild-index", key=False, inventory=True) == DAMAGED
    assert office.said[-1] == office_archive.UNKNOWN_COMPLETENESS and len(index_rows(office)) == 2
    assert run(office, "verify", key=False, inventory=True) == DAMAGED
    assert office.said[-1] == office_archive.UNKNOWN_COMPLETENESS
    assert (
        run(office, inventory=True) == DAMAGED and office.inventory.read_bytes() == b""
    )  # nor is it filled now
    assert run(office, "verify", key=False, inventory=True) == DAMAGED


@pytest.mark.parametrize("damage", ["garbage", "cut short", "blank line"])
def test_an_inventory_with_a_line_that_cannot_be_read_is_refused_not_read_around(cast, office, damage):
    """The inventory had lost the record of the very copy the archive had lost: the line was skipped, the rest
    matched the index, and the result was clean."""
    row = lose_a_copy_and_the_index(cast, office)
    lines = office.inventory.read_bytes().splitlines()
    at = next(i for i, line in enumerate(lines) if json.loads(line)["id"] == row["id"])
    lines[at] = {"garbage": b"\x00\x00 not a record", "cut short": lines[at][:40], "blank line": b""}[damage]
    if damage == "cut short":
        lines.append(lines.pop(at))  # as the last line, without its line end
    office.inventory.write_bytes(b"\n".join(lines) + (b"" if damage == "cut short" else b"\n"))
    office.said.clear()
    assert run(office, "rebuild-index", key=False, inventory=True) == REFUSED
    assert "γραμμή που δεν διαβάζεται" in office.said[-1]
    assert not (office.root / office_archive.INDEX).exists()
    # Without it the index is rebuilt as "unknown"; the check and a run over that index refuse the damaged
    # inventory too, and nothing more is acknowledged.
    assert run(office, "rebuild-index", key=False) == DAMAGED
    assert run(office, "verify", key=False, inventory=True) == REFUSED
    assert "γραμμή που δεν διαβάζεται" in office.said[-1]
    acknowledged = deliveries(cast)
    send(cast, "owner_a", "SYNTHETIC later question")
    assert run(office, inventory=True) == REFUSED and deliveries(cast) == acknowledged


def test_an_unfinished_last_line_is_written_again_from_an_index_that_was_never_lost(cast, office):
    """A run that stopped while it wrote the inventory: the index still names that copy, so the line is taken away
    and written again whole. Only the index decides this; over a rebuilt index the same line is a refusal (above)."""
    client_items(cast)
    assert run(office, inventory=True) == DONE
    whole = office.inventory.read_bytes()
    keys = inventory_keys(office)
    office.inventory.write_bytes(whole[:-30])  # the last record cut, no line end
    assert run(office, "verify", key=False, inventory=True) == REFUSED
    assert run(office, inventory=True) == DONE and inventory_keys(office) == keys
    assert office.inventory.read_bytes().endswith(b"\n")
    assert run(office, "verify", key=False, inventory=True) == DONE

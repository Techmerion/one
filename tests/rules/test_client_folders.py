"""OFFICEFOLDER-01..07: one folder for each client on the office's computer, «Φάκελος» and
«Τράπεζα» in it, and what the office drops there reaches that client's app on its own, through the same checks as any
publication. The script never deletes or rewrites a file of the office, sends a file once it stopped changing, sends it
again only when its bytes change, and says once why a file cannot go."""

import hashlib
import json
import os
import uuid
from urllib.parse import urlsplit
import httpx
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from core.tenancy import tenant_context
from core.validation import check_publication
from apps.accounts.models import ServiceCredential
from apps.publishing.models import Submission
from tests.support.content import Model, Reply, run_worker
from tests.support.world import random_ip
from tools import client_folders
from tools.client_folders import Held, Refused, describe, load_key, place, sweep

A = {"id": str(uuid.UUID(int=1)), "afm": "094000001", "name": "SYNTHETIC Πελάτης Α Ο.Ε."}
B = {"id": str(uuid.UUID(int=2)), "afm": "094000002", "name": "SYNTHETIC Πελάτης: Β/Γ"}
PDF = b"%PDF-1.7 SYNTHETIC report"


class Answer:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        return self.body


class Hub:
    """Stands in for the script's httpx.Client: keeps each post and answers in turn with `answers` (status, body), or
    raises one that is an exception; then a new submission each time."""

    def __init__(self, *answers):
        self.posts, self.answers = [], list(answers)

    def post(self, url, headers, data, files):
        name, raw, _mime = files["file"]
        self.posts.append(
            {
                "url": url,
                "auth": headers["Authorization"],
                "metadata": json.loads(data["metadata"]),
                "name": name,
                "raw": raw,
            }
        )
        answer = (
            self.answers.pop(0)
            if self.answers
            else (201, {"id": str(uuid.uuid4()), "status": "received", "created": True})
        )
        if isinstance(answer, Exception):
            raise answer
        return Answer(*answer)


def look(tmp_path, hub, now=1000.0, settle=0, clients=(A,)):
    return sweep(
        tmp_path / "Πελάτες",
        "https://portal.invalid",
        "synthetic-token",
        list(clients),
        tmp_path / "state",
        hub,
        now=now,
        settle=settle,
    )


def drop(tmp_path, name, raw=PDF, shelf="Φάκελος", client=A):
    folder = next((tmp_path / "Πελάτες").glob(client["afm"] + "*")) / shelf
    (folder / name).write_bytes(raw)
    return folder / name


# OFFICEFOLDER-01: the key names the clients, and each gets its folder ---------------------------------------------


def test_the_key_names_each_client_and_the_hub_for_the_office_folders(cast, tmp_path):
    out = tmp_path / "key.json"
    call_command(
        "issue_service_key",
        "--business",
        str(cast.A.id),
        "--business",
        str(cast.B.id),
        "--scope",
        "publish:write",
        "--scope",
        "publish:auto",
        "--out",
        str(out),
        "--label",
        "SYNTHETIC folders",
    )
    data, clients = load_key(out)
    assert [(c["id"], c["afm"], c["name"]) for c in clients] == [
        (str(b.id), b.afm, b.name) for b in (cast.A, cast.B)
    ]
    assert data["scopes"] == ["publish:auto", "publish:write"] and data["hub"].startswith("http")
    unknown = tmp_path / "unknown.json"
    before = ServiceCredential.objects.count()
    with pytest.raises(CommandError, match="Unknown business"):
        call_command(
            "issue_service_key",
            "--business",
            str(uuid.uuid4()),
            "--scope",
            "publish:write",
            "--out",
            str(unknown),
            "--label",
            "SYNTHETIC unknown",
        )
    assert not unknown.exists() and ServiceCredential.objects.count() == before
    (tmp_path / "old.json").write_text(
        json.dumps({"token": "synthetic", "business_ids": [A["id"]]}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="names no clients"):
        load_key(tmp_path / "old.json")  # a key from before the folders: a new one is needed


def test_each_client_gets_its_folder_with_two_shelves_found_again_by_its_afm(tmp_path):
    root = tmp_path / "Πελάτες"
    pairs, twins = place(root, [A, B])
    # Windows takes no ":" or "/" in a name, and no dot at its end
    assert sorted(p.name for p in root.iterdir()) == [
        "094000001 - SYNTHETIC Πελάτης Α Ο.Ε",
        "094000002 - SYNTHETIC Πελάτης Β Γ",
    ]
    assert all(sorted(p.name for p in home.iterdir()) == ["Τράπεζα", "Φάκελος"] for _client, home in pairs)
    (root / "094000001 - SYNTHETIC Πελάτης Α Ο.Ε").rename(root / "094000001 Α (το όνομα του γραφείου)")
    pairs, twins = place(root, [A, B])
    assert [home.name for _client, home in pairs][0] == "094000001 Α (το όνομα του γραφείου)" and twins == []
    assert len(list(root.iterdir())) == 2  # a renamed folder is not made again
    (root / "094000002 copy").mkdir()
    pairs, twins = place(root, [A, B])
    assert twins == [B] and [client for client, _home in pairs] == [A]


# OFFICEFOLDER-02: what goes carries the client's AFM and the period, as the hub checks them -----------------------


@pytest.mark.parametrize(
    "name,period,sent_as,title",
    [
        ("ΦΠΑ 2026-09.pdf", "2026-09", "094000001_ΦΠΑ 2026-09.pdf", "ΦΠΑ 2026-09"),
        ("094000001_Ισοζύγιο_2026-Q3.xlsx", "2026-Q3", "094000001_Ισοζύγιο_2026-Q3.xlsx", "Ισοζύγιο 2026-Q3"),
        ("Ισολογισμός 2025.pdf", "2025", "094000001_Ισολογισμός 2025.pdf", "Ισολογισμός 2025"),
        ("Κίνηση 15-09-2026.csv", "2026", "094000001_Κίνηση 15-09-2026.csv", "Κίνηση 15-09-2026"),
        ("Βεβαίωση οφειλής.pdf", "2024", "094000001_2024_Βεβαίωση οφειλής.pdf", "Βεβαίωση οφειλής"),
    ],
)
def test_what_goes_names_the_client_and_the_period_and_passes_the_hubs_name_checks(
    name, period, sent_as, title
):
    modified = 1717200000  # June 2024: the year a file without one in its name is for
    metadata, upload = describe(A, "report", name, "0" * 64, modified)
    assert (metadata["period"], upload, metadata["title"]) == (period, sent_as, title)
    assert set(metadata) == {
        "title",
        "period",
        "category",
        "afm",
        "sha256",
        "source_ref",
        "idempotency_key",
        "kind",
    }
    checks = check_publication(
        b"SYNTHETIC", upload, "", A["afm"], period, hashlib.sha256(b"SYNTHETIC").hexdigest()
    )
    assert not {"afm_missing", "afm_mismatch", "period_missing", "period_mismatch"} & set(checks.errors), (
        checks.errors
    )


def test_one_deliverable_for_each_name_and_shelf():
    def ref(category, name, digest="0" * 64):
        return describe(A, category, name, digest, 1717200000)[0]["source_ref"]

    assert ref("report", "Ισοζύγιο 2026-09.pdf") == ref(
        "report", "Ισοζύγιο 2026-09.pdf", "1" * 64
    )  # a new version
    assert ref("report", "Ισοζύγιο 2026-09.pdf") != ref("report", "Ισοζύγιο 2026-09.xlsx")
    assert ref("report", "Ισοζύγιο 2026-09.pdf") != ref("bank", "Ισοζύγιο 2026-09.pdf")
    with pytest.raises(Held, match="periods"):
        describe(A, "report", "ΦΠΑ 2026-08 και 2026-09.pdf", "0" * 64, 1717200000)
    long_name = "Α" * 200 + " 2026-09.pdf"
    upload = describe(A, "report", long_name, "0" * 64, 1717200000)[1]
    assert len(upload) == 160 and upload.startswith("094000001_2026-09_") and upload.endswith(".pdf")


# OFFICEFOLDER-03: once, after it settles, and again only with new bytes ------------------------------------------


def test_a_file_goes_once_it_stopped_changing_and_again_only_when_its_bytes_change(tmp_path):
    hub = Hub()
    look(tmp_path, hub)
    source = drop(tmp_path, "ΦΠΑ 2026-09.pdf")
    assert [e for e, *_ in look(tmp_path, hub, now=1000, settle=20)] == [
        "waiting"
    ]  # a copy may still be writing
    assert [e for e, *_ in look(tmp_path, hub, now=1010, settle=20)] == ["waiting"]
    assert [e for e, *_ in look(tmp_path, hub, now=1021, settle=20)] == ["sent"]
    assert look(tmp_path, hub, now=1100, settle=20) == [] and len(hub.posts) == 1
    sent = hub.posts[0]
    assert (
        sent["url"] == f"https://portal.invalid/b/{A['id']}/api/import/"
        and sent["auth"] == "Bearer synthetic-token"
    )
    assert (sent["raw"], sent["metadata"]["sha256"]) == (PDF, hashlib.sha256(PDF).hexdigest())
    assert (sent["metadata"]["category"], sent["metadata"]["kind"]) == ("report", "report")
    os.utime(source, ns=(1, 1))  # the same bytes, touched: read again, never sent again
    look(tmp_path, hub)
    assert len(hub.posts) == 1
    source.write_bytes(PDF + b" corrected")
    assert [e for e, *_ in look(tmp_path, hub)] == ["sent"]
    first, second = (post["metadata"] for post in hub.posts)
    assert (
        first["source_ref"] == second["source_ref"] and first["idempotency_key"] != second["idempotency_key"]
    )
    assert source.read_bytes() == PDF + b" corrected"  # never moved, renamed or rewritten


def test_a_bank_file_goes_as_a_bank_file(tmp_path):
    hub = Hub()
    look(tmp_path, hub)
    drop(tmp_path, "Βεβαίωση 2026-09.pdf", shelf="Τράπεζα")
    look(tmp_path, hub)
    assert [(p["metadata"]["category"], p["metadata"]["kind"]) for p in hub.posts] == [("bank", "bank")]


def test_a_renamed_or_copied_file_is_not_sent_again_and_a_removed_one_leaves_the_book(tmp_path):
    hub = Hub()
    look(tmp_path, hub)
    source = drop(tmp_path, "ΦΠΑ 2026-09.pdf")
    look(tmp_path, hub)
    source.rename(source.with_name("ΦΠΑ Σεπτεμβρίου 2026-09.pdf"))
    assert look(tmp_path, hub) == [
        ("same", f"{source.parent.parent.name}/Φάκελος/ΦΠΑ Σεπτεμβρίου 2026-09.pdf", "ΦΠΑ 2026-09.pdf")
    ]
    book = json.loads((tmp_path / "state" / "client_folders.json").read_text(encoding="utf-8"))
    assert list(book["sent"]) == [f"{A['id']}/report/ΦΠΑ Σεπτεμβρίου 2026-09.pdf"] and len(hub.posts) == 1


# OFFICEFOLDER-04: what cannot go is said once ---------------------------------------------------------------------


def test_what_cannot_go_is_said_once_and_looked_at_again_when_it_changes(tmp_path):
    hub = Hub()
    look(tmp_path, hub)
    for name in ("~$Ισοζύγιο.xlsx", ".hidden", "Ισοζύγιο.xlsx.tmp", "Thumbs.db", "desktop.ini"):
        drop(
            tmp_path, name, b"SYNTHETIC"
        )  # what Office, Explorer and a copy in progress leave: never looked at
    drop(tmp_path, "Φωνητικό.m4a", b"SYNTHETIC")
    program = drop(tmp_path, "setup.exe", b"SYNTHETIC")
    first = look(tmp_path, hub)
    assert sorted((event, where.rsplit("/", 1)[1], detail) for event, where, detail in first) == [
        ("held", "setup.exe", client_folders.HELD["type"]),
        ("held", "Φωνητικό.m4a", client_folders.HELD["audio"]),
    ]
    assert look(tmp_path, hub) == [] and hub.posts == []
    program.write_bytes(b"SYNTHETIC changed")
    assert [e for e, *_ in look(tmp_path, hub)] == ["held"]


def test_the_hubs_refusal_is_kept_with_its_reason(tmp_path):
    hub = Hub((409, {"error": "idempotency_conflict", "message": "idempotency_conflict"}))
    look(tmp_path, hub)
    drop(tmp_path, "ΦΠΑ 2026-09.pdf")
    assert [(e, d) for e, _w, d in look(tmp_path, hub)] == [
        ("held", client_folders.HELD["idempotency_conflict"])
    ]
    assert look(tmp_path, hub) == [] and len(hub.posts) == 1


# OFFICEFOLDER-05: a refused key stops everything; a busy hub only delays --------------------------------------------


def test_a_refused_key_stops_and_a_busy_or_unreachable_hub_only_delays(tmp_path):
    hub = Hub(
        (423, {"error": "read_only"}),
        httpx.ConnectError("synthetic"),
        (401, {"error": "service_auth_required"}),
    )
    look(tmp_path, hub)
    drop(tmp_path, "ΦΠΑ 2026-09.pdf")
    drop(tmp_path, "ΦΠΑ 2026-10.pdf", PDF + b" October")
    assert [(e, d) for e, _w, d in look(tmp_path, hub)] == [
        ("paused", "423")
    ]  # the client's rest waits with it
    assert look(tmp_path, hub) == [("later", "", "ConnectError")]
    with pytest.raises(Refused):
        look(tmp_path, hub)
    assert [e for e, *_ in look(tmp_path, hub)] == ["sent", "sent"] and len(hub.posts) == 5


def test_a_paused_client_waits_without_holding_back_the_others(tmp_path):
    """A read-only client's 423 stopped the whole look, so a client paused for good held back every other
    client's files. Its own files wait; the next client's go in the same look."""
    hub = Hub((423, {"error": "read_only"}))
    look(tmp_path, hub, clients=(A, B))
    drop(tmp_path, "ΦΠΑ 2026-09.pdf")
    drop(tmp_path, "ΦΠΑ 2026-10.pdf", PDF + b" October")
    drop(tmp_path, "ΦΠΑ 2026-09.pdf", PDF + b" B", client=B)
    assert [e for e, *_ in look(tmp_path, hub, clients=(A, B))] == ["paused", "sent"]
    assert [post["url"].split("/")[4] for post in hub.posts] == [A["id"], B["id"]]
    assert [e for e, *_ in look(tmp_path, hub, clients=(A, B))] == ["sent", "sent"]  # resumed: both of A's go


def test_the_hub_is_reached_over_https_only(tmp_path, monkeypatch):
    for hub in (
        "http://portal.invalid",
        "https://user:pass@portal.invalid",
        "https://portal.invalid/?x=1",
        "",
    ):
        with pytest.raises(ValueError):
            client_folders.origin(hub)
    assert client_folders.origin("http://localhost:8000/") == "http://localhost:8000"
    monkeypatch.setenv("TECHMERION_MODE", "production")
    with pytest.raises(ValueError, match="HTTPS"):
        client_folders.origin("http://localhost:8000")


# OFFICEFOLDER-06: what the office reads on its screen ---------------------------------------------------------------


def test_the_office_reads_what_went_and_a_refused_key_ends_the_run(tmp_path, monkeypatch, capsys):
    key = tmp_path / "key.json"
    key.write_text(
        json.dumps(
            {
                "token": "synthetic-token",
                "business_ids": [A["id"]],
                "businesses": [A],
                "expires_at": "2026-11-18T10:00:00+00:00",
                "scopes": ["publish:write"],
                "hub": "https://portal.invalid",
            }
        ),
        encoding="utf-8",
    )
    hub = Hub()
    hub.close = lambda: None
    monkeypatch.setattr(client_folders.httpx, "Client", lambda **options: hub)
    monkeypatch.setattr(client_folders, "SETTLE", 0)
    arguments = [
        "client_folders",
        "--key",
        str(key),
        "--root",
        str(tmp_path / "Πελάτες"),
        "--state",
        str(tmp_path / "state"),
        "--once",
    ]
    monkeypatch.setattr("sys.argv", arguments)
    assert client_folders.main() == 0
    drop(tmp_path, "ΦΠΑ 2026-09.pdf")
    assert client_folders.main() == 0
    shown = capsys.readouterr().out
    assert "1 πελάτες · το κλειδί λήγει 18/11/2026" in shown and "περιμένει έγκριση στις «Αναφορές»" in shown
    assert "Στάλθηκε: 094000001 - SYNTHETIC Πελάτης Α Ο.Ε/Φάκελος/ΦΠΑ 2026-09.pdf" in shown
    assert "synthetic-token" not in shown
    hub.answers.append((401, {"error": "service_auth_required"}))
    drop(tmp_path, "ΦΠΑ 2026-10.pdf", PDF + b" October")
    assert client_folders.main() == 2
    assert "Το κλειδί δεν γίνεται δεκτό (HTTP 401)" in capsys.readouterr().out


# OFFICEFOLDER-07: from the office's folder to the client's app, for real ---------------------------------------------


class Courier:
    """The script's httpx.Client, reaching the app through Django's test client."""

    def __init__(self):
        self.client = Client(REMOTE_ADDR=random_ip())

    def post(self, url, headers, data, files):
        name, raw, mime = files["file"]
        response = self.client.post(
            urlsplit(url).path,
            {**data, "file": SimpleUploadedFile(name, raw, content_type=mime)},
            headers={"authorization": headers["Authorization"]},
        )
        return Reply(response)


def test_a_file_dropped_in_a_clients_folder_reaches_the_clients_app(cast, jobs, monkeypatch, tmp_path):
    out = tmp_path / "key.json"
    call_command(
        "issue_service_key",
        "--business",
        str(cast.A.id),
        "--scope",
        "publish:write",
        "--scope",
        "publish:auto",
        "--out",
        str(out),
        "--label",
        "SYNTHETIC folders",
    )
    data, clients = load_key(out)
    root, state = tmp_path / "Πελάτες", tmp_path / "state"

    def run():
        return sweep(root, "https://portal.invalid", data["token"], clients, state, Courier(), settle=0)

    run()
    home = next(root.iterdir())
    (home / "Τράπεζα" / "Βεβαίωση 2026-09.txt").write_bytes(
        f"AFM {cast.A.afm} period 2026-09 SYNTHETIC".encode()
    )
    (home / "Φάκελος" / "Ισοζύγιο 2026-09.txt").write_bytes(
        f"AFM {cast.A.afm} period 2026-09 SYNTHETIC σύνολα".encode()
    )
    assert sorted(e for e, *_ in run()) == ["sent", "sent"]
    jobs.run()
    for _ in range(4):
        if not run_worker(cast.worker_token, cast.A, ["publication_check"], Model(), monkeypatch).found:
            break
    with tenant_context(cast.A.id):
        items = {
            s.deliverable.title: s
            for s in Submission.objects.select_related("deliverable", "document").filter(
                deliverable__source_ref__startswith="folder:"
            )
        }
    assert {title: s.status for title, s in items.items()} == {
        "Βεβαίωση 2026-09": "published",
        "Ισοζύγιο 2026-09": "published",
    }, {title: s.script_checks for title, s in items.items()}
    assert items["Βεβαίωση 2026-09"].document.kind == "bank"
    assert items["Βεβαίωση 2026-09"].document.name == f"{cast.A.afm}_Βεβαίωση 2026-09.txt"
    bank = cast.client("owner_a").get(cast.page(cast.A, "documents/bank/")).content.decode()
    folder = cast.client("owner_a").get(cast.page(cast.A, "documents/")).content.decode()
    assert "Βεβαίωση 2026-09" in bank and "Ισοζύγιο 2026-09" not in bank
    assert "Ισοζύγιο 2026-09" in folder and "Βεβαίωση 2026-09" not in folder
    assert run() == []  # sent once

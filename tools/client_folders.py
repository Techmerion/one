"""The office's folder for each client, on the office's own computer. A file the office drops in
a client's folder reaches that client's app through the same checks as every other publication: «Φάκελος» holds the
monthly deliverables, «Τράπεζα» what the client asked for the bank.

    python -m tools.client_folders --key <key file> --root <clients folder> --state <state folder> [--once]

The key file is the one `manage.py issue_service_key` writes. It names the clients the key serves, and their folders
are made from it as «<ΑΦΜ> - <Επωνυμία>»; a folder the office renamed is still found by its ΑΦΜ. With publish:auto a
file that passes the checks is published on its own; without it each one waits in «Αναφορές». A video or a
picture always waits for a person.

This script never deletes, moves or rewrites a file of the office. What it sent is written in the state folder: a file
goes once, and again only when its bytes change (then it is a new version of the same deliverable). A file goes only
once it has stayed the same for SETTLE seconds, so a copy still being written is never sent half-way.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID
from urllib.parse import urlsplit
import httpx
from core.validation import (
    ALLOWED,
    afm,
    _PERIOD_TOKEN as PERIOD,
    _YEAR as YEAR,
)  # the server's own reading of a name
from tools.watched_folder import keep, snapshot

SHELVES = {
    "Φάκελος": "report",
    "Τράπεζα": "bank",
}  # the folder, and the category the «Νέα αναφορά» form sends
SETTLE = 20
AUDIO = {"wav", "ogg", "webm", "mp3", "m4a"}
SKIP = re.compile(r"^(~\$|\.)|\.(tmp|part|partial|crdownload|download)$|^desktop\.ini$|^thumbs\.db$", re.I)
UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
BOOK = "client_folders.json"
HELD = {
    "audio": "τα φωνητικά στέλνονται από τη συνομιλία του πελάτη",
    "type": "αυτό το είδος αρχείου δεν ανεβαίνει (PDF, HTML, CSV, XLSX, DOCX, TXT, JSON, XML, MP4, PNG, JPG)",
    "size": "είναι πάνω από 64 MB",
    "periods": "το όνομα γράφει δύο περιόδους· αφήστε μία",
    "twins": "δύο φάκελοι έχουν τον ίδιο ΑΦΜ· αφήστε έναν",
    "not_served": "το κλειδί δεν εξυπηρετεί αυτόν τον πελάτη",
    # the hub's refusals of a file, as its error codes name them
    "idempotency_conflict": "το ίδιο αρχείο στάλθηκε ήδη με λίγο διαφορετικό όνομα",
    "business_identifier_mismatch": "ο ΑΦΜ του φακέλου δεν είναι αυτού του πελάτη",
    "file_type_or_size": "το αρχείο δεν διαβάζεται ως αυτό που λέει η κατάληξή του",
    "file_signature_mismatch": "το αρχείο δεν διαβάζεται ως αυτό που λέει η κατάληξή του",
    "too_large": "είναι πάνω από 64 MB",
    "413": "είναι πάνω από 64 MB",
}


class Held(Exception):
    """A file that cannot go as it is: said once, and looked at again when it changes."""


class Refused(Exception):
    """The hub refused the key itself (expired, revoked or without publish:write): nothing else can go."""


class Later(Exception):
    """The hub cannot take files now (busy or unreachable): the rest waits for the next look."""


class Paused(Later):
    """This client is paused (read-only): its files wait for the next look, the other clients' go now."""


def origin(hub):
    parsed = urlsplit(hub)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid hub origin")
    local = parsed.hostname in {"localhost", "127.0.0.1"} and os.getenv("TECHMERION_MODE") != "production"
    if parsed.scheme != "https" and not local:
        raise ValueError("HTTPS required")
    return hub.rstrip("/")


def load_key(path):
    """The key file and its clients. One written before the office's folders names no clients: refused with that."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not data.get("businesses"):
        raise ValueError("The key file names no clients: issue a new key")
    served = {str(UUID(b)) for b in data["business_ids"]}
    clients = [
        {"id": str(UUID(c["id"])), "afm": afm(str(c["afm"])), "name": str(c.get("name") or "")}
        for c in data["businesses"]
    ]
    if any(c["id"] not in served for c in clients):
        raise ValueError("The key file names a client the key does not serve")
    return data, clients


def folder_name(client):
    """«<ΑΦΜ> - <Επωνυμία>», without what Windows refuses in a name."""
    name = " ".join(UNSAFE.sub(" ", client["name"]).split()).rstrip(" .")[:80].rstrip(" .")
    return f"{client['afm']} - {name}" if name else client["afm"]


def place(root, clients):
    """Each client's folder with «Φάκελος» and «Τράπεζα» in it, made when missing. A folder is found by the ΑΦΜ its
    name starts with, so the office may rename it. Returns (client, folder) pairs, and the ΑΦΜ held for two folders."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    found = {}
    for entry in root.iterdir():
        match = re.match(r"(\d{9})(?!\d)", entry.name)
        if match and entry.is_dir() and not entry.is_symlink():
            found.setdefault(match.group(1), []).append(entry)
    pairs, twins = [], []
    for client in clients:
        homes = found.get(client["afm"], [])
        if len(homes) > 1:
            twins.append(client)
            continue
        home = homes[0] if homes else root / folder_name(client)
        for shelf in SHELVES:
            (home / shelf).mkdir(parents=True, exist_ok=True)
        pairs.append((client, home))
    return pairs, twins


def describe(client, category, filename, digest, modified):
    """What the «Νέα αναφορά» form sends for this file (core/views.py, _form_metadata), and the name it goes under.
    The period is the one the name gives (a month, a quarter or a year), else the year the file was last changed. One
    deliverable for each name: the same name with new bytes is its new version, and a PDF and an XLSX of one report
    are two files. The hub reads the client's ΑΦΜ and the period in the name, so either one missing goes in front: the
    office put the file in this client's folder. The client reads the title; the name is what a download is saved
    as."""
    stem, dot, ext = filename.rpartition(".")
    months, years = set(PERIOD.findall(stem)), set(YEAR.findall(stem))
    if len(months) > 1 or not months and len(years) > 1:
        raise Held("periods")
    when = next(iter(months or years), None) or str(time.localtime(modified).tm_year)
    own = re.compile(rf"(?<!\d){client['afm']}(?!\d)")
    title = " ".join(own.sub(" ", stem).replace("_", " ").split())[:220] or " ".join(stem.split())[:220]
    source_ref = f"folder:{category}:{when}:" + hashlib.sha256(filename.lower().encode()).hexdigest()[:16]
    metadata = {
        "title": title,
        "period": when,
        "category": category,
        "afm": client["afm"],
        "sha256": digest,
        "source_ref": source_ref,
        "idempotency_key": f"folder:{digest}:{source_ref}",
        "kind": category,
    }
    front = [client["afm"]] if not own.search(stem) else []
    front += [when] if not months and not years else []
    head = "_".join(front + [""])
    if len(head + stem + dot + ext) > 160:
        head = f"{client['afm']}_{when}_"  # the hub keeps 160 characters: a cut name says both
    return metadata, head + stem[: 160 - len(head) - len(dot + ext)] + dot + ext


def readable(source):
    kind = source.suffix.lower().lstrip(".")
    if kind in AUDIO:
        raise Held("audio")
    if kind not in ALLOWED:
        raise Held("type")
    try:
        return snapshot(source)
    except ValueError:
        raise Held("size") from None


def send(transport, base, token, client, name, raw, metadata):
    """One file to the hub. The hub's own refusal of the file is kept as its reason; one of the key stops everything;
    a hub that cannot take it now leaves it for the next look."""
    try:
        response = transport.post(
            f"{base}/b/{client['id']}/api/import/",
            headers={"Authorization": "Bearer " + token},
            data={"metadata": json.dumps(metadata, ensure_ascii=False)},
            files={"file": (name, raw, "application/octet-stream")},
        )
    except httpx.TransportError as exc:
        raise Later(type(exc).__name__) from None
    if response.status_code in (401, 403):
        raise Refused(response.status_code)
    if response.status_code == 404:
        raise Held("not_served")
    if response.status_code == 423:
        raise Paused(response.status_code)
    if response.status_code in (408, 429) or response.status_code >= 500:
        raise Later(response.status_code)
    try:
        answer = response.json()
    except ValueError:
        answer = {}
    if response.status_code >= 400:  # its reason as this script says it, else as the hub does
        code = str(answer.get("error") or response.status_code)
        raise Held(code if code in HELD else str(answer.get("message") or code))
    if not answer.get("id"):
        raise Later("receipt")
    return answer


def sweep(root, hub, token, clients, state_dir, client=None, now=None, settle=None):
    """One look at every client's folders. Returns what happened, as (event, where, detail): sent, again (the hub had
    it already), same (the bytes went under another name), held, waiting (still settling) and later (the hub cannot
    take files now: the rest goes on the next look)."""
    base = origin(hub)
    now = time.time() if now is None else now
    settle = SETTLE if settle is None else settle
    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    path = state / BOOK
    book = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    sent, seen, held = (book.setdefault(part, {}) for part in ("sent", "seen", "held"))
    pairs, twins = place(root, clients)
    said = set(book.get("twins", []))
    book["twins"] = sorted(client["afm"] for client in twins)
    events = [("held", client["afm"], HELD["twins"]) for client in twins if client["afm"] not in said]
    due, listed, visited = [], set(), set()
    for person, home in pairs:
        for shelf, category in SHELVES.items():
            prefix = f"{person['id']}/{category}/"
            try:
                entries = sorted((home / shelf).iterdir())
            except OSError:
                continue  # a folder away for now: its receipts stay
            listed.add(prefix)
            for source in entries:
                if SKIP.search(source.name) or source.is_symlink() or not source.is_file():
                    continue
                key = prefix + source.name
                visited.add(key)
                try:
                    status = source.stat()
                except OSError:
                    continue  # gone since the folder was read
                look = [status.st_size, status.st_mtime_ns]
                if sent.get(key, {}).get("look") == look or held.get(key, {}).get("look") == look:
                    continue
                if settle > 0 and seen.get(key, {}).get("look") != look:
                    seen[key] = {"look": look, "at": now}
                    events.append(("waiting", f"{home.name}/{shelf}/{source.name}", ""))
                    continue
                if settle > 0 and now - seen[key]["at"] < settle:
                    events.append(("waiting", f"{home.name}/{shelf}/{source.name}", ""))
                    continue
                due.append(
                    (
                        person,
                        category,
                        source,
                        key,
                        look,
                        status.st_mtime,
                        f"{home.name}/{shelf}/{source.name}",
                    )
                )
    transport = None
    paused = set()
    try:
        for person, category, source, key, look, modified, where in due:
            if person["id"] in paused:
                continue
            try:
                raw = readable(source)
                digest = hashlib.sha256(raw).hexdigest()
                if (
                    sent.get(key, {}).get("sha256") == digest
                ):  # touched, the same bytes: read once, never sent again
                    sent[key]["look"] = look
                    seen.pop(key, None)
                    continue
                twin = next(
                    (
                        other
                        for other, row in sent.items()
                        if other.startswith(key.rsplit("/", 1)[0] + "/")
                        and other != key
                        and row.get("sha256") == digest
                    ),
                    None,
                )
                if twin:  # renamed or copied: the same bytes went already
                    sent[key] = {**sent[twin], "look": look}
                    seen.pop(key, None)
                    events.append(("same", where, twin.rsplit("/", 1)[1]))
                    continue
                metadata, name = describe(person, category, source.name, digest, modified)
                if transport is None:
                    transport = (
                        httpx.Client(timeout=90, follow_redirects=False, trust_env=False)
                        if client is None
                        else client
                    )
                answer = send(transport, base, token, person, name, raw, metadata)
                sent[key] = {
                    "look": look,
                    "sha256": digest,
                    "submission": answer["id"],
                    "state": answer.get("status"),
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
                seen.pop(key, None)
                held.pop(key, None)
                events.append(("sent" if answer.get("created", True) else "again", where, ""))
            except Held as reason:
                held[key] = {"look": look, "reason": str(reason)}
                seen.pop(key, None)
                events.append(("held", where, HELD.get(str(reason), str(reason))))
            except Paused as why:
                paused.add(person["id"])
                events.append(("paused", where, str(why)))
            except Later as why:
                events.append(("later", "", str(why)))
                break
            except OSError:  # open in a program that locks it, or gone: looked at again next time
                events.append(("waiting", where, ""))
            finally:
                keep(path, book)
    finally:
        if transport is not None and client is None:
            transport.close()
    for part in (
        sent,
        seen,
        held,
    ):  # a file the office took away: its receipt goes, from a folder that was read only
        for key in [k for k in part if k.rsplit("/", 1)[0] + "/" in listed and k not in visited]:
            part.pop(key)
    keep(path, book)
    return events


SAID = {
    "sent": "Στάλθηκε",
    "again": "Είχε ήδη σταλεί",
    "same": "Δεν ξαναστέλνεται, είναι ίδιο με «{}»",
    "held": "Δεν στέλνεται: {}",
    "paused": "Ο πελάτης είναι σε παύση ({}): περιμένει, μαζί με τα υπόλοιπα αρχεία του",
}


def main():
    p = argparse.ArgumentParser(description="Στέλνει ό,τι μπαίνει στους φακέλους των πελατών.")
    p.add_argument("--key", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--hub", default=os.getenv("TECHMERION_HUB_URL", ""))
    p.add_argument("--once", action="store_true")
    args = p.parse_args()
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        data, clients = load_key(args.key)
        hub = args.hub or data.get("hub", "")
        origin(hub)
        until = datetime.fromisoformat(data["expires_at"])
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:  # the messages are this script's own: never the token
        print(f"Το κλειδί ή η διεύθυνση δεν γίνονται δεκτά ({type(exc).__name__}: {exc}).", flush=True)
        return 2
    auto = "publish:auto" in data.get("scopes", [])
    print(
        f"{len(clients)} πελάτες · το κλειδί λήγει {until.astimezone():%d/%m/%Y} · "
        + (
            "ό,τι περάσει τους ελέγχους δημοσιεύεται μόνο του"
            if auto
            else "κάθε αρχείο περιμένει έγκριση στις «Αναφορές»"
        ),
        flush=True,
    )
    last, rounds = None, 0
    while True:
        rounds += 1
        try:
            events = sweep(args.root, hub, data["token"], clients, args.state)
            problem = next(
                (
                    f"Ο διακομιστής δεν δέχεται αρχεία τώρα ({why}): ξαναδοκιμάζει."
                    for event, _where, why in events
                    if event == "later"
                ),
                None,
            )
        except Refused as code:
            print(f"Το κλειδί δεν γίνεται δεκτό (HTTP {code}): εκδώστε νέο με issue_service_key.", flush=True)
            return 2
        except Exception as exc:  # no token, no file content
            events, problem = [], f"Ο έλεγχος σταμάτησε ({type(exc).__name__}): ξαναδοκιμάζει."
        for event, where, detail in events:
            if event in SAID:
                print(f"{SAID[event].format(detail)}: {where}", flush=True)
        if problem and problem != last:
            print(problem, flush=True)
        last = problem
        waiting = any(event in ("waiting", "later", "paused") for event, _where, _detail in events)
        if args.once and (not waiting or rounds > 3):
            return 0
        time.sleep(SETTLE if args.once else 15)


if __name__ == "__main__":
    sys.exit(main())

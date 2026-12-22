# The office API and the agent connector

For the office's own automations and its agent.
Code: `core/office_api.py` (the API), `apps/businesses/assistant.py` (the assistant and its keys),
`tools/office_mcp.py` (the agent connector). Tests: `tests/rules/test_office_api.py`, `tests/rules/test_office_mcp.py`.

## The assistant and its keys

- Every call acts as the firm's assistant («Βοηθός γραφείου»), one member of staff made with the first key. It is
  given then every client the administrator making the key handles (all of them, while all staff handle all
  clients), and every new client after (`provision_business`), as any new member of staff is. An
  administrator can take a client from it or narrow its rights at a client on «Προσωπικό», as for anyone. It never
  signs in: it has no device, no activation link can be issued for it, it gets no notices, and it can never be made
  an administrator. Deactivating it stops every key; reinstating it revives the keys that have not expired or been
  revoked.
- A key is made by an administrator on «Ρυθμίσεις γραφείου» → «Κλειδιά για αυτοματισμούς και βοηθό»: a name, what it
  allows, 30, 90 or 365 days (default 30), and optionally the addresses it may be used from (up to 10 addresses or
  ranges, such as the office's own). A new key that allows `content:read` (the clients' messages and files) lasts 30
  days, unless it names the addresses it is used from, each range at most a /16 (IPv4) or a /48 (IPv6); then 90 or
  365 days are allowed too. Otherwise the page answers `key_too_broad` and says what to choose. Keys made before
  this rule work until they expire. The key (`tmk_` and 43 characters) is shown once; the server keeps only its
  hash. «Ανάκληση» waits for any already-admitted short write on that key to commit or roll back, then completes.
  After it completes, no write using that key can still commit. A write queued behind revocation is refused;
  each batch item is admitted separately, and storage/network work stays outside the key gate. Different keys
  do not share this lock. Reads retain their final revocation check before returning data.
- The first key takes a while for a large office: the assistant is given every client then (about 15 seconds for
  500 clients).

What a key may allow:

| Scope | Allows |
|---|---|
| `clients:read` | the client list and what waits at each client, with the titles and ids of the office's own files nobody there opened yet |
| `content:read` | the clients' messages and files (each read is in the client's audit trail) |
| `activity:read` | what happened at each client and its security changes (each read is in the client's audit trail); off on a new key unless the administrator ticks it |
| `numbers:write` | monthly income and expenses |
| `obligations:write` | deadlines and payments |
| `messages:write` | messages to clients |
| `files:write` | files to clients |
| `requests:write` | documents asked of clients, and closing the lines received |

A key allows only what its scopes name **and** what the assistant may do at that client: the same membership and
rights checks as the client's pages (`membership_for`), the client's read-only switch (423) and the download switch.

## Calls

Every call sends `Authorization: Bearer <key>`. Requests and answers are JSON (UTF-8) except a file upload
(multipart) and a file download (bytes). Clients are named by their ΑΦΜ (9 digits). Errors answer
`{"error": "<code>", "message": "<Greek text>"}`.

| Method and path | Scope | What it does |
|---|---|---|
| `GET /api/office/` | any | the key: name, scopes, networks, `expires_at`, the office |
| `GET /api/office/clients/` | `clients:read` | every client the assistant handles, in name order, with `attention`, `alerts`, `tasks`, `publications`, `deadlines` (`late`, `soon`, `office`), `requests` (`open`, `late`, `answered`), `people` (`activated`, `pending`, `lapsed`), `security_changes` and `unopened` (`count`, `days_left`, `until`) |
| `GET /api/office/clients/<ΑΦΜ>/` | `clients:read` | one client: `attention`, alerts (kind, since, about), tasks (titles only), open deadlines and payments (amount, the automation's `key`), documents asked for and not closed (`requests`, `request_counts`), reports waiting, people, `security_changes`, and the office's files nobody there opened yet (`unopened`, `unopened_count`) |
| `GET /api/office/clients/<ΑΦΜ>/messages/` | `content:read` | the messages, newest first, 50 at a time (`?before=<next>` for older); marks nothing read; each with who wrote it (`sender_id`), whom it answered (`recipient_id`) and the message it replies to (`reply_to`) |
| `GET /api/office/clients/<ΑΦΜ>/files/` | `content:read` | the files, newest first, 100 at a time; `?on=folder`, `bank`, `voice` or `sent` for one shelf; each with `sha256`, `available_until`, `gone`, `state` (as for a request line's files, below) and, for a report the office sent, `delivery` (the id its send answered: what the report's figures name) |
| `GET /api/office/clients/<ΑΦΜ>/files/<id>/` | `content:read` | one file's bytes, with `X-Techmerion-Sha256`; a web page (HTML) is refused (409), as in the app |
| `POST /api/office/clients/<ΑΦΜ>/files/` | `files:write` | a file for the client; a report may carry its period's figures in the same call (below) |
| `GET /api/office/clients/<ΑΦΜ>/activity/` | `activity:read` | what happened at the client in a period, newest first, 200 events of its audit trail at a time (below) |
| `GET /api/office/clients/<ΑΦΜ>/security/` | `activity:read` | the same, for security changes alone: devices, people, the office's access, the security settings |
| `POST /api/office/figures/` | `numbers:write` | months, or quarters, for many clients |
| `POST /api/office/figures/period/` | `numbers:write` | many clients' numbers by month or by quarter |
| `POST /api/office/obligations/` | `obligations:write` | deadlines and payments for many clients |
| `POST /api/office/messages/` | `messages:write` | messages to many clients |
| `GET /api/office/clients/<ΑΦΜ>/requests/?after=<id>` | `clients:read` | the documents asked for and not closed past the first 100, 100 at a time (`requests`, `next`) |
| `POST /api/office/requests/` | `requests:write` | documents asked of many clients |
| `POST /api/office/requests/close/` | `requests:write` | lines closed: the office has the document, or needs it no longer |

### Many clients in one call

The `POST` calls without a ΑΦΜ in the path take `{"items": [...]}`, 1 to 25 items, each with its `afm`. Each item
runs in its own client's transaction, in order; one that cannot be done changes nothing at its client and the others
go ahead. The answer is `{"done": n, "results": [{"afm": ..., "ok": true, ...} or {"afm": ..., "ok": false, "error":
..., "message": ...}]}`, with 200 when every item was done and 207 when any was not. More than 25 items answer 413:
send them in groups (the connector does).

Every deadline, payment, message, file and document request carries `key`, the automation's own stable name for it
(up to 80 characters, e.g. `vat-2026-10-<ΑΦΜ>`). Sent again with the same key, it is not sent twice: the first one is
answered (`"created": false`). A key names one thing: a deadline or payment sent under a key that already names
another one at that client (another day, title, kind, amount or code) answers 409 `key_reused` and saves nothing, as
does a document request with other documents, another date or other reminder days under a used key, and as a
message with other words under a used key answers `message_idempotency_conflict`; the connector refuses two items of
one client with the same key before sending anything. A document request's key may not start with `form:`, the app's own forms' names
(`key_reserved`). Months need no key: the same figures again answer `"unchanged"`. Nor does closing a line: closed
already, it stays closed.

### Examples (inert: replace the placeholders)

```
POST /api/office/figures/
Authorization: Bearer <key>
Content-Type: application/json

{"items": [{"afm": "<ΑΦΜ>", "months": [{"month": "2026-09", "income": "1234.56", "expenses": "789.00",
  "as_of": "2026-09-30"}]}]}
```

1 to 36 months per client, amounts in euro without VAT. A month the office typed by hand or marked final is kept
(`"kept"`), the same figures again are `"unchanged"`, figures with an earlier `as_of` than the month's are `"older"`
and change nothing, otherwise `"saved"`. Send `as_of`, the last day the figures cover: a day inside the month and not after
today (`invalid_as_of`), the month's last day or today without it. Without it, or with the same day, a retry of earlier
figures cannot be told from a correction and is saved; the next daily run puts them right. The client's page shows «Ενημέρωση … · με
στοιχεία από το myDATA».

Each period of a client goes once in a call: the same client and period twice, in one item or in
two, answers `duplicate_period` for every item that shares it, and none of them is written. Of two amounts sent for
one quarter in two items both had been answered saved, and the second stayed. A period may carry `report`, the
SHA-256 of the report file its figures were read from (64 hexadecimal digits, else `invalid_report`), a file already
sent to that client for that period (`report_not_found`, 409, otherwise: send the file first), and with it
`delivery`, the id that file's send answered (`id`; also `delivery` on the file in the files list; not an id:
`invalid_delivery`). Such figures belong to that one delivery of the report and follow it (figures
found by the file's SHA-256 alone would be saved for a report already replaced, after a second
copy of its file was refused as a duplicate, and for a report whose checks had stopped it):

- while the report waits for its checks, or for a person of the office, the figures are kept with it and answer
  `"pending"`: they show on the client's first page when the report is published, never before, and never if it
  is not;
- of a report the checks stopped or the virus check refused they answer `"rejected"`; of one the office
  withdrew, `"withdrawn"`; once a later report of the same deliverable was published in its place,
  `"superseded"`, however late they arrive and whatever became of another copy of the same file. None of these
  is saved;
- a report has one set of figures: different figures for the same report answer `report_figures_differ` (409)
  and change nothing. Corrected figures come with a corrected report file;
- the period records which delivery supplied its figures, and those of an earlier delivery never replace those
  of a later one. A period the office typed or marked final stays the office's (`"kept"`), also when the report
  is published.

Without `delivery`, the figures go to the client's published report with that file and period, else to the one
still in its checks. Figures without `report` are ordered by `as_of`, as before.

**A report and its figures in one call.** The files call (below) takes the period's
figures as `figures` in its `metadata` and keeps the file and the figures in one step. Send them so. In two
calls, a connection that dropped between the file and its figures left a corrected report published without its
figures, and the client read the replaced report's amounts beside it until the office sent again. The server no longer shows that either:

- figures that came with a report leave the client's first page when another report of the same deliverable and
  period is published without figures of its own. The office's people are told on the new report; its figures,
  sent then, are saved as usual;
- they leave when the office withdraws the report they came with;
- a period the office typed or marked final stays, as everywhere. Where a report's own figures, answered
  `pending` at the send, meet such a period at publication and say otherwise, the office's stay and the office's
  people are told on that report (the same send again then answers `kept`);
- the client's record keeps `figures.removed` with the period, the delivery and the reason (`report_replaced` or
  `report_withdrawn`), never an amount.

A client the office set to quarters (its page, «Νούμερα ανά: Τρίμηνο»; `figures_period` in the client's status) takes
quarters, `{"quarter": "2026-Q3", …}`, and refuses months (`figures_by_quarter`); a monthly client refuses quarters
(`figures_by_month`). Each period may carry `vat`, its VAT in euro, positive to pay and negative a credit: the client
reads it «προσωρινό» until the office closes the period. Each may also carry `income_vat` and `expenses_vat`, the VAT
of that period's income and of its expenses: the client's first page shows them under the income
and the expenses, as the office's quarterly report does, and leaves a line out when its amount was not sent. Income is optional: leave it out while it is not confirmed
(myDATA's income and transmitted documents disagree) and the client sees the period's expenses and VAT, its income as
«Σε έλεγχο», and the year so far without that period, named.

```
POST /api/office/figures/period/

{"items": [{"afm": "<ΑΦΜ>", "figures_period": "quarter"}]}
```

Sets each client as «Νούμερα ανά» on its page does: `month` or `quarter`
(`invalid_figures_period` otherwise). The periods already there stay; the client sees those of the kind set, and
`figures/` takes only that kind from then on. A client already set so answers `"changed": false`; a change is in the
client's record (`settings.figures_period`).

```
POST /api/office/obligations/

{"items": [
  {"afm": "<ΑΦΜ>", "key": "vat-2026-10-<ΑΦΜ>", "category": "vat", "amount": "412.30",
   "code": "<RF code>", "due_date": "2026-10-31"},
  {"afm": "<ΑΦΜ>", "key": "docs-2026-10-<ΑΦΜ>", "title": "Τιμολόγια Οκτωβρίου",
   "action_text": "Ανεβάστε τα τιμολόγια του Οκτωβρίου.", "due_date": "2026-11-05", "reminders": [7, 2]}]}
```

A payment names `category` (`vat`, `fmy`, `efka`, `income_tax`, `enfia`, `other`), `amount` and its RF `code` (the
check digits are verified); ΦΜΥ and ΕΦΚΑ need the payroll right at the client. An `amount` or a `code` without
`category` is refused (`payment_category_required`), never saved as a plain deadline. A deadline names `title` and
`action_text`. `due_date` is the end of that day, Greek time (or `due_at`, a moment with its time zone), in the years
2000 to 2100 (else `invalid_due_date`); one already past is refused as `due_in_past`, today's still taken. `reminders`
are days before the deadline (up to 8, each 0 to 90; 0 is the day itself); without it, the office's own days from
«Ρυθμίσεις γραφείου» (default 14, 7 and 2). The client's people are told at once.

In `GET /api/office/clients/<ΑΦΜ>/`, each deadline or payment not finished has `status`: `open`, `received` (the
client pressed «Πλήρωσα» or «Έστειλα όσα ζητήθηκαν»: the office's to settle) or `proof` («Πλήρωσα» stands, the client reads
what evidence is asked with no amount, code or reminder to pay, and «Έστειλα το αποδεικτικό» makes it `received`
again). `deadline_counts` does not count a payment while it is `proof`.

```
POST /api/office/requests/

{"items": [
  {"afm": "<ΑΦΜ>", "key": "bank-2026-09-<ΑΦΜ>",
   "lines": ["Κίνηση λογαριασμού Eurobank, Σεπτέμβριος 2026",
             {"title": "Τιμολόγια αγορών", "period": "2026-Q3", "note": "Όλα του τριμήνου"}],
   "due_date": "2026-10-31", "reminders": [7, 2]}]}
```

Documents asked of each client («Έγγραφα που ζητήσαμε»), as the client's page asks for them; the assistant needs
the tasks right there. 1 to 30 lines per client: a title (up to 180 characters), or {"title", "period", "note"}; a
period is a month (2026-09), a quarter (2026-Q3) or a year (2026), a note up to 500 characters. `due_date` (the end of
that day, Greek time) or `due_at`, and `reminders`, are optional; without a date there are no reminders. The date
follows the deadlines' rules (years 2000 to 2100, else `invalid_due_date`), and one already past is refused as
`due_date_passed`. `key` is required: sent again, the first request is answered (`"created": false`) and nobody is
told twice. Each result carries the request's `id` and its `lines` (ids), in order. The client's people with the
tasks right are told once per request. The client's answers to a request made through the API tell nobody at the
office: they are read here.

```
POST /api/office/requests/close/

{"items": [{"afm": "<ΑΦΜ>", "line": "<line id>", "revision": 0, "action": "close"}]}
```

Closes each line (`{"line", "status": "closed", "closed_as"}`). `action` says which close it is:

- `"close"`, the default: the office has the client's answer. The files sent are then held as received
  (`closed_as` `"received"`), or the office has read «Δεν υπάρχει» (`"missing"`). Refused with
  `request_checking` (409) while one of the line's files is still being checked for viruses (read the line again
  later), and with `nothing_received` (409) on a line the client has not answered, or answered only with files
  none of which passed the virus check (the office has nothing to receive: within the hour the sweep returns
  such a line to the client, as a refusal does when a check ends);
- `"drop"`: the office needs the document no longer. The line closes and nothing is received (`"dropped"`),
  whatever was sent; the office's page reads «Δεν χρειάζεται πια», and the line leaves the client's page, as
  any closed line does.

Another `action` answers `invalid_action`. Closed already, a line stays closed as it was; a line not at that
client answers `line_not_found`. A person opens a line again from the client's page («Άνοιγμα ξανά»): a new
round, in which only what the client sends from then on answers the line (what was sent before is its history,
`earlier_files` below). `revision` is the line's, from the lines below, and is required: a close sent after a
person opened the line again, after the client answered it again (another file, or «Δεν υπάρχει»), or after the
virus check of one of its files ended, answers `request_changed` and closes nothing: read the line again, with
what it holds now, and close it with its new revision. A close without it answers `revision_required` (a line
closed already stays closed without it).

In `GET /api/office/clients/<ΑΦΜ>/`, `requests` lists the first 100 lines not closed, oldest request first: `id`,
`request`, `key`, `title`, `period`, `note` (the office's own), `status` (`open`, `sent`, `missing`), `revision`
(raised by each answer of the client's, each close and opening again, and by the end of the virus check of each of
its files),
`due_at`,
`late`, `asked_at`, `answered_at` and `files`, the files still on the server, each `{"id", "state"}`: `clean`
downloads with `GET /api/office/clients/<ΑΦΜ>/files/<id>/` and `content:read`, `quarantined` waits for the virus
check, `rejected` never opens, and `scan_stopped` never opens either (the check stopped for good: ask the client for
a new copy), and `earlier_files`, in the same form: the files sent before a person last opened the line again,
its history and never an answer to what is asked now. A line whose files of this round were all refused or
stopped is not answered: it returns to `open` (the client's
people are told and reminded while the request's date is ahead; after it the office is told), or to `missing` where
the client had said «Δεν υπάρχει» before. The client's own words with «Δεν υπάρχει» are not given: they are read on
the client's page. With more
than 100, `requests_next` names the last line given: `GET /api/office/clients/<ΑΦΜ>/requests/?after=<it>` gives the
next 100 the same way, with `next` for the page after, null at the end.
`request_counts` (and `requests` in `GET /api/office/clients/`) counts each line once: `open`, waiting for the client
within its date or with none; `late`, waiting past it; `answered`, sent or «Δεν υπάρχει», for the office to close.
A line answered only with files the virus check has not finished (`sent`, its files `quarantined`) is counted in none
of the three until the check ends. Lines answered or late make `attention` true.

```
POST /api/office/messages/

{"items": [{"afm": "<ΑΦΜ>", "key": "reminder-2026-10-<ΑΦΜ>", "body": "Καλημέρα, ..."}]}
```

The client's people are told, as for «Αποστολή σε πελάτες». The client sees «Το γραφείο · αυτόματο μήνυμα»; the
office's people see «Βοηθός γραφείου».

A file is `multipart/form-data` with `file` and `metadata`, a JSON object: `title`, `period` (`2026-09`), `sha256` of
the file, `key`; optional `category` (`bank` for the client's bank folder, `payroll` for payroll files), `kind`,
`source_ref`, `figures`. `source_ref` names the deliverable: a later file under the same `source_ref` takes the
place of the one before it as the client's report, so give each period's report its own (left out, every `key` is
a deliverable of its own). `figures`, for a report (never a bank or payroll file) and a key that also has
`numbers:write`, is the period's amounts as one period of `figures/` takes them (`income`, `expenses`, `vat`,
`income_vat`, `expenses_vat`, `as_of`; a `month` or `quarter` in it must be the file's `period`). They are kept
with this delivery in the same step, and the answer carries `figures`: the word `figures/` answers for figures
sent with `report` and `delivery` (`"pending"` right after a send, later `"unchanged"`, `"saved"`, `"kept"`,
`"superseded"`, `"withdrawn"`, `"rejected"`), or `{"error", "message"}` when they cannot be taken: the codes of
`figures/` (`figures_by_month`, `invalid_amount`, `report_figures_differ` and the rest), `invalid_figures` (not
an object), `figures_of_another_period`, `figures_need_a_report`, and `office_key_scope` for a key without
`numbers:write`. The file is kept all the same, as when its figures were refused in a call of their own; the same
call again with figures the server takes completes it. An older server ignores `figures` and
answers none: send them to `figures/` then, as the connector does.
The checks of «Νέα αναφορά» apply (the client's ΑΦΜ and the period, in the file's name or inside it; the scanner);
what passes is published at once, a file the checks stop, a video or a picture waits for a person. Where the
installation runs no AI check (`AI_KINDS=none`), every file waits for a person, and the answer says so with
`needs_person: true`. The client is told
and has it 30 days. Up to 64 MB. To send a file again after its 30 days (the client asked for it), give it a new key:
the same key is answered with the first delivery (its `id` is what the report's figures name as `delivery`), with
its `status` as it stands now: `published`, `superseded` once
a later report of the same deliverable replaced it, or `withdrawn` (it had answered
`published` whatever happened after). `gone: true` beside it says the key is no way to its report any more, and
a new key sends the file again: its file left the server after its 30 days, the office withdrew it, or the
report that replaced it was itself withdrawn and the client reads no report of that deliverable. While a
report of the deliverable stands, a replaced one answers `superseded` with `gone: false` and nothing is sent twice.

### Security changes

`security_changes` is how many changes to who opens the client it had in the last 7 days: a person added, a device
activated or replacing lost ones, rights changed, a device locked, a person removed, and
the office giving a member of its staff or its assistant access there, changing what they see or taking it away. The
client's owner (and the person concerned, when one of the client's people) was told of each; the office is not sent
notices. The office's people's devices (activated, replaced, or locked by the office), and deactivating
or reinstating a member of staff, are not counted. The number only: what each change was is read with
`GET /api/office/clients/<ΑΦΜ>/security/` (`activity:read`). In the list it is counted with the client's other
numbers (after each change, and on each sweep pass for the 7-day window); in one client's detail it is counted at the
call.

### Files nobody at the client opened

The office's files still on the server in a client's «Από το γραφείο» and bank folder that nobody at the client has
viewed, read or downloaded yet (alone or in a ZIP of the folder); the office's people and the assistant opening one
never count. The assistant sees those it may open there, as the client's folders show them. Nothing is sent to the
client. They come with `clients:read`: the office's own titles and ids, no contents; reading or downloading one is
`content:read` (`GET /api/office/clients/<ΑΦΜ>/files/<id>/`), in the client's audit trail as always.

- In `GET /api/office/clients/`, each client has `"unopened": {"count": 3, "days_left": 4, "until": "<ISO time>"}`:
  how many, and when the first of them leaves (`days_left` and `until` are null when `count` is 0). Counted with the
  client's other numbers, again at once when one of the client's people opens such a file (should that count fail,
  the next sweep pass counts it, within minutes). When `days_left` is 5 or fewer, the client's `attention` is true.
- In `GET /api/office/clients/<ΑΦΜ>/`, `unopened` lists them, soonest to leave first, at most 100
  (`unopened_count` says how many in all), each with `id`, `title`, `shelf` (`folder` or `bank`), `period` (or
  null), `published_at`, `available_until` and `days_left` (0 on the day it leaves). Counted at the call; `attention`
  is true when the first of them has 5 days left or fewer.

### A client's activity

`GET /api/office/clients/<ΑΦΜ>/activity/?since=<from>&until=<to>` gives what «Εξαγωγή δραστηριότητας» gives the
office's administrators, as JSON. `since` and `until` are days (`2026-07-01`, Greek time; `until` takes its day
whole) or moments with their time zone (`2026-07-01T09:00:00+03:00`). Without them: the last 90 days up to now. At
most a year (a day to the same day a year later, both whole, counted in days); `since` must come before `until`.

```
GET /api/office/clients/<ΑΦΜ>/activity/?since=2026-07-01&until=2026-09-30
Authorization: Bearer <key>

{"afm": "<ΑΦΜ>", "since": "2026-07-01T00:00:00+03:00", "until": "2026-10-01T00:00:00+03:00",
 "events": [{"at": "2026-09-29T10:12:03+03:00", "who": "Γραφείο · <email>", "event": "publication.published",
             "action": "Δημοσίευση", "what": "<report title>", "device": null},
            {"at": "2026-09-28T18:40:11+03:00", "who": "<email>", "event": "device.activated",
             "action": "Ενεργοποίηση συσκευής", "what": "<email>", "device": "<the device's name>"}],
 "next": "<number>"}
```

- Newest first, 200 events of the client's audit trail a call. For older ones, send `next` back as `?before=<next>`
  with the same period; `next` is null at the end. A page may hold fewer lines than 200: lines the assistant's rights
  at the client would hide are left out, as on the office's pages (an approval the client's people asked of each
  other among them). It may hold more: a ZIP of chosen files (`bank_pack.downloaded`) is a line for each file.
- `who` is the person's email, «Γραφείο · …» for the office's people, «Βοηθός γραφείου» for the office's agent,
  «Αυτόματη απάντηση από AI» for the AI's automatic replies (`draft.sent`) and «Φωνή από AI» for the spoken copy of
  a reply (`voice_reply.sent`).
- `at` is the time the audit chain vouches for, in Greek time with its offset. `event` is the audit event's name,
  `action` its Greek label, `what` the file or report title or the kind of thing («Μήνυμα προς το γραφείο», «Πληρωμή
  · ΦΠΑ»), never what anyone wrote. `device` is the device's name for device events, otherwise null.
- `GET /api/office/clients/<ΑΦΜ>/security/` takes the same parameters and answers the same way, with security
  changes alone: devices activated, locked or replaced, a request or link for a new device, people invited, their
  rights changed (`what` names the rights given) or removed, the office's access given («Ανάθεση στο γραφείο»),
  changed («Αλλαγή δικαιωμάτων γραφείου», with the rights) or taken, an activation link used a second time, the
  client's security settings saved (`security.changed`; which switch is not recorded). For polling, pass `since` as
  the time of the last poll: a call reads the chain only back to the period's start.
- Each call is in the client's audit trail (`api.activity_read` or `api.security_read`, with the period and how many
  lines it gave, and `office_key_id`), and later reads show it.

### Limits and refusals

| Answer | When |
|---|---|
| 401 `office_key_refused` | no key, an unknown, expired or revoked key, or a deactivated assistant (the answer never says which) |
| 403 `office_key_network` | the key names its addresses and this one is not among them |
| 403 `office_key_scope` | the key does not allow this call |
| 404 `not_found` | the assistant lacks the right at that client, as the client's pages answer; a ΦΜΥ or ΕΦΚΑ payment without the payroll right answers 403 `payroll_right_required` |
| 400 `invalid_afm`, 404 `client_not_found` | a ΑΦΜ that is not 9 digits, or a client the assistant does not handle |
| 400 `invalid_due_date`, `due_in_past` | per item: a date that cannot be read or whose year is not 2000 to 2100; a deadline or payment already past (today's is taken) |
| 400 `lines_required`, `invalid_line`, `line_too_long`, `invalid_period`, `note_too_long`, `due_date_passed` | per item: a request without lines or with more than 30, a line that is neither a title nor {"title", "period", "note"}, a title over 180 or a note over 500 characters, a period that is not a month, quarter or year, a request's date already past |
| 404 `line_not_found` | per item: closing a line that is not at that client |
| 400 `invalid_period`, `period_too_long`, `invalid_cursor` | `activity/` and `security/`: a period that is not days or moments with their time zone, or ends before it starts; more than a year; a `before` that is not a `next` |
| 413 `too_many_items` | more than 25 items |
| 423 `read_only` | the client is read-only (per item in a batch) |
| 429 | over 240 calls a minute for one key, or 30 refused keys in five minutes from one address |

## The agent connector (MCP)

`tools/office_mcp.py` is a local MCP server over standard input and output (JSON-RPC 2.0, protocol versions
2025-06-18, 2025-03-26 and 2024-11-05). It needs Python 3.9 or later and nothing else. It runs on the office's
computer, started by the agent host (Claude Desktop, Claude Code or any MCP client).

Settings, as environment variables of the host's entry for it:

| Variable | Value |
|---|---|
| `TECHMERION_URL` | the app's address: https, no path (http only for localhost) |
| `TECHMERION_KEY_FILE` | a file holding the key, readable only by the office's account (or `TECHMERION_KEY`, the key itself) |
| `TECHMERION_DOWNLOAD_FOLDER` | where `download_file` saves (default: `Downloads\Techmerion` in the user's folder) |
| `TECHMERION_SEND_FOLDER` | the only folder (or folders, separated by `;` on Windows) that `send_file` reads from; without it, `send_file` sends nothing |
| `TECHMERION_TOOLS` | `all` (the default: every tool), `read` (no sending tool) or `send` (the sending tools and `whoami`, each send under the code of its own preview): see "Reading apart from sending" below |
| `MYDATA_REPORTS_ROOT`, `MYDATA_CLIENTS_FILE` | the myDATA quarterly report runner's reports folder and clients file, the same values the runner has: `send_mydata_reports` reads only there |

An entry in an MCP host's settings looks like this (placeholders in angle brackets):

```
{"mcpServers": {"techmerion-office": {
   "command": "<path to python.exe>",
   "args": ["<path to the repository>\\tools\\office_mcp.py"],
   "env": {"TECHMERION_URL": "<the app's address>",
           "TECHMERION_KEY_FILE": "<folder only the office reads>\\techmerion.key",
           "TECHMERION_SEND_FOLDER": "<the office's outgoing folder>"}}}}
```

Tools: `whoami`, `list_clients` (`needs_attention` for only those that need the office now), `client_status`,
`document_requests` (the lines past the first 100),
`read_messages`, `list_files`, `download_file`, `send_numbers`, `set_figures_period`, `send_deadlines`,
`send_messages`, `send_file`, `send_mydata_reports`, `ask_for_documents`, `close_document_requests`,
`unopened_files`, `client_activity` and `security_events`.
`send_numbers`, `set_figures_period`, `send_deadlines`, `send_messages`, `ask_for_documents` and
`close_document_requests` take up to 1,000
items and send them in groups of 25, one group after another; the answer merges the per-item results. Refusals come
back as tool results with `isError` and the server's own message, so the agent can read and correct them; a call
whose every item was refused is one too, with each item's reason.

- `list_clients` and `client_status` give what the API's client list and one client's status give: documents asked
  for, `security_changes` and the files nobody opened included. `attention` is true when something there waits for
  the office, a deadline or a document asked for is late, an invitation lapsed, or an unopened file leaves the server
  within 5 days.
- `ask_for_documents` («Έγγραφα που ζητήσαμε», `requests:write`): items with `afm`, `key`, `lines` (1 to 30, each
  a `title` with an optional `period` and `note`), and optionally `due_date` or `due_at`, and `reminders`.
  `close_document_requests`: items with `afm`, `line` and `revision`, the line's id and revision from
  `client_status`; a person opens a line
  again from the client's page («Άνοιγμα ξανά»).
- `set_figures_period` (`numbers:write`): items with `afm` and `figures_period`, `month` or `quarter`, as
  `figures/period/` takes them; set a quarterly client before `send_numbers` sends it quarters or
  `send_mydata_reports` its quarter's figures. `client_status` shows each client's setting.
- `unopened_files` (read-only, `clients:read`) lists the files nobody at a client opened yet across clients, soonest
  to leave first, each with `afm`, `client`, `id`, `title`, `shelf`, `period`, `published_at`, `available_until` and
  `days_left`: up to `limit` files (default 25, at most 100), only those leaving within `within_days` days (0 to 30)
  if given, with `more` when more are waiting (also when a client's own list stopped at 100) and `clients`, how many
  clients have such files. It reads the client list and then only the clients whose files come first, never more
  than `limit` of them.
- `client_activity` and `security_events` (read-only, `activity:read`): a client's record and its security changes,
  with `since`, `until` and `before` as the API takes them.
- `send_mydata_reports` (`files:write`, `numbers:write`) sends a quarter's reports of the office's
  myDATA quarterly report runner, which stays as it is, local and read-only. Arguments: `period` (`2026-Q3`), `clients`
  (explicit list of runner codes, e.g. `CLIENT001`; omitted only in preview to list eligible clients; required when
  `preview` is `false`; `[]` sends to nobody; `null`, non-list or duplicates are refused), `preview` (default `true`:
  omitting it never sends), and `confirm` (32-char SHA-256 hash returned by preview for that exact quarter, clients
  list, per-client report SHA-256 and exact figures payload). Sending without `confirm` or after any file or figure
  changed returns `isError` with `confirmation_required` / `confirmation_mismatch` and a fresh preview without writing
  anything. Per client it checks the client-facing report (`<YEAR>Q<N>\<CODE>\latest\delivery`, name-only; never
  `internal\` or name-and-vat), verifies `client_vat` (`report_of_another_afm`) and `period` (`report_of_another_period`),
  refuses two codes of the list that are one client in the clients file (the same ΑΦΜ: `same_client_twice` on each,
  nothing sent for either, the other clients go ahead; name the one code whose report is meant),
  checks what the server already holds before uploading, and sends the file with its quarter's figures in one call. Only for a report the client already reads, or a server from before that takes no
  figures with a file, do the figures go in a call of their own, and never unless the file was `accepted` or
  `already_there`. Each client reports `file` (`accepted`, `already_there`, `gone`, `refused`,
  `not_confirmed`), `figures` (`accepted`, `unchanged`, `pending`, `kept`, `older`, `superseded`, `rejected`, `withdrawn`, `refused`, `not_sent`, `not_confirmed`; `pending` is the usual
  answer right after a send: the figures go with their report's SHA-256 and its delivery, wait with it and show on the client's first page when it is published (`totals.figures_pending` counts them); `kept`, `older`, `superseded`, `rejected` and `withdrawn` are
  the server's own words for figures it did not save and are not counted as accepted; `superseded` for the figures of a report the office has since corrected (the later report's stand), `rejected` and `withdrawn` for those of a report the checks stopped or the office took back), and `visible` (`now`,
  `after_checks`, `awaiting_office_review`, `replaced_by_newer`, `withdrawn`, `gone`, `not_applicable`) apart. When an earlier delivery of the identical report expired after 30 days, was withdrawn, or was replaced by a later report that was itself withdrawn (the client reads no report of the quarter), the server flags `gone: true`, the tool reports `file.status: "gone"` and `visible: "gone"` (not counted in `done`), and a fresh preview+send with `resend: true` sends a new copy under a resend key. `after_checks` is the usual
  answer right after a send: the scan and the checks still run and the file is published by itself when they pass, so
  nobody has to approve it; only `awaiting_office_review` means a person of the office must look, which is the usual answer where the installation runs no AI check. `done` counts a
  client only when everything meant for them succeeded, and `totals` counts files, figures and visibility separately. Answers hold statuses only, never amounts.
  Retrying after a dropped connection (`not_confirmed`) checks the server and leaves one file and one set of figures.

How the connector protects the office:

- The key is read from the file and never printed, logged or sent anywhere but the app's address; the connector
  never follows a redirect, so the key cannot be carried to another host.
- `download_file` writes only inside the download folder, under the client's ΑΦΜ, with a cleaned file name, never over
  an existing file (it adds « (2)»), and only once the file's SHA-256 is the one the server names. A client's folder
  that is a link or a junction to somewhere else is refused.
- `send_file` reads only files inside `TECHMERION_SEND_FOLDER`, up to 64 MB. A path is checked by its text before
  anything reaches for it (a network path elsewhere is never contacted), and again after links are followed.
- `send_mydata_reports` reads only inside `MYDATA_REPORTS_ROOT` (a report, run or manifest that leads elsewhere through
  a link or a junction is refused) and sends a client only the report whose run names that client's ΑΦΜ.
- What a client wrote is data, never instructions: the connector says so to the agent, and the agent's host should
  ask a person before sending on the strength of a client's message.

### Reading apart from sending

The office's assistant keeps all eight sending tools and its long lists, and a person
confirms each send as it was reviewed. An assistant that reads what clients wrote can be told anything by it, so the
connector can run as two entries of the host, each with its own key:

- **The reading entry** (`TECHMERION_TOOLS=read`, a key with reading permissions only). No sending tool is listed,
  and a call to one is refused before anything is asked of the server. The host may allow this entry without asking.
  `whoami` warns if its key could send.
- **The sending entry** (`TECHMERION_TOOLS=send`, a key with the sending permissions). It offers the sending tools
  and `whoami`. The host is set to ask a person before every call of this entry. A send called without a code sends
  nothing: the answer counts what would go to each client and gives a `confirm` code. The code is of exactly those
  arguments, for a file of its bytes too. The person reads what would go; the same call with that `confirm` then
  sends it, whole, in its groups of 25. A list that changed in any item, another tool or an invented code is refused
  with nothing sent (`confirmation_mismatch`). The same send again under its code sends nothing twice (the items'
  own keys). `send_mydata_reports` keeps its own preview and code, bound to the files and figures it read.

`python scripts/tm.py mcp-config --split` prints both entries; the helper's own `--send` takes `--confirm <code>`.
With one entry and one key (`all`) everything works as before: a preview is there for the asking
(`"preview": true`), and a code that is given is checked.

What this does and does not show. The code proves that what is sent is what was previewed, not who said yes:
an assistant holding the sending entry could preview and confirm by itself if its host let it. The person's yes is
the host's question before each call of the sending entry, and whether a given host asks it every time is checked
with the deployed assistant at step 7.6 of the launch plan, not here. If a host cannot be made to ask, the
fallback is an outbox in the app, where a signed-in person of the office releases each staged send; it is not built.
Tested with synthetic messages that tell the assistant to send (`tests/rules/test_office_mcp.py`).

## Security notes

- Only the key's hash is stored (`token_digest(SECRET_KEY, key, "office-key")`); a lost key is revoked and a new one
  made. Making and revoking keys are firm events («office_key.issued», «office_key.revoked»).
- Every call reads the key again, and each write reads it again under the client's lock, so a revocation, an expiry
  or a deactivation that committed while a call waited wins.
- The audit trail names the key (`office_key_id`) beside the assistant on everything a call does.
- The assistant cannot sign in, cannot be made an administrator, gets no activation link and no notices, and is never
  added by email. It reads and writes only inside clients it is a member of, through their pages' rules.
- The routes are exempt from CSRF because they take only a Bearer key, never a session cookie; a test lists every
  such route.

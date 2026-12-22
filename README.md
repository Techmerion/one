# Techmerion One

**Ένας ιδιωτικός χώρος ανάμεσα σε ένα λογιστικό γραφείο και τους πελάτες του.** Ο πελάτης βλέπει τα νούμερά του, τις
προθεσμίες και τις πληρωμές του, στέλνει τα έγγραφα που του ζητήθηκαν, γράφει στο γραφείο και εγκρίνει. Το γραφείο
βλέπει σε μία σελίδα ποιος πελάτης χρειάζεται κάτι. Ανοιχτός κώδικας, σε δικό σας server, χωρίς τεχνητή νοημοσύνη αν
δεν την ανάψετε εσείς.

A private space between an accounting office and its clients: figures, deadlines and payments, requested documents,
reports, messages and approvals. It is a web app (Django and PostgreSQL) that an office runs on its own server. The
screens are in Greek and the content is about Greek tax work.

## Try it

You need Docker with Compose, and about 3 GB of free memory (the virus scanner takes most of it). Get a copy of this
repository and, in its folder:

```
docker compose up
```

The first start builds the app and takes several minutes. It then prints three one-time links: the office and two
clients, all invented. Open each in its own browser profile or private window and choose a PIN. Things to try:

1. As the office, open the client «ΔΕΙΓΜΑ Καφέ Ο.Ε.». A report waits under «Αναφορές»: read it and publish it.
2. As that client, see the figures, the VAT payment and the two documents the office asked for. Send a file.
3. Back at the office, find the file and the answer waiting.

For new links, which close the earlier sign-ins: `docker compose up welcome`. To remove everything:
`docker compose down --volumes`.

The demo makes its own random keys, opens on this computer only, writes emails to files instead of sending them and
has no AI. Do not put real data in it.

## What it does

- **For the client:** monthly or quarterly figures, a calendar of deadlines, payments with their code, the documents
  the office asked for, reports, a folder for the bank, messages and voice notes, approvals. Sign-in is a link from the
  office and then a six-digit PIN on that device.
- **For the office:** what waits at each client, sending to many clients at once, checks on every report before it is
  published (tax number, period, file integrity, duplicates), who opened what, and a trail of what happened.
- **For the office's own tools:** an API with narrow, expiring keys, a command line and an MCP connector for an AI
  assistant ([docs/integrations/OFFICE_API.md](docs/integrations/OFFICE_API.md)). Sending needs a preview that a person
  confirms.
- **AI is optional and off.** Without it a person of the office reviews every report before it is published
  ([docs/integrations/AI_BACKENDS.md](docs/integrations/AI_BACKENDS.md)).

## How clients are kept apart

Each client's rows are separated by PostgreSQL itself (forced row-level security under a role that cannot bypass it),
not only by the app's code. Files and message texts are encrypted before they are stored, uploads are scanned before
anyone can open them, and a member of staff sees payroll only if an administrator allows it. The rules, and the
tests that guard them, are in [docs/SECURITY_INVARIANTS.md](docs/SECURITY_INVARIANTS.md).

## Before you use it for real clients

Read [docs/DEPLOY.md](docs/DEPLOY.md). In short:

- It has been tested with invented data only. No independent security audit has been made.
- It needs someone who runs Linux servers: updates, backups, restore drills and monitoring are theirs.
- One installation serves one office.
- The privacy, terms and security pages are a starting text built from your settings. Have your own lawyer read them.
- It does not submit anything to myDATA, TAXISnet, ERGANI or EFKA, and it does not replace your accounting program.

## Support

There is none to count on. A small firm keeps this in its own time, two hours a month at most, and may stop. Issues may
stay unanswered. See [CONTRIBUTING.md](CONTRIBUTING.md), and [SECURITY.md](SECURITY.md) for a security problem.

## Licence and name

Copyright (C) 2026 Techmerion. The code is under the GNU Affero General Public License, version 3
([LICENSE](LICENSE)), without any warranty. If you change it and let others use it over a network, you owe them your
changed source: set `OFFICE_SOURCE_URL` and every page links to it.

The licence does not cover the names and the logo: see [TRADEMARKS.md](TRADEMARKS.md). Work by others in this repository
is listed in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

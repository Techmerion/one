# Outside services: contracts, adapters and test doubles

Every outside service has one real adapter. The tests replace the network underneath it, not the adapter, so they run
production code. A "sent" in a test is never evidence of real delivery.

## One outcome contract for every message channel

| Outcome | Meaning | What happens next |
|---|---|---|
| `sent` | The provider accepted it. This does not mean delivered or read, and no provider reports back. | Final. |
| `failed` | Certainly not accepted: could not connect, an explicit 4xx refusal, 429, 500/503. | Retried with exponential backoff and jitter, never sooner than the provider's Retry-After (capped at six hours); at most 5 attempts. It never falls back to another channel. |
| `undelivered` | Every allowed attempt failed, or a refusal a person can act on (an address the mail server refuses). | Not retried. An office alert offers resend (a new generation) or abandon. |
| `unknown` | Maybe accepted: a timeout after the request went out, a 502 or 504 (a gateway that may have passed it on), or a lost SMTP session after DATA. | Never resent automatically. An office alert asks a person to confirm, resend (knowing it may duplicate) or abandon. |
| `blocked` | Refused for good: bad request, auth or config error, no STARTTLS, expired destination. | Not retried. An expired push subscription revokes that binding. |
| `cancelled` | Not sent: the notice stopped being true before it left (a deadline's reminder whose time passed while the mail server was being reached), or its reason went (`should_cancel`), or the office abandoned it from an alert. | Final. Nothing left the server, except a send abandoned while its outcome was unknown. |

An in-app notice is in its person's list as soon as it is made, quiet hours and a freeze included; it reads
`delivered` once the courier has handled it and `opened` when its person opens it. Only a notice shown in the app can
be marked opened: an email's id travels in its Message-ID. A confirmation is final against anything concluded later: a
late timeout, a block or an expired send lease never overwrites it. Each attempt keeps the provider's id for its send
(a Message-ID, a push location) as evidence; a late answer without one never erases it, and an answer that arrives
after the send's lease expired is kept on that attempt only.

Code: `apps/notifications/channels.py` (adapters). Tests: `tests/rules/test_job.py` (the adapters under a scripted mail
server and push service; leases, unknown outcomes, resends) and `tests/rules/test_notice.py` (who is told, when and
where).

## Per service

| Service | Real adapter | Test double | Verified by tests | Still needs the real service |
|---|---|---|---|---|
| Email | Django SMTP with `EMAIL_TIMEOUT`, Message-ID per delivery key | `Mailhost`, a scripted server under Django's real SMTP backend | Refused connection or unknown name: failed. No STARTTLS: blocked. Explicit 4xx refusal (recipient or DATA): failed; 5xx: blocked. Line lost or no answer after DATA: unknown. The mail carries no link | Verified sender domain (SPF/DKIM/DMARC); bounce handling |
| Web Push | Our own RFC 8291/8292 code (`notifications/webpush.py`) with VAPID and a one-day TTL; 404/410 revokes the subscription | patched `webpush.push` | 404/410: blocked as expired. 429, 500 and 503: failed, asked again no sooner than Retry-After (capped). 502, 504 or no answer: unknown. Other 4xx: blocked. An endpoint off the push services' list is never contacted | VAPID keys; real browsers |
| Object storage | django-storages S3: private (no ACL), no overwrite, 5 s connect / 30 s read timeouts, 3 retries; AEAD bound to business + document | FileSystemStorage | A ciphertext opens only for its business, purpose and object; a stored file swapped under another document, or changed after its scan, is never served | EU S3 bucket, credentials, `check_providers` probe (also checks it is not public) |
| AI worker (`dgx/`) | Pull over the private listener; `/internal/worker/businesses/` lists its active businesses | Test doubles of claim/finish | Leases, replay, wrong client, kill switch, envelope digest | VPN, worker credentials, real models |
| ClamAV | clamd's own protocol over TCP (`documents/clamav.py`); unavailable = stays quarantined | A stand-in for the scanner (`tests/conftest.py`) | OK/FOUND/error/unavailable | Live PONG, EICAR detection, definitions age (`check_providers`) |

## First command after connecting servers

Run `python manage.py check_providers` inside the app container. Each configured service (storage, ClamAV, SMTP,
web push) gets a synthetic probe (PASS/FAIL/SKIP). Nothing reaches a person unless `--send-email ADDRESS` names a
synthetic test address you control.

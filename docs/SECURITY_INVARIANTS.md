# Security invariants

Each rule names the failure it forbids and a mutation that would break it.

The witnesses are in `tests/`: `tests/rules/test_<section>.py` per section below, each module's docstring naming its rules, and `tests/races` for JOB-01, JOB-03, RIGHTS-07 and AUDIT-02 under real concurrency. A rule that does not hold today is a strict xfail naming the finding (`tests/support/defects.py`): it fails now and fails the run once fixed, until its mark goes. Not witnessed by tests: OPS-04 to OPS-06 (drills on a server) and V2-04. The office archive's routes and tool have their own section, ARCHIVE-01 to ARCHIVE-06.

These rules apply across web endpoints, workers, provider adapters and operational tooling. Planned v2 rules are listed separately.

## Tenant isolation

### TENANT-01: Tenant tables enforce isolation through forced RLS under non-owner, non-bypass runtime roles.

- Fails if: A query without tenant context reads client rows, or a transaction for client A reads or writes client B’s rows.
- Plausible mutation: Broaden an RLS `USING` or `WITH CHECK` expression to permit every row.

### TENANT-02: Every business endpoint checks tenant authority before entering business code.

- Fails if: A person or service credential authorized for A changes a route to B and reaches its handler, or a field of the wrong type (a list or an object where text is read) fails inside business code as a server error instead of being refused as an invalid request.
- Plausible mutation: Remove the service credential’s business allowlist check or automatically widen publishing credentials.

### TENANT-03: Office access requires current firm authority and the configured client assignment.

- Fails if: An `is_staff` flag opens office records, a clerk reaches an unassigned client, a deactivated member of staff keeps any client's pages, or an administrator manages another firm. Every active member of staff is assigned every client by default; a new client or a new member of staff gets the same, on every live device of theirs, the creator's included, and a member of staff is added with all of it or not at all.
- Plausible mutation: Replace active firm capability and assignment checks with `person.is_staff`.

### TENANT-04: Maintenance enumeration grants only the minimum directory access, without bypassing tenant data isolation.

- Fails if: The web role enumerates clients through the worker directory, or directory access exposes tenant content.
- Plausible mutation: Grant directory execution to the web role or return client names and tax identifiers.

### TENANT-05: Stored objects retain their original tenant provenance.

- Fails if: A staged file from A is attached in B.
- Plausible mutation: Resolve a staged file by its storage key alone, without the business it was staged for.

## Rights and visibility

### RIGHTS-01: Direct reads, lists, summaries and alerts enforce the protected subject’s current rights.

- Fails if: Restricted information disappears from its detail page but remains visible through an office summary or alert.
- Plausible mutation: Authorize an alert through office membership alone, without checking its subject.

### RIGHTS-02: Message audiences and internal-note boundaries apply before serialization and pagination.

- Fails if: A helper receives another client person’s private message, internal notes reach clients, or hidden messages crowd authorized messages off a page; or, where the owner chose separate conversations, an owner or representative reads, is told of or opens the file of a conversation message sent by or to another person of the client, other than the office's messages to the whole business.
- Plausible mutation: Apply audience filtering after limiting the conversation query, or read `separate_conversations` in the page and not in `messaging.services.is_visible`.

### RIGHTS-03: Derived answers and attachments inherit their source’s restrictions, including payroll restrictions for office staff.

- Fails if: A payroll question produces an unrestricted AI answer, a payroll reply produces audio readable through generic document access, or an answer, narration or video drawn from a report loses the restriction of the message that carried the report, or staff who may not read a report withdraw it or approve its narration.
- Plausible mutation: Initialize a derived answer or audio attachment with only the generic `messages` right.

### RIGHTS-04: Approval visibility and decisions require current access to the associated document.

- Fails if: An approver loses payroll access but still reads the approval’s title or description, or approves a withdrawn file; an approval is created for, shown to or decided by someone who cannot open its file by the full rule (including a restriction the file takes from the message it was sent in); or an approval nobody can decide any more (its file withdrawn, its approver without access) stays pending, reminding and keeping its file on the server, instead of being cancelled in the audit chain.
- Plausible mutation: Check only the `approvals` right when displaying or deciding an approval, or only the file's own right; or cancel approvals their approver can still open.

### RIGHTS-05: Only an authorized client can consume a current decision confirmation, once.

- Fails if: Office staff consume the client’s confirmation, or a repeated confirmation changes an already confirmed decision.
- Plausible mutation: Permit every member holding `decisions` to confirm, regardless of office status.

### RIGHTS-06: Delegation cannot exceed the actor’s authority or cross the office administration boundary.

- Fails if: An owner grants payroll they do not hold, or changes an office employee’s membership through client administration.
- Plausible mutation: Remove the requested-rights subset check from invitation creation.

### RIGHTS-07: Read-only mode preserves authorized reads and rejects mutations, including requests already waiting for a lock.

- Fails if: A service request passes its initial checks, waits while the business is frozen, then commits a write.
- Plausible mutation: Check read-only mode only before acquiring the business lock.

## Revocation before anything leaves the server

### EGRESS-01: Buffered document views, downloads and exports reauthorize at the final release gate.

- Fails if: Access is revoked or a document withdrawn while storage is read or a ZIP is built, yet the prepared bytes are returned.
- Plausible mutation: Return buffered content using only the authorization performed before storage I/O.

### EGRESS-01b: Every page, file, ZIP and office API read is checked once more against the rights as they are before it leaves.

- Scope: `core/policy.still_holds` and `core/http.check_release` for browser reads, the POST ZIP and the office API's unlocked reads.
- Fails if: An access or right removed while a read was in flight still lets its prepared answer go out.
- Plausible mutation: Recheck only document downloads, or compare the membership's existence without its current rights.

### EGRESS-02: Queued notices revalidate recipient authority before delivery.

Scope: each kind of notice by its own rule in `should_cancel`. A fixed notice that names
no content may still go, since the page it opens applies the reader's rights then.

- Fails if: A person loses staff status or the subject’s required right while a notice waits, but still receives it.
- Plausible mutation: Trust the recipient eligibility recorded when the notice was created.

### EGRESS-03: AI input cannot be released after its requester loses access to the question.

- Fails if: A payroll question is queued, the asker loses payroll or becomes inactive, and the worker still receives its text; or an approved answer the office withdrew still reaches the model, or a draft built on it is sent.
- Plausible mutation: Replace claim-time requester visibility checks with a bare membership lookup.

### EGRESS-04: Voice copies use only the exact released source text while its source remains current.

- Fails if: A reply is recalled or changed after voice work is queued, but its stored text still leaves through the worker claim.
- Plausible mutation: Return stored voice-job input before checking source release state and digest.

### EGRESS-05: External AI processing requires zero retention, an explicit approved provider list and a valid region.

- Scope: the `openrouter` backend, and speech through it. `claude_cli` runs under the office's own Anthropic account and processor agreement (`dgx/backends.py`); its retention is not enforced in code. `local` sends nothing out.
- Fails if: An empty provider list enables arbitrary processors, a mistyped region silently changes routing, or speech bypasses the text-processing policy.
- Plausible mutation: Send only a preferred provider order and permit provider fallbacks.

## Devices and sign-in

### DEVICE-01: A PIN opens only the device it was chosen on, and only with that device's key.

- Fails if: A right PIN signs in from a browser without the device's key cookie, or with another device's key; the PIN's digest does not depend on the device's secret (the same PIN on two devices leaves the same digest), so it could be tried from the database alone; the PIN is kept as anything but Django's password record (scrypt) of that digest; a PIN anyone would try first (one digit six times, a straight run, a common password) is taken when it is chosen; or activating a device replaces another device's key or PIN.
- Plausible mutation: Find the device by its person and compare the PIN alone, digest the PIN without the device's secret, keep the bare digest, or leave out `obvious_pin` at the activation's finish.

### DEVICE-01b: A device's key is made with it and sent in the activation's last answer; until the device is first used, its link may start over, and the device it made is then locked.

- Fails if: A lost last answer leaves the person with no way in but a new link; a link whose device was used starts again; a link started again leaves its unused device able to sign in or counted among the person's two; or a sign-in return path carries anything but the plain fields `core/http.return_path` keeps.
- Plausible mutation: Set `confirmed_at` at the finish instead of at the device's first page, skip locking the unused device in `accounts._never_used`, or pass the whole query string through `next`.

### DEVICE-02: A wrong PIN is counted on its device; the fifth in a row locks the device, as «Κλείδωμα» would, until a new link from the office.

- Fails if: A sixth try is weighed, or the right PIN signs in after the lock; a try without the device's key, or with a wrong one, counts on a device (anyone could lock another person's device from afar); a PIN that is not six digits costs a try; a right PIN does not start the count again; or the lock leaves the device's push links or its person's unused links working (also when the cancelling of those links failed after the lock was written), or goes unrecorded and untold at a client of its person.
- Plausible mutation: Count tries per person or per address, weigh the PIN before the device key, leave out `cancel_enrolling` at the PIN lock, or leave out the check of an older lock in `_complete_activation`.

### DEVICE-03: Business sessions require a live device, matching session binding and unexpired device proof.

- Fails if: A copied session without its binding cookie, a revoked device or expired proof still opens business data.
- Plausible mutation: Treat ordinary account authentication as sufficient business authentication.

### DEVICE-04: Cookie-authenticated mutations require CSRF protection.

- Fails if: A third-party page submits a mutation using the victim’s authenticated cookies without the required CSRF proof.
  Also fails the other way if the protection refuses the site's own forms: the pages' `Referrer-Policy` is
  `same-origin`, because under `no-referrer` a browser posts a plain form (the terms, the bank pack) with
  `Origin: null`, which the check must refuse. A refused form answers 403 with words and a way back to this site
  only (`core.http.csrf_refused`), never with the reason, and the forms the browser posts itself are a closed list
  (`test_every_form_the_browser_posts_itself_is_known`): a new one is pressed in a real browser first.
- Plausible mutation: Exempt the message-send endpoint from CSRF checks.

### DEVICE-05: New-device activation requires office authority, browser binding and current enrollment permission.

- Fails if: A client issues its own activation, another browser takes over an activation, or an old pending activation reverses membership revocation.
- Plausible mutation: Complete enrollment from the activation identifier without rechecking its browser binding and invitation.

### DEVICE-06: A device is only its person's key: it opens exactly the businesses its person is an active member of, and a lock or a replacement stops it everywhere.

- Fails if: A lost or locked device still opens any business or is sent anything new (pages, data, push; a notice the push service already held may still arrive, NOTICE rules); a device opens a business its person is not an active member of, or misses one they are; a link made before a lock or a replacement makes a device after it, also one whose device was never opened; or a client's owner locks a device of the office's staff, also one deactivated for now (which would close every client of the office).
- Plausible mutation: Check the device alone and not the membership, keep the person's unused or restartable links at a lock or a replacement (`accounts.cancel_enrolling`), check only active staff in `accounts.revoke_device`, or drop the office-device check there.

### DEVICE-07: Network identity is trusted only through the configured edge; worker access also requires the private listener and allowed address.

- Fails if: Forged forwarding headers bypass rate limits or turn a public request into an internal worker request.
- Plausible mutation: Trust the forwarded address or listener header before authenticating its proxy source.

### DEVICE-08: A one-time activation link enrolls one device only; a second use of a spent link alerts the office.

- Fails if: The link enrolls a second device once its first was used, a wrong token raises a false alarm or learns whether the link exists, was used, expired or was cancelled (only the whole link is told which link it is and what ended it), an expired link still starts, the reuse alert is rolled back with the refused request, or it names another device of the same person, or, when the link was finished on a device the person already had, that device's first activation instead of where the link was used, or that device's key is replaced by one a lost response never delivers.
- Plausible mutation: Raise the refusal inside the transaction that records the alert, or match a spent invitation without its token.

### DEVICE-09: Business pages open only after the current terms are accepted; each acceptance is recorded with its version.

- Fails if: An activation or a signed-in session proceeds on terms the person never saw, an old page accepts newer terms, an activation started on older terms is resumed after the newer ones are accepted, or the accept step redirects off site.
- Plausible mutation: Compare the accepted version only at activation, or take the redirect target from the request unchecked.

### DEVICE-10: Whoever holds a link becomes that person, so a link is issued only by someone with authority over that person everywhere.

- Fails if: A key made with a client owner's link opens a second client, also after its person left the first, or such a link activates someone who is or was at another client by the time it is opened or finished (the owner saw the link; `accounts._office_takes_over`); a client's link reaches an office person, someone another client was invited to, or a current member (whose devices the office issues); a client's link already issued to an office person still activates (also one deactivated, or added as staff while the link was in use); an email a client's link reached becomes office staff; or anyone but a firm administrator issues a device or replacement link (a clerk could become an administrator's device).
- Plausible mutation: Reuse an existing person for a client's link without checking their ties beyond this business, drop the person's row lock in activation or in adding staff, or let any office role issue a device link.

### DEVICE-11: The device key cookie keeps the name, path and lifetime the activated computers hold it under.

- Fails if: The device key is sent under any name but `device_key` (a renamed one is gone at the next start, and the device needs a new link), on a path wider than `/auth/`, readable by a script, without `Secure` in production, with a `Domain`, for less than 400 days, or a sign-in stops sending it again. A `__Secure-` or `__Host-` name is a rename (a cookie planted from another host of the domain only gets a sign-in refused, DEVICE-01). Witnesses: `tests/rules/test_rotation.py`.
- Plausible mutation: Set `DEVICE_KEY_COOKIE = "__Secure-device_key"` in `apps/accounts/services.py`, or widen its path to `/`.

### DEVICE-12: On Windows the link activates the app and never the browser, where the app is offered; a device without a working key is asked for no PIN.

- Fails if: Where the server offers the Windows app (`WINDOWS_APP_FILE`), a browser on Windows starts an activation, or its refusal spends anything of the link (the same link must then activate the app); the app, a Mac or a phone is refused; a browser on Windows is refused where the app is not offered (no Windows computer could be activated there); or the sign-in page's question (`GET /auth/device/`) answers yes without the key of a working device, says more than yes or no, counts a try, renews the key, signs anyone in or may be kept by a cache; or a key that opens no working device leaves no line in the security log when the page asks (its holder is shown no PIN field and may never try a sign-in; OPS-09), or a page view without a key leaves one. A guide and no protection: the server knows the app by the name it gives itself (`TechmerionOne/`), so a browser that changes its name activates as a browser, as every browser did before. Witnesses: `tests/rules/test_device.py`, `tests/rules/test_ops.py` (the log's line), journey 16.
- Plausible mutation: Hide the form on the page but drop `app_only_here` from `begin_activation`, or answer `/auth/device/` from the cookie's presence instead of `pinned_device`.

## Encryption and keys

### CRYPTO-01: Document bodies and sensitive persisted text are encrypted at rest.

- Fails if: Storage or database access reveals document content, extracted text, messages, approval descriptions or the AI's explanation of why an update concerns a client (it may repeat the encrypted body) without decryption keys.
- Plausible mutation: Save uploaded bytes directly instead of sealing them before storage.

### CRYPTO-02: Encryption is randomized and authenticates business, purpose and object identity.

- Fails if: Ciphertext is substituted between clients or objects, modified bytes decrypt successfully, or repeated encryption reuses deterministic output.
- Plausible mutation: Remove business and object identity from authenticated associated data.

### CRYPTO-03: Invalid keyrings fail closed; rotation retains keys required to read retained ciphertext.

- Fails if: Startup accepts a malformed or missing current key, or rotation makes existing documents unreadable.
- Plausible mutation: Replace the keyring with only the newly active key during rotation.

### CRYPTO-04: Object storage denies anonymous reads and listing; privacy checks require explicit refusal.

- Fails if: A public storage alias exposes objects, or a network error is accepted as proof that anonymous access is blocked.
- Plausible mutation: Treat every unsuccessful probe, including timeout or server error, as a privacy pass.

### CRYPTO-05: Stored content moves to the current data key item by item, each still opening only as itself, and an old key is called removable only by a pass that opened everything.

- Scope: `core/rekey.py` and the `rekey_data` command, as `techmerion_worker`.
- Fails if: An encrypted column or the files' stored objects are missing from the pass (`FIELDS`; anything else that seals with the data keys); an item opens after the move as another purpose, business or object, or with different content, `sha256` or size; a row saved while the pass ran is overwritten with what the pass read; a row names a new object before that object was read back and opened, or the old object is deleted by the pass (a download on its way, a stop between the two steps); a stop at any point loses content or leaves something neither key opens, or a second run does not finish the work; the audit chain, the office archive's envelopes and acknowledgements or a backup made afterwards stop verifying; an item that does not open is changed, or hidden from the counts; `old_keys_removable` is said while any item is under another key, could not be read, a purged file's object is still on its way out, a business failed, or only some businesses were named; `--apply` runs without `--expect-current` naming the key the process really has; the web role lists the businesses; content or key material is printed. Witnesses: `tests/rules/test_rekey.py`.
- Plausible mutation: Drop a line from `FIELDS`; replace the column by id alone instead of over the bytes that were read; or let `Tally.clean` ignore items still under another key.

### CRYPTO-06: Stored token hashes are keyed by `TOKEN_PEPPER`, which is the Django secret unless set; replacing the Django secret ends sessions and nothing else.

- Fails if: With no `TOKEN_PEPPER` in the environment (or an empty one) any stored hash differs from what `SECRET_KEY` gives; a pepper under 32 characters starts; application code hashes a token with `settings.SECRET_KEY`; after the pepper took the Django secret's value and the Django secret was replaced, an activated device needs a new link, an office key or service credential is refused, or a link not yet opened no longer starts; or a session made under the old Django secret is still accepted. The hash format (HMAC-SHA256 over purpose, a zero byte and the token, as hex) and every stored value stay as they were. Witnesses: `tests/rules/test_rotation.py`.
- Plausible mutation: Hash the device key with `settings.SECRET_KEY` in `accounts.pinned_device`, or default `TOKEN_PEPPER` to a new random value instead of the Django secret.

## File intake

### FILE-01: Intake rejects invalid types, malformed signatures and unsafe container paths before processing.

- Fails if: A renamed executable reaches a parser, or an archive member escapes its permitted extraction location.
- Plausible mutation: Trust the filename extension and skip signature or archive-member validation.

### FILE-02: Files remain quarantined until a successful scan; scanner uncertainty never means clean.

- Fails if: A scanner timeout releases a file, or an explicit malware result becomes downloadable.
- Plausible mutation: Convert scanner exceptions into a successful scan result.

### FILE-03: Extraction includes supported text outside the main body; unreadable content requires manual handling.

- Fails if: Another client’s details hide in headers, comments, displayed attributes (tooltips, alternative text, link addresses, input messages, drop-down choices, sheet names), number formats, list labels, button captions or a pivot table’s stored rows while only the main text is checked; or a part is skipped for its name rather than the content type the package declares (a header named settings.xml or header1.dat), an array formula's stored result goes unread, or the phonetic guide Excel shows above a cell is dropped, or an embedded workbook or object passes because its part has another name (word/payload.dat) or declares a picture type.
- Plausible mutation: Extract only main-document text and spreadsheet cell values.

### FILE-04: Extraction budgets count actual traversal and reject incomplete reads instead of silently truncating.

- Fails if: A sparse workbook exhausts worker resources, or forged dimensions hide later rows from publication checks.
- Plausible mutation: Count only nonempty cells or trust the workbook’s declared dimensions.

### FILE-05: Publication authorizes the exact checked bytes and displayed metadata through scripted and matching AI checks.

- PDF images in page/form resources and inline streams require explicit visual review, even beside readable text.
  OCR selection is per page; OCR success never removes that review. Pending PDFs carrying the older scan format also
  require review before either manual or automatic publication. Text-only PDFs checked with the current coverage
  decision retain automation. Witnesses: `tests/rules/test_pdf_coverage.py`; actual renderer/OCR checks remain separate.

- Fails if: A correct file carries another client’s summary, an unsupported amount, or an AI verdict that does not match the publication snapshot; or the AI reads less of the text than the scripted checks let through without a person (one limit, `AI_TEXT_LIMIT`, serves both).
- Plausible mutation: Check only the file hash and omit visible metadata from the publication envelope.

### FILE-06: Active HTML requires explicit rendered review; client uploads never gain script execution.

- Fails if: Scripts or styles display content neither automated check inspected (generated content, list markers, quotation marks, counter styles, list numbers set by `start`, `value` or a CSS counter, the text of a CDATA section in an inline drawing or formula, a formula's markup, a drawing that shows another, `xmp`, `plaintext` or `textarea`), or an office viewer causes a client upload’s scripts to run, or a chart whose labels both checks read is sent to a person.
- Plausible mutation: Grant script permission based on the viewer’s office role rather than reviewed document provenance.

### FILE-07: Late publication results cannot replace a newer correction, and displayed titles belong to the approved version.

- Fails if: An older check finishes last and becomes current, or a rejected submission’s title survives beside corrected approved bytes.
- Plausible mutation: Publish every ready submission without comparing it to the current version’s ordering.

## Notices

### NOTICE-01: Business notices contain fixed neutral wording, without financial or client-supplied subject text.

- Fails if: An obligation’s IBAN, payroll detail, amount or free-text instruction is copied into an external notice.
- Plausible mutation: Use the obligation’s action text as the notification body.

### NOTICE-02: Channels address only their verified binding and honor applicable personal choices.

- Fails if: Push reaches a device that never subscribed, push ignores personal opt-in, a stored route that no longer exists (SMS, Viber) is used, news opt-out suppresses necessary service notices, a notice reaches someone without a right its page needs (a representative without decisions told of each proposal; a clerk without payroll told of a payroll report waiting for review, or of a payroll question; the office told of an approval between the client's own people), or a business route sends push past a person's device checks.
- Also fails if: While real mail is on, an email notice is made for an address in a reserved test namespace
  (`.test`, `.example`, `example.com`, `.local` and the like, in any spelling the relay would read as one), or
  such a person gets no notice at all because the business chose email alone. Nobody has a mailbox there: the
  person is told in the app, and by push where they chose it, and `send_mail` still refuses a reserved address as
  the last line.
- Plausible mutation: Select recipients from business channel settings without checking their individual bindings and preferences.

### NOTICE-03: Notices about expired, withdrawn, completed or superseded subjects are cancelled before sending.

Scope: the kinds `should_cancel` names (approvals, funding updates, deadlines and their revisions,
request answers, security notices) and a deadline's notice whose time passes while the mail server is reached.

- Fails if: A funding deadline passes or an obligation changes revision while its old notice waits, yet that notice remains eligible.
- Plausible mutation: Remove subject expiry and revision checks from the cancellation predicate.

### NOTICE-04: Delivery scheduling respects configured quiet hours using Athens local time.

- Fails if: A notice queued during quiet hours sends immediately, or UTC arithmetic releases it at the wrong local hour.
- Plausible mutation: Compare quiet-hour boundaries directly against UTC clock hours.

### NOTICE-05: Push destinations cannot turn notification handling into arbitrary network access.

- Fails if: An attacker supplies a lookalike push host that reaches loopback, private services or instance metadata.
- Plausible mutation: Permit any HTTPS push endpoint instead of the known push services' hosts.

### NOTICE-06: Every change to who opens a business is told to its owner, and to the person concerned when one of the client's people, once each, in the change's own transaction; never to the office.

- Fails if: A person added, a device activated, replaced or locked, rights changed or a person removed at a client (through any path: activation, «Κλείδωμα» at any business of the device's person or of one's own device, «Άνθρωποι & συσκευές»; a new device or a lock is told at each business of its person) leaves the owner untold; the office giving a member of its staff or its assistant access to a client, changing what they see there or taking it away, leaves the owner untold or uncounted; a person is told twice of one change; the office or its member of staff is told; a notice names a person, an email, a device's name or the rights, or carries a link other than the app's own page; an owner who can no longer open «Άνθρωποι & συσκευές» is still sent one; «Πρόσφατες αλλαγές» there cannot say which person a notice was about; an office member who cannot open that page reads a security notice's words or recipients on «Αποστολές»; or an office person's device activated or replaced, a lock the office makes of one, or its deactivating a member of staff, is told to anyone or counted in `security_changes`. Witnesses: `tests/rules/test_security_notices.py`.
- Plausible mutation: Call `record` instead of `notifications.security.recorded` in a new path that changes a membership or a device's access, or put the device's label in the words.

## Jobs and queues

### JOB-01: Mutations use a consistent lock order and re-read authority after waiting.

- Fails if: Enrollment deadlocks with revocation, or a waiting administrator request proceeds after its device or firm authority was revoked.
- Plausible mutation: Authorize before lock acquisition and reuse that result afterward.

### JOB-02: Storage, scanning, extraction and provider I/O stay outside business locks and tenant transactions.

- Fails if: Slow external work holds the lock needed to revoke access or serializes unrelated work behind an open transaction.
- Plausible mutation: Move storage reads or scanner calls inside the locked finalization transaction.

### JOB-03: Retries and concurrent claims preserve one logical effect and reject conflicting reuse.

- Fails if: Two couriers send one notification twice, an import key accepts changed metadata, a retried message is not recognised once its text is purged or a later message restricted its file, the folder tool takes a corrected title or period on the same files for a bundle already sent, or repeated sweeps accumulate equivalent waiting work.
- Plausible mutation: Claim delivery work without atomic reservation or omit the queueing lock.

### JOB-04: Worker access and results require a live lease bound to the worker, job and tenant, with kill switches enforced.

- Fails if: A worker reuses another lease, submits after expiry, crosses clients or continues processing after AI is paused (a further model request, a fallback or a speech request once its heartbeat was refused).
- Plausible mutation: Accept a result by job identifier without validating its lease, worker and expiry.

### JOB-05: Ambiguous delivery remains unknown and cannot trigger an automatic resend.

- Fails if: A provider accepts a send, the process loses its response or crashes, and another courier repeats the side effect; an adapter reports a send whose answer was lost (a line dropped after DATA, a gateway timeout) as a retryable failure; a courier told to stop starts another send; or a killed courier's job holds back the business's later notices.
- Plausible mutation: Classify timeouts or expired unresolved send leases as ordinary retryable failures.

### JOB-06: Delivery evidence never moves backwards; an explicit resend creates a new logical delivery.

- Fails if: A late answer without an identity erases the known provider identity, a send counts as delivery, a person marks their own email notice opened through the id in its Message-ID (turning a send of unknown outcome into a confirmed one), or a resend reuses the old deduplication key, or a notice refused for good for a reason a person can act on (an address the mail server refuses) is left where no alert, resend or abandon reaches it.
- Plausible mutation: Reuse the first generation's idempotency key for an authorised resend.

## Audit

### AUDIT-01: Security-sensitive actions produce durable audit records that runtime roles cannot rewrite or erase.

- Fails if: A sensitive export leaves no audit evidence, or application SQL access can update, delete or truncate its trail.
- Plausible mutation: Grant runtime roles mutation privileges on audit events.

### AUDIT-02: Concurrent audit writers preserve one valid chain per business.

- Fails if: Two writers use the same predecessor and create a fork, lose events or leave an unverifiable chain.
- Plausible mutation: Calculate and append the next event without serializing access to the chain head.

### AUDIT-03: Verification detects changed, removed or reordered audit events.

- Fails if: Stored audit evidence is altered and verification still reports a valid chain.
- Plausible mutation: Verify only stored hash formatting without recomputing event hashes and predecessor links.

## Operations

### OPS-01: Remote database connections verify server identity, including backup and restore tooling.

- Fails if: Production accepts an encrypted connection to an unverified database server or starts with an unreadable trust certificate.
- Plausible mutation: Accept encryption-only database transport instead of full server verification.

### OPS-02: Secrets enter through controlled runtime configuration and never become image contents or captured build output.

- Fails if: A local environment file is copied into an image, or image inspection misses a secret canary in an early layer segment.
- Plausible mutation: Replace allowlisted image copies with a copy of the complete repository tree.

### OPS-03: Released components use tested image identities and reproducible, hash-locked dependencies.

- Fails if: Deployment installs dependencies different from those checked by CI, or a lock omits a declared dependency’s integrity hashes, or CI runs an action by a movable tag rather than its commit.
- Few dependencies: Web Push, the ClamAV client, Greek holidays and `.env` are our own code; witnesses `test_notice.py` (RFC 8291 Appendix A, VAPID), `test_file.py` (ClamAV protocol), `test_deadlines.py` (holidays).
- Plausible mutation: Install production requirements from an unhashed requirements file.

### OPS-04: Deploy, rollback and restore control every executor, including the courier, before changing shared state.

- Fails if: An old courier sends during restoration, a worker continues writing with code incompatible with the changing database, or an upgrade drops work the old code has not processed yet, including work the old code accepts while the migration runs.
- Plausible mutation: Omit the courier from lifecycle stop, image replacement or restart lists.

### OPS-05: Recovery is proven on a clean host using separately held backups and independently held current and historical keys.

- Fails if: Recovery depends on secrets available only on the failed host, restored ciphertext lacks its old key, or database and object snapshots disagree.
- Plausible mutation: Back up the database and objects while excluding historical key recovery from the restore drill.

### OPS-06: Rollback requires a rehearsed compatible downgrade; otherwise recovery uses a verified restore.

- Fails if: An earlier image starts against a schema or data transformation it cannot safely interpret.
- Plausible mutation: Permit rollback to any previous image without checking its rehearsed database compatibility.

### OPS-07: Operational reports expose counts, ages and failure classes without client content or recipient identifiers.

- Fails if: Monitoring or alert output includes message text, document contents, notification identifiers or recipient contact details. A send refused for good is counted by its failure class, never by address.
- Plausible mutation: Serialize failing notification rows into the operations report instead of reporting aggregate counts.

### OPS-08: The public status page says one word, fails closed, and no request can make it say the server is well.

- Scope: `GET /health/status/` (`core/heartbeat.py`, MONITORING.md). `businesses_heartbeat` holds no client data and
  has no row policy; the web role reads it and only the worker role writes it (`deploy/grants.sql`).
- Fails if: The page answers anything but `ok` or `degraded` (a count, a reason, a name, a time, a version); it says
  `ok` while the database does not answer, a part never reported or reported too long ago, or the last operations
  report raised an alert about the server (a mail relay that cannot be reached is one: `mail_relay_unreachable`);
  it says `degraded` only because a notice waits for a person's decision or the relay refused one address
  (`OFFICE_DECISIONS`, `ops_report.py`), which stays the monitor's alert; an error becomes an exception page; anonymous requests make it read the database more than
  once in 30 seconds for each web process; or the web role can write a heartbeat.
- Plausible mutation: Put the reasons in the answer, treat a missing heartbeat as well, or leave the table's default
  rights with the web role.

### OPS-09: The security log holds one line for each refused sign-in or key, with the server's own ids and the client's address only, and changes no answer.

- Scope: logger `techmerion.security` (`core/security_log.py`, MONITORING.md): refused sign-ins (also a device key refused when the sign-in page asks about it, DEVICE-12) and activations, a
  session without its device, refused office and service keys, the app's rate limits.
- Fails if: A refusal of these kinds leaves no line or more than one; a line holds a secret, a token, a key, a PIN,
  a cookie, an email, a name, an ΑΦΜ, an activation link's id or anything that was sent; an id is written that
  is not the server's own (read from its database or its session); or writing the line changes an answer or raises.
- Plausible mutation: Log the DomainError's message or the request's headers, or take the device id from the cookie
  as sent.

## v2 rules ("none yet" marks the ones still to build)

### V2-01: Messages, office notes and the clients' own files stay on the server 30 days from when they were offered, then leave once the office archive holds their current envelope and no server work needs them; only a tombstone stays.

- Fails if: An item leaves before its 30 days, or while the archive lacks its current envelope or server work (an AI job, a draft in review, an open publication, a pending approval) still needs it; an item offered before the purge was switched on leaves before 30 days after that; a publication, a release or a transcript does not restart the 30 days; a failed delete of a stored object is not tried again, or one object that keeps failing holds up the others; a tombstone blocks a retry, a task assignment, an acceptance or a data export; or a purged item is still served or processed. Witnesses: `tests/rules/test_relay.py`.
- Plausible mutation: Count the 30 days from upload when the purge was switched on later, ignore holds, or delete the storage object together with the row before a download that passed its gate completes.

### V2-02: Nothing leaves the relay before the office archive has acknowledged its current copy; the archive's delay is reported.

- Fails if: The server purges an item the archive has not acknowledged with the current hash, or the 30 days purge it anyway; the office is not told (or cannot see the alert); or the archive's alert stays open after it caught up, or closes while it still lacks an item. Witnesses: `tests/rules/test_relay.py`; the whole loop with the office's own tool (offered, copied to its disk, acknowledged, only then purged; unacknowledged: kept, with `archive_behind`): `test_an_item_leaves_the_server_only_once_the_offices_copy_exists_and_was_acknowledged` in `tests/rules/test_office_archive.py`.
- Plausible mutation: Treat the archive as delivered without its acknowledgement, or purge at 30 days whatever the archive holds.

### V2-03: Nothing is pushed to a device; people open or download what they ask for, through the pages' read rules and the release gate.

- Fails if: A device route lists, fetches or acknowledges content outside the pages (the removed `sync/` API answers), or a file reaches a device without a person asking for it on a page that applies their current rights. Witnesses: `test_devices_have_no_sync_of_their_own` in `tests/rules/test_relay.py`; EGRESS-01.
- Plausible mutation: Bring back a device listing that skips the pages' read rules.

### V2-04: An approval ("Συμφωνώ") authorises one named filing: the authority, the period and the exact text shown, kept with its digest.

- Fails if: An approval is reused for another filing or period, a "Συμφωνώ" counts for words other than those on the approver's screen, the text the person saw cannot be shown later, or office staff name themselves approver and agree in the client's place.
- Plausible mutation: Record the approval against the obligation alone, without the authority, period and text digest.

### V2-05: Server copies of content end with the work that needed them.

- Fails if: An applied, failed or stale AI job keeps its input or result, a draft out of review keeps its text, or a purge leaves the content in a job payload or a draft. A transcript is kept once, on its recording. A finished task ends its question's queued and leased draft jobs, and a job reads its files only while still wanted.
- Plausible mutation: Empty the payloads only when the relay switch is on, or keep the input of a job the deadline made stale.

### V2-06: The office's files leave the server 30 days after their publication, downloaded or not; a pending approval keeps its file until it is decided.

- Fails if: A published office file is served after its 30 days, the sweep leaves it there while the relay switch is off, or a file is purged while an approval of it waits. Witnesses: `tests/rules/test_folder.py`.
- Plausible mutation: Count the 30 days from the last download, or expire the folder only with `RELAY_PURGE` on.

## The office archive

Witnesses: `tests/rules/test_archive.py` (the server's four routes under `/b/<business id>/internal/archive/`) and `tests/rules/test_office_archive.py` (the office's tool, `tools/office_archive.py`, whose requests reach the app through the test client as from the private listener). Built, not switched on: `RELAY_PURGE` stays off until the archive has run and holds everything. Each rule was checked once against the mutations named here: every one failed a witness.

### ARCHIVE-01: The archive's routes open only to a live key with `relay:archive`, for the businesses that key names, on the private listener from an allowed address; the scope is issued alone and opens nothing else.

- Fails if: A key without the scope (the worker's, the folders', an office key, none) lists, fetches or acknowledges; the archive's key opens any other service route, a page or the office API; `issue_service_key` puts `relay:archive` beside another scope; the key reaches a business it does not name (404, as for an unknown one); a route answers on the public listener, or to an address outside `PRIVATE_WORKER_NETWORKS`, whatever headers the caller sends (403; DEVICE-07); a revoked or expired key gets an answer, or one revoked while an item was being read still gets it (KEY-01); a route takes another method than its own.
- Plausible mutation: Drop `private=True` from one route, compare the key's scopes with any instead of the route's own, skip the key's business list, or let `issue_service_key` combine the scope.

### ARCHIVE-02: Only an acknowledgement that names the current envelope's exact SHA-256 counts as the office's copy; listing and fetching never do.

- Fails if: Listing, or fetching an envelope or a file's bytes, records the archive's delivery; an acknowledgement with another hash, an earlier envelope's hash (a transcript arrived since), no hash or something that is not text counts (409 `envelope_changed`); an item that left is listed, served or acknowledged (410 on every route); what is not offered (an office file not yet published, an upload still in quarantine, another business's item) answers anything but 404; a file that left or changed while its bytes were being read is served; the bytes served are not the ones whose SHA-256 and size the acknowledged envelope names; an acknowledgement longer than 256 bytes is read (413); a cursor that names no item of the business starts the listing over (400), or a page beyond the end returns anything.
- Plausible mutation: Acknowledge inside the fetch, skip the hash comparison in `relay.acknowledge`, serve the first read of a file without reading its row again under the lock, or treat an unknown cursor as none.

### ARCHIVE-03: Every read by the archive is in the client's audit trail with the key that made it, and the incident switches stop the archive as they stop everyone.

- Fails if: An envelope or a file's bytes leave without a `relay.fetched` record carrying `service_credential_id`, or an acknowledgement without `relay.archived`; with downloads paused the archive still reads content, or with the business read-only it reads or acknowledges (423). The archive then falls behind, which keeps items on the server: the safe side.
- Plausible mutation: Drop the `record` or the `check_download()` from one route.

### ARCHIVE-04: The office's tool acknowledges only a copy that is on its disk, read back from it, and exactly what the acknowledged hash names; it may be stopped anywhere.

- Fails if: A run stopped at any point (before or after the envelope's request, between a file and its envelope, before the index is written, before or after the acknowledgement) leaves the server holding an acknowledgement whose copy is not on the disk, or a later run cannot finish it; bytes whose SHA-256 or length differ from the envelope's, an envelope whose bytes differ from the hash the server named for them, a whole envelope of another item, kind or business, or one with no hash named is stored or acknowledged; a copy the disk did not keep as written is acknowledged; an answer that is not exactly `{"archived": true}` (a sign-in page, a redirect) is taken as the server's confirmation; an acknowledgement the server lost is not given again from the copy on the disk; an envelope that changed replaces the earlier copy instead of being kept beside it; a paused client stops the others.
- Plausible mutation: Acknowledge by the listing's hash before the fetch, drop the read-back before the acknowledgement, or compare only the length of a file.

### ARCHIVE-05: The tool never deletes or replaces a file of the archive and writes nowhere outside the archive folder, whatever names the server sends.

- Fails if: A file name from the server (separators, `..`, a drive or a network path, a reserved device name, control or right-to-left characters, a dot or space at its end, 300 characters) leads out of its month's folder, makes a path longer than 160 characters under the archive folder, or keeps an ending that runs or renders (a program, a macro document, a web page: kept as `.bin` or `.html.txt`); an existing file is written over (another item of the same name and day, a file the office put there, a copy somebody altered); a client's folder that is a link or a junction leading elsewhere is written through; a path of the index that leads out of the folder is read; two runs write one folder at once.
- Plausible mutation: Move a copy into place with `os.replace`, join the server's name unchanged, or skip the check of where a folder really leads.

### ARCHIVE-06: `verify` names every missing or altered copy; the tool's key goes only to the address it was given and is never shown; each outcome has its exit code.

- Fails if: `verify` exits 0 with a copy missing or altered, or with no index or an unreadable one, or changes a file; `status` prints a client, an id or a file's name; the key is printed, stored in the index or a copy, taken as an argument, sent after a redirect or through a proxy named in the environment, or sent to an address that is not https (http for localhost only) or that names a user; a key file with another scope, with more than `relay:archive`, without a key or expired sends any request; a refusal a person must act on (the key, the private network, a redirect, a folder leading elsewhere) ends with another code than 2, a damaged copy with another than 3, a server that does not answer with another than 4.
- Plausible mutation: Let the client follow redirects, have `verify` check that files exist only, or skip the key file's scope.

## The office's keys and its assistant

Witnesses: `tests/rules/test_office_api.py` (OFFICEAPI) and `tests/rules/test_office_mcp.py` (OFFICEMCP).

### KEY-01: A key works only while unrevoked, unexpired and its assistant an active member of staff, only for the scopes it names and only from the networks it names; the server keeps only its hash.

- Fails if: A revoked or expired key, or a key of a deactivated assistant, is accepted; a key reaches a call its scopes do not name or is used from another address than the ones it names; the secret is stored or shown again; or the answer to a refused key says why (unknown, expired, revoked and deactivated all answer the same 401). Wrong keys from one address are slowed down (30 in five minutes) and one key is limited to 240 calls a minute.
- Plausible mutation: Check expiry and revocation only when the key is made, or compare the scopes with any instead of the one the call needs.
- Also checked when the call or phase ends: a key revoked while a file was read gets nothing; witness `test_job.py::test_a_worker_key_revoked_while_a_file_is_read_takes_no_bytes`.

### KEY-02: A key acts only as the firm's assistant, inside each client's own space, by that client's pages' rules; a revocation that committed while a call waited wins.

- Fails if: A key reads or writes at a client the assistant is not a member of, or another firm's client; a call skips the membership, the rights (payroll included), the read-only switch or the download switch; a write goes ahead after a revocation, an expiry or a deactivation that committed while it waited for the client's lock; or one item of a batch changes another client's data when it fails.
- Plausible mutation: Look up clients by ΑΦΜ across the database instead of the assistant's memberships, or check the key only before waiting for the lock.
- Also fails if: a key revoked, or a browser device locked, while a read's answer was being built still receives it; reads check the key and the device again after reading.

### KEY-03: The assistant never signs in and never administers.

- Fails if: An activation link or device invitation is issued for the assistant, an invitation for it is consumed, it is added as staff by email, it is made or reinstated as an administrator, it receives notices, or a person can sign in as it.
- Plausible mutation: Let `issue_invitation` or `reinstate_staff` treat the assistant as any member of staff.

### KEY-04: Reading a client's content through a key is recorded and changes nothing the office's people see.

- Fails if: Reading messages or listing files leaves no audit record naming the key, marks a message read, or a call's audit records lack `office_key_id`. What waits at a client names work by title, never what the client wrote.
- Plausible mutation: Reuse the inbox's read path, which marks messages read.

### KEY-05: The agent connector sends the key only to the configured app address and touches only its own folders.

- Fails if: The connector follows a redirect (carrying the key elsewhere), starts with an address that is not https (http only for localhost) or has a path, prints the key, writes a download outside its folder (through a link or a junction named for a client too) or over an existing file, saves a file whose SHA-256 differs from the server's, sends a file from outside `TECHMERION_SEND_FOLDER`, or reaches for a path outside it (a network one included) before refusing it.
- Plausible mutation: Use urllib's default opener, which follows redirects with the Authorization header.

### KEY-06: A client's record is read only by the office's administrators and keys that allow `activity:read`, each line by the reader's current rights, and every read is itself recorded.

- Fails if: A member of staff who is not an administrator, the client's own people, or a key without `activity:read` reads the record; a new key allows `activity:read` without the administrator ticking it; a line names a file, report, message or deadline the reader's rights at the client would hide on the pages, or holds what anyone wrote; an approval the client's people asked of each other shows; the time is the row's own instead of the one the chain vouches for; a period over a year is served; the export or an API read leaves no audit record; access taken away while the export streams still lets later parts out (EGRESS-01). Witnesses: `tests/rules/test_activity.py`.
- Plausible mutation: Query `AuditEvent` for the client and print every row's `object_id` and metadata, check rights once before streaming, or name approvals by `visible_approvals` alone instead of what the office follows.
- Also fails if: a cell Excel would read as a formula, after spaces or in a full-width form, leaves unmarked; a cursor past the chain's head makes work beyond it; a device that never opened this client is named by the name its holder typed.

### KEY-07: A new key that reads the clients' messages and files lasts 30 days, or is tied to the office's own addresses.

- Fails if: A key with `content:read` is made for 90 or 365 days with no address list, or with one that fences nothing (wider than /16 for IPv4 or /48 for IPv6, `0.0.0.0/0` included, or an IPv6 range that holds IPv4 addresses inside it, such as `::ffff:0:0/96`), by the office page, a script with the administrator's session or any other caller of `assistant.issue_key`; the refusal is not said in Greek with what to choose instead, or leaves a key or the assistant's person behind; a scope that serves clients' content is not in `CONTENT_SCOPES` (each new scope is classified in the witness); a key that reads no content, or one of 30 days, is refused or made differently than before; a key made before the rule stops working before it expires; or `issue_service_key` gives a credential more than 30 days. Witnesses: `tests/rules/test_office_keys.py`.
- Plausible mutation: Count any address list as a restriction (drop the prefix check in `check_reach`), or drop the `check_reach` call from `issue_key`.

### TENANT-06: The office's kept counts are read only by their own person and counted with each reader's current rights.

- Fails if: One member of staff reads another's `OfficeDigest` rows, a row counted with rights the person no longer holds is shown without counting again, or a count includes what the person's rights would hide on the pages (a payroll task, a payroll deadline or its alert). Witnesses: `tests/rules/test_office.py` (OFFICE-13).
- Plausible mutation: Count once per client for everyone, or drop the `own_read` row policy.

## More witnesses

- RIGHTS-06: a clerk cannot add or withdraw the approved answers (`test_office.py`); the office's administrator ends
  an owner's access, a client's owner cannot (`test_rights.py`).
- EGRESS-01b: an office API answer or a CSV chunk built after its reader was removed is not sent (`test_office_api.py`,
  `test_activity.py`).
- RIGHTS-03: a client cannot attach a file they did not send (`test_rights.py`); a client file's content never becomes
  a task title (`test_file.py`).
- FILE-01, FILE-04: a ZIP with a member name twice, or a member whose CRC fails, is refused (`test_file.py`).
- TENANT-01: every scoped table has exactly its four tenant policies, with named exceptions (`test_tenant.py`).
- JOB-03: every message form carries a send code (`test_job.py`).
- DEVICE-06: a replacement cancels the person's links before it locks the device (`accounts.replace_or_check_devices`).

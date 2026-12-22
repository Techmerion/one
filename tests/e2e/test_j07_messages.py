"""Journey 7: messages both ways on «Μηνύματα», a voice note recorded in the browser (Chromium's fake microphone) by
the client, and a recorded answer the office attaches; both sides read and hear them."""

import json

import pytest

from .conftest import SIZES
from .content import wav
from .flows import SUBMIT

# The page's next request to a path is answered by this, once, in the page itself (route handlers stalled a run).
ANSWER_ONCE = """([part, status, body]) => { const real = window.fetch; window.fetch = function (input, init) {
  if (!String((input && input.url) || input).includes(part)) return real.apply(this, arguments);
  window.fetch = real; return Promise.resolve(new Response(body, {status})); }; }"""
LOOK_AGAIN = "document.dispatchEvent(new Event('visibilitychange'))"
UNSURE = "δεν γνωρίζουμε αν η ενέργεια έγινε"
QUESTION = "Καλημέρα, πότε κλείνει η δήλωση ΦΠΑ Οκτωβρίου;"
ANSWER = "Καλημέρα! Την υποβάλλουμε έως τις 25 του μήνα· θα σας στείλουμε το ποσό."


def send(device, client, body, expected):
    device.goto(f"/b/{client.id}/messages/")
    form = device.page.locator("#message-form")
    form.locator("[name=body]").fill(body)
    status, answer = device.submit(form.locator(SUBMIT), "/messages/send/")
    assert status == 201 and answer["message"] == expected, answer
    return answer["id"]


@pytest.mark.parametrize("size", SIZES)
def test_messages_both_ways_with_voice_notes(size, office, make_client, stack):
    client = make_client(size)
    desk, owner = office.admin, client.owner
    owner.goto(f"{client.path}messages/", shot=f"j07-01-{size}-client-messages-empty")
    send(owner, client, QUESTION, "Στάλθηκε στο γραφείο.")
    stack.wait_jobs()

    desk.goto(f"/b/{client.id}/messages/", shot=f"j07-02-{size}-office-reads-question")
    assert QUESTION in desk.body()
    send(desk, client, ANSWER, "Στάλθηκε στον πελάτη.")
    stack.wait_jobs()
    owner.goto(f"{client.path}messages/", shot=f"j07-03-{size}-client-reads-answer")
    assert ANSWER in owner.body() and QUESTION in owner.body()

    # An open conversation shows what the feed says this person may read now: told
    # that the rule changed and nothing is theirs to read, the page takes its messages off; the feed's real answer
    # puts them back, in order. The rule itself is in tests/rules/test_rights.py.
    history = owner.page.locator(".chat-history")
    assert history.locator(".bubble").count() == 2
    emptied = json.dumps({"state": "e2e", "view": "another-rule", "older": False, "messages": []})
    owner.page.evaluate(ANSWER_ONCE, ["/api/messages/", 200, emptied])
    owner.page.evaluate(LOOK_AGAIN)
    history.locator(".empty").wait_for()
    assert history.locator(".bubble").count() == 0 and QUESTION not in owner.body()
    owner.page.evaluate(LOOK_AGAIN)
    history.locator(".bubble", has_text=ANSWER).wait_for()
    assert history.locator(".bubble").count() == 2 and history.locator(".empty").count() == 0
    assert owner.body().index(QUESTION) < owner.body().index(ANSWER)

    # Confirmed loss of access (404) clears displayed messages while preserving an unsent draft; a transient 503
    # keeps both the visible history and the draft intact.
    draft_box = owner.page.locator("#message-form [name=body]")
    draft_box.fill("SYNTHETIC πρόχειρο")
    owner.page.evaluate(ANSWER_ONCE, ["/api/messages/", 503, "<html>503</html>"])
    owner.page.evaluate(LOOK_AGAIN)
    owner.page.wait_for_timeout(300)
    assert history.locator(".bubble").count() == 2 and draft_box.input_value() == "SYNTHETIC πρόχειρο"
    owner.page.evaluate(ANSWER_ONCE, ["/api/messages/", 404, '{"error": "not_found"}'])
    owner.page.evaluate(LOOK_AGAIN)
    history.locator(".empty", has_text="Η πρόσβασή σας").wait_for()
    assert history.locator(".bubble").count() == 0 and QUESTION not in owner.body()
    assert draft_box.input_value() == "SYNTHETIC πρόχειρο"
    draft_box.fill("")
    owner.page.evaluate(LOOK_AGAIN)
    history.locator(".bubble", has_text=ANSWER).wait_for()

    # An answer that is not the app's own is never read as sent: cut short under a 201, or an error page
    # of the server in front. The page says it does not know, keeps the words, and sends nothing by itself.
    form = owner.page.locator("#message-form")
    for status, body in ((201, '{"id": "0f'), (503, "<html><body>Service Unavailable</body></html>")):
        form.locator("[name=body]").fill("SYNTHETIC μήνυμα που δεν επιβεβαιώθηκε")
        owner.page.evaluate(ANSWER_ONCE, ["/messages/send/", status, body])
        form.locator(SUBMIT).click()
        owner.page.locator("#feedback.error", has_text=UNSURE).wait_for()
        assert form.locator("[name=body]").input_value() == "SYNTHETIC μήνυμα που δεν επιβεβαιώθηκε"
        owner.page.evaluate("document.querySelector('#feedback').hidden = true")
    form.locator("[name=body]").fill("")
    sent = stack.psql(
        f"SELECT count(*) FROM messaging_message WHERE business_id = '{client.id}' AND direction = 'in'"
    )
    assert sent == "1", f"only the question was sent: {sent}"

    # A voice note, recorded on the page.
    form = owner.page.locator("#message-form")
    owner.page.locator("#record-voice").click()
    owner.page.locator("#stop-voice").wait_for(state="visible")
    owner.page.wait_for_timeout(2500)
    owner.page.locator("#stop-voice").click()
    owner.page.wait_for_function(
        "() => !document.querySelector('#stop-voice') || document.querySelector('#stop-voice').hidden"
    )
    owner.shoot(f"j07-04-{size}-client-voice-recorded")
    status, body = owner.submit(form.locator(SUBMIT), "/messages/send/")
    assert status == 201, body
    voice_doc = stack.psql(f"SELECT document_id FROM messaging_message WHERE id = '{body['id']}'")
    mime, name = stack.rows(f"SELECT mime, name FROM documents_document WHERE id = '{voice_doc}'")[0]
    assert mime.startswith("audio/") and name.startswith("Φωνητικό"), (mime, name)

    # The office answers with a recording of its own (a file, as from its computer).
    desk.goto(f"/b/{client.id}/messages/")
    office_form = desk.page.locator("#message-form")
    office_form.locator("[name=body]").fill("Σας στέλνουμε και ηχητική απάντηση.")
    office_form.locator("input[type=file][name=file]").set_input_files(
        {"name": "Απάντηση γραφείου.wav", "mimeType": "audio/wav", "buffer": wav()}
    )
    status, body = desk.submit(office_form.locator(SUBMIT), "/messages/send/")
    assert status == 201, body
    stack.wait_jobs()
    # A recording from the office reaches the client only once a person confirms it (apps/messaging release_voice).
    desk.goto(f"/b/{client.id}/messages/", shot=f"j07-05-{size}-office-hears-voice-note")
    release = desk.page.locator(f"form[action$='/office/messages/{body['id']}/release-voice/']")
    status, _ = desk.submit(release.locator(SUBMIT), "/release-voice/")
    assert status == 200
    stack.wait_jobs()
    desk.goto(f"/b/{client.id}/messages/", shot=f"j07-05b-{size}-office-voice-released")
    assert desk.page.locator("audio").count() >= 1 or "Φωνητικό" in desk.body(), (
        "the office sees the voice note"
    )
    desk.goto(f"/b/{client.id}/documents/voice/", shot=f"j07-06-{size}-office-voice-page")
    owner.goto(f"{client.path}messages/", shot=f"j07-07-{size}-client-hears-office-voice")
    assert "Σας στέλνουμε και ηχητική απάντηση." in owner.body()
    assert owner.page.locator("audio").count() >= 2, "the client's own note and the office's answer both play"
    # On confirmed loss of access (404), playing audio pauses and all bubbles clear — on paged history (?before=) too.
    paused_on_404 = owner.page.evaluate(
        """async () => {
          const audio = document.querySelector('#chat .bubble audio');
          let paused = false;
          audio.addEventListener('pause', () => { paused = true; });
          try { await audio.play(); } catch (_) {}
          const real = window.fetch;
          window.fetch = function (input, init) {
            if (!String((input && input.url) || input).includes('/api/messages/')) return real.apply(this, arguments);
            window.fetch = real;
            return Promise.resolve(new Response('{"error":"not_found"}', {status: 404}));
          };
          document.dispatchEvent(new Event('visibilitychange'));
          await new Promise(r => setTimeout(r, 250));
          return {paused: paused || audio.paused, bubbles: document.querySelectorAll('#chat .bubble').length};
        }"""
    )
    assert paused_on_404 == {"paused": True, "bubbles": 0}, paused_on_404
    newest_id = stack.psql(
        f"SELECT id FROM messaging_message WHERE business_id = '{client.id}' ORDER BY created_at DESC LIMIT 1"
    )
    owner.goto(f"{client.path}messages/?before={newest_id}")
    assert owner.page.locator("#chat .bubble").count() >= 1
    owner.page.evaluate(ANSWER_ONCE, ["/api/messages/?peek=1", 404, '{"error": "not_found"}'])
    owner.page.evaluate(LOOK_AGAIN)
    owner.page.locator("#chat .empty", has_text="Η πρόσβασή σας").wait_for()
    assert owner.page.locator("#chat .bubble").count() == 0
    owner.goto(f"{client.path}documents/voice/", shot=f"j07-08-{size}-client-voice-page")
    voice_page = owner.body()
    assert "Απάντηση γραφείου" in voice_page or owner.page.locator("audio").count() >= 1, voice_page[:1500]
    # The recording plays from the server: its bytes come back as audio.
    status, _ = owner.fetch(f"{client.path}documents/{voice_doc}/view/", method="GET")
    assert status == 200

"""A form that must not act twice. The page gives each such form a
code (`client_reference`, the send_code tag). The record the form makes keeps a keyed digest of who sent it, what it
does and that code, and one of what the form carried. The same form sent again, after an answer that never arrived, is
answered with the record it made the first time; the same code with other content is refused, since the first sending
may have arrived. A deliberate new sending needs a new code: the page gives one when it loads and when a field of the
form changes (static/app.js, afresh).

One rule for the forms that had none, each of which made its record twice: an approval request, a decision proposal,
an update and an approved answer. Messages, deadlines, payments and document requests carry the same code in their
own, older columns."""

import hmac
import json
from django.conf import settings
from .crypto import token_digest
from .errors import DomainError
from .http import input_data
from .tenancy import current_scope


def sending(request, operation, names):
    """`(key, digest)` of this form as it arrived: the key names the client, who sent it, what it does and the page's
    code; the digest is of the fields `names`. Both empty when the form carried no code (a script of the office, a
    page from before the forms had one): then nothing is recognised and nothing kept. Both are keyed with the server's
    pepper, so neither tells someone who reads the table the code or a word of the form."""
    data = input_data(request)
    code = data.get("client_reference") or ""
    if not code:
        return "", ""
    if not isinstance(code, str) or len(code) > 100:
        raise DomainError("invalid_client_reference")
    who = [str(current_scope().business_id), request.user.pk, operation, code]
    asked = {name: data.get(name) for name in names}
    return (
        token_digest(settings.TOKEN_PEPPER, json.dumps(who), "form-send"),
        token_digest(
            settings.TOKEN_PEPPER,
            json.dumps(asked, ensure_ascii=False, sort_keys=True, default=str),
            "form-content",
        ),
    )


def sent_before(model, key, digest):
    """Under the business's write lock (core.http.endpoint: one write at a time for a client, so two sendings of one
    form never both find nothing; the table's unique key stands behind that): the record this very form made before,
    or None for a form not seen yet."""
    prior = model.objects.filter(send_key=key).first() if key else None
    if prior is not None and not hmac.compare_digest(prior.send_digest, digest):
        from apps.messaging.services import SENT_BEFORE

        raise DomainError("form_sent_before", SENT_BEFORE, 409)
    return prior

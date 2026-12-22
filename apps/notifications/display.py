"""Notices as people read them: one row per notice, whatever
the number of people and channels it went to, and the kind of each, which sets how it is shown."""

from collections import Counter

# The first part of an event key names what the notice is about.
KINDS = {
    "obligation-created": "deadline",
    "obligation": "deadline",
    "publication": "file",
    "withdrawn": "file",
    "publication-exception": "file",
    "publication-review": "file",
    "message": "message",
    "reply": "message",
    "approval": "decision",
    "approval-decided": "decision",
    "approval-ended": "decision",  # its report was replaced before an answer (approvals.retire_replaced)
    "decision": "decision",
    "update": "news",
    # Documents the office asked for (document_requests.py), and a client's answer to whoever asked.
    "request-created": "file",
    "request": "file",
    "request-answered": "file",
    "security": "account",
}
KIND_LABELS = {
    "deadline": "Προθεσμία",
    "file": "Αρχείο",
    "message": "Μήνυμα",
    "decision": "Απόφαση ή έγκριση",
    "news": "Ενημέρωση",
    "account": "Ασφάλεια",
}  # devices and who opens the business (security.py)
PROBLEM = {"failed", "blocked", "unknown", "undelivered"}
ORDER = ["undelivered", "unknown", "failed", "blocked", "queued", "sent", "delivered", "opened", "cancelled"]


def notice_kind(event_key):
    return KINDS.get(str(event_key).split(":", 1)[0], "account")


def grouped(notifications, office_people):
    """One row per event key, in the order given (newest first): when it was made, its kind and words, who it went to,
    whether only the office got it, and each channel's outcomes counted. An in-app notice read counts as opened."""
    rows = {}
    for item in notifications:
        # A push copy's key ends with its device binding's id (services.notify): it is the same notice.
        event_key = item.event_key.rsplit(":", 1)[0] if item.channel == "webpush" else item.event_key
        row = rows.get(event_key)
        if row is None:
            kind = notice_kind(event_key)
            row = rows[event_key] = {
                "kind": kind,
                "kind_label": KIND_LABELS[kind],
                "texts": set(),
                "at": item.created_at,
                "people": {},
                "channels": {},
                "office": True,
                "security": event_key.startswith("security:"),
            }
        row["texts"].add(
            item.action_text
        )  # a security notice says it one way to the owner, another to the person
        row["at"] = min(row["at"], item.created_at)
        row["people"][item.recipient_id] = item.recipient.email
        row["office"] = row["office"] and item.recipient_id in office_people
        state = "opened" if item.opened_at and item.status not in PROBLEM | {"cancelled"} else item.status
        row["channels"].setdefault(item.channel, Counter())[state] += 1
    for row in rows.values():
        # Each wording once, in a fixed order: the row showed whichever its first copy had, which changed between
        # loads (copies made in one moment come in their ids' order).
        row["text"] = " — ".join(sorted(row.pop("texts")))
        row["people"] = sorted(row["people"].values())
        row["channels"] = [
            {
                "channel": channel,
                "states": sorted(
                    states.items(), key=lambda s: ORDER.index(s[0]) if s[0] in ORDER else len(ORDER)
                ),
                "problem": bool(PROBLEM & set(states)),
            }
            for channel, states in sorted(row["channels"].items())
        ]
        row["problem"] = any(channel["problem"] for channel in row["channels"])
    return list(rows.values())

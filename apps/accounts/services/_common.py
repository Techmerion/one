"""Shared low-level account service constants and helpers (acyclic leaf module)."""

import sys
import uuid


def _pkg():
    """Return the apps.accounts.services package so package-level monkeypatches apply across submodules."""
    return sys.modules["apps.accounts.services"]


# The PIN. Six digits the person chooses at activation, typed twice,
# then asked at every sign-in on that device. It opens One only together with the device key cookie, so a fake page
# that learns it has nothing to sign in with; the fifth wrong one in a row locks the device, and a new link from the
# office activates it again, with a new PIN. A forgotten PIN is the same new link.
PIN_TRIES = 5

# Locked, or the browser forgot it: the server cannot tell which.
DEVICE_GONE = (
    "Η συσκευή δεν αναγνωρίστηκε: ίσως κλειδώθηκε ή το πρόγραμμα περιήγησης ξέχασε τα στοιχεία της. "
    "Ανοίξτε ξανά τον σύνδεσμο για να ενεργοποιηθεί ως νέα συσκευή."
)


def _uuid(value):
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return None

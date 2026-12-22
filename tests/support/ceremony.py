"""A browser walking through activation and sign-in over HTTP, as static/auth.js does: the link, «Αποδέχομαι», then
the PIN the person chooses for the device; sign-in with that PIN."""

import json
import secrets
from django.conf import settings
from django.test import Client
from apps.accounts.services import TERMS_VERSION
from .world import random_ip

JSON = {"accept": "application/json"}


def new_pin():
    """Six digits, as a person chooses them: none the app refuses as obvious (services.obvious_pin)."""
    from apps.accounts.services import obvious_pin

    while True:
        pin = f"{secrets.randbelow(10**6):06d}"
        if not obvious_pin(pin):
            return pin


class Browser:
    def __init__(self, ip=None, csrf=False):
        self.client = Client(enforce_csrf_checks=csrf, REMOTE_ADDR=ip or random_ip())
        self.csrf = csrf

    def _headers(self):
        headers = dict(JSON)
        if self.csrf and "csrftoken" in self.client.cookies:
            headers["x-csrftoken"] = self.client.cookies["csrftoken"].value
        return headers

    def post(self, path, data=None):
        return self.client.post(
            path, data=json.dumps(data or {}), content_type="application/json", headers=self._headers()
        )

    def get(self, path, **kw):
        return self.client.get(path, **kw)

    def cookie(self, name):
        return self.client.cookies[name].value if name in self.client.cookies else None

    def forget_session(self):
        """A new browser session on the same device: the session and binding go, the device key stays."""
        for name in ("techmerion_session", "device_binding"):
            if name in self.client.cookies:
                del self.client.cookies[name]

    # Activation: the link's page, "Αποδέχομαι", then the PIN.
    def start(self, invitation_id, token, terms=TERMS_VERSION):
        self.get(f"/activate/{invitation_id}/")
        return self.post(
            "/auth/activation/start/",
            {"invitation_id": str(invitation_id), "token": token, "terms_version": terms},
        )

    def register(self, activation_id, pin, label="Synthetic phone", repeat=None):
        """The PIN step: `pin` typed twice, or `repeat` the second time."""
        return self.post(
            "/auth/activation/pin/",
            {
                "activation_id": activation_id,
                "pin": pin,
                "repeat": pin if repeat is None else repeat,
                "label": label,
            },
        )

    def activate(self, invitation_id, token, pin=None, **answer):
        """The whole activation; returns (response, the PIN chosen)."""
        pin = pin or new_pin()
        started = self.start(invitation_id, token)
        if started.status_code != 200:
            return started, pin
        finished = self.register(started.json()["activation_id"], pin, **answer)
        if finished.status_code == 200:
            self.get("/")  # as the page does at once (static/auth.js): the device's first use spends its link
        return finished, pin

    def sign_in(self, pin):
        return self.post("/auth/login/", {"pin": pin})


def link_parts(url):
    """(invitation id, token) from an activation link as the office or owner receives it: the full address, which
    works wherever it is pasted (a bare path did not), and the secret only in the fragment."""
    path, _, ticket = url.partition("#ticket=")
    assert path.startswith(settings.PUBLIC_ORIGIN + "/activate/") and ticket, url
    return path.rstrip("/").rsplit("/", 1)[-1], ticket


def device_link(cast, label, by="admin", replace=False, business="A"):
    """The link the office issues for another device of `label` (`replace`: one that replaces the lost ones)."""
    response = cast.client(by).post(
        cast.page(getattr(cast, business), "people/extra-device/"),
        {"person_id": cast.people[label].pk, "replace": "true" if replace else ""},
        headers=JSON,
    )
    assert response.status_code == 201, response.content
    return link_parts(response.json()["activation_url"])

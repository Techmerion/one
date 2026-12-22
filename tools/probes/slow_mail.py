"""An email backend for the probes (EMAIL_BACKEND=tools.probes.slow_mail.Backend): nothing leaves the machine. Each
message waits the seconds written in .runtime/probes/slow_mail.seconds (if any), then only its Message-ID and
recipients are logged to .runtime/probes/mail.log (never the body: invitation emails carry links), so a probe can
count how many times one notice went out."""

import json
import time
from pathlib import Path

from django.core.mail.backends.base import BaseEmailBackend

STATE = Path(__file__).resolve().parents[2] / ".runtime" / "probes"
DELAY = STATE / "slow_mail.seconds"
LOG = STATE / "mail.log"


class Backend(BaseEmailBackend):
    def send_messages(self, messages):
        try:
            delay = float(DELAY.read_text().strip()) if DELAY.exists() else 0.0
        except ValueError:
            delay = 0.0
        for message in messages:
            if delay:
                time.sleep(delay)
            with LOG.open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "t": round(time.time(), 3),
                            "id": message.extra_headers.get("Message-ID", ""),
                            "to": list(message.to),
                        }
                    )
                    + "\n"
                )
        return len(messages)

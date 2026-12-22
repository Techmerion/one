"""The AI worker for the live run: dgx/worker.py's own work_once (claim, heartbeat, input download, result) against
the live server, reached as the edge's private listener reaches it, with a deterministic stand-in for the language
model, as the rule tests use (tests/support/content.py, Model): the publication check reads the AFM and the period
back from the document's text and name; other contracts get fixed synthetic answers. No model or provider is called.

    python tests/e2e/ai_worker.py <origin> <credential file written by issue_service_key>
"""

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["DGX_SYNTHETIC_LOCAL"] = "true"

import httpx  # noqa: E402
import dgx.worker as worker  # noqa: E402
from dgx.contracts import hub_endpoint  # noqa: E402

KINDS = ["publication_check", "draft_reply", "match_update"]


def model(data, contract, lost=None):
    key = re.match(r'\{"(\w+)"', contract).group(1)
    if key == "afm":
        text, name = data.get("document_text", ""), data.get("file_name", "")
        found = re.search(r"AFM\s*(\d{9})", text) or re.search(r"(?<!\d)(\d{9})(?!\d)", name)
        period = re.search(r"20\d{2}-(?:0[1-9]|1[0-2]|Q[1-4])", f"{name} {text}")
        return {
            "afm": found.group(1) if found else "",
            "period": period.group(0) if period else "",
            "evidence": text[:80],
            "conflicts": [],
        }
    if key == "consistent":
        return {"consistent": True, "reason": "synthetic"}
    if key == "text":
        return {
            "text": "Συνθετικό προσχέδιο απάντησης.",
            "sources": [],
            "topic": "unknown",
            "requires_accountant": True,
        }
    if key == "title":
        return {"title": "Συνθετικός τίτλος", "kind": "invoice", "period": "unknown", "afm": "unknown"}
    if key == "approved":
        return {"approved": True, "relevant": True, "reason": "synthetic"}
    raise ValueError("unexpected contract")


def main():
    origin = hub_endpoint(sys.argv[1])
    token = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))["token"]
    worker.llm = model
    headers = {"Authorization": "Bearer " + token, "X-Techmerion-Listener": "private"}
    with httpx.Client(
        base_url=origin, headers=headers, timeout=120, follow_redirects=False, trust_env=False
    ) as hub:
        while True:
            did = False
            try:
                listing = hub.get("/internal/worker/businesses/")
                listing.raise_for_status()
                for business in [str(uuid.UUID(b)) for b in listing.json()["businesses"]]:
                    did = worker.work_once(hub, business, KINDS) or did
            except Exception as exc:
                print("hub unavailable:", type(exc).__name__, flush=True)
            if not did:
                time.sleep(2)


if __name__ == "__main__":
    main()

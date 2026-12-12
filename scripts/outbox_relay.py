"""Send queued Anchorline mail through Gmail SMTP. Runs every 5 minutes in GitHub Actions (.github/workflows/mail-relay.yml).

Why: Render's free plan blocks outbound SMTP ports, so the worker queues reports and acknowledgements in its
database. This job fetches the queue over HTTPS (bearer token), sends each message from the sender mailbox and
marks it sent. It needs only the standard library.

Env: ANCHORLINE_URL, OUTBOX_TOKEN, SENDER_EMAIL, SENDER_APP_PASSWORD, REPORT_TO (allowed recipients:
REPORT_TO and SENDER_EMAIL only). Prints no addresses, bodies or secrets (the Actions log of a public repo is public).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

from anchorline.mail.client import build_message, smtp_send

SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465


def _req(url: str, token: str, method: str = "GET") -> dict:
    r = urllib.request.Request(url, method=method, headers={"Authorization": f"Bearer {token}",
                                                            "User-Agent": "anchorline-outbox-relay"})
    with urllib.request.urlopen(r, timeout=120) as resp:   # 120 s: allows a cold start of the free instance
        return json.loads(resp.read().decode())


def main() -> int:
    base = os.environ["ANCHORLINE_URL"].rstrip("/")
    token = os.environ["OUTBOX_TOKEN"]
    sender, password = os.environ["SENDER_EMAIL"], os.environ["SENDER_APP_PASSWORD"]
    allowed = {a.strip().lower() for a in (os.environ.get("REPORT_TO", ""), sender) if a.strip()}
    msgs = _req(f"{base}/internal/outbox", token)["messages"]
    print(f"{len(msgs)} queued message(s)")
    failures = 0
    for m in msgs:
        if m["to_addr"].strip().lower() not in allowed:
            print(f"id={m['id']}: recipient not allowed; skipped")
            _req(f"{base}/internal/outbox/{m['id']}/failed", token, "POST")
            failures += 1
            continue
        msg = build_message(sender, m["to_addr"], m["subject"], m["text_body"], m.get("html_body"),
                            m.get("in_reply_to"), m["message_id"])
        try:
            smtp_send(SMTP_HOST, SMTP_PORT, sender, password, msg)
        except Exception as e:  # noqa: BLE001 - report and keep going
            print(f"id={m['id']}: send failed ({type(e).__name__})")
            _req(f"{base}/internal/outbox/{m['id']}/failed", token, "POST")
            failures += 1
            continue
        _req(f"{base}/internal/outbox/{m['id']}/sent", token, "POST")
        print(f"id={m['id']}: sent")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

"""IMAP (read) + SMTP (send) for a Gmail / Google Workspace mailbox using an App Password."""
from __future__ import annotations

import email
import urllib.error
import imaplib
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage, Message
from email.utils import make_msgid, formatdate

log = logging.getLogger("anchorline.mail")


def build_message(sender: str, to: str, subject: str, text: str, html: str | None = None,
                  in_reply_to: str | None = None, message_id: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = message_id or make_msgid(domain=(sender or "anchorline.local").split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


def smtp_send(host: str, port: int, user: str, password: str, msg: EmailMessage) -> None:
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)


def enqueue(conn, msg: EmailMessage, text: str, html: str | None) -> None:
    """Queue a message for scripts/outbox_relay.py (used where outbound SMTP is blocked, e.g. Render free)."""
    from datetime import datetime, timezone
    conn.execute("INSERT OR IGNORE INTO outbox(message_id, created_at, to_addr, subject, text_body, html_body, in_reply_to)"
                 " VALUES (?,?,?,?,?,?,?)", (msg["Message-ID"], datetime.now(timezone.utc).isoformat(), msg["To"],
                                             msg["Subject"], text, html, msg["In-Reply-To"]))


RELAY_WORKFLOW = "mail-relay.yml"


def dispatch_relay(wait: bool = False) -> int | None:
    """Ask GitHub to run the mail-relay workflow now, instead of waiting for its unreliable cron.

    Needs GITHUB_DISPATCH_TOKEN (fine-grained, Actions: read and write on this one repo). Returns the HTTP
    status (204 = accepted) or None when no token is set. Never raises and never logs the token."""
    import json
    import threading
    import urllib.request
    token = os.environ.get("GITHUB_DISPATCH_TOKEN", "").strip()
    if not token:
        return None
    repo = os.environ.get("GITHUB_RELAY_REPO", "swapnilbhatt-del/anchorline-pilot")
    ref = os.environ.get("GITHUB_RELAY_REF", "main")
    result: dict = {}

    def _go():
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/{RELAY_WORKFLOW}/dispatches",
            data=json.dumps({"ref": ref}).encode(), method="POST",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "anchorline-pilot"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                result["status"] = r.status
        except urllib.error.HTTPError as e:
            result["status"] = e.code
        except Exception as e:          # network trouble: the periodic nudge retries later
            result["status"] = -1
            log.warning("relay dispatch failed: %s", type(e).__name__)
        log.info('{"evt": "relay_dispatch", "status": %s}', result.get("status"))

    if wait:
        _go()
        return result.get("status")
    threading.Thread(target=_go, daemon=True).start()
    return 0


def nudge_if_stuck(conn, min_age_s: int = 180) -> int | None:
    """Backup for a lost dispatch: if mail has waited in the outbox for over min_age_s, ask GitHub again."""
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=min_age_s)).isoformat()
    n = conn.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL AND attempts < 5 AND created_at < ?",
                     (cutoff,)).fetchone()[0]
    return dispatch_relay() if n else None


class MailClient:
    def __init__(self, settings, kv_get, kv_set, outbox_conn=None):
        self.s = settings
        self.kv_get, self.kv_set = kv_get, kv_set
        self.outbox_conn = outbox_conn
        self.queue_only = os.environ.get("MAIL_TRANSPORT", "smtp").lower() == "outbox"

    # ------------------------------------------------------------------ send
    def send(self, to: str, subject: str, text: str, html: str | None = None,
             in_reply_to: str | None = None) -> str:
        msg = build_message(self.s.sender_email, to, subject, text, html, in_reply_to)
        mid = msg["Message-ID"]
        if not (self.queue_only and self.outbox_conn is not None):
            try:
                smtp_send(self.s.smtp_host, self.s.smtp_port, self.s.sender_email, self.s.sender_app_password, msg)
                log.info('{"evt": "email_sent", "subject": "%s"}', subject.replace('"', "'"))
                return mid
            except OSError as e:          # network-level failure (port blocked, unreachable) -> queue if we can
                if self.outbox_conn is None or isinstance(e, smtplib.SMTPAuthenticationError):
                    raise
                log.warning("SMTP unavailable (%s); queueing for the relay", type(e).__name__)
        enqueue(self.outbox_conn, msg, text, html)
        log.info('{"evt": "email_queued", "subject": "%s"}', subject.replace('"', "'"))
        dispatch_relay()
        return mid

    # ------------------------------------------------------------------ read
    def fetch_new(self) -> list[Message]:
        """New INBOX messages since the last seen UID. On first run, set a baseline and process nothing
        older (so an old backlog can never replay stale commands)."""
        out: list[Message] = []
        with imaplib.IMAP4_SSL(self.s.imap_host, 993, ssl_context=ssl.create_default_context()) as imap:
            imap.login(self.s.sender_email, self.s.sender_app_password)
            typ, data = imap.select("INBOX", readonly=True)
            if typ != "OK":
                raise RuntimeError(f"IMAP select failed: {data}")
            uidvalidity = self._uidvalidity(imap)
            key = f"imap_last_uid:{uidvalidity}"
            last = self.kv_get(key)
            typ, data = imap.uid("search", None, "ALL")
            uids = [int(u) for u in (data[0] or b"").split()]
            if last is None:
                self.kv_set(key, str(max(uids) if uids else 0))
                log.info("IMAP baseline set at UID %s; older mail ignored", max(uids) if uids else 0)
                return []
            last = int(last)
            for uid in [u for u in uids if u > last]:
                typ, msgdata = imap.uid("fetch", str(uid), "(BODY.PEEK[])")
                if typ == "OK" and msgdata and isinstance(msgdata[0], tuple):
                    out.append(email.message_from_bytes(msgdata[0][1]))
                self.kv_set(key, str(uid))
        return out

    @staticmethod
    def _uidvalidity(imap) -> str:
        typ, data = imap.response("UIDVALIDITY")
        return (data[0].decode() if data and data[0] else "0")


def plain_body(msg: Message) -> str:
    """Best-effort plain text, with quoted replies removed."""
    text = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                text = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                break
        if not text:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    import re
                    html = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                    text = re.sub(r"<[^>]+>", " ", html)
                    break
    else:
        payload = msg.get_payload(decode=True)
        text = payload.decode(msg.get_content_charset() or "utf-8", "replace") if payload else ""
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith(">") or (s.startswith("On ") and s.endswith("wrote:")) or s.startswith("-----Original Message"):
            break
        lines.append(ln)
    return "\n".join(lines).strip()

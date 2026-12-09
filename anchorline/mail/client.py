"""IMAP (read) + SMTP (send) for a Gmail / Google Workspace mailbox using an App Password."""
from __future__ import annotations

import email
import imaplib
import logging
import smtplib
import ssl
from email.message import EmailMessage, Message
from email.utils import make_msgid, formatdate

log = logging.getLogger("anchorline.mail")


class MailClient:
    def __init__(self, settings, kv_get, kv_set):
        self.s = settings
        self.kv_get, self.kv_set = kv_get, kv_set

    # ------------------------------------------------------------------ send
    def send(self, to: str, subject: str, text: str, html: str | None = None,
             in_reply_to: str | None = None) -> str:
        msg = EmailMessage()
        msg["From"] = self.s.sender_email
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=False)
        mid = make_msgid(domain=(self.s.sender_email or "anchorline.local").split("@")[-1])
        msg["Message-ID"] = mid
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(self.s.smtp_host, self.s.smtp_port, context=ctx, timeout=30) as smtp:
            smtp.login(self.s.sender_email, self.s.sender_app_password)
            smtp.send_message(msg)
        log.info('{"evt": "email_sent", "to": "%s", "subject": "%s"}', to, subject.replace('"', "'"))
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

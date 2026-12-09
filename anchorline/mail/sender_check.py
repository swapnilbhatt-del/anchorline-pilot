"""Decide whether an inbound email may change the system's rules.

Accept only if:
  1. exactly one From address, equal (case-insensitive) to the allowed commander, and
  2. (when require_auth) the topmost Authentication-Results header written by a
     trusted receiving server reports dmarc=pass, or dkim=pass for the sender's domain.
A From header alone is trivially spoofable, hence (2).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from email.message import Message
from email.utils import getaddresses


@dataclass(frozen=True)
class SenderVerdict:
    accepted: bool
    reason: str
    from_addr: str | None


def _from_addresses(msg: Message) -> list[str]:
    raw = msg.get_all("From", []) or []
    return [addr.strip().lower() for _, addr in getaddresses(raw) if addr.strip()]


def _auth_ok(msg: Message, domain: str, trusted_authserv_ids: tuple[str, ...]) -> tuple[bool, str]:
    headers = msg.get_all("Authentication-Results", []) or []
    if not headers:
        return False, "no Authentication-Results header"
    # The receiving server prepends its header, so the first one is the trusted one.
    top = " ".join(str(headers[0]).split())
    authserv = top.split(";", 1)[0].strip().lower()
    if trusted_authserv_ids and authserv not in {t.lower() for t in trusted_authserv_ids}:
        return False, f"Authentication-Results from untrusted server {authserv!r}"
    low = top.lower()
    if re.search(r"\bdmarc=pass\b", low) and re.search(r"header\.from=" + re.escape(domain) + r"\b", low):
        return True, "dmarc=pass"
    for m in re.finditer(r"dkim=pass[^;]*", low):
        seg = m.group(0)
        if re.search(r"header\.(i|d)=@?" + re.escape(domain) + r"\b", seg):
            return True, "dkim=pass"
    return False, "no dmarc/dkim pass for sender domain"


def check_sender(
    msg: Message,
    allowed: str,
    *,
    require_auth: bool = True,
    trusted_authserv_ids: tuple[str, ...] = ("mx.google.com",),
) -> SenderVerdict:
    allowed = allowed.strip().lower()
    addrs = _from_addresses(msg)
    if len(addrs) != 1:
        return SenderVerdict(False, f"expected exactly one From address, got {len(addrs)}", addrs[0] if addrs else None)
    sender = addrs[0]
    if sender != allowed:
        return SenderVerdict(False, f"sender {sender} is not the authorised commander", sender)
    if require_auth:
        domain = allowed.split("@", 1)[1]
        ok, why = _auth_ok(msg, domain, trusted_authserv_ids)
        if not ok:
            return SenderVerdict(False, f"authentication failed: {why}", sender)
        return SenderVerdict(True, f"authorised ({why})", sender)
    return SenderVerdict(True, "authorised (From match; auth check disabled)", sender)

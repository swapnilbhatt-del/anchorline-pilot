"""Turn inbound emails into accepted / ignored / clarify outcomes and acknowledge them."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from email.message import Message

from anchorline import registry
from anchorline import tradingcal as tc
from anchorline.llm import LLM, RULES_SYSTEM, RuleEmailParse, email_prompt, parse_effective, parse_value
from anchorline.mail.client import plain_body
from anchorline.mail.sender_check import check_sender
from anchorline.rules.store import RulesStore, parse_safety_command, validate_change

log = logging.getLogger("anchorline.email")
UTC = timezone.utc
DISCLAIMER = "Paper-trading learning exercise. Not investment advice."


def fmt_both(dt: datetime) -> str:
    return (f"{dt.astimezone(tc.NY).strftime('%a %d %b %Y %H:%M:%S %Z')} / "
            f"{dt.astimezone(tc.IST).strftime('%H:%M:%S IST')}")


class EmailHandler:
    def __init__(self, conn, rules_store: RulesStore, llm: LLM, settings, send, now_fn, cost_cb=None):
        self.conn, self.store, self.llm, self.s = conn, rules_store, llm, settings
        self.send = send          # callable(to, subject, text, html=None, in_reply_to=None) -> message_id
        self.now_fn = now_fn
        self.cost_cb = cost_cb    # callable(usd, detail)

    def _record(self, msg: Message, status: str, reason: str, parsed=None, body: str = "") -> None:
        frm, to, subj = msg.get("From"), msg.get("To"), msg.get("Subject")
        if status == "ignored":
            # The sender mailbox also receives personal mail. Keep no sender, subject or body for anything
            # that is not from the authorised commander: the dashboard and logs are public.
            frm, to, subj, reason, parsed, body = "(other sender)", None, "(hidden)", "not the authorised sender", None, ""
        self.conn.execute(
            "INSERT OR IGNORE INTO emails(message_id, direction, from_addr, to_addr, subject, received_at, status, reason,"
            " parsed_json, body_excerpt) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (msg.get("Message-ID") or f"<no-id-{self.now_fn().timestamp()}>", "in", frm, to,
             subj, self.now_fn().astimezone(UTC).isoformat(), status, reason,
             json.dumps(parsed) if parsed is not None else None, body[:1000] or None))
        log.info(json.dumps({"evt": "email_in", "status": status, "from": frm, "subject": subj, "reason": reason}))

    def _reply(self, msg: Message, subject_prefix: str, text: str) -> None:
        subj = msg.get("Subject") or "(no subject)"
        subject = f"{subject_prefix} Re: {subj}"
        try:
            mid = self.send(self.s.report_to, subject, text + f"\n\n— Anchorline pilot bot. {DISCLAIMER}",
                            in_reply_to=msg.get("Message-ID"))
            status = "queued" if self.conn.execute("SELECT 1 FROM outbox WHERE message_id=? AND sent_at IS NULL",
                                                   (mid,)).fetchone() else "sent"
        except Exception as e:
            mid, status = f"<failed-{self.now_fn().timestamp()}>", "failed"
            log.exception("reply failed: %s", e)
        self.conn.execute(
            "INSERT OR IGNORE INTO emails(message_id, direction, from_addr, to_addr, subject, received_at, status, reason)"
            " VALUES (?,?,?,?,?,?,?,?)", (mid, "out", self.s.sender_email, self.s.report_to, subject,
                                          self.now_fn().astimezone(UTC).isoformat(), status, subject_prefix))

    def handle(self, msg: Message) -> str:
        mid = msg.get("Message-ID")
        if mid and self.conn.execute("SELECT 1 FROM emails WHERE message_id=?", (mid,)).fetchone():
            return "duplicate"
        verdict = check_sender(msg, self.s.command_from, require_auth=self.s.require_email_auth,
                               trusted_authserv_ids=self.s.trusted_authserv_ids)
        body = plain_body(msg)
        if not verdict.accepted:
            self._record(msg, "ignored", verdict.reason, body=body)
            return "ignored"   # never reply to unauthorised senders
        subject = msg.get("Subject") or ""
        now = self.now_fn()
        current = self.store.current(now)

        cmd = parse_safety_command(subject, body)
        if cmd == "AMBIGUOUS":
            self._record(msg, "clarify", "both PAUSE and RESUME present", body=body)
            self._reply(msg, "[Clarification needed]", "Your email contains both PAUSE and RESUME. Nothing was changed. "
                        "Please send a single word: PAUSE or RESUME.")
            return "clarify"
        if cmd in ("PAUSE", "RESUME"):
            return self._apply(msg, {"paused": cmd == "PAUSE"}, current, now, now, body, parsed={"intent": cmd.lower()})

        res = self.llm.run(RULES_SYSTEM, email_prompt(subject, body, now.isoformat()), RuleEmailParse, max_tokens=3000)
        if self.cost_cb:
            self.cost_cb(res.cost_usd, f"rule-email parse {res.model} in={res.input_tokens} out={res.output_tokens}")
        if not res.ok:
            self._record(msg, "clarify", f"could not parse: {res.error}", body=body)
            self._reply(msg, "[Clarification needed]", "I could not interpret this email as a rule change, so nothing "
                        "changed. Please restate it, e.g. 'Set min_score to 0.4' or 'Block TSLA'. Send PAUSE or RESUME "
                        "on its own line for the kill switch.")
            return "clarify"
        p: RuleEmailParse = res.parsed
        parsed = p.model_dump()
        if p.intent in ("pause", "resume") and not p.changes:
            return self._apply(msg, {"paused": p.intent == "pause"}, current, now, now, body, parsed)
        if p.ambiguous or not p.changes:
            q = p.clarification_question or "What exactly should change, and to what value?"
            self._record(msg, "clarify", f"ambiguous: {q}", parsed, body)
            self._reply(msg, "[Clarification needed]", f"Nothing was changed; the previous rules stay in force.\n\n{q}")
            return "clarify"
        change = {c.key: parse_value(c) for c in p.changes}
        eff = parse_effective(p.requested_effective_time_iso, now)
        return self._apply(msg, change, current, now, eff, body, parsed)

    def _apply(self, msg, change: dict, current: dict, now: datetime, effective: datetime, body: str, parsed) -> str:
        v = validate_change(change, current)
        if not v.ok:
            why = "; ".join(v.errors)
            status = "rejected" if v.hard_rule_conflict else "clarify"
            self._record(msg, status, why, parsed, body)
            lead = ("This conflicts with a hard rule of the pilot, which email cannot override."
                    if v.hard_rule_conflict else "I could not apply this change.")
            self._reply(msg, "[Not applied]" if v.hard_rule_conflict else "[Clarification needed]",
                        f"{lead} Nothing was changed; the previous rules stay in force.\n\nDetails: {why}\n\n"
                        f"Please reply with a corrected instruction if you want a different change.")
            return status
        version = self.store.apply(v.new_rules, effective_at=effective, applied_at=now, author=self.s.command_from,
                                   original_text=f"Subject: {msg.get('Subject')}\n\n{body}"[:4000], diff=v.diff,
                                   email_id=msg.get("Message-ID"))
        registry.sync_rules_versions(self.conn, self.store.versions())
        # source mute/unmute also reflected in the registry table
        for sid, st in (v.diff.get("source_status", [None, {}])[1] or {}).items():
            self.conn.execute("UPDATE sources SET status=? WHERE source_id=?", (st, sid))
        self._record(msg, "accepted", f"applied as rules v{version}", {"parsed": parsed, "diff": v.diff}, body)
        lines = [f"  - {k}: {old!r} -> {new!r}" for k, (old, new) in v.diff.items()]
        note = ""
        if "paused" in v.diff:
            note = ("\nPAUSE stops new entries only. Time exits, price exits and reports keep running.\n"
                    if v.diff["paused"][1] else "\nRESUME: new entries are allowed again from the effective time.\n")
        self._reply(msg, f"[Applied v{version}]",
                    f"Rule change accepted and versioned as v{version}.\n\nChanged:\n" + "\n".join(lines) + "\n" + note +
                    f"\nEffective from: {fmt_both(effective)}\nApplied to decisions from then on; not retroactive.\n\n"
                    f"Your original text is stored with the version in rules.yaml.")
        return "accepted"

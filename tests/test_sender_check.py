from email import message_from_string

from anchorline.mail.sender_check import check_sender

ALLOWED = "squad_1@pg27.mesaschool.co"


def mk(from_hdr, auth=None):
    hdrs = []
    if auth is not None:
        hdrs.append(f"Authentication-Results: {auth}")
    hdrs.append(f"From: {from_hdr}")
    hdrs += ["Subject: PAUSE", "", "PAUSE"]
    return message_from_string("\n".join(hdrs))


GOOD_AUTH = ("mx.google.com; dkim=pass header.i=@pg27.mesaschool.co header.s=google; "
             "spf=pass smtp.mailfrom=squad_1@pg27.mesaschool.co; dmarc=pass (p=NONE) header.from=pg27.mesaschool.co")


def test_accepts_authorised_and_authenticated():
    v = check_sender(mk(f"Squad One <{ALLOWED}>", GOOD_AUTH), ALLOWED)
    assert v.accepted, v.reason


def test_case_insensitive_address():
    assert check_sender(mk("SQUAD_1@PG27.MESASCHOOL.CO", GOOD_AUTH), ALLOWED).accepted


def test_rejects_other_sender():
    v = check_sender(mk("attacker@evil.example", GOOD_AUTH), ALLOWED)
    assert not v.accepted and "not the authorised" in v.reason


def test_rejects_lookalike_display_name():
    v = check_sender(mk(f'"{ALLOWED}" <attacker@evil.example>', GOOD_AUTH), ALLOWED)
    assert not v.accepted


def test_rejects_spoofed_from_without_auth():
    v = check_sender(mk(ALLOWED, "mx.google.com; spf=fail; dmarc=fail header.from=pg27.mesaschool.co"), ALLOWED)
    assert not v.accepted and "authentication failed" in v.reason


def test_rejects_missing_auth_header():
    assert not check_sender(mk(ALLOWED), ALLOWED).accepted


def test_rejects_auth_header_from_untrusted_server():
    v = check_sender(mk(ALLOWED, GOOD_AUTH.replace("mx.google.com", "evil.example")), ALLOWED)
    assert not v.accepted and "untrusted" in v.reason


def test_rejects_multiple_from_addresses():
    v = check_sender(mk(f"{ALLOWED}, other@pg27.mesaschool.co", GOOD_AUTH), ALLOWED)
    assert not v.accepted


def test_auth_check_can_be_disabled_explicitly():
    assert check_sender(mk(ALLOWED), ALLOWED, require_auth=False).accepted

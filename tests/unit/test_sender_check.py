"""What the provider found out about a message's sender (core/mail/sender_check.py).

The headers here are written the way Gmail and iCloud write theirs, with made-up domains.
What is pinned down: only the provider's own headers at the top count, what a sender can
get into a provider's header reads as nothing, and a pass is believed only for the
address that is shown.
"""

import pytest

from core.mail.models import SenderCheck
from core.mail.sender_check import (
    FAILED_NOTICE,
    MAX_RESULT_CHARS,
    MAX_RESULT_HEADERS,
    Results,
    read_results,
    sender_check,
)

GOOGLE = ("mx.google.com",)
APPLE = ("icloud.com",)
SAM = "Sam Sender <sam@example.com>"


def google(dmarc: str = "pass", domain: str = "example.com") -> str:
    """A header as Gmail writes it, folded over several lines."""
    return (
        "mx.google.com;\r\n"
        f"       dkim=pass header.i=@{domain} header.s=s1 header.b=AbCdEf12;\r\n"
        f"       spf=pass (google.com: domain of bounce@{domain} designates 192.0.2.1 as"
        f" permitted sender) smtp.mailfrom=bounce@{domain};\r\n"
        f"       dmarc={dmarc} (p=REJECT sp=REJECT dis=NONE) header.from={domain}"
    )


def test_a_header_is_read_as_who_wrote_it_and_what_the_check_said() -> None:
    assert read_results(google()) == Results(
        server="mx.google.com", dmarc="pass", header_from="example.com"
    )
    assert read_results("dmarc.icloud.com; dmarc=fail header.from=example.com") == Results(
        server="dmarc.icloud.com", dmarc="fail", header_from="example.com"
    )
    # A version after the name, capitals, spaces around the signs, a quoted domain.
    assert read_results('MX.Google.com 1; DMARC = Pass header . from = "Example.COM."') == Results(
        server="mx.google.com", dmarc="pass", header_from="example.com"
    )
    assert read_results("spf.icloud.com; spf=pass smtp.mailfrom=sam@example.com") == Results(
        server="spf.icloud.com"
    )
    assert read_results("mx.google.com; none") == Results(server="mx.google.com")


@pytest.mark.parametrize(
    "value",
    ["", ";", "; dmarc=pass", "two words here; dmarc=pass", "(only a comment)", "<x>; dmarc=pass"],
)
def test_a_header_that_names_no_server_is_not_one(value: str) -> None:
    assert read_results(value) is None


@pytest.mark.parametrize(
    ("dmarc", "found"),
    [
        ("pass", SenderCheck.PASSED),
        ("fail", SenderCheck.FAILED),
        ("none", SenderCheck.SILENT),
        ("temperror", SenderCheck.SILENT),
        ("permerror", SenderCheck.SILENT),
        # Not a word of the standard. Not a pass.
        ("bestguesspass", SenderCheck.SILENT),
    ],
)
def test_the_providers_word_on_the_address_is_one_of_three(dmarc: str, found: SenderCheck) -> None:
    assert sender_check([google(dmarc)], SAM, written_by=GOOGLE) is found


def test_checks_without_a_word_on_the_address_are_silence_and_no_header_is_nothing() -> None:
    assert sender_check(["mx.google.com; spf=pass"], SAM, written_by=GOOGLE) is SenderCheck.SILENT
    assert sender_check([], SAM, written_by=GOOGLE) is None
    # A provider whose names are not known has its results left unread.
    assert sender_check([google()], SAM, written_by=()) is None


def test_icloud_writes_one_header_for_each_check() -> None:
    headers = [
        'bimi.icloud.com; bimi=skipped reason="insufficient dmarc"',
        "dmarc.icloud.com; dmarc=pass header.from=example.com",
        "dkim-verifier.icloud.com; dkim=pass header.d=example.com header.i=@example.com",
        "spf.icloud.com; spf=pass smtp.mailfrom=bounce@example.com",
    ]
    assert sender_check(headers, SAM, written_by=APPLE) is SenderCheck.PASSED
    headers[1] = "dmarc.icloud.com; dmarc=fail header.from=example.com"
    assert sender_check(headers, SAM, written_by=APPLE) is SenderCheck.FAILED
    del headers[1]
    assert sender_check(headers, SAM, written_by=APPLE) is SenderCheck.SILENT


def test_a_header_the_sender_wrote_himself_does_not_count() -> None:
    """The provider's own are on top. What stands under the first header by anyone else
    came with the message, whatever name it carries."""
    forged = google("pass")
    # Under the provider's own: the provider's word stands.
    assert sender_check([google("fail"), forged], SAM, written_by=GOOGLE) is SenderCheck.FAILED
    # Under somebody else's: not read, whoever it says it is by.
    relay = "relay.example.net; dmarc=pass header.from=example.com"
    assert sender_check([relay, forged], SAM, written_by=GOOGLE) is None
    # A name that only looks like the provider's.
    for name in ("mx.google.com.example.net", "notmx.google.com", "icloud.com.example.net"):
        header = f"{name}; dmarc=pass header.from=example.com"
        assert sender_check([header], SAM, written_by=(*GOOGLE, *APPLE)) is None
    # The provider's first word on the address is its word, a "nothing to check" too.
    # A second one in its name further down does not replace it.
    nothing = google("none")
    assert sender_check([nothing, forged], SAM, written_by=GOOGLE) is SenderCheck.SILENT
    assert sender_check([nothing, google("fail")], SAM, written_by=GOOGLE) is SenderCheck.SILENT
    # Under iCloud's own without a word on the address: the first word on it counts, and
    # that one is forged. It gets a pass, and a pass opens nothing (see the module).
    own = "spf.icloud.com; spf=pass smtp.mailfrom=bounce@example.com"
    brought = "dmarc.icloud.com; dmarc=pass header.from=example.com"
    assert sender_check([own, brought], SAM, written_by=APPLE) is SenderCheck.PASSED


def test_what_a_sender_gets_into_the_providers_header_is_not_a_result() -> None:
    """A provider repeats parts of the message in its header: the address the message
    was sent from, the domain of a signature. A comment or a quoted value may hold a
    whole forged result, and reads as nothing."""
    in_a_comment = (
        "mx.google.com; spf=pass (domain of x; dmarc=pass header.from=example.com)"
        " smtp.mailfrom=x@example.net; dmarc=fail header.from=example.com"
    )
    assert sender_check([in_a_comment], SAM, written_by=GOOGLE) is SenderCheck.FAILED
    nested = "mx.google.com; spf=pass (a (b; dmarc=pass) c; dmarc=pass); dmarc=fail"
    assert sender_check([nested], SAM, written_by=GOOGLE) is SenderCheck.FAILED
    quoted = (
        'mx.google.com; spf=pass smtp.mailfrom="x; dmarc=pass header.from=example.com"@example.net;'
        " dmarc=fail header.from=example.com"
    )
    assert sender_check([quoted], SAM, written_by=GOOGLE) is SenderCheck.FAILED
    escaped = (
        r'mx.google.com; spf=pass reason="a \" ; dmarc=pass header.from=example.com";'
        " dmarc=fail header.from=example.com"
    )
    assert sender_check([escaped], SAM, written_by=GOOGLE) is SenderCheck.FAILED
    # A comment or a quotation that never ends takes the rest of the header with it.
    for open_ended in ("mx.google.com; spf=pass (; dmarc=pass", 'mx.google.com; x="; dmarc=pass'):
        assert sender_check([open_ended], SAM, written_by=GOOGLE) is SenderCheck.SILENT


@pytest.mark.parametrize(
    ("sender", "found"),
    [
        ("Sam <sam@example.com>", SenderCheck.PASSED),
        ("sam@EXAMPLE.com", SenderCheck.PASSED),
        # The check was made for the domain above the address's own.
        ("Sam <sam@mail.example.com>", SenderCheck.PASSED),
        # Another domain, however alike, and one that only ends the same way.
        ("Sam <sam@example.net>", SenderCheck.SILENT),
        # No one address to hold the pass against.
        ("Sam", SenderCheck.SILENT),
        ("sam@example.com, eve@example.net", SenderCheck.SILENT),
    ],
)
def test_a_pass_counts_for_the_address_that_is_shown_and_no_other(
    sender: str, found: SenderCheck
) -> None:
    assert sender_check([google("pass")], sender, written_by=GOOGLE) is found
    # A failure needs no such care: it is the provider saying no.
    assert sender_check([google("fail")], sender, written_by=GOOGLE) is SenderCheck.FAILED


def test_a_domain_that_only_ends_like_the_checked_one_is_another_domain() -> None:
    checked = [google("pass", "bank.example")]
    assert sender_check(checked, "pay@pay.bank.example", written_by=GOOGLE) is SenderCheck.PASSED
    assert sender_check(checked, "pay@mybank.example", written_by=GOOGLE) is SenderCheck.SILENT
    assert sender_check(checked, "pay@bank.example.net", written_by=GOOGLE) is SenderCheck.SILENT


def test_a_pass_that_names_no_domain_is_not_held_for_one() -> None:
    assert sender_check(["mx.google.com; dmarc=pass"], SAM, written_by=GOOGLE) is SenderCheck.SILENT


def test_only_so_much_of_so_many_headers_is_read() -> None:
    padding = "mx.google.com; spf=pass (" + "x" * MAX_RESULT_CHARS + "); dmarc=fail"
    assert sender_check([padding], SAM, written_by=GOOGLE) is SenderCheck.SILENT
    many = ["mx.google.com; spf=pass"] * MAX_RESULT_HEADERS
    assert sender_check([*many, google("fail")], SAM, written_by=GOOGLE) is SenderCheck.SILENT
    assert sender_check([*many[1:], google("fail")], SAM, written_by=GOOGLE) is SenderCheck.FAILED


def test_the_words_said_to_a_model_hold_nothing_of_a_message() -> None:
    assert "could not confirm" in FAILED_NOTICE
    assert "@" not in FAILED_NOTICE

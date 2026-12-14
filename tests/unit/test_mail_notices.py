"""Mail that reads like a notice about an account's security (core/mail/notices.py), and
what the rules do with it (core/mail/rules.py): a label, and nothing that takes it out of
the owner's sight, whatever the agent made of it.
"""

import pytest

from core.domain.space import Space
from core.mail.models import MailAction
from core.mail.notices import MAX_SNIPPET_CHARS, security_notice
from core.mail.rules import DEFAULT_RULES, MailRules, planned
from core.mail.triage import Category, Verdict


@pytest.mark.parametrize(
    "subject",
    [
        "Security alert",
        "Security alert for alex.example@example.com",
        "New sign-in to your account",
        "New login from Chrome on Windows",
        "Did you just sign in? New device signed in to your account",
        "Unusual sign-in activity",
        "Suspicious activity detected on your account",
        "Your password was changed",
        "Your password has been reset",
        "Password reset request",
        "Reset your password",
        "Your verification code is 123456",
        "123456 is your security code",
        "Two-factor authentication was turned off",
        "2-Step Verification turned off",
        "A passkey was added to your account",
        "Passkeys were removed",
        "Your account has been locked",
        "Your account was suspended",
        "Recovery email changed",
        "Account recovery request",
        # Spanish, with and without its accents, in any case.
        "Alerta de seguridad",
        "ALERTA DE SEGURIDAD",
        "Nuevo inicio de sesión en tu cuenta",
        "Nuevo inicio de sesion en tu cuenta",
        "Inicio de sesión sospechoso",
        "Intento de inicio de sesión",
        "Actividad inusual en tu cuenta",
        "Tu contraseña ha sido cambiada",
        "Se ha restablecido tu contraseña: restablecer contraseña",
        "Restablece tu contraseña",
        "Cambio de contraseña",
        "Código de verificación",
        "Tu código de seguridad",
        "Verificación en dos pasos desactivada",
        "Tu cuenta ha sido bloqueada",
        "Nuevo dispositivo",
        "Correo de recuperación cambiado",
    ],
)
def test_a_notice_about_an_accounts_security_is_recognised(subject: str) -> None:
    assert security_notice(subject)
    # In the first words of the message too, under a subject that says nothing.
    assert security_notice("Important information", f"Hello. {subject}. Thank you.")


@pytest.mark.parametrize(
    "subject",
    [
        "Winter sale: 40% off everything",
        "Lunch on Friday?",
        "Your invoice for November",
        "Tu pedido ha sido enviado",
        "Weekly digest",
        "New comment on your post",
        "Code review requested",
        "Password managers compared: our guide",
        "Security deposit returned",
        "Nuevo episodio disponible",
        "Your account statement is ready",
        "Sign in to see what is new this week",
        "Recovery after a marathon: ten tips",
        # A phrase counts as whole words, not as the end of other ones.
        "Our 12 step guide to better sleep",
        "Renew login details for the gym? No: the gym is closed",
        "",
    ],
)
def test_other_mail_is_not_taken_for_one(subject: str) -> None:
    assert not security_notice(subject)
    assert not security_notice(subject, "Here is this week's news.")


def test_only_the_beginning_of_a_message_is_looked_at() -> None:
    late = "x" * MAX_SNIPPET_CHARS + " security alert"
    assert not security_notice("News", late)
    assert security_notice("News", "security alert " + "x" * MAX_SNIPPET_CHARS)


def verdict(**changes: object) -> Verdict:
    fields: dict[str, object] = {
        "category": Category.PROMOTIONS,
        "priority": 1,
        "needs_reply": False,
        "summary": "An advert.",
        "confidence": 1.0,
    }
    return Verdict.model_validate(fields | changes)


def test_a_message_that_stays_in_sight_is_labelled_and_nothing_else() -> None:
    """Whatever the agent called it and however sure it was: sorted as an advert or as a
    routine notification, it would have left the inbox or been marked as read."""
    rules = DEFAULT_RULES[Space.PERSONAL]
    advert, routine = verdict(), verdict(category=Category.NOTIFICATIONS, priority=2)
    assert planned(rules, advert) == (MailAction.APPLY_LABELS, MailAction.ARCHIVE)
    assert planned(rules, routine) == (MailAction.APPLY_LABELS, MailAction.MARK_READ)
    for said in (advert, routine):
        assert planned(rules, said, stays_in_sight=True) == (MailAction.APPLY_LABELS,)
    # Whatever a space's own rules say.
    both = MailRules(archive=(Category.PROMOTIONS,), mark_read=(Category.PROMOTIONS,))
    assert planned(both, advert) == (
        MailAction.APPLY_LABELS,
        MailAction.MARK_READ,
        MailAction.ARCHIVE,
    )
    assert planned(both, advert, stays_in_sight=True) == (MailAction.APPLY_LABELS,)
    # Mail that stays anyway is no different for it.
    kept = verdict(category=Category.PERSONAL, priority=3)
    assert planned(rules, kept, stays_in_sight=True) == planned(rules, kept)

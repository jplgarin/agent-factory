"""Mail that reads like a notice about the security of an account (SPEC 5.2).

A sign-in from a new device, a changed password, a code to sign in with: such a notice is
how the owner learns that somebody else is in one of his accounts. If it is sorted as an
advert or as a routine notification, by a model's mistake or because the one who is in
the account had a hand in what the notice says, a rule would mark it as read or take it
out of the inbox, and the owner would not see it in time.

So this is decided by code, from the subject and the first words of the message, and
before the rules: such a message gets its label and nothing else is done to it. Reading
like a notice is all it takes. A sender can make any message read like one, and all he
gets by it is that his message stays where the owner sees it.

The phrases are English and Spanish, the languages of the owner's mail. A notice in other
words is not recognised, and is then handled by the rules like any other message.
"""

import re
import unicodedata

# How much of the beginning of a message is looked at, beyond its subject.
MAX_SNIPPET_CHARS = 300

_PHRASES = (
    # A sign-in, or an attempt at one.
    r"new (sign in|signin|login|log in|device)",
    r"(sign in|signin|login|log in) (attempt|alert|from a new|on a new|detected)",
    r"(unusual|suspicious|unrecogni[sz]ed) (sign in|signin|login|log in|activity|device|attempt)",
    r"signed in (from|on|to)",
    r"nuevo (inicio de sesion|acceso|dispositivo)",
    r"inicio de sesion (nuevo|sospechoso|inusual|desde|en un)",
    r"intento de (inicio de sesion|acceso)",
    r"actividad (sospechosa|inusual)",
    r"se ha iniciado sesion",
    # A password.
    r"password (was |has been |is being )?(changed|reset|updated)",
    r"(reset|change|changed|recover) (your|the) password",
    r"password (reset|change|recovery)",
    r"contrasena (ha sido |se ha |fue )?(cambiad[ao]|restablecid[ao]|actualizad[ao]|modificad[ao])",
    r"(restablece|restablecer|restablecimiento|cambia|cambiar|cambio|recupera|recuperar)"
    r"( de)?( tu| su| la)? contrasena",
    # A code, or a second step.
    r"(verification|security|login|sign in|one time|confirmation) code",
    r"codigo de (verificacion|seguridad|acceso|confirmacion|un solo uso)",
    r"(two|2) (factor|step)",
    r"(dos|2) (factores|pasos)",
    r"passkeys?",
    r"clave de acceso",
    # The account itself.
    r"security (alert|notice|warning|notification)",
    r"(alerta|aviso|notificacion) de seguridad",
    r"account (was |has been |is )?(locked|suspended|disabled|compromised)",
    r"account recovery",
    r"cuenta (ha sido |fue |esta )?(bloqueada|suspendida|deshabilitada|comprometida)",
    r"recovery (email|phone|code|key)",
    r"(correo|telefono|codigo) de recuperacion",
    r"recuperacion de (la |tu |su )?cuenta",
)
_NOTICE = re.compile(r"\b(?:" + "|".join(_PHRASES) + r")\b")


def _words(text: str) -> str:
    """Lower case, without accents, every run of anything else as one space."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    kept = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", kept).split())


def security_notice(subject: str, snippet: str = "") -> bool:
    """Whether a message reads like a notice about the security of an account, by its
    subject and its first words."""
    return _NOTICE.search(_words(f"{subject} {snippet[:MAX_SNIPPET_CHARS]}")) is not None

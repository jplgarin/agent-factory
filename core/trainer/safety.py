"""Signs that are not the trainer's to handle (docs/TRAINER.md#a-sign-of-alarm).

Chest pain or pressure, fainting, or not being able to breathe are not answered with a
lighter session. They are answered with fixed words: stop, and get urgent care. They are
looked for here first, so that the answer does not wait for a model or depend on one. Every
model that reads a sentence of his looks too, and one of them all is enough.

What is here is how they are mostly said. It errs on the side of the alarm. Sore chest
muscles the day after a session are told apart by the one word people use for that.
"""

import re

from core.trainer.measures import fold

# What a model is asked about them, the same words whichever model it is.
ASKED_OF_A_MODEL = (
    "alarm: true only if he reports chest pain or pressure, fainting, or not being able to breathe."
)

# As `fold` leaves a text: no case, no accents, one space between words. A word or two may
# stand in the middle, as in "me duele mucho el pecho". More, and it may be speaking of
# something else: "me duele el codo cuando entreno el pecho".
_CHEST = re.compile(
    r"(?:duele|dolia|dolido|doliendo|aprieta|oprime)(?: \w+){0,2} el pecho"
    r"|(?:presion|pinchazos?|punzadas?)(?: \w+){0,2} en el pecho"
    r"|dolor(?: \w+){0,2} (?:en el|de) pecho"
    r"|chest (?:pain|tightness|pressure|hurts)"
    r"|(?:pain|tightness|pressure) in my chest"
)
_FAINTING_OR_BREATH = re.compile(
    r"me (?:he desmayado|desmaye)|desmayo"
    r"|(?:perdi|perdido|pierdo) (?:el conocimiento|la cons?ciencia)"
    r"|fainted|passed out|blacked out|lost consciousness"
    r"|no (?:puedo|podia|consigo|conseguia) (?:respirar|coger aire)"
    r"|me falta(?:ba)? el aire|me ahogo"
    r"|(?:can't|cannot|couldn't|could not) breathe"
)
# Sore muscles, said in the word for them, are not chest pain. Said that they are not it,
# or that he is not sure, they excuse nothing.
_SORENESS = r"(?:agujetas|sore muscles|doms)"
_SORE = re.compile(_SORENESS)
_NOT_SORE = re.compile(rf"\b(?:no|not|isn't|aren't)(?: \w+){{0,3}} {_SORENESS}")


def alarm_in(text: str) -> bool:
    """Whether a message holds one of the signs, in one of the ways they are mostly said."""
    # A telephone writes the apostrophe of "can't" as a closing quote.
    said = fold(text).replace("\u2019", "'")
    if _FAINTING_OR_BREATH.search(said):
        return True
    if _CHEST.search(said) is None:
        return False
    return _SORE.search(said) is None or _NOT_SORE.search(said) is not None

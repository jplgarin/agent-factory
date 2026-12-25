"""Signs that are not the trainer's to handle (docs/TRAINER.md).

Chest pain or pressure, fainting, or not being able to breathe are not answered with a
lighter session. They are answered with fixed words: stop, and get urgent care. This list
is in code so that the answer does not depend on a model noticing. A model looks too, and
either of the two is enough.

It errs on the side of the alarm. A sentence about sore chest muscles the day after a
session is told apart by the one word people use for that.
"""

from core.trainer.measures import fold

_ALARMS = (
    "dolor en el pecho",
    "dolor de pecho",
    "me duele el pecho",
    "opresion en el pecho",
    "presion en el pecho",
    "me he desmayado",
    "me desmaye",
    "desmayo",
    "perdi el conocimiento",
    "no puedo respirar",
    "me falta el aire",
    "me ahogo",
    "chest pain",
    "chest tightness",
    "pain in my chest",
    "fainted",
    "passed out",
    "can't breathe",
    "cannot breathe",
)
# Sore muscles, said in the word for them, are not chest pain.
_SORENESS = ("agujetas", "sore muscles", "doms")


def alarm_in(text: str) -> bool:
    """Whether a message holds one of the signs."""
    said = fold(text)
    return any(sign in said for sign in _ALARMS) and not any(word in said for word in _SORENESS)

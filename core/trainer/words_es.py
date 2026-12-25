"""What the trainer says, in Spanish (docs/TRAINER.md).

Every sentence here is fixed and is the system's own. What changes in it is a number, a
date or a word out of the lists below, which code chose. Nothing a model wrote and
nothing the user typed is repeated.

The rest of the system speaks English. The trainer speaks to its user in his language,
and this is the one place that language lives, so that another one is another module.
"""

import textwrap
from collections.abc import Iterable, Sequence
from datetime import date
from decimal import Decimal

from core.messaging.models import MAX_LINE_CHARS, MAX_REPLY_LINES
from core.trainer.cycle import CycleDay, DayKind
from core.trainer.measures import UNITS, Measure, Measurement, Unit
from core.trainer.models import (
    Area,
    Cycle,
    Equipment,
    Experience,
    Goal,
    Limitation,
    Profile,
    Side,
)
from core.trainer.profile import Said, Topic

GOALS = {
    Goal.BUILD_MUSCLE: "ganar músculo",
    Goal.LOSE_FAT: "perder grasa",
    Goal.RECOMPOSITION: "perder grasa y ganar músculo a la vez",
    Goal.STRENGTH: "ganar fuerza",
    Goal.FITNESS: "estar en forma",
}
EXPERIENCES = {
    Experience.BEGINNER: "principiante",
    Experience.INTERMEDIATE: "intermedio",
    Experience.ADVANCED: "avanzado",
}
EQUIPMENT = {
    Equipment.BODYWEIGHT: "sin material, con el peso del cuerpo",
    Equipment.DUMBBELLS: "mancuernas",
    Equipment.BARBELL: "barra y discos",
    Equipment.BENCH: "banco",
    Equipment.RACK: "rack",
    Equipment.PULLUP_BAR: "barra de dominadas",
    Equipment.BANDS: "gomas",
    Equipment.KETTLEBELL: "kettlebell",
    Equipment.CABLES: "poleas",
    Equipment.MACHINES: "máquinas",
    Equipment.GYM: "gimnasio completo",
}
AREAS = {
    Area.NECK: "cuello",
    Area.SHOULDER: "hombro",
    Area.ELBOW: "codo",
    Area.WRIST: "muñeca",
    Area.UPPER_BACK: "parte alta de la espalda",
    Area.LOWER_BACK: "zona lumbar",
    Area.HIP: "cadera",
    Area.KNEE: "rodilla",
    Area.ANKLE: "tobillo",
}
SIDES = {Side.LEFT: "lado izquierdo", Side.RIGHT: "lado derecho"}
MEASURES = {
    Measure.WEIGHT: "peso",
    Measure.WAIST: "cintura",
    Measure.CHEST: "pecho",
    Measure.ARM: "brazo",
    Measure.THIGH: "muslo",
    Measure.HIPS: "cadera",
    Measure.BODY_FAT: "grasa corporal",
    Measure.MUSCLE_MASS: "masa muscular",
    Measure.VISCERAL_FAT: "grasa visceral",
}
TOPICS = {
    Topic.GOAL: "objetivo",
    Topic.EXPERIENCE: "experiencia",
    Topic.EQUIPMENT: "material",
    Topic.WORK_MINUTES: "minutos en día de trabajo",
    Topic.OFF_MINUTES: "minutos en día libre",
    Topic.LIMITATION: "zona que cuidar",
    Topic.NO_LIMITATIONS: "zonas que cuidar",
    Topic.CYCLE: "turnos",
    Topic.HEIGHT: "altura",
}
_UNITS = {Unit.KG: " kg", Unit.CM: " cm", Unit.PERCENT: " %", Unit.INDEX: ""}
_MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")

QUESTIONS = {
    Topic.GOAL: (
        "¿Qué quieres conseguir: ganar músculo, perder grasa, las dos cosas, ganar fuerza"
        " o estar en forma?"
    ),
    Topic.EXPERIENCE: "¿Cuánta experiencia tienes entrenando: principiante, intermedio o avanzado?",
    Topic.EQUIPMENT: (
        "¿Con qué material cuentas? Por ejemplo mancuernas, barra, banco, gomas o un"
        " gimnasio completo. Si no tienes nada, dímelo."
    ),
    Topic.WORK_MINUTES: (
        "¿Cuántos minutos puedes entrenar un día que trabajas y cuántos un día libre?"
    ),
    Topic.LIMITATION: (
        "¿Hay alguna zona que te moleste o que tengas que cuidar, como un hombro o una"
        " rodilla? Si no, dime que ninguna."
    ),
    Topic.CYCLE: (
        "¿Cómo son tus turnos? Dime cuántos días trabajas seguidos, cuántos libras y qué"
        " día empieza tu próximo bloque de trabajo."
    ),
}

OFF: tuple[str, ...] = ("El entrenador está apagado. Se enciende en trainer.yaml.",)
NO_KEY: tuple[str, ...] = (
    "El entrenador no puede guardar nada: este espacio no tiene clave de cifrado.",
    "Lo que le cuentas se guarda cifrado, así que sin clave no apunta nada.",
)
SHADOW = "Modo sombra: no he guardado nada. Se cambia en trainer.yaml."
NOT_UNDERSTOOD: tuple[str, ...] = (
    "No he sacado nada en claro de eso para el entrenador.",
    "Escribe entrenador para ver qué entiendo.",
)
ALARM: tuple[str, ...] = (
    "Para lo que estés haciendo.",
    "Dolor u opresión en el pecho, un desmayo o no poder respirar bien son motivo para"
    " pedir atención urgente ahora: llama al 112, o al 999 en el Reino Unido.",
    "No te propongo ningún entrenamiento hoy. Yo no puedo valorar esto: tiene que verlo un médico.",
    "Si lo que tienes son agujetas del músculo, dímelo con esa palabra.",
)
NOTHING_WAITING: tuple[str, ...] = ("No hay ningún cambio esperando tu respuesta.",)
EXPIRED: tuple[str, ...] = ("Ese cambio ya había caducado. Si lo quieres, dímelo otra vez.",)
ACCEPTED = "Hecho. Cambio aplicado:"
REJECTED: tuple[str, ...] = ("De acuerdo, lo dejo como estaba.",)
NOTHING_TO_UNDO: tuple[str, ...] = ("No hay ninguna medida tuya que deshacer.",)
ALREADY: tuple[str, ...] = ("Ese mensaje ya lo había apuntado.",)
READ_FAILED: tuple[str, ...] = (
    "No he podido leer tu mensaje ahora. Prueba otra vez en un momento.",
)
NOTHING_NEW: tuple[str, ...] = ("Eso ya lo tenía apuntado así.",)
HELP: tuple[str, ...] = (
    "Soy tu entrenador. Esto es lo que entiendo por ahora:",
    "- hoy: en qué día de tu ciclo estás",
    "- perfil: lo que sé de ti",
    "- peso 80,4 o cintura 85: apunta una medida. Puedes juntar varias con comas",
    "- deshacer: quita las medidas de tu último mensaje",
    "- sí o no: responde a un cambio que te haya consultado",
    "También puedes contarme con tus palabras tu objetivo, tu material, tus minutos, tus"
    " molestias y tus turnos.",
    "El plan de entrenamiento y el registro de series llegan en las próximas entregas.",
)


def fitted(lines: Iterable[str]) -> tuple[str, ...]:
    """Lines as a reply can carry them: none too long, and not too many."""
    out: list[str] = []
    for line in lines:
        out += textwrap.wrap(line, MAX_LINE_CHARS, break_long_words=False) or []
    return tuple(out[:MAX_REPLY_LINES])


def number(value: Decimal | int) -> str:
    return f"{value:.1f}".replace(".", ",") if isinstance(value, Decimal) else str(value)


def day(when: date) -> str:
    return f"{when.day} {_MONTHS[when.month - 1]}"


def limitation(one: Limitation) -> str:
    side = SIDES.get(one.side)
    return AREAS[one.area] + (f" ({side})" if side else "")


def cycle(one: Cycle) -> str:
    work = "1 día de trabajo" if one.work_days == 1 else f"{one.work_days} días de trabajo"
    off = "1 libre" if one.off_days == 1 else f"{one.off_days} libres"
    return f"{work} y {off}, contando desde el {day(one.first_work_day)}"


def minutes(count: int) -> str:
    return "no entrenas" if count == 0 else f"{count} minutos"


def measured(one: Measurement) -> str:
    side = SIDES.get(one.side) if one.side else None
    name = MEASURES[one.measure] + (f" ({side})" if side else "")
    return f"{name} {number(one.value)}{_UNITS[UNITS[one.measure]]}"


def said(one: Said) -> str:
    """One thing he said, as it is told back to him."""
    value = one.value
    if isinstance(value, Goal):
        text = GOALS[value]
    elif isinstance(value, Experience):
        text = EXPERIENCES[value]
    elif isinstance(value, Equipment):
        text = EQUIPMENT[value]
    elif isinstance(value, Limitation):
        text = limitation(value)
    elif isinstance(value, Cycle):
        text = cycle(value)
    elif one.topic is Topic.NO_LIMITATIONS:
        text = "ninguna"
    elif one.topic is Topic.HEIGHT:
        text = f"{value} cm"
    elif isinstance(value, int):
        text = minutes(value)
    else:
        text = ""
    return f"- {'quitar ' if one.removed else ''}{TOPICS[one.topic]}: {text}"


def took_lines(took: Sequence[Said]) -> list[str]:
    return ["Apuntado en tu perfil:", *(said(one) for one in took)] if took else []


def asking_lines(asking: Sequence[Said]) -> list[str]:
    if not asking:
        return []
    return [
        "Esto cambia algo que ya me habías dicho, así que te lo consulto:",
        *(said(one) for one in asking),
        "Contesta sí para aplicarlo o no para dejarlo como estaba. Espero diez minutos.",
    ]


def doubt_lines(doubtful: Sequence[Topic | Measure]) -> list[str]:
    if not doubtful:
        return []
    names = [MEASURES[one] if isinstance(one, Measure) else TOPICS[one] for one in doubtful]
    return [
        "No me cuadra el número que me das para: " + ", ".join(dict.fromkeys(names)) + ".",
        "No lo he apuntado. Dímelo otra vez si me he equivocado.",
    ]


def question_lines(topics: Sequence[Topic]) -> list[str]:
    if not topics:
        return [
            "Con esto tengo tu perfil completo.",
            "El plan de entrenamiento llega en la siguiente entrega.",
        ]
    return ["Para seguir necesito saber:", *(f"- {QUESTIONS[topic]}" for topic in topics)]


def profile_lines(profile: Profile) -> list[str]:
    unsaid = "sin decir"
    both = (profile.work_day_minutes, profile.off_day_minutes)
    limits = ", ".join(limitation(one) for one in profile.limitations)
    return [
        "Lo que sé de ti:",
        f"- Objetivo: {GOALS[profile.goal] if profile.goal else unsaid}",
        f"- Experiencia: {EXPERIENCES[profile.experience] if profile.experience else unsaid}",
        f"- Material: {', '.join(EQUIPMENT[one] for one in profile.equipment) or unsaid}",
        "- Día de trabajo: "
        + (unsaid if both[0] is None else minutes(both[0]))
        + ". Día libre: "
        + (unsaid if both[1] is None else minutes(both[1])),
        "- Zonas que cuidar: " + (limits or ("ninguna" if profile.limitations_known else unsaid)),
        f"- Turnos: {cycle(profile.cycle) if profile.cycle else unsaid}",
        *([f"- Altura: {profile.height_cm} cm"] if profile.height_cm else []),
    ]


def today_lines(profile: Profile, today: date, where: CycleDay | None) -> list[str]:
    if where is None or profile.cycle is None:
        return [f"Hoy es {day(today)}. Todavía no sé cómo son tus turnos.", QUESTIONS[Topic.CYCLE]]
    if where.kind is DayKind.WORK:
        kind, time = "día de trabajo", profile.work_day_minutes
    else:
        kind, time = "día libre", profile.off_day_minutes
    lines = [f"Hoy, {day(today)}, es tu {kind} {where.day} de {where.of}."]
    if time is not None:
        lines.append(
            "Hoy no te toca entrenar." if time == 0 else f"Tienes {time} minutos para entrenar."
        )
    lines.append("Tu plan de entrenamiento llega en la siguiente entrega.")
    return lines


def measure_lines(
    taken: Sequence[Measurement], weight_mean: tuple[Decimal, int] | None = None
) -> list[str]:
    if not taken:
        return []
    lines = ["Apuntado: " + ", ".join(measured(one) for one in taken) + "."]
    if weight_mean is not None:
        mean, days = weight_mean
        made_of = "1 día" if days == 1 else f"{days} días"
        lines.append(
            f"Tu media de peso de los últimos siete días: {number(mean)} kg, con {made_of}."
        )
    lines.append("Escribe deshacer para quitar lo último.")
    return lines


def undone_lines(taken: Sequence[Measurement]) -> list[str]:
    return [
        "Quitado: " + ", ".join(measured(one) for one in taken) + ".",
        "Sigue guardado como retirado: no se borra y ya no cuenta.",
    ]

"""What the trainer says, in Spanish (docs/TRAINER.md).

Every sentence here is fixed and is the system's own. What changes in it is a number, a
date or a word out of the lists below, which code chose. Nothing a model wrote and
nothing the user typed is repeated.

The rest of the system speaks English. The trainer speaks to its user in his language,
and this is the one place that language lives, so that another one is another module.
"""

import textwrap
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal

from core.messaging.models import MAX_LINE_CHARS, MAX_REPLY_LINES
from core.trainer.conditioning import MODERATE, Conditioning, Follows
from core.trainer.cycle import CycleDay, DayKind
from core.trainer.exercises import BY_ID, Exercise, Pattern
from core.trainer.log import Day, Done, Proposal
from core.trainer.measures import UNITS, Measure, Measurement, Unit
from core.trainer.models import (
    Area,
    Cycle,
    Equipment,
    Experience,
    Goal,
    Limitation,
    Move,
    Muscle,
    Profile,
    Routine,
    Shifts,
    Side,
    Tight,
)
from core.trainer.moves import Offer, Why
from core.trainer.plan import (
    FOCUS_EXTRA_SETS,
    Kind,
    Note,
    NoteKind,
    Session,
    Split,
    StrengthPlan,
)
from core.trainer.planning import CyclePlan
from core.trainer.profile import Said, Topic
from core.trainer.progress import RECENT_DAYS, WEEKS, Change, Lift, Progress, WeekOf, Weight
from core.trainer.progression import CARDIO_AIM_MIN, STRETCH_HOLD_S
from core.trainer.reading import Unclear
from core.trainer.schedule import SHORTEST_SESSION_MIN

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
    Topic.SHIFTS: "turnos",
    Topic.HEIGHT: "altura",
    Topic.TRAINING_DAYS: "días de entreno por ciclo",
    Topic.ROUTINE: "rutina",
    Topic.FOCUS: "prioridad",
    Topic.AEROBIC: "cardio que haces ahora",
    Topic.AEROBIC_SESSION: "cardio por sesión",
    Topic.TIGHT: "estirar",
    Topic.MOVE: "sesión movida",
}
ROUTINES = {
    Routine.FULL_BODY: "cuerpo completo",
    Routine.PUSH_PULL_LEGS: "empuje, tirón y pierna",
    Routine.UPPER_LOWER: "torso y pierna",
}
SPLITS = {
    Split.FULL_BODY: ROUTINES[Routine.FULL_BODY],
    Split.PUSH_PULL_LEGS: ROUTINES[Routine.PUSH_PULL_LEGS],
    Split.UPPER_LOWER: ROUTINES[Routine.UPPER_LOWER],
}
KINDS = {
    Kind.FULL: "cuerpo completo",
    Kind.PUSH: "empuje",
    Kind.PULL: "tirón",
    Kind.LEGS: "pierna",
    Kind.UPPER: "torso",
    Kind.LOWER: "pierna",
}
PATTERNS = {
    Pattern.SQUAT: "sentadilla",
    Pattern.HINGE: "peso muerto y puente",
    Pattern.LUNGE: "zancada",
    Pattern.PUSH_HORIZONTAL: "press de pecho",
    Pattern.PUSH_VERTICAL: "press de hombros",
    Pattern.PULL_HORIZONTAL: "remo",
    Pattern.PULL_VERTICAL: "jalón o dominada",
    Pattern.CHEST_FLY: "aperturas de pecho",
    Pattern.BICEPS: "bíceps",
    Pattern.TRICEPS: "tríceps",
    Pattern.SIDE_DELT: "hombro lateral",
    Pattern.REAR_DELT: "hombro posterior",
    Pattern.QUAD: "extensión de cuádriceps",
    Pattern.HAMSTRING: "curl femoral",
    Pattern.CALF: "gemelo",
    Pattern.CORE: "abdomen",
    Pattern.BRACE: "estabilidad del tronco",
}
MUSCLES = {
    Muscle.CHEST: "pecho",
    Muscle.BACK: "espalda",
    Muscle.SHOULDERS: "hombros",
    Muscle.BICEPS: "bíceps",
    Muscle.TRICEPS: "tríceps",
    Muscle.QUADS: "cuádriceps",
    Muscle.HAMSTRINGS: "femorales",
    Muscle.GLUTES: "glúteos",
    Muscle.CALVES: "gemelos",
    Muscle.CORE: "abdomen",
}
TIGHT = {
    Tight.HAMSTRINGS: "femorales",
    Tight.HIP_FLEXORS: "flexores de cadera",
    Tight.QUADS: "cuádriceps",
    Tight.CALVES: "gemelos",
    Tight.GLUTES: "glúteos",
    Tight.ADDUCTORS: "aductores",
    Tight.CHEST: "pecho",
    Tight.SHOULDERS: "hombros",
    Tight.LATS: "dorsales",
}
UNCLEAR = {
    Unclear.MINUTES: (
        "No me ha quedado claro cuántos minutos tienes. Dímelo así: los días libres puedo"
        " entrenar 90 minutos y los de trabajo no entreno."
    ),
    Unclear.SHIFTS: (
        "No me han quedado claros tus turnos. Dímelo así: trabajo 4 días y libro 4, y mi"
        " próximo bloque de trabajo empieza el lunes."
    ),
    Unclear.MEASURE: "No me ha quedado clara la medida. Dímela así: peso 80,4 o cintura 85.",
    Unclear.EQUIPMENT: (
        "No me ha quedado claro con qué material cuentas. Dímelo así: entreno en un"
        " gimnasio completo, o tengo mancuernas y un banco."
    ),
    Unclear.GOAL: "No me ha quedado claro tu objetivo. Dímelo así: quiero ganar músculo.",
    Unclear.SETS: (
        "No me han quedado claras las series. Dímelas así: 1 80 8 8 8 7 (ejercicio de hoy,"
        " kilos y repeticiones)."
    ),
    Unclear.MISSED: (
        "Muevo las sesiones de una en una y necesito saber de qué día es. Dímelo así: el"
        " jueves no puedo entrenar."
    ),
}
QUESTION_START = (
    "¿Qué día empieza tu próximo bloque de trabajo? Por ejemplo: empieza el lunes, o hoy"
    " es mi segundo día libre."
)
_UNITS = {Unit.KG: " kg", Unit.CM: " cm", Unit.PERCENT: " %", Unit.INDEX: ""}
_WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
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
NOTHING_TO_UNDO: tuple[str, ...] = ("No hay ninguna medida ni serie tuya que deshacer.",)
ALREADY: tuple[str, ...] = ("Ese mensaje ya lo había apuntado.",)
READ_FAILED: tuple[str, ...] = (
    "No he podido leer tu mensaje ahora. Prueba otra vez en un momento.",
    "Lo que se pide con una palabra o con números sigue funcionando: hoy, plan, peso 80,5.",
)
NOTHING_NEW: tuple[str, ...] = ("Eso ya lo tenía apuntado así.",)
HELP: tuple[str, ...] = (
    "Soy tu entrenador. Esto es lo que entiendo:",
    "- hoy: tu día del ciclo y la sesión que toca",
    "- plan: el plan de tu ciclo",
    "- perfil: lo que sé de ti",
    "- progreso: cómo han cambiado tu peso, tus medidas y tus cargas",
    "- peso 80,4 o cintura 85: apunta una medida. Puedes juntar varias con comas",
    "- 1 80 8 8 8 7: apunta el ejercicio 1 de hoy, con 80 kg y las repeticiones de cada"
    " serie. Sin peso, pon 0",
    "- deshacer: quita lo último que apuntaste, medidas o series",
    "- sí o no: responde a un cambio que te haya consultado",
    "También puedes contarme con tus palabras tu objetivo, tu material, tus minutos, tus"
    " molestias y tus turnos, qué grupo muscular quieres mejorar, cuánto cardio haces a la"
    " semana, qué músculo notas corto, o que hoy solo tienes 20 minutos.",
    "Si un día no puedes entrenar, dímelo y te propongo a cuál pasar la sesión.",
    "Si algo cambia, dímelo y el plan se ajusta solo.",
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


def weekday(when: date) -> str:
    """A day as he would look it up: Wednesday, 30 Dec."""
    return f"{_WEEKDAYS[when.weekday()]} {day(when)}"


def limitation(one: Limitation) -> str:
    side = SIDES.get(one.side)
    return AREAS[one.area] + (f" ({side})" if side else "")


def shifts(one: Shifts | Cycle) -> str:
    work = "1 día de trabajo" if one.work_days == 1 else f"{one.work_days} días de trabajo"
    off = "1 libre" if one.off_days == 1 else f"{one.off_days} libres"
    return f"{work} y {off}"


def cycle(one: Cycle) -> str:
    work = "1 día de trabajo" if one.work_days == 1 else f"{one.work_days} días de trabajo"
    off = "1 libre" if one.off_days == 1 else f"{one.off_days} libres"
    return f"{work} y {off}, contando desde el {day(one.first_work_day)}"


def minutes(count: int) -> str:
    return "no entrenas" if count == 0 else f"{count} minutos"


def aerobic_now(count: int) -> str:
    return "nada" if count == 0 else f"{count} minutos a la semana"


def aerobic_a_session(count: int) -> str:
    return "ninguno" if count == 0 else f"hasta {count} minutos"


def listed(names: Sequence[str]) -> str:
    """Names as they are said in a row: one, two and three."""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " y " + names[-1]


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
    elif isinstance(value, Shifts):
        text = shifts(value)
    elif isinstance(value, Routine):
        text = ROUTINES[value]
    elif isinstance(value, Muscle):
        text = MUSCLES[value]
    elif isinstance(value, Tight):
        text = TIGHT[value]
    elif isinstance(value, Move):
        text = moved_to(value)
    elif one.topic is Topic.AEROBIC and isinstance(value, int):
        text = aerobic_now(value)
    elif one.topic is Topic.AEROBIC_SESSION and isinstance(value, int):
        text = aerobic_a_session(value)
    elif one.topic is Topic.HEIGHT:
        text = f"{value} cm"
    elif one.topic is Topic.TRAINING_DAYS:
        text = str(value)
    elif isinstance(value, int):
        text = minutes(value)
    else:
        text = ""
    return f"- {'quitar ' if one.removed else ''}{TOPICS[one.topic]}: {text}"


def moved_to(one: Move) -> str:
    if one.to == one.day:
        return f"la del {weekday(one.day)} vuelve a su día"
    return f"la del {weekday(one.day)} pasa al {weekday(one.to)}"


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
    lines = [told for topic, told in TOO_MANY.items() if topic in doubtful]
    figures = [one for one in doubtful if one not in TOO_MANY]
    if not figures:
        return lines
    names = [MEASURES[one] if isinstance(one, Measure) else TOPICS[one] for one in figures]
    return [
        *lines,
        "No me cuadra el número que me das para: " + ", ".join(dict.fromkeys(names)) + ".",
        "No lo he apuntado. Dímelo otra vez si me he equivocado.",
    ]


def question_lines(topics: Sequence[Topic], *, awaits_day: bool = False) -> list[str]:
    """What is still to be asked. `awaits_day`: his shifts are known and only the day
    they are counted from is missing, so only that is asked."""
    if not topics:
        return []
    asked = (
        QUESTION_START if topic is Topic.CYCLE and awaits_day else QUESTIONS[topic]
        for topic in topics
    )
    return ["Para seguir necesito saber:", *(f"- {question}" for question in asked)]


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
        f"- Turnos: {_turns(profile) or unsaid}",
        *_new_turns(profile),
        *([f"- Altura: {profile.height_cm} cm"] if profile.height_cm else []),
        *(
            [f"- Días de entreno por ciclo: {profile.training_days}"]
            if profile.training_days
            else []
        ),
        *([f"- Rutina: {ROUTINES[profile.routine]}"] if profile.routine else []),
        *(
            ["- Prioridad: " + ", ".join(MUSCLES[one] for one in profile.focus)]
            if profile.focus
            else []
        ),
        *(
            [f"- Cardio que haces ahora: {aerobic_now(profile.aerobic_week_minutes)}"]
            if profile.aerobic_week_minutes is not None
            else []
        ),
        *(
            [f"- Cardio por sesión: {aerobic_a_session(profile.aerobic_session_minutes)}"]
            if profile.aerobic_session_minutes is not None
            else []
        ),
        *(
            ["- Estirar: " + ", ".join(TIGHT[one] for one in profile.tight)]
            if profile.tight
            else []
        ),
    ]


def _turns(profile: Profile) -> str:
    if profile.cycle is not None:
        return cycle(profile.cycle)
    if profile.shifts is not None:
        return shifts(profile.shifts) + ". Falta el día en que empieza un bloque de trabajo"
    return ""


def _new_turns(profile: Profile) -> list[str]:
    """Shifts he gave that wait for their day while his cycle still holds."""
    if profile.cycle is None or profile.shifts is None:
        return []
    return [f"- Turnos nuevos, a falta de su primer día: {shifts(profile.shifts)}"]


def today_lines(profile: Profile, today: date, where: CycleDay | None) -> list[str]:
    """Where today falls in his cycle. What he does on it is said by whoever has the plan."""
    if where is None or profile.cycle is None:
        asked = QUESTION_START if profile.shifts is not None else QUESTIONS[Topic.CYCLE]
        return [f"Hoy es {day(today)}. Todavía no sé en qué día de tu ciclo estás.", asked]
    kind = "día de trabajo" if where.kind is DayKind.WORK else "día libre"
    return [f"Hoy, {day(today)}, es tu {kind} {where.day} de {where.of}."]


REST_DAY = "Hoy no toca entrenar: descansa."
FOCUS_TWO = "Puedo dar prioridad a dos grupos musculares como mucho. Dime cuáles."
TIGHT_THREE = "Puedo estirar tres músculos como mucho. Dime cuáles."
# What he asked for more of than he can have at once, and what he is told.
TOO_MANY = {Topic.FOCUS: FOCUS_TWO, Topic.TIGHT: TIGHT_THREE}
# Rule `spacing`, as it is told: what the plan does about it and what that rests on.
DAYS_RUNNING: tuple[str, ...] = (
    "Entrenas todo el cuerpo en días seguidos, así que cada día manda un movimiento distinto.",
    "En los estudios que he leído, entrenar en días seguidos dio los mismos resultados.",
)
PLAN_READY = "Con esto tengo lo que necesito. Escribe plan para ver tu plan."
PLAN_ADJUSTED = "Tu plan ha cambiado con esto. Escribe plan para verlo."
SKIPPED_TODAY = "Entendido: hoy no entrenas."
# A move he said yes to that his plan can no longer hold.
MOVE_GONE: tuple[str, ...] = (
    "Tu plan ha cambiado desde que te lo propuse y esa sesión ya no puede ir ahí.",
    "Dime otra vez qué día no puedes entrenar y busco otro.",
)
OTHER_DAY = "Si prefieres otro día, dímelo así: mueve la sesión del lunes al jueves."


def _on(when: date, today: date) -> str:
    return "Hoy" if when == today else f"El {weekday(when)}"


def _of(when: date, today: date) -> str:
    return "de hoy" if when == today else f"del {weekday(when)}"


def _to(when: date, today: date) -> str:
    return "a hoy" if when == today else f"al {weekday(when)}"


def moved_away(one: Move) -> str:
    """Said on a day whose session he moved."""
    return f"Hoy no te toca entrenar: la sesión de hoy va el {weekday(one.to)}."


def moved_here(planned: date) -> str:
    """Said on a day that holds a session of another."""
    return f"Es la sesión del {weekday(planned)}, que moviste a hoy."


def moves_line(moves: Sequence[Move]) -> list[str]:
    """The sessions that are not on their day this time, under a plan that repeats."""
    if not moves:
        return []
    return ["Sesiones movidas: " + listed([moved_to(one) for one in moves]) + "."]


def offer_lines(offer: Offer, today: date) -> list[str]:
    """A move he is asked about: which session, which day, and what comes with it."""
    to = offer.move.to
    of = _of(offer.missed, today)
    lines = [f"Puedo pasar la sesión {of} ({KINDS[offer.kind]}) {_to(to, today)}."]
    if offer.crowded:
        lines.append(f"Entrenarías {offer.running} días seguidos, más de los que yo te pondría.")
    elif offer.running > 1:
        lines += [f"Entrenarías {offer.running} días seguidos.", DAYS_RUNNING[1]]
    if offer.cut_to is not None:
        lines.append(f"Ese día tienes {offer.cut_to} minutos, así que iría recortada.")
    return [
        *lines,
        "Contesta sí para moverla o no para dejarla como está. Espero diez minutos.",
        OTHER_DAY,
    ]


def not_moved_lines(why: Why, missed: date, to: date | None, today: date) -> list[str]:
    """Why a session is not moved. When it is the day he named that will not do, he is
    told how to name another."""
    there = _on(to or today, today)
    told = {
        Why.NO_SESSION: f"{_on(missed, today)} no te toca entrenar, así que no hay sesión que"
        " mover.",
        Why.TRAINED: f"{_on(missed, today)} apuntaste series, así que cuento esa sesión como"
        " hecha.",
        Why.NOWHERE: "No la recoloco: hasta que vuelva a tocarte, los demás días ya tienen"
        " sesión, no tienes tiempo en ellos o quedarían demasiados días seguidos. El plan"
        " sigue igual.",
        Why.WAITS: "La sesión la recoloco después: contesta primero a esto y dímelo otra vez.",
    }
    not_there = {
        Why.PAST: "Ese día ya ha pasado. Puedo mover la sesión a hoy o a un día que venga.",
        Why.TAKEN: f"{there} ya tiene una sesión, y no junto dos en un día.",
        Why.NO_TIME: f"Según tu perfil, {there.lower()} no tienes tiempo para entrenar.",
        Why.TOO_FAR: "Para entonces ya te habrá vuelto a tocar esa sesión. Elige un día antes.",
    }
    return [told[why]] if why in told else [not_there[why], OTHER_DAY]


NO_PLAN_YET = "Para darte tu plan me falta saber:"
NO_DAYS: tuple[str, ...] = (
    f"No hay ningún día con al menos {SHORTEST_SESSION_MIN} minutos para entrenar.",
    "Dime cuántos minutos tienes un día de trabajo y cuántos un día libre.",
)
LEGEND = (
    "En reserva: las repeticiones que te quedarían antes de fallar. Calienta antes unos"
    " cinco minutos."
)


LOG_HINT = (
    "Para apuntar: número del ejercicio, kilos y repeticiones. Por ejemplo 1 80 8 8 8 7."
    " Sin peso, pon 0."
)
NO_SESSION_TO_NUMBER: tuple[str, ...] = (
    "Hoy no tienes sesión, así que no sé a qué ejercicio corresponde ese número.",
    "Dímelo por su nombre, por ejemplo: press de banca 60 kg 8 8 7.",
)


def no_such_number(exercises: int) -> list[str]:
    return [f"Tu sesión de hoy tiene {exercises} ejercicios. Escribe hoy para ver sus números."]


def load(kilos: Decimal) -> str:
    """A load as he would write it: no decimals it does not need."""
    return f"{kilos.normalize():f}".replace(".", ",") + " kg"


def _sets(reps: Sequence[int], *, hold: bool) -> str:
    return ", ".join(str(one) for one in reps) + (" s" if hold else "")


def sets_said(one: Done) -> str:
    """The sets of an exercise as they are told back to him."""
    exercise = BY_ID[one.exercise]
    with_what = load(one.load_kg) if one.load_kg else "sin peso"
    return f"{exercise.name}, {with_what}: {_sets(one.reps, hold=exercise.hold)}"


def last_time(exercise: Exercise, found: Proposal) -> str:
    """What he did last of an exercise and the load for today, in the line under it."""
    last = found.last
    did = _sets(last.reps, hold=exercise.hold)
    if not last.load_kg:
        return f"· Última vez, {day(last.day)}: {did} sin peso."
    today = f"Hoy sube a {load(found.load_kg)}." if found.up else f"Hoy: {load(found.load_kg)}."
    return f"· Última vez, {day(last.day)}: {load(last.load_kg)}, series de {did}. {today}"


def done_lines(
    reported: Sequence[Done], found: Mapping[str, Proposal], tops: Mapping[str, int]
) -> list[str]:
    """What was kept of the sets he reported, and the load each leads to."""
    lines = ["Apuntado:"]
    for one in reported:
        lines.append(f"- {sets_said(one)}")
        next_time, top = found.get(one.exercise), tops.get(one.exercise)
        if next_time is None or top is None or not one.load_kg:
            continue
        if next_time.up:
            lines.append(
                f"  Próxima vez sube a {load(next_time.load_kg)}: llevas dos sesiones seguidas"
                f" con {top} en todas las series."
            )
        else:
            lines.append(
                f"  Próxima vez: {load(next_time.load_kg)}. Sube cuando hagas {top} en todas"
                " las series dos sesiones seguidas."
            )
    return lines


def undone_sets_lines(taken: Sequence[Done]) -> list[str]:
    return [
        "Quitado:",
        *(f"- {sets_said(one)}" for one in taken),
        "Sigue guardado como retirado: no se borra y ya no cuenta.",
    ]


def rest(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


WEEK_DAYS = 7


def day_label(place: int, pattern: Cycle) -> str:
    """A day of his cycle by its name: the day of the week when his cycle is a week,
    and otherwise which day of work or which day off it is."""
    if pattern.work_days + pattern.off_days == WEEK_DAYS:
        return _WEEKDAYS[(pattern.first_work_day.weekday() + place) % WEEK_DAYS].capitalize()
    if place < pattern.work_days:
        return f"Día de trabajo {place + 1}"
    return f"Día libre {place - pattern.work_days + 1}"


def holds(count: int) -> str:
    """So many holds of a stretch on each side."""
    once = f"{STRETCH_HOLD_S} s por lado"
    return once if count == 1 else f"{count} x {once}"


def follows_lines(follows: Follows) -> list[str]:
    """What follows the lifting in a session: rule `concurrent` puts the aerobic work
    after it, and rule `aerobic_effort` says how hard."""
    lines: list[str] = []
    if follows.aerobic_min:
        low, high = MODERATE
        lines.append(
            f"Después, cardio: {follows.aerobic_min} min a ritmo moderado, un {low} o {high}"
            " sobre 10. Vale correr, bici, remo o elíptica."
        )
    if follows.stretches:
        names = listed([TIGHT[one.muscle] for one in follows.stretches])
        lines.append(
            f"Para acabar, estira sin dolor: {names}, {holds(follows.stretches[0].holds)}."
        )
    return lines


def session_lines(
    session: Session,
    *,
    cut_to: int | None = None,
    found: Mapping[str, Proposal] | None = None,
    follows: Follows | None = None,
    planned: date | None = None,
) -> list[str]:
    """One session, an exercise to a line. Under it, what he did of it last and the load
    for today, or the one thing to keep in mind while he has not done it yet. Then what
    follows the lifting.
    `cut_to`: the minutes he has today, when the session was cut to them.
    `planned`: the day it was moved from, if it was."""
    name, after = KINDS[session.kind], follows or Follows()
    whole = session.minutes + after.minutes
    lifting = f", {session.minutes} de fuerza" if after.minutes else ""
    lines = [f"Sesión de hoy: {name}, {whole} minutos{lifting}."]
    if cut_to is not None:
        lines = [f"Sesión de hoy, recortada: {name}, {whole} minutos{lifting}."]
        if whole > cut_to:
            lines.append("Menos que esto no merece la pena: haz lo que te dé tiempo, por orden.")
    if planned is not None:
        lines.append(moved_here(planned))
    for number, slot in enumerate(session.slots, start=1):
        unit = " s" if slot.exercise.hold else ""
        lines.append(
            f"{number}. {slot.exercise.name}: {slot.sets} x {slot.low}-{slot.high}{unit},"
            f" {slot.in_reserve} en reserva, descanso {rest(slot.rest_s)}"
        )
        before = (found or {}).get(slot.exercise.id)
        lines.append(
            f"· {slot.exercise.cue}" if before is None else last_time(slot.exercise, before)
        )
    return [*lines, *follows_lines(after), LEGEND, LOG_HINT]


def _named(notes: Sequence[Note], kind: NoteKind) -> list[Note]:
    return [note for note in notes if note.kind is kind]


def note_lines(plan: StrengthPlan) -> list[str]:
    """What did not fit in a plan, each kind of thing in one line."""
    notes = plan.notes
    lines: list[str] = []
    if _named(notes, NoteKind.NOT_ENOUGH_SESSIONS):
        lines.append("La rutina que pediste necesita más sesiones. Te pongo la que encaja.")
    if _named(notes, NoteKind.BACK_TO_BACK):
        lines += list(DAYS_RUNNING)
    left = [PATTERNS[note.pattern] for note in _named(notes, NoteKind.LEFT_OUT) if note.pattern]
    by_session = (
        (NoteKind.TRIMMED, "Recortadas para caber en tu tiempo: "),
        (NoteKind.TOO_SHORT, "Demasiado cortas incluso para lo mínimo: "),
    )
    by_muscle = (
        (NoteKind.SELDOM, "Se trabajan una sola vez por ciclo: "),
        (NoteKind.BELOW_AIM, "Por debajo de las series semanales que busco: "),
    )
    listed = [("Sin ejercicio que encaje con tu material o tus molestias: ", left)]
    listed += [
        (text, [f"sesión {note.session}" for note in _named(notes, kind)])
        for kind, text in by_session
    ]
    listed += [
        (text, [MUSCLES[note.muscle] for note in _named(notes, kind) if note.muscle])
        for kind, text in by_muscle
    ]
    lines += [text + ", ".join(dict.fromkeys(names)) + "." for text, names in listed if names]
    return lines


def aerobic_lines(after: Conditioning) -> list[str]:
    """The aerobic work of his cycle: how much follows the lifting, where it is going,
    and what his sessions cannot hold. Rules `cardio_target` and `cardio_progression`."""
    blocks = sorted({one.aerobic_min for one in after.sessions if one.aerobic_min})
    wanted = after.wishes.aerobic
    if not blocks and wanted == 0:
        return [NO_AEROBIC]
    if not blocks:
        return ["Cardio: no cabe en sesiones tan cortas. Con más minutos lo añado."]
    each = f"{blocks[0]} min" if len(blocks) == 1 else f"de {blocks[0]} a {blocks[-1]} min"
    lines = [
        f"Cardio: {each} después de las pesas, a ritmo moderado. Unos {after.held_week} min"
        " semanales."
    ]
    if after.held_week >= CARDIO_AIM_MIN or (after.asked_week >= CARDIO_AIM_MIN and not after.full):
        # Everything the rule asks for is in his sessions, give or take a minute lost to
        # whole minutes, and it asks for no more than this.
        return [
            *lines,
            f"Con eso estás en los {CARDIO_AIM_MIN} min semanales que recomienda la OMS.",
        ]
    if after.full and wanted is not None:
        return [
            *lines,
            f"Es el tope por sesión que me has pedido. La OMS recomienda {CARDIO_AIM_MIN} min"
            " semanales.",
        ]
    if after.full:
        # The quarter is ours, so he is told that it is his to change, and what it costs.
        return [
            *lines,
            f"Es el cuarto de la sesión que le toca. La OMS recomienda {CARDIO_AIM_MIN} min"
            " semanales.",
            MORE_AEROBIC,
        ]
    lines.append(
        f"Sube un 10 % cada ciclo que entrenes, hacia los {CARDIO_AIM_MIN} min semanales que"
        " recomienda la OMS."
    )
    if after.start_assumed:
        lines.append("Parto de cero: si ya haces cardio, dime cuántos minutos a la semana.")
    return lines


NO_AEROBIC = "Cardio: ninguno en las sesiones, como has pedido."
MORE_AEROBIC = "Si quieres más, dime cuántos minutos de cardio por sesión: saldrán de la fuerza."
NO_STRETCHING = "Estiramientos: ninguno. Si notas algún músculo corto, dímelo y lo añado al final."


def stretch_lines(after: Conditioning) -> list[str]:
    """The stretching of his cycle. Rule `stretching`: only the muscles he says are
    tight."""
    tight = after.wishes.tight
    if not tight:
        return [NO_STRETCHING]
    names = listed([TIGHT[one] for one in tight])
    done = {one.stretches for one in after.sessions}
    if done <= {()}:
        return [f"Estiramientos: {names} no caben en sesiones tan cortas. Con más minutos, sí."]
    if len(done) == 1 and len(after.sessions[0].stretches) == len(tight):
        each = holds(after.sessions[0].stretches[0].holds)
        return [f"Estiramientos al final de cada sesión: {names}, {each}."]
    return [f"Estiramientos al final: {names}, los que quepan en cada sesión, por turnos."]


def plan_lines(
    profile: Profile, plan: CyclePlan, *, cycles_done: int = 0, moves: Sequence[Move] = ()
) -> list[str]:
    """The plan of his cycle: the routine, which day holds which session, what did not
    fit, what it starts from, and what follows the lifting. `moves`: the sessions that
    are not on their day this time."""
    if profile.cycle is None:
        return []
    strength, where = plan.strength, plan.placement
    if not strength.sessions:
        return list(NO_DAYS)
    count = len(strength.sessions)
    sessions = "1 sesión" if count == 1 else f"{count} sesiones"
    routine = SPLITS[strength.split]
    lines = [f"Tu plan para cada ciclo de {where.length} días: {routine}, {sessions}."]
    if profile.focus:
        groups = " y ".join(MUSCLES[one] for one in profile.focus)
        more = strength.aim + FOCUS_EXTRA_SETS
        lines.append(f"Prioridad: {groups}, con unas {more} series semanales.")
    after = plan.conditioning
    for place, session, follows in zip(where.days, strength.sessions, after.sessions, strict=True):
        label, kind = day_label(place, profile.cycle), KINDS[session.kind]
        lifting = f", {session.minutes} de fuerza" if follows.minutes else ""
        lines.append(f"- {label}: {kind}, {session.minutes + follows.minutes} min{lifting}")
    lines += moves_line(moves)
    lines += note_lines(strength)
    aim = f"unas {strength.aim} series semanales por grupo, a 1-3 repeticiones del fallo."
    cycles = "1 ciclo entrenado" if cycles_done == 1 else f"{cycles_done} ciclos entrenados"
    lines += [
        f"Llevas {cycles}: ahora van {aim}" if cycles_done else f"Parte de {aim}",
        *aerobic_lines(after),
        *stretch_lines(after),
        "Escribe hoy para ver la sesión de hoy.",
        "Si prefieres otra rutina, pídela: cuerpo completo, torso y pierna, o empuje, tirón y"
        " pierna.",
    ]
    return lines


def unclear_lines(unclear: Sequence[Unclear]) -> list[str]:
    """What a sentence spoke of and did not make clear, with a way of saying it."""
    return [UNCLEAR[one] for one in dict.fromkeys(unclear)]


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


NO_PROGRESS = (
    "Aún no hay nada que comparar. Apunta tu peso, tus medidas o tus series y aquí verás"
    " cómo cambian."
)


def signed(value: Decimal) -> str:
    """A change with its sign, as it is read: +1,2 or -0,5."""
    return ("+" if value > 0 else "") + number(value)


def _when(week: WeekOf) -> str:
    if week.weeks_ago == 0:
        return "esta semana"
    return "la semana pasada" if week.weeks_ago == 1 else f"hace {week.weeks_ago} semanas"


def weight_lines(weight: Weight) -> list[str]:
    """His weight in means of a week, the latest and the oldest there is."""
    latest, days = weight.latest, weight.latest.days
    made_of = "1 día" if days == 1 else f"{days} días"
    lines = [f"Peso: {number(latest.mean)} kg de media {_when(latest)}, con {made_of}."]
    first, change, a_week = weight.first, weight.change, weight.a_week
    if first is None or change is None or a_week is None:
        return [*lines, "Aún no hay otra semana con peso para comparar."]
    apart = first.weeks_ago - latest.weeks_ago
    before = "La semana anterior" if apart == 1 else f"{apart} semanas antes"
    if not change:
        return [*lines, f"{before} era lo mismo."]
    pace = "" if apart == 1 else f", unos {signed(a_week)} kg por semana"
    return [*lines, f"{before} era {number(first.mean)} kg: {signed(change)} kg{pace}."]


def change_line(one: Change) -> str:
    """A measure of his body, the last time and what it was the first."""
    side = SIDES.get(one.side) if one.side else None
    name = (MEASURES[one.measure] + (f" ({side})" if side else "")).capitalize()
    unit = _UNITS[UNITS[one.measure]]
    (first_day, first), (last_day, last) = one.first, one.last
    now = f"{name}: {number(last)}{unit} el {day(last_day)}."
    if one.by is None:
        return now
    if not one.by:
        return f"{now} Igual que el {day(first_day)}."
    return f"{now} Era {number(first)}{unit} el {day(first_day)}: {signed(one.by)}{unit}."


def _best(exercise: Exercise, on: Day) -> str:
    """The best set of a day at the load he used, as he would say it."""
    most = max(on.reps)
    if exercise.hold:
        return f"{most} s" + (f" con {load(on.load_kg)}" if on.load_kg else "")
    return f"{load(on.load_kg)} x {most}" if on.load_kg else f"{most} repeticiones"


def lift_line(one: Lift) -> str:
    exercise = BY_ID[one.exercise]
    first, last = _best(exercise, one.first), _best(exercise, one.last)
    return f"- {exercise.name}: de {first} a {last}, en {one.days} sesiones"


def progress_lines(found: Progress, *, cycles_done: int = 0) -> list[str]:
    """What his weight, his measures and his loads have done. It describes, and calls
    nothing good or bad."""
    if found.empty:
        return [NO_PROGRESS]
    lines = [f"Tu progreso de las últimas {WEEKS} semanas:"]
    if found.weight is not None:
        lines += weight_lines(found.weight)
    lines += [change_line(one) for one in found.measures]
    if found.lifts:
        lines.append("Cargas, de la primera sesión a la última, con la mejor serie de cada día:")
        lines += [lift_line(one) for one in found.lifts]
    if found.more_lifts:
        lines.append(f"No caben en la lista otros {found.more_lifts} que has repetido.")
    if found.done_once and found.lifts:
        lines.append(f"Hechos un solo día, todavía sin comparación: {found.done_once}.")
    elif found.done_once:
        lines.append(
            "Cargas: aún no has repetido ningún ejercicio, así que no hay con qué comparar."
        )
    trained = "1 día" if found.trained_days == 1 else f"{found.trained_days} días"
    cycles = "1 ciclo entrenado" if cycles_done == 1 else f"{cycles_done} ciclos entrenados"
    lines.append(f"Series apuntadas en {trained} de los últimos {RECENT_DAYS}. Llevas {cycles}.")
    return lines


def undone_lines(taken: Sequence[Measurement]) -> list[str]:
    return [
        "Quitado: " + ", ".join(measured(one) for one in taken) + ".",
        "Sigue guardado como retirado: no se borra y ya no cuenta.",
    ]

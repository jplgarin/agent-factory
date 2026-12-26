"""The exercises a plan is made of (docs/TRAINER.md).

A list that a person can read and correct. Each exercise says what movement it is, what
it needs, which muscles it trains directly and which along the way, and which parts of
the body it does not suit when they hurt. The planner chooses from it by rule, so the
same person gets the same plan, and a plan can be explained.

Which exercise suits which sore part is a cautious list of ours. Nobody qualified has
reviewed it.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from core.trainer.models import Area, Equipment, Muscle

VERSION = 2


class Pattern(StrEnum):
    """What kind of movement an exercise is. A session is a list of these."""

    SQUAT = "squat"
    HINGE = "hinge"
    LUNGE = "lunge"
    PUSH_HORIZONTAL = "push_horizontal"
    PUSH_VERTICAL = "push_vertical"
    PULL_HORIZONTAL = "pull_horizontal"
    PULL_VERTICAL = "pull_vertical"
    CHEST_FLY = "chest_fly"
    BICEPS = "biceps"
    TRICEPS = "triceps"
    SIDE_DELT = "side_delt"
    REAR_DELT = "rear_delt"
    QUAD = "quad"
    HAMSTRING = "hamstring"
    CALF = "calf"
    # The trunk moved against a load: it bends or the legs rise.
    CORE = "core"
    # The trunk held still against a load that would bend it, tip it or turn it.
    BRACE = "brace"


# The movements that use several joints and carry the most load. They come first in a
# session, rest longest, and are the last to be cut when time is short.
MAIN = frozenset(
    {
        Pattern.SQUAT,
        Pattern.HINGE,
        Pattern.LUNGE,
        Pattern.PUSH_HORIZONTAL,
        Pattern.PUSH_VERTICAL,
        Pattern.PULL_HORIZONTAL,
        Pattern.PULL_VERTICAL,
    }
)


@dataclass(frozen=True, slots=True)
class Exercise:
    id: str
    # Its name as the trainer says it.
    name: str
    pattern: Pattern
    # Everything it needs, all at once. Nothing, for one done with the body alone.
    needs: frozenset[Equipment]
    direct: tuple[Muscle, ...]
    indirect: tuple[Muscle, ...] = ()
    # The parts of the body it is left out for when they hurt.
    avoid: frozenset[Area] = frozenset()
    # One thing to keep in mind while doing it.
    cue: str = ""
    # It is held still for a time and not repeated.
    hold: bool = False

    @property
    def main(self) -> bool:
        return self.pattern in MAIN

    @property
    def small(self) -> bool:
        """It trains small muscles alone, so its load goes up in smaller steps."""
        return not self.main


_E = Equipment
_M = Muscle
_A = Area


def _one(
    id_: str,
    name: str,
    pattern: Pattern,
    needs: Iterable[Equipment],
    direct: Iterable[Muscle],
    indirect: Iterable[Muscle] = (),
    avoid: Iterable[Area] = (),
    cue: str = "",
    *,
    hold: bool = False,
) -> Exercise:
    return Exercise(
        id=id_,
        name=name,
        pattern=pattern,
        needs=frozenset(needs),
        direct=tuple(direct),
        indirect=tuple(indirect),
        avoid=frozenset(avoid),
        cue=cue,
        hold=hold,
    )


_LEGS = (_M.QUADS, _M.GLUTES)
_BACK_OF_LEG = (_M.HAMSTRINGS, _M.GLUTES)

# In each movement the first that fits is the first choice, and the ones after it are
# what the other days of a cycle use, so that no two days are the same.
LIBRARY: tuple[Exercise, ...] = (
    # Squat
    _one(
        "back_squat",
        "Sentadilla con barra",
        Pattern.SQUAT,
        [_E.BARBELL, _E.RACK],
        _LEGS,
        [_M.HAMSTRINGS, _M.CORE],
        [_A.KNEE, _A.LOWER_BACK, _A.HIP],
        "Baja hasta donde mantengas la espalda neutra y sube empujando el suelo.",
    ),
    _one(
        "leg_press",
        "Prensa de piernas",
        Pattern.SQUAT,
        [_E.MACHINES],
        _LEGS,
        [_M.HAMSTRINGS],
        [_A.KNEE, _A.HIP],
        "No bloquees las rodillas arriba ni despegues la cadera del respaldo.",
    ),
    _one(
        "hack_squat",
        "Sentadilla hack",
        Pattern.SQUAT,
        [_E.MACHINES],
        _LEGS,
        [],
        [_A.KNEE, _A.HIP],
        "Baja controlado, con todo el pie apoyado.",
    ),
    _one(
        "goblet_squat",
        "Sentadilla goblet",
        Pattern.SQUAT,
        [_E.DUMBBELLS],
        _LEGS,
        [_M.CORE],
        [_A.KNEE, _A.HIP],
        "El peso pegado al pecho y el torso alto.",
    ),
    _one(
        "bodyweight_squat",
        "Sentadilla sin peso",
        Pattern.SQUAT,
        [],
        _LEGS,
        [],
        [_A.KNEE, _A.HIP],
        "Rodillas en la línea de los pies.",
    ),
    # Hinge
    _one(
        "romanian_deadlift",
        "Peso muerto rumano",
        Pattern.HINGE,
        [_E.BARBELL],
        _BACK_OF_LEG,
        [_M.BACK],
        [_A.LOWER_BACK, _A.HIP],
        "Cadera atrás, barra pegada a las piernas y espalda neutra.",
    ),
    _one(
        "hip_thrust",
        "Hip thrust con barra",
        Pattern.HINGE,
        [_E.BARBELL, _E.BENCH],
        [_M.GLUTES],
        [_M.HAMSTRINGS],
        [_A.HIP],
        "Barbilla al pecho y aprieta el glúteo arriba, sin arquear la lumbar.",
    ),
    _one(
        "dumbbell_rdl",
        "Peso muerto rumano con mancuernas",
        Pattern.HINGE,
        [_E.DUMBBELLS],
        _BACK_OF_LEG,
        [_M.BACK],
        [_A.LOWER_BACK, _A.HIP],
        "Cadera atrás y mancuernas cerca de las piernas.",
    ),
    _one(
        "back_extension",
        "Hiperextensiones",
        Pattern.HINGE,
        [_E.MACHINES],
        _BACK_OF_LEG,
        [_M.BACK],
        [_A.LOWER_BACK],
        "Sube hasta la línea del cuerpo, no más.",
    ),
    _one(
        "glute_bridge",
        "Puente de glúteo",
        Pattern.HINGE,
        [],
        [_M.GLUTES],
        [_M.HAMSTRINGS],
        [_A.HIP],
        "Aprieta el glúteo arriba un segundo.",
    ),
    # Lunge
    _one(
        "bulgarian_split_squat",
        "Sentadilla búlgara",
        Pattern.LUNGE,
        [_E.DUMBBELLS, _E.BENCH],
        _LEGS,
        [_M.HAMSTRINGS],
        [_A.KNEE, _A.HIP, _A.ANKLE],
        "El peso en la pierna de delante y el torso algo inclinado.",
    ),
    _one(
        "walking_lunge",
        "Zancadas con mancuernas",
        Pattern.LUNGE,
        [_E.DUMBBELLS],
        _LEGS,
        [_M.HAMSTRINGS],
        [_A.KNEE, _A.HIP, _A.ANKLE],
        "Paso largo y rodilla estable.",
    ),
    _one(
        "reverse_lunge",
        "Zancada atrás sin peso",
        Pattern.LUNGE,
        [],
        _LEGS,
        [_M.HAMSTRINGS],
        [_A.KNEE, _A.HIP, _A.ANKLE],
        "Paso atrás controlado.",
    ),
    # Horizontal push
    _one(
        "bench_press",
        "Press de banca",
        Pattern.PUSH_HORIZONTAL,
        [_E.BARBELL, _E.BENCH, _E.RACK],
        [_M.CHEST],
        [_M.TRICEPS, _M.SHOULDERS],
        [_A.SHOULDER, _A.ELBOW, _A.WRIST],
        "Escápulas juntas y abajo, y la barra baja a la mitad del pecho.",
    ),
    _one(
        "incline_dumbbell_press",
        "Press inclinado con mancuernas",
        Pattern.PUSH_HORIZONTAL,
        [_E.DUMBBELLS, _E.BENCH],
        [_M.CHEST],
        [_M.TRICEPS, _M.SHOULDERS],
        [_A.SHOULDER, _A.ELBOW],
        "Banco a unos 30 grados y codos a 45 del cuerpo.",
    ),
    _one(
        "machine_chest_press",
        "Press de pecho en máquina",
        Pattern.PUSH_HORIZONTAL,
        [_E.MACHINES],
        [_M.CHEST],
        [_M.TRICEPS, _M.SHOULDERS],
        [_A.SHOULDER, _A.ELBOW],
        "Ajusta el asiento para empujar a la altura del pecho.",
    ),
    _one(
        "dumbbell_bench_press",
        "Press de banca con mancuernas",
        Pattern.PUSH_HORIZONTAL,
        [_E.DUMBBELLS, _E.BENCH],
        [_M.CHEST],
        [_M.TRICEPS, _M.SHOULDERS],
        [_A.SHOULDER, _A.ELBOW],
        "Baja hasta sentir el pecho estirado, sin rebotar.",
    ),
    _one(
        "push_up",
        "Flexiones",
        Pattern.PUSH_HORIZONTAL,
        [],
        [_M.CHEST],
        [_M.TRICEPS, _M.SHOULDERS, _M.CORE],
        [_A.SHOULDER, _A.ELBOW, _A.WRIST],
        "El cuerpo en una línea, de la cabeza a los talones.",
    ),
    # Vertical push
    _one(
        "overhead_press",
        "Press militar con barra",
        Pattern.PUSH_VERTICAL,
        [_E.BARBELL, _E.RACK],
        [_M.SHOULDERS],
        [_M.TRICEPS, _M.CORE],
        [_A.SHOULDER, _A.ELBOW, _A.LOWER_BACK, _A.NECK],
        "Glúteo y abdomen firmes para no arquear la espalda.",
    ),
    _one(
        "dumbbell_shoulder_press",
        "Press de hombros con mancuernas",
        Pattern.PUSH_VERTICAL,
        [_E.DUMBBELLS, _E.BENCH],
        [_M.SHOULDERS],
        [_M.TRICEPS],
        [_A.SHOULDER, _A.ELBOW, _A.NECK],
        "Sentado, con la espalda apoyada.",
    ),
    _one(
        "machine_shoulder_press",
        "Press de hombros en máquina",
        Pattern.PUSH_VERTICAL,
        [_E.MACHINES],
        [_M.SHOULDERS],
        [_M.TRICEPS],
        [_A.SHOULDER, _A.ELBOW, _A.NECK],
        "Empuja sin encoger los hombros.",
    ),
    _one(
        "pike_push_up",
        "Flexiones en pica",
        Pattern.PUSH_VERTICAL,
        [],
        [_M.SHOULDERS],
        [_M.TRICEPS],
        [_A.SHOULDER, _A.ELBOW, _A.WRIST, _A.NECK],
        "Cadera alta y la cabeza baja entre las manos.",
    ),
    # Horizontal pull
    _one(
        "seated_cable_row",
        "Remo en polea baja",
        Pattern.PULL_HORIZONTAL,
        [_E.CABLES],
        [_M.BACK],
        [_M.BICEPS, _M.SHOULDERS],
        [_A.ELBOW],
        "Tira con los codos y junta las escápulas al final.",
    ),
    _one(
        "barbell_row",
        "Remo con barra",
        Pattern.PULL_HORIZONTAL,
        [_E.BARBELL],
        [_M.BACK],
        [_M.BICEPS, _M.SHOULDERS, _M.HAMSTRINGS],
        [_A.LOWER_BACK, _A.ELBOW],
        "Torso inclinado y quieto, la barra al ombligo.",
    ),
    _one(
        "dumbbell_row",
        "Remo con mancuerna",
        Pattern.PULL_HORIZONTAL,
        [_E.DUMBBELLS, _E.BENCH],
        [_M.BACK],
        [_M.BICEPS, _M.SHOULDERS],
        [_A.ELBOW],
        "Una mano apoyada en el banco y el codo sube pegado al cuerpo.",
    ),
    _one(
        "machine_row",
        "Remo en máquina",
        Pattern.PULL_HORIZONTAL,
        [_E.MACHINES],
        [_M.BACK],
        [_M.BICEPS, _M.SHOULDERS],
        [_A.ELBOW],
        "Pecho contra el apoyo.",
    ),
    _one(
        "band_row",
        "Remo con goma",
        Pattern.PULL_HORIZONTAL,
        [_E.BANDS],
        [_M.BACK],
        [_M.BICEPS],
        [_A.ELBOW],
        "Aguanta un segundo con las escápulas juntas.",
    ),
    # Vertical pull
    _one(
        "lat_pulldown",
        "Jalón al pecho",
        Pattern.PULL_VERTICAL,
        [_E.CABLES],
        [_M.BACK],
        [_M.BICEPS],
        [_A.SHOULDER, _A.ELBOW],
        "Lleva la barra al pecho, sin balancearte.",
    ),
    _one(
        "pull_up",
        "Dominadas",
        Pattern.PULL_VERTICAL,
        [_E.PULLUP_BAR],
        [_M.BACK],
        [_M.BICEPS, _M.CORE],
        [_A.SHOULDER, _A.ELBOW],
        "Empieza colgado del todo y sube el pecho hacia la barra.",
    ),
    _one(
        "machine_pulldown",
        "Jalón en máquina",
        Pattern.PULL_VERTICAL,
        [_E.MACHINES],
        [_M.BACK],
        [_M.BICEPS],
        [_A.SHOULDER, _A.ELBOW],
        "Baja los codos hacia la cadera.",
    ),
    # Chest fly
    _one(
        "cable_fly",
        "Cruces en polea",
        Pattern.CHEST_FLY,
        [_E.CABLES],
        [_M.CHEST],
        [],
        [_A.SHOULDER],
        "Codos algo doblados y fijos.",
    ),
    _one(
        "pec_deck",
        "Aperturas en máquina",
        Pattern.CHEST_FLY,
        [_E.MACHINES],
        [_M.CHEST],
        [],
        [_A.SHOULDER],
        "Abre hasta sentir el pecho estirado, sin forzar el hombro.",
    ),
    _one(
        "dumbbell_fly",
        "Aperturas con mancuernas",
        Pattern.CHEST_FLY,
        [_E.DUMBBELLS, _E.BENCH],
        [_M.CHEST],
        [],
        [_A.SHOULDER],
        "Baja despacio.",
    ),
    # Arms
    _one(
        "dumbbell_curl",
        "Curl con mancuernas",
        Pattern.BICEPS,
        [_E.DUMBBELLS],
        [_M.BICEPS],
        [],
        [_A.ELBOW, _A.WRIST],
        "Codos quietos junto al cuerpo.",
    ),
    _one(
        "cable_curl",
        "Curl en polea",
        Pattern.BICEPS,
        [_E.CABLES],
        [_M.BICEPS],
        [],
        [_A.ELBOW, _A.WRIST],
        "Sin mover los hombros.",
    ),
    _one(
        "barbell_curl",
        "Curl con barra",
        Pattern.BICEPS,
        [_E.BARBELL],
        [_M.BICEPS],
        [],
        [_A.ELBOW, _A.WRIST],
        "Sin balancear el cuerpo.",
    ),
    _one(
        "band_curl",
        "Curl con goma",
        Pattern.BICEPS,
        [_E.BANDS],
        [_M.BICEPS],
        [],
        [_A.ELBOW, _A.WRIST],
        "Baja en dos segundos.",
    ),
    _one(
        "triceps_pushdown",
        "Extensión de tríceps en polea",
        Pattern.TRICEPS,
        [_E.CABLES],
        [_M.TRICEPS],
        [],
        [_A.ELBOW],
        "Codos pegados y extiende del todo.",
    ),
    _one(
        "overhead_triceps_extension",
        "Extensión de tríceps sobre la cabeza",
        Pattern.TRICEPS,
        [_E.DUMBBELLS],
        [_M.TRICEPS],
        [],
        [_A.ELBOW, _A.SHOULDER],
        "Codos apuntando al frente.",
    ),
    _one(
        "bench_dip",
        "Fondos en banco",
        Pattern.TRICEPS,
        [_E.BENCH],
        [_M.TRICEPS],
        [_M.CHEST],
        [_A.ELBOW, _A.SHOULDER, _A.WRIST],
        "Baja solo hasta 90 grados.",
    ),
    # Shoulders
    _one(
        "lateral_raise",
        "Elevaciones laterales",
        Pattern.SIDE_DELT,
        [_E.DUMBBELLS],
        [_M.SHOULDERS],
        [],
        [_A.SHOULDER, _A.NECK],
        "Sube hasta la altura del hombro.",
    ),
    _one(
        "cable_lateral_raise",
        "Elevaciones laterales en polea",
        Pattern.SIDE_DELT,
        [_E.CABLES],
        [_M.SHOULDERS],
        [],
        [_A.SHOULDER, _A.NECK],
        "Sin impulso.",
    ),
    _one(
        "face_pull",
        "Face pull",
        Pattern.REAR_DELT,
        [_E.CABLES],
        [_M.SHOULDERS],
        [_M.BACK],
        [_A.ELBOW],
        "Tira hacia la cara con los codos altos.",
    ),
    _one(
        "reverse_fly",
        "Pájaros con mancuernas",
        Pattern.REAR_DELT,
        [_E.DUMBBELLS],
        [_M.SHOULDERS],
        [_M.BACK],
        [_A.LOWER_BACK],
        "Torso inclinado y poco peso.",
    ),
    _one(
        "band_pull_apart",
        "Aperturas con goma",
        Pattern.REAR_DELT,
        [_E.BANDS],
        [_M.SHOULDERS],
        [_M.BACK],
        [],
        "Brazos rectos y escápulas juntas.",
    ),
    # Legs, one joint
    _one(
        "leg_extension",
        "Extensión de cuádriceps",
        Pattern.QUAD,
        [_E.MACHINES],
        [_M.QUADS],
        [],
        [_A.KNEE],
        "Aguanta un segundo arriba.",
    ),
    _one(
        "leg_curl",
        "Curl femoral",
        Pattern.HAMSTRING,
        [_E.MACHINES],
        [_M.HAMSTRINGS],
        [],
        [_A.KNEE],
        "Cadera pegada al banco.",
    ),
    _one(
        "calf_raise_machine",
        "Elevación de talones en máquina",
        Pattern.CALF,
        [_E.MACHINES],
        [_M.CALVES],
        [],
        [_A.ANKLE],
        "Recorrido completo, con pausa abajo.",
    ),
    _one(
        "calf_raise",
        "Elevación de talones",
        Pattern.CALF,
        [],
        [_M.CALVES],
        [],
        [_A.ANKLE],
        "En un escalón, con pausa abajo.",
    ),
    # Trunk
    _one(
        "cable_crunch",
        "Crunch en polea",
        Pattern.CORE,
        [_E.CABLES],
        [_M.CORE],
        [],
        [_A.LOWER_BACK, _A.NECK],
        "Enrolla el tronco, no tires con los brazos.",
    ),
    _one(
        "hanging_leg_raise",
        "Elevaciones de piernas colgado",
        Pattern.CORE,
        [_E.PULLUP_BAR],
        [_M.CORE],
        [],
        [_A.LOWER_BACK, _A.SHOULDER],
        "Sin balanceo.",
    ),
    _one(
        "reverse_crunch",
        "Crunch inverso",
        Pattern.CORE,
        [],
        [_M.CORE],
        [],
        [_A.LOWER_BACK],
        "Sube la cadera del suelo con el abdomen, sin impulso de las piernas.",
    ),
    # Trunk, held. The first is for the sides, the second against a turn, the third for
    # the front: a cycle that has two of them trains two different things.
    _one(
        "side_plank",
        "Plancha lateral",
        Pattern.BRACE,
        [],
        [_M.CORE],
        [_M.SHOULDERS],
        [_A.SHOULDER, _A.WRIST],
        "Cadera alta y cuerpo en línea. Los segundos son por lado.",
        hold=True,
    ),
    _one(
        "pallof_press",
        "Press Pallof",
        Pattern.BRACE,
        [_E.CABLES],
        [_M.CORE],
        [],
        [],
        "De lado a la polea, extiende los brazos sin dejar que el tronco gire.",
    ),
    _one(
        "plank",
        "Plancha",
        Pattern.BRACE,
        [],
        [_M.CORE],
        [_M.SHOULDERS],
        [_A.SHOULDER, _A.WRIST],
        "Glúteo y abdomen apretados, sin hundir la cadera.",
        hold=True,
    ),
    _one(
        "suitcase_carry",
        "Paseo con una mancuerna",
        Pattern.BRACE,
        [_E.DUMBBELLS],
        [_M.CORE],
        [],
        [_A.WRIST],
        "Una mancuerna en una mano, camina recto sin inclinarte. Los segundos son por lado.",
        hold=True,
    ),
    _one(
        "dead_bug",
        "Dead bug",
        Pattern.BRACE,
        [],
        [_M.CORE],
        [],
        [],
        "La zona lumbar pegada al suelo todo el tiempo.",
    ),
)

BY_ID: dict[str, Exercise] = {one.id: one for one in LIBRARY}
# What a full gym has.
GYM = frozenset(Equipment) - {Equipment.GYM, Equipment.BODYWEIGHT}


def available(equipment: Iterable[Equipment]) -> frozenset[Equipment]:
    """What he can use, with a full gym spelled out as everything it holds."""
    has = frozenset(equipment)
    return (has | GYM if Equipment.GYM in has else has) - {Equipment.GYM, Equipment.BODYWEIGHT}


def choices(
    pattern: Pattern, equipment: Iterable[Equipment], sore: Iterable[Area]
) -> tuple[Exercise, ...]:
    """The exercises of one movement that he can do, in the order they are preferred:
    with what he has, and none that loads a part of him that hurts."""
    has, hurts = available(equipment), frozenset(sore)
    return tuple(
        one
        for one in LIBRARY
        if one.pattern is pattern and one.needs <= has and not one.avoid & hurts
    )

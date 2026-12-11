"""Which messages are worth asking the model about (SPEC 5.4, stage 1).

Decided by code from what the stored copy holds of a message: who it is from or to, what
it is called, and its first words. It costs nothing and sends nothing anywhere. It is
meant to let through more than it should: the model then says which of these messages
are about an application at all. A message it does not let through is never read.
"""

import re
import unicodedata
from collections.abc import Collection

from pydantic import BaseModel, ConfigDict

from core.mail.models import MessageMeta

# Applicant tracking systems. Mail from them is about an application or it is nothing.
TRACKING_SYSTEMS = (
    "myworkday.com",
    "myworkdayjobs.com",
    "greenhouse.io",
    "greenhouse-mail.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "teamtailor.com",
    "icims.com",
    "successfactors.com",
    "successfactors.eu",
    "taleo.net",
    "bamboohr.com",
    "workable.com",
    "workablemail.com",
    "recruitee.com",
    "jobvite.com",
    "breezy.hr",
    "personio.com",
    "personio.de",
    "pinpointhq.com",
    "hirevue.com",
    "codility.com",
    "hackerrank.com",
)
# Whom an application sent by mail is written to.
CAREERS_MAILBOXES = (
    "careers",
    "career",
    "jobs",
    "job",
    "recruiting",
    "recruitment",
    "talent",
    "hr",
    "hiring",
    "people",
    "rrhh",
    "empleo",
    "seleccion",
    "talento",
)
# Words and phrases, in English and Spanish, without accents and in lower case.
KEYWORDS = (
    "application",
    "applying",
    "applied",
    "applicant",
    "candidate",
    "candidacy",
    "interview",
    "recruiter",
    "recruiting",
    "recruitment",
    "hiring",
    "vacancy",
    "job offer",
    "offer of employment",
    "position",
    "assessment",
    "coding challenge",
    "take-home",
    "your cv",
    "your resume",
    "cover letter",
    "candidatura",
    "candidato",
    "entrevista",
    "proceso de seleccion",
    "vacante",
    "oferta de empleo",
    "oferta de trabajo",
    "puesto",
    "prueba tecnica",
    "curriculum",
    "carta de presentacion",
)
# Mail that lists jobs somebody else chose. It is about no application of the owner's.
ALERTS = (
    "job alert",
    "jobs for you",
    "new jobs",
    "jobs you may",
    "recommended jobs",
    "jobs similar",
    "alerta de empleo",
    "nuevos empleos",
    "empleos para ti",
    "ofertas para ti",
    "nuevas ofertas",
)
_ADDRESS = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


class JobRules(BaseModel):
    """What a space adds to the lists above (SPEC 5.4: domains and keywords live in
    config). It can add. It cannot take a shipped entry away."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    extra_domains: tuple[str, ...] = ()
    extra_keywords: tuple[str, ...] = ()


def plain(text: str) -> str:
    """Lower case, without accents, with every run of other characters as one space."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    kept = "".join(c for c in folded if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9@._+-]+", " ", kept).split())


def words(text: str) -> str:
    """The words of a text, one space apart: no case, no accents, no punctuation."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", plain(text)).split())


def _has(text: str, phrases: Collection[str]) -> bool:
    """Whether `text`, already as words, holds one of the phrases as whole words."""
    padded = f" {text} "
    return any(f" {words(phrase)} " in padded for phrase in phrases)


def _addresses(*fields: str) -> list[tuple[str, str]]:
    return [
        (local.lower(), domain.lower()) for f in fields for local, domain in _ADDRESS.findall(f)
    ]


def _from_tracking_system(domain: str, domains: Collection[str]) -> bool:
    return any(domain == known or domain.endswith(f".{known}") for known in domains)


def is_candidate(message: MessageMeta, rules: JobRules | None = None) -> bool:
    """Whether the message may be about a job application of the owner's."""
    rules = rules or JobRules()
    said = words(f"{message.subject} {message.snippet}")
    if _has(said, ALERTS):
        return False
    if _has(said, (*KEYWORDS, *rules.extra_keywords)):
        return True
    domains = (*TRACKING_SYSTEMS, *(d.lower() for d in rules.extra_domains))
    if message.in_sent:
        return any(
            local in CAREERS_MAILBOXES or _from_tracking_system(domain, domains)
            for local, domain in _addresses(*message.recipients)
        )
    return any(_from_tracking_system(domain, domains) for _, domain in _addresses(message.sender))

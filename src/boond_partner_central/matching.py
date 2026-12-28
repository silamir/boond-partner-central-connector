"""Company and contact matching, shared by the lead and account map flows.

``score`` compares two companies and returns a confidence from 0 to 1, with its reasons.
The clues, from strongest to weakest:

1. **The legal identifier**: the SIREN, also taken from a SIRET or a French VAT number.
    The same SIREN means the same entity; two different SIRENs mean two entities, even with
    the same name and the same website (subsidiaries).
2. **The domain** of the website and e-mails, reduced to the registrable domain
    (``fr.acme.com`` and ``www.acme.com`` give ``acme.com``). Consumer e-mail providers
    (``gmail.com``, ``orange.fr``…) prove nothing.
3. **The name**, without accents, punctuation or legal form (``SAS``, ``GmbH``,
    ``Ltd``…). An identical name with no other clue may be a namesake: it stays below the
    threshold.

Two known and different countries lower the confidence (namesakes, subsidiaries). At or
above ``THRESHOLD``, the match is presented as certain; between ``FLOOR`` and
``THRESHOLD``, it is presented to the salesperson as "to confirm"; below ``FLOOR``, it is
not a candidate. In every case, nothing is written without the salesperson's validation in
Boond.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Final
from urllib.parse import urlsplit

THRESHOLD: Final = 0.85
FLOOR: Final = 0.5

GENERIC_DOMAINS: Final = frozenset(
    {
        "aol.com",
        "bbox.fr",
        "free.fr",
        "gmail.com",
        "gmx.com",
        "gmx.fr",
        "googlemail.com",
        "hotmail.com",
        "hotmail.fr",
        "icloud.com",
        "laposte.net",
        "live.com",
        "live.fr",
        "mac.com",
        "me.com",
        "msn.com",
        "neuf.fr",
        "orange.fr",
        "outlook.com",
        "outlook.fr",
        "proton.me",
        "protonmail.com",
        "sfr.fr",
        "wanadoo.fr",
        "yahoo.com",
        "yahoo.fr",
    }
)
"""Consumer e-mail providers: a shared domain there proves nothing."""

LEGAL_FORMS: Final = frozenset(
    {
        "ag",
        "bv",
        "co",
        "corp",
        "corporation",
        "cie",
        "eurl",
        "gie",
        "gmbh",
        "inc",
        "incorporated",
        "limited",
        "llc",
        "llp",
        "ltd",
        "nv",
        "plc",
        "sa",
        "sarl",
        "sas",
        "sasu",
        "sca",
        "scop",
        "sci",
        "scs",
        "selarl",
        "sl",
        "snc",
        "spa",
        "srl",
    }
)
"""Legal forms removed from names before comparison."""

_SUFFIXES: Final = (
    "ac.uk asso.fr co.in co.jp co.nz co.uk co.za com.au com.br com.cn "
    "com.hk com.mx com.sg com.tr gouv.fr gov.uk net.au org.au org.uk"
)
_MULTI_PART_SUFFIXES: Final = frozenset(_SUFFIXES.split())
_HOST: Final = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+$")
_NOT_WORD: Final = re.compile(r"[^a-z0-9]+")
_DOTTED: Final = re.compile(r"\b((?:[a-z]\.){1,3}[a-z]?)(?=\s|$)")
# [0-9] and not \d: \d also matches other scripts' digits ("٣"), which are no SIREN.
_FRENCH_VAT: Final = re.compile(r"^FR[0-9A-Z]{2}([0-9]{9})$")
_DIGITS: Final = re.compile(r"[0-9]+")


def _ascii(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def name_tokens(name: str) -> tuple[str, ...]:
    """Return the words of the name, without accents, punctuation or legal form."""
    # "S.A.S." and "S.A" become "sas" and "sa" before splitting.
    compact = _DOTTED.sub(lambda found: found.group(1).replace(".", ""), _ascii(name))
    words = [word for word in _NOT_WORD.split(compact) if word]
    kept = [word for word in words if word not in LEGAL_FORMS]
    return tuple(kept or words)


def normalize_name(name: str) -> str:
    return " ".join(name_tokens(name))


def name_similarity(first: str, second: str) -> float:
    """Return how close two names are, from 0 to 1: shared words or similar spelling."""
    a, b = name_tokens(first), name_tokens(second)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    common = len(set(a) & set(b)) / len(set(a) | set(b))
    spelling = SequenceMatcher(None, " ".join(a), " ".join(b)).ratio()
    return round(max(common, spelling), 3)


def registrable_domain(value: str) -> str | None:
    """Return the registrable domain of a URL, a host or an e-mail address."""
    text = value.strip().lower()
    if not text:
        return None
    if "@" in text:
        host = text.rsplit("@", 1)[1]
    else:
        try:
            host = urlsplit(text if "://" in text else f"//{text}").hostname or ""
        except ValueError:  # "http://[", a full-width "/"…: no usable host
            return None
    host = host.strip(".")
    if not _HOST.fullmatch(host):
        return None
    labels = host.split(".")
    size = 3 if ".".join(labels[-2:]) in _MULTI_PART_SUFFIXES else 2
    return ".".join(labels[-size:]) if len(labels) >= size else None


def _luhn(digits: str) -> bool:
    total = 0
    for position, char in enumerate(reversed(digits)):
        value = int(char) * (2 if position % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def siren_of(legal_id: str) -> str | None:
    """Return the SIREN of a SIREN, a SIRET or a French VAT number, if it is valid."""
    compact = re.sub(r"[\s.-]", "", legal_id.upper())
    vat = _FRENCH_VAT.fullmatch(compact)
    digits = vat.group(1) if vat else (compact if _DIGITS.fullmatch(compact) else "")
    if len(digits) == 14 and _luhn(digits):
        digits = digits[:9]
    if len(digits) == 9 and _luhn(digits):
        return digits
    return None


@dataclass(frozen=True)
class CompanyFacts:
    """What identifies a company, on either side."""

    name: str
    website: str = ""
    emails: tuple[str, ...] = ()
    legal_id: str = ""
    country: str = ""
    """Two-letter ISO code, if known."""

    @property
    def domains(self) -> frozenset[str]:
        found = {registrable_domain(value) for value in (self.website, *self.emails)}
        return frozenset(d for d in found if d and d not in GENERIC_DOMAINS)

    @property
    def siren(self) -> str | None:
        return siren_of(self.legal_id) if self.legal_id else None


@dataclass(frozen=True)
class Score:
    value: float
    reasons: tuple[str, ...]

    @property
    def certain(self) -> bool:
        return self.value >= THRESHOLD


def _same_domain(domain: str, similarity: float) -> Score:
    if similarity >= 0.6:
        return Score(0.95, (f"même domaine {domain}", f"noms proches ({similarity:.2f})"))
    return Score(0.8, (f"même domaine {domain}", f"noms différents ({similarity:.2f})"))


def _other_domains(similarity: float) -> Score:
    reason = "domaines différents"
    if similarity == 1.0:
        return Score(0.55, ("même nom", reason))
    return Score(round(min(similarity, 0.9) * 0.5, 3), (f"noms ({similarity:.2f})", reason))


def _no_domain(similarity: float) -> Score:
    if similarity == 1.0:
        return Score(0.8, ("même nom", "aucun domaine à comparer : homonyme possible"))
    if similarity >= 0.85:
        return Score(0.65, (f"noms proches ({similarity:.2f})", "aucun domaine à comparer"))
    return Score(
        round(similarity * 0.6, 3), (f"noms ({similarity:.2f})", "aucun domaine à comparer")
    )


def _by_name_and_domain(first: CompanyFacts, second: CompanyFacts) -> Score:
    similarity = name_similarity(first.name, second.name)
    shared = first.domains & second.domains
    if shared:
        return _same_domain(sorted(shared)[0], similarity)
    if first.domains and second.domains:
        return _other_domains(similarity)
    return _no_domain(similarity)


def score(first: CompanyFacts, second: CompanyFacts) -> Score:
    """Return the confidence that ``first`` and ``second`` are the same company."""
    sirens = first.siren, second.siren
    if all(sirens):
        if sirens[0] == sirens[1]:
            return Score(0.99, (f"même SIREN {sirens[0]}",))
        found = _by_name_and_domain(first, second)
        return Score(
            min(found.value, 0.4),
            ("SIREN différents : entités distinctes (filiale ou homonyme)", *found.reasons),
        )
    found = _by_name_and_domain(first, second)
    countries = first.country.upper(), second.country.upper()
    if all(countries) and countries[0] != countries[1]:
        return Score(round(found.value * 0.75, 3), (*found.reasons, "pays différents"))
    return found


@dataclass(frozen=True)
class Candidate[Key]:
    key: Key
    facts: CompanyFacts
    score: Score = field(compare=False)


def ranked[Key](
    subject: CompanyFacts, others: Iterable[tuple[Key, CompanyFacts]]
) -> list[Candidate[Key]]:
    """Return the candidates scoring at least ``FLOOR``, from most to least certain."""
    scored = [Candidate(key, facts, score(subject, facts)) for key, facts in others]
    kept = [candidate for candidate in scored if candidate.score.value >= FLOOR]
    return sorted(kept, key=lambda candidate: candidate.score.value, reverse=True)


@dataclass(frozen=True)
class Person:
    first_name: str
    last_name: str
    email: str = ""


def same_person(first: Person, second: Person) -> bool:
    """Same person: same e-mail, or same name when either of them has no e-mail."""
    emails = first.email.strip().lower(), second.email.strip().lower()
    if all(emails):
        return emails[0] == emails[1]
    names = [normalize_name(f"{p.first_name} {p.last_name}") for p in (first, second)]
    return bool(names[0]) and names[0] == names[1]

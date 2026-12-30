"""AWS codes in plain words, for the notes a salesperson reads in Boond.

Partner Central gives sales codes (``ENT``, ``HCLS``…). Only the codes whose meaning is
known are translated: any other value is shown as AWS gives it. The links and proposals
table keeps the codes, so changing a label never looks like a change at AWS.
"""

from collections.abc import Mapping
from typing import Final

SEGMENTS: Final[Mapping[str, str]] = {
    "ENT": "grande entreprise",
    "ISV": "éditeur de logiciels",
    "SMB": "PME",
    "STRAT": "compte stratégique pour AWS",
    "SUP": "start-up",
}
ZONES: Final[Mapping[str, str]] = {
    "APJ": "Asie-Pacifique et Japon",
    "AUTOMFG": "automobile et industrie",
    "EMEA": "Europe, Moyen-Orient et Afrique",
    "ENERGY": "énergie",
    "GFS": "services financiers",
    "HCLS": "santé et sciences de la vie",
    "NAMER": "Amérique du Nord",
    "RCG": "distribution et biens de consommation",
    "STRAT": "comptes stratégiques",
    "TELCO": "télécoms",
}
"""AWS sales organizations: a region of the world or an industry."""
COUNTRY_NAMES: Final[Mapping[str, str]] = {
    "AE": "Émirats arabes unis",
    "AT": "Autriche",
    "BE": "Belgique",
    "CA": "Canada",
    "CH": "Suisse",
    "DE": "Allemagne",
    "ES": "Espagne",
    "FR": "France",
    "GB": "Royaume-Uni",
    "IE": "Irlande",
    "IL": "Israël",
    "IN": "Inde",
    "IT": "Italie",
    "JP": "Japon",
    "LU": "Luxembourg",
    "MA": "Maroc",
    "NL": "Pays-Bas",
    "PL": "Pologne",
    "PT": "Portugal",
    "SG": "Singapour",
    "UK": "Royaume-Uni",
    "US": "États-Unis",
}
CHANNELS: Final[Mapping[str, str]] = {"CALL": "appel", "EMAIL": "e-mail", "PHONE": "appel"}


def in_words(labels: Mapping[str, str], value: str) -> str:
    """The label of an AWS code, or the value itself when it is not known."""
    return labels.get(value.strip().upper(), value)

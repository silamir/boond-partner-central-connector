"""Réglages propres au partenaire AWS qui utilise le connecteur.

Le code commun ne connaît ni le nom du partenaire, ni son dictionnaire Boond :
celui qui le déploie les donne ici.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from boond_partner_central.ace_candidates import AWS_TOOL
from boond_partner_central.ace_draft import DEFAULT_SOLUTION


@dataclass(frozen=True)
class Settings:
    partner: str
    """Nom du partenaire AWS, cité dans le prompt de Claude."""
    boond_states: Mapping[int, str]
    """Étape ACE de chaque état d'opportunité Boond (dictionnaire ``setting.state.opportunity``).

    Un état absent (hors co-sell) ne se compare pas à ACE. Les états dont l'étape
    est ouverte délimitent les opportunités lues pour la carte des comptes.
    """
    solution: str = DEFAULT_SOLUTION
    """Solution du partenaire déclarée dans chaque brouillon ACE (``OtherSolutionDescription``)."""
    aws_tool: str = AWS_TOOL
    """Outil du dictionnaire Boond ``setting.tool`` qui marque une opportunité à composante AWS."""
    accounts_flag: str | None = None
    """Si renseigné, la carte des comptes ne lit que les sociétés Boond qui portent ce flag."""

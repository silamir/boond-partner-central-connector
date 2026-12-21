"""Partenaire d'exemple des tests : réglages et accès à Partner Central."""

from collections.abc import Mapping
from dataclasses import dataclass, replace

from boond_partner_central.partner_central import Catalog
from boond_partner_central.settings import Settings

BOOND_STATES: Mapping[int, str] = {
    **dict.fromkeys((0, 4, 14, 26), "Prospect"),
    **dict.fromkeys((18, 28, 30), "Qualified"),
    **dict.fromkeys((8, 9, 10), "Technical Validation"),
    **dict.fromkeys((11, 22), "Business Validation"),
    **dict.fromkeys((12, 23, 27), "Committed"),
    **dict.fromkeys((1, 5, 20, 21, 24), "Launched"),
    **dict.fromkeys((2, 3, 16), "Closed Lost"),
}
"""Étape ACE de chaque état du dictionnaire Boond d'exemple."""

SETTINGS = Settings(partner="Exemple Conseil", boond_states=BOOND_STATES)
DEMO_SETTINGS = replace(SETTINGS, accounts_flag="DEMO")
"""Carte des comptes limitée aux sociétés du jeu de démo (flag ``DEMO``)."""


@dataclass(frozen=True)
class Access:
    """Accès à Partner Central, comme ``PartnerCentralAccess`` le décrit."""

    partner_central_role_arn: str | None = "arn:aws:iam::111111111111:role/partner-central"
    partner_central_external_id: str | None = "external-id-example"
    region: str = "us-east-1"
    catalog: Catalog = Catalog.SANDBOX


SANDBOX = Access()
PRODUCTION = Access(
    partner_central_role_arn="arn:aws:iam::111111111111:role/partner-central-production",
    partner_central_external_id="external-id-production",
    catalog=Catalog.AWS,
)

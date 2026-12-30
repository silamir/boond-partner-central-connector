"""Commercial terms of the partner that must not reach AWS.

The title and description of a Boond opportunity are copied to Partner Central. They may
hold the partner's own terms: daily selling or buying rate, margin, purchase price. A text
that mentions them is not sent: the salesperson removes them in Boond first.

Rate names (TJM…) are enough on their own. Words that also describe a customer project
(price, margin) count only next to a figure.
"""

import re
from typing import Final

_AMOUNT: Final = (
    r"\d[\d\s.,]{0,12}(?:k\s?)?(?:€|\$|%|euros?\b|eur\b|usd\b|mad\b|dhs?\b|tnd\b|chf\b)"
)
_RATE: Final = (
    r"\b(?:tjm|tjh|cjm|thm|(?:taux|tarif|coût|cout|prix)\s+(?:journalier|jour)|daily\s+rate)\b"
)
_TERM: Final = r"\b(?:marges?|prix\s+d['\u2019]achat|prix\s+de\s+vente|tarifs?)\b"
_PER_DAY: Final = rf"{_AMOUNT}\s*(?:ht\s*)?(?:/|par\s+)\s*(?:jour|j|day)\b"
_PRICE: Final = re.compile(rf"{_RATE}|{_PER_DAY}|{_TERM}[^.\n●•]{{0,40}}?{_AMOUNT}", re.IGNORECASE)


def mentions_price(text: str) -> bool:
    """Whether the text gives a daily rate, a margin or a purchase or selling price."""
    return _PRICE.search(text) is not None


def price_problems(title: str, description: str = "") -> list[str]:
    """What to remove in Boond before the text may go to AWS; the price is not repeated."""
    return [
        f"{field} de l'opportunité Boond : contient un prix (TJM, tarif, marge ou prix "
        "d'achat), à retirer dans Boond car ce texte part chez AWS"
        for field, text in (("titre", title), ("description", description))
        if mentions_price(text)
    ]

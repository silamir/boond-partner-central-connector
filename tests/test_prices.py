import pytest

from boond_partner_central.prices import mentions_price, price_problems


@pytest.mark.parametrize(
    "text",
    [
        "Profil senior ● TJM de vente : aux alentours de 450€ ● TJM d'achat : < 2 500 MAD",
        "Data engineer, tjm à définir",
        "Taux journalier négociable",
        "Budget : 600 € HT / jour",
        "Mission à 550 euros par jour",
        "Marge visée : 22 %",
        "Prix d'achat du consultant 380 €",
        "Daily rate to be agreed",
    ],
)
def test_the_partner_terms_are_found(text: str) -> None:
    assert mentions_price(text)


@pytest.mark.parametrize(
    "text",
    [
        "Centraliser les données de production pour prévoir la demande.",
        "Optimiser les prix de vente en magasin avec un modèle de prévision.",
        "Suivre la marge par produit dans un tableau de bord.",
        "Traiter 500 000 commandes par jour sur AWS.",
        "Réduire de 30 % le coût des serveurs.",
        "Dépense AWS prévue de 8 000 € par mois.",
    ],
)
def test_a_customer_project_is_left_alone(text: str) -> None:
    assert not mentions_price(text)


def test_the_seller_knows_which_field_to_fix_without_seeing_the_price() -> None:
    [problem] = price_problems("Plateforme data", "TJM 450 €")
    assert problem.startswith("description de l'opportunité Boond")
    assert "450" not in problem
    assert price_problems("Data engineer 450 €/j")[0].startswith("titre")

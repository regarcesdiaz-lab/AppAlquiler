"""Assisted mode: the owner sends the notice from their own WhatsApp with a wa.me link.

Nothing is sent from here. wa.me opens the chat with the text written; the owner taps send. The
texts speak in the first person: these functions write who signs, what is owed and where to pay.
"""

import unicodedata
from decimal import Decimal
from urllib.parse import quote

from app.channels.whatsapp.templates import catalog, render
from app.domain.formatting import format_dop


def wa_me_url(phone: str, text: str) -> str:
    return f"https://wa.me/{phone.lstrip('+')}?text={quote(text, safe='')}"


def same_name(one: str, other: str) -> bool:
    """The same name written with other capitals, accents or spaces."""

    def plain(text: str) -> str:
        letters = unicodedata.normalize("NFKD", text)
        return " ".join("".join(c for c in letters if not unicodedata.combining(c)).split())

    return plain(one).casefold() == plain(other).casefold()


def signature(owner_name: str, organization_name: str) -> str:
    """ "Carmen, de Inversiones Rodríguez", or the full name when the owner uses no other."""
    organization = organization_name.strip().removesuffix(".")  # it always closes a sentence
    if not organization or same_name(owner_name, organization):
        return " ".join(owner_name.split())
    return f"{owner_name.split()[0]}, de {organization}"


def account_text(bank: str, *, savings: bool, number: str, holder: str, owner_name: str) -> str:
    """ "Banco Popular, ahorros, No. 7801234567, a mi nombre, Carmen Rodríguez"."""
    phrases = catalog().phrases
    own = same_name(holder, owner_name)
    return render(
        phrases.account_own if own else phrases.account_other,
        {
            "banco": bank,
            "tipo": phrases.savings if savings else phrases.checking,
            "numero": number,
            "titular": holder,
        },
    )


def debt_text(unit_label: str, amount: Decimal, *, partial: bool, rent: bool = True) -> str:
    """ "La renta de Apto 302, por RD$30,000,": never says that what is left is the whole rent."""
    phrases = catalog().phrases
    rent_phrase = phrases.debt_partial if partial else phrases.debt
    phrase = rent_phrase if rent else phrases.debt_other
    return render(
        phrase,
        {"unidad": unit_label, "monto": format_dop(amount)},
    )

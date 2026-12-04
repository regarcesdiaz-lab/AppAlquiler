"""Assisted mode: the owner sends the notice from their own WhatsApp with a wa.me link.

Nothing is sent from here. wa.me opens the chat with the text written; the owner taps send.
"""

from urllib.parse import quote


def wa_me_url(phone: str, text: str) -> str:
    return f"https://wa.me/{phone.lstrip('+')}?text={quote(text, safe='')}"

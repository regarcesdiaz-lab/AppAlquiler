"""Templates and session messages live in TOML files and are validated before anything is sent."""

import json
import re
import tomllib
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.channels.assisted import account_text, debt_text, signature
from app.channels.whatsapp.templates import (
    MESSAGES_FILE,
    TEMPLATES_FILE,
    TemplateError,
    catalog,
    load_catalog,
    render,
)
from app.domain.messaging_rules import BUSINESS_INITIATED

pytestmark = pytest.mark.usefixtures("full_automation")

EXPECTED_TEMPLATES = {
    "bienvenida",
    "aviso_amable",
    "aviso_dia_pago",
    "aviso_gracia",
    "aviso_gracia_mora",
    "aviso_fecha_acordada",
    "aviso_firme",
    "comprobante_recibido",
    "recibo_enviado",
    "promesa_confirmada",
    "baja_confirmada",
}


def test_every_template_exists_in_both_tones() -> None:
    assert set(catalog().templates) == EXPECTED_TEMPLATES
    exported = catalog().export_for_meta()
    assert len(exported) == 2 * len(EXPECTED_TEMPLATES)
    names = {t["name"] for t in exported}
    assert {"bienvenida_tu", "bienvenida_usted", "baja_confirmada_usted"} <= names


def test_export_is_ready_for_meta() -> None:
    by_name = {t["name"]: t for t in catalog().export_for_meta()}
    welcome = by_name["bienvenida_tu"]
    assert welcome["category"] == "UTILITY" and welcome["language"] == "es"
    assert welcome["parameter_format"] == "NAMED"
    kinds = [c["type"] for c in welcome["components"]]
    assert kinds == ["BODY", "FOOTER", "BUTTONS"]
    body = welcome["components"][0]
    assert [p["param_name"] for p in body["example"]["body_text_named_params"]] == [
        "nombre",
        "asistente",
        "propietario",
        "apartamento",
    ]
    assert welcome["components"][2]["buttons"] == [
        {"type": "QUICK_REPLY", "text": "Ver opciones"},
        {
            "type": "URL",
            "text": "Ver mi cuenta",
            "url": "http://localhost:8081/i/{{1}}",
            "example": ["http://localhost:8081/i/EJEMPLO"],
        },
    ]
    assert "asistido" not in str(by_name)  # assisted texts are ours, not Meta's
    receipt = by_name["recibo_enviado_usted"]
    assert receipt["components"][0]["format"] == "DOCUMENT"
    assert catalog().export_for_meta("es_MX")[0]["language"] == "es_MX"


def test_render_fills_every_variable_or_fails() -> None:
    text = catalog().render_template(
        "baja_confirmada", "usted", {"nombre": "María", "propietario": "Inversiones Pérez"}
    )
    assert text == (
        "Muy bien, María. Ya no recibirá mensajes de Inversiones Pérez por este número. "
        "Si cambia de opinión, responda ALTA."
    )
    with pytest.raises(TemplateError):
        catalog().render_template("baja_confirmada", "tu", {"nombre": "María"})
    with pytest.raises(TemplateError):
        render("Hola, {{nombre}}.", {})


def test_session_menu_is_a_list_within_whatsapp_limits() -> None:
    menu = catalog().message("menu")
    assert menu.list_button == "Ver opciones"
    assert [r.action for r in menu.rows] == [
        "balance",
        "pay_info",
        "send_receipt",
        "pay_later",
        "other",
    ]
    assert all(len(r.title) <= 24 for r in menu.rows)


def write_variant(tmp_path: Path, mutate) -> Path:
    data = tomllib.loads(TEMPLATES_FILE.read_text(encoding="utf-8"))
    mutate(data)
    lines = [f'language = "{data["language"]}"', f'category = "{data["category"]}"', "[footer]"]
    lines += [f'{k} = "{v}"' for k, v in data["footer"].items()]
    for part, texts in data["assisted"].items():
        lines.append(f"[assisted.{part}]")
        lines += [f"{k} = {json.dumps(v)}" for k, v in texts.items()]
    for key, template in data["templates"].items():
        lines.append(f"[templates.{key}]")
        for field, value in template.items():
            if isinstance(value, str):
                lines.append(f"{field} = {json.dumps(value)}")
            elif isinstance(value, bool):
                lines.append(f"{field} = {'true' if value else 'false'}")
            elif isinstance(value, list):
                items = []
                for item in value:
                    if isinstance(item, dict):
                        inner = ", ".join(f'{k} = "{v}"' for k, v in item.items())
                        items.append("{ " + inner + " }")
                    else:
                        items.append(f'"{item}"')
                lines.append(f"{field} = [{', '.join(items)}]")
            elif isinstance(value, dict):
                inner = ", ".join(f'{k} = "{v}"' for k, v in value.items())
                lines.append(f"{field} = {{ {inner} }}")
    path = tmp_path / "templates.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "mutate",
    [
        # starts with a variable
        lambda d: d["templates"]["baja_confirmada"].update(
            tu="{{nombre}}, listo. {{propietario}}."
        ),
        # ends with a variable
        lambda d: d["templates"]["baja_confirmada"].update(tu="Listo {{nombre}} {{propietario}}"),
        # two variables together
        lambda d: d["templates"]["baja_confirmada"].update(
            tu="Listo, {{nombre}} {{propietario}}. Responde ALTA."
        ),
        # a declared variable is not used in one tone
        lambda d: d["templates"]["baja_confirmada"].update(tu="Listo, {{nombre}}. Responde ALTA."),
        # undeclared variable
        lambda d: d["templates"]["baja_confirmada"].update(
            tu="Listo, {{nombre}}, {{otra}} de {{propietario}}. Responde ALTA."
        ),
        # quick-reply button too long for Meta
        lambda d: d["templates"]["aviso_amable"]["buttons"][0].update(
            text="Ya pagué todo lo que debía este mes"
        ),
        # missing tone
        lambda d: d["templates"]["baja_confirmada"].pop("usted"),
        # example without a value
        lambda d: d["templates"]["baja_confirmada"]["example"].pop("propietario"),
        # footer too long
        lambda d: d["footer"].update(tu="x" * 61),
        # link button before a quick reply
        lambda d: d["templates"]["bienvenida"]["buttons"].reverse(),
        # a notice without its text for assisted mode
        lambda d: d["templates"]["aviso_firme"].pop("tu_asistido"),
        # an assisted text that nobody signs
        lambda d: d["templates"]["aviso_dia_pago"].update(
            assisted_variables=["nombre", "deuda"], tu_asistido="Hola, {{nombre}}. {{deuda}} hoy."
        ),
        # an assisted text signed by the assistant
        lambda d: d["templates"]["aviso_dia_pago"].update(
            assisted_variables=["nombre", "firma", "asistente"],
            tu_asistido="Hola, {{nombre}}. Te escribe {{asistente}}, de {{firma}}.",
        ),
        # assisted texts that mention what v1 doesn't have
        lambda d: d["templates"]["bienvenida"].update(
            tu_asistido=d["templates"]["bienvenida"]["tu_asistido"] + " Entra a tu enlace."
        ),
        lambda d: d["assisted"]["tu"].update(receipt="Sube el comprobante en el portal."),
        # a piece with a variable nobody fills in
        lambda d: d["assisted"]["phrases"].update(debt="La renta de {{unidad}}, {{fecha}},"),
        # assisted texts that only work with the central number
        lambda d: d["templates"]["bienvenida"].update(
            tu_asistido=d["templates"]["bienvenida"]["tu_asistido"] + " Escribe MENÚ."
        ),
        lambda d: d["assisted"]["usted"].update(stop="Responda BAJA si no desea avisos."),
        # template name Meta would reject
        lambda d: d["templates"].update({"Aviso-Nuevo": d["templates"]["baja_confirmada"]}),
    ],
    ids=[
        "starts-with-variable",
        "ends-with-variable",
        "adjacent-variables",
        "unused-variable",
        "undeclared-variable",
        "long-button",
        "missing-tone",
        "missing-example",
        "long-footer",
        "link-button-first",
        "missing-assisted-text",
        "assisted-text-unsigned",
        "assisted-text-signed-by-the-assistant",
        "assisted-text-with-link",
        "assisted-piece-with-portal",
        "assisted-piece-with-unknown-variable",
        "assisted-text-with-menu",
        "assisted-stop-with-baja",
        "bad-name",
    ],
)
def test_validator_rejects_what_meta_would_reject(tmp_path: Path, mutate) -> None:
    path = write_variant(tmp_path, mutate)
    with pytest.raises(ValidationError):
        load_catalog(path, MESSAGES_FILE)


def test_unchanged_files_round_trip_through_the_validator(tmp_path: Path) -> None:
    load_catalog(write_variant(tmp_path, lambda d: None), MESSAGES_FILE)


# -- assisted mode -----------------------------------------------------------------------------

ONE = ["Banco Popular, ahorros, No. 7801234567, a mi nombre, Carmen Rodríguez"]
TWO = [*ONE, "Banreservas, corriente, No. 9601112223, a nombre de Inversiones Rodríguez, S.R.L."]
SAMPLE = {
    "nombre": "Pedro",
    "firma": "Carmen, de Inversiones Rodríguez",
    "unidad": "Apto 302",
    "apartamento": "Apto 302, Torre Mirador",
    "deuda": "La renta de Apto 302, por RD$30,000,",
    "fecha": "jueves 24 de diciembre",
    "hasta": "domingo 27 de diciembre",
    "dias": "12 días",
    "monto": "RD$30,000",
    "periodo": "diciembre 2026",
    "numero": "0042",
}
PAY = {
    "tu": "Puedes transferir a Banco Popular, ahorros, No. 7801234567, a mi nombre, "
    "Carmen Rodríguez.",
    "usted": "Puede transferir a Banco Popular, ahorros, No. 7801234567, a mi nombre, "
    "Carmen Rodríguez.",
}
RECEIPT = {
    "tu": "Cuando pagues, envíame el comprobante por aquí.",
    "usted": "Cuando pague, envíeme el comprobante por aquí.",
}
STOP = {
    "tu": "Si no quieres recibir estos avisos, dímelo por aquí.",
    "usted": "Si no desea recibir estos avisos, dígamelo por aquí.",
}
HI = {
    "tu": "Hola, Pedro. Te escribe Carmen, de Inversiones Rodríguez.",
    "usted": "Saludos, Pedro. Le escribe Carmen, de Inversiones Rodríguez.",
}
FIRM = "La renta de Apto 302 tiene 12 días de atraso y el balance pendiente es RD$30,000."
GRACE = "La renta de Apto 302, por RD$30,000, venció el jueves 24 de diciembre."
AGREED = "Hoy es la fecha que acordamos para el pago pendiente de Apto 302, RD$30,000."
UPCOMING = "La renta de Apto 302, por RD$30,000, vence"
# The approved sentences (plan of phase 4D), without where to pay and the closing.
APPROVED = {
    ("bienvenida", "tu"): "Hola, Pedro. Soy Carmen, de Inversiones Rodríguez. "
    "Por aquí te enviaré los avisos de la renta de Apto 302, Torre Mirador.",
    ("bienvenida", "usted"): "Saludos, Pedro. Soy Carmen, de Inversiones Rodríguez. "
    "Por aquí le enviaré los avisos de la renta de Apto 302, Torre Mirador.",
    ("aviso_amable", "tu"): f"{HI['tu']} {UPCOMING} el jueves 24 de diciembre.",
    ("aviso_amable", "usted"): f"{HI['usted']} {UPCOMING} el jueves 24 de diciembre.",
    ("aviso_dia_pago", "tu"): f"{HI['tu']} {UPCOMING} hoy.",
    ("aviso_dia_pago", "usted"): f"{HI['usted']} {UPCOMING} hoy.",
    ("aviso_gracia", "tu"): f"{HI['tu']} {GRACE}",
    ("aviso_gracia", "usted"): f"{HI['usted']} {GRACE}",
    ("aviso_gracia_mora", "tu"): f"{HI['tu']} {GRACE} "
    "Puedes pagar sin mora hasta el domingo 27 de diciembre.",
    ("aviso_gracia_mora", "usted"): f"{HI['usted']} {GRACE} "
    "Puede pagar sin mora hasta el domingo 27 de diciembre.",
    ("aviso_fecha_acordada", "tu"): f"{HI['tu']} {AGREED}",
    ("aviso_fecha_acordada", "usted"): f"{HI['usted']} {AGREED}",
    ("aviso_firme", "tu"): f"{HI['tu']} {FIRM} Te pido que te pongas al día lo antes posible.",
    ("aviso_firme", "usted"): f"{HI['usted']} {FIRM} Le pido que se ponga al día lo antes posible.",
    ("recibo_enviado", "tu"): f"{HI['tu']} Recibí tu pago de RD$30,000 correspondiente a "
    "diciembre 2026. Tu recibo es el No. 0042. Gracias.",
    ("recibo_enviado", "usted"): f"{HI['usted']} Recibí su pago de RD$30,000 correspondiente a "
    "diciembre 2026. Su recibo es el No. 0042. Gracias.",
}


def assisted(key: str, tone, accounts=()) -> str:
    names = catalog().template(key).assisted_variables
    return catalog().render_assisted(key, tone, {n: SAMPLE[n] for n in names}, accounts)


def test_every_notice_the_business_starts_has_its_assisted_text() -> None:
    keys = {k for k, d in catalog().templates.items() if d.assisted_body("tu")}
    assert keys == {k for k, d in catalog().templates.items() if d.kind in BUSINESS_INITIATED}
    assert keys == {key for key, _ in APPROVED}


@pytest.mark.parametrize(("key", "tone"), APPROVED)
def test_assisted_texts_word_for_word(key: str, tone) -> None:
    sentence = APPROVED[key, tone]
    if key == "recibo_enviado":  # nothing to pay: no accounts and no receipt to ask for
        assert assisted(key, tone, ONE) == f"{sentence} {STOP[tone]}"
        return
    assert assisted(key, tone, ONE) == f"{sentence} {PAY[tone]} {RECEIPT[tone]} {STOP[tone]}"
    # Without accounts there is no gap.
    assert assisted(key, tone) == f"{sentence} {RECEIPT[tone]} {STOP[tone]}"
    can = "Puedes" if tone == "tu" else "Puede"
    listed = f"{can} transferir a cualquiera de estas cuentas:\n- {TWO[0]}\n- {TWO[1]}"
    assert assisted(key, tone, TWO) == (f"{sentence}\n\n{listed}\n\n{RECEIPT[tone]} {STOP[tone]}")


@pytest.mark.parametrize(("key", "tone"), APPROVED)
def test_assisted_texts_belong_in_the_owners_chat(key: str, tone) -> None:
    for accounts in ([], ONE, TWO):
        text = assisted(key, tone, accounts)
        assert "Carmen, de Inversiones Rodríguez." in text
        assert not re.search(r"\b(menú|menu|baja|alta|portal|enlace|asistente)\b", text, re.I)
        assert "{{" not in text and ".." not in text and "  " not in text
        # Nobody guesses whether the owner is a man or a woman.
        assert not re.search(r"\b(el|la) (dueñ[oa]|propietari[oa])\b", text)
    if key.startswith("aviso_gracia"):
        assert "atras" not in assisted(key, tone, ONE).lower()


def test_who_signs() -> None:
    assert signature("Carmen Rodríguez", "Inversiones Rodríguez") == (
        "Carmen, de Inversiones Rodríguez"
    )
    for name in ("Carmen Rodríguez", " carmen  RODRIGUEZ ", ""):
        assert signature("Carmen Rodríguez", name) == "Carmen Rodríguez"
    assert signature("Carmen Rodríguez", "Rodríguez, S.R.L.") == "Carmen, de Rodríguez, S.R.L"


def test_whose_account_it_is() -> None:
    def account(holder: str) -> str:
        return account_text(
            "Banco Popular",
            savings=True,
            number="7801234567",
            holder=holder,
            owner_name="Carmen Rodríguez",
        )

    assert account("CARMEN RODRIGUEZ").endswith(", a mi nombre, CARMEN RODRIGUEZ")
    assert account("Inversiones Rodríguez").endswith(", a nombre de Inversiones Rodríguez")


def test_a_partial_payment_never_reads_as_the_whole_rent() -> None:
    amount = Decimal("10000")
    assert debt_text("Apto 302", amount, partial=False) == "La renta de Apto 302, por RD$10,000,"
    assert debt_text("Apto 302", amount, partial=True) == (
        "Lo que falta de la renta de Apto 302, RD$10,000,"
    )


def test_texts_never_guess_the_assistants_gender() -> None:
    # The owner chooses the name: "Soy Lucía, asistente de", never "el" or "la asistente".
    for definition in catalog().templates.values():
        for text in (definition.tu, definition.usted, definition.tu_asistido or ""):
            assert not re.search(r"\b(el|la) asistente\b", text)

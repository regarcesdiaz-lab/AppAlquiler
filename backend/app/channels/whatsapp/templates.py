"""WhatsApp texts from configuration files: templates (for Meta's approval) and session messages.

The texts live in ``whatsapp_templates.toml`` and ``whatsapp_messages.toml`` next to this file,
never in code. Both files are validated with Pydantic when first loaded (and in the tests), so a
template that Meta would reject, or a variable without a value, fails before anything is sent.
"""

import re
import tomllib
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.config import get_settings
from app.domain.messaging_rules import BUSINESS_INITIATED, MessageKind
from app.models.enums import AssistantTone

HERE = Path(__file__).resolve().parent
TEMPLATES_FILE = HERE / "whatsapp_templates.toml"
MESSAGES_FILE = HERE / "whatsapp_messages.toml"

Tone = Literal["tu", "usted"]
TONES: tuple[Tone, ...] = ("tu", "usted")

VARIABLE = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
ADJACENT_VARIABLES = re.compile(r"\}\}\s*\{\{")
NAME = re.compile(r"^[a-z][a-z0-9_]*$")

# The tenant's portal link in automatic session messages. Its value is a key to the lease, so it
# is filled in when the text is sent, never when it is stored.
LINK_PLACEHOLDER = "{{enlace}}"

# What an assisted text may say about the lease. Neither the assistant nor the portal exist there.
ASSISTED_VARIABLES = frozenset(
    {
        "nombre",
        "firma",
        "unidad",
        "apartamento",
        "deuda",
        "fecha",
        "hasta",
        "dias",
        "monto",
        "periodo",
        "numero",
    }
)
SIGNATURE_VARIABLE = "firma"
# Words that only work with the central number, and what v1 doesn't have.
CENTRAL_NUMBER_WORDS = re.compile(r"\b(MENÚ|MENU|BAJA|ALTA)\b")
NOT_IN_ASSISTED = re.compile(
    r"\b(enlaces?|portal|asistente|por este número|número central)\b", re.I
)

# Meta limits (WhatsApp Cloud API).
TEMPLATE_BODY_MAX = 1024
TEMPLATE_FOOTER_MAX = 60
TEMPLATE_BUTTON_MAX = 25
TEMPLATE_MAX_BUTTONS = 3
SESSION_BODY_MAX = 4096
SESSION_BUTTON_MAX = 20
SESSION_MAX_BUTTONS = 3
LIST_BUTTON_MAX = 20
LIST_ROW_TITLE_MAX = 24
LIST_ROW_DESCRIPTION_MAX = 72
LIST_MAX_ROWS = 10


class TemplateError(ValueError):
    pass


def tone_for(tone: AssistantTone | None) -> Tone:
    return "usted" if tone == AssistantTone.FORMAL else "tu"


def variables_in(text: str) -> list[str]:
    return VARIABLE.findall(text)


def render(text: str, params: dict[str, str]) -> str:
    """Fill {{variables}}; a missing value is an error, never an empty gap."""

    def fill(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in params:
            raise TemplateError(f"Missing value for {{{{{name}}}}}")
        return str(params[name])

    return VARIABLE.sub(fill, text)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TemplateButton(_Strict):
    """A quick reply ("action") or a link to the tenant's portal (url = "portal")."""

    text: str = Field(min_length=1, max_length=TEMPLATE_BUTTON_MAX)
    action: str | None = Field(default=None, pattern=NAME.pattern)
    url: Literal["portal"] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> "TemplateButton":
        if (self.action is None) == (self.url is None):
            raise ValueError(f"Button {self.text!r} needs either an action or a url")
        return self


def check_assisted_text(label: str, text: str) -> None:
    """The owner sends it from their own chat, where only the two of them talk."""
    found = CENTRAL_NUMBER_WORDS.search(text) or NOT_IN_ASSISTED.search(text)
    if found:
        raise ValueError(f"{label}: {found.group(0)!r} has no place in the owner's own chat")


def check_phrase(label: str, text: str, variables: set[str]) -> None:
    used = set(variables_in(text))
    if used != variables:
        raise ValueError(f"{label}: variables {sorted(used)} != {sorted(variables)}")
    check_assisted_text(label, text)


class TemplateDef(_Strict):
    key: str
    kind: MessageKind
    footer: bool = False
    header: Literal["document"] | None = None
    variables: tuple[str, ...]
    buttons: tuple[TemplateButton, ...] = ()
    example: dict[str, str]
    tu: str
    usted: str
    # Assisted mode: required in every template the business starts.
    assisted_variables: tuple[str, ...] = ()
    assisted_payment: bool = False  # adds where to pay and asks for the receipt
    tu_asistido: str | None = None
    usted_asistido: str | None = None

    @field_validator("key")
    @classmethod
    def _key(cls, value: str) -> str:
        if not NAME.match(value):
            raise ValueError(f"Template name {value!r} must be lowercase letters, digits and _")
        return value

    @model_validator(mode="after")
    def _meta_rules(self) -> "TemplateDef":
        if len(self.buttons) > TEMPLATE_MAX_BUTTONS:
            raise ValueError(f"{self.key}: at most {TEMPLATE_MAX_BUTTONS} buttons")
        if set(self.example) != set(self.variables):
            raise ValueError(f"{self.key}: example must give a value for every variable")
        for tone in TONES:
            body = self.body(tone)
            label = f"{self.key}_{tone}"
            if len(body) > TEMPLATE_BODY_MAX:
                raise ValueError(f"{label}: body is longer than {TEMPLATE_BODY_MAX} characters")
            used = variables_in(body)
            if sorted(set(used)) != sorted(self.variables):
                raise ValueError(f"{label}: variables {sorted(set(used))} != {self.variables}")
            stripped = body.strip()
            if stripped.startswith("{{") or stripped.endswith("}}"):
                raise ValueError(f"{label}: a body cannot start or end with a variable")
            if ADJACENT_VARIABLES.search(body):
                raise ValueError(f"{label}: two variables cannot be next to each other")
        return self

    @model_validator(mode="after")
    def _url_button(self) -> "TemplateDef":
        links = [b for b in self.buttons if b.url is not None]
        if len(links) > 1 or (links and self.buttons[-1].url is None):
            raise ValueError(f"{self.key}: at most one link button, after the quick replies")
        return self

    @model_validator(mode="after")
    def _assisted_rules(self) -> "TemplateDef":
        for tone in TONES:
            label = f"{self.key}_{tone}_asistido"
            text = self.assisted_body(tone)
            if text is None:
                if self.kind in BUSINESS_INITIATED:
                    raise ValueError(f"{label}: missing text for assisted mode")
                continue
            unknown = set(self.assisted_variables) - ASSISTED_VARIABLES
            if unknown:
                raise ValueError(f"{label}: {sorted(unknown)} can't be used in assisted texts")
            if SIGNATURE_VARIABLE not in self.assisted_variables:
                raise ValueError(f"{label}: the owner signs every notice ({{{{firma}}}})")
            check_phrase(label, text, set(self.assisted_variables))
        return self

    def body(self, tone: Tone) -> str:
        return self.tu if tone == "tu" else self.usted

    def assisted_body(self, tone: Tone) -> str | None:
        return self.tu_asistido if tone == "tu" else self.usted_asistido

    @property
    def quick_replies(self) -> tuple[TemplateButton, ...]:
        return tuple(b for b in self.buttons if b.action is not None)

    @property
    def link_button(self) -> TemplateButton | None:
        return next((b for b in self.buttons if b.url is not None), None)

    def meta_name(self, tone: Tone) -> str:
        return f"{self.key}_{tone}"


class ListRow(_Strict):
    action: str = Field(pattern=NAME.pattern)
    title: str = Field(min_length=1, max_length=LIST_ROW_TITLE_MAX)
    description: str | None = Field(default=None, max_length=LIST_ROW_DESCRIPTION_MAX)


class SessionMessageDef(_Strict):
    key: str
    variables: tuple[str, ...] = ()
    text: str | None = None
    tu: str | None = None
    usted: str | None = None
    list_button: str | None = Field(default=None, max_length=LIST_BUTTON_MAX)
    rows: tuple[ListRow, ...] = ()

    @model_validator(mode="after")
    def _rules(self) -> "SessionMessageDef":
        if self.text is None and (self.tu is None or self.usted is None):
            raise ValueError(f"{self.key}: needs 'text', or both 'tu' and 'usted'")
        if self.text is not None and (self.tu is not None or self.usted is not None):
            raise ValueError(f"{self.key}: use 'text' or 'tu'/'usted', not both")
        if len(self.rows) > LIST_MAX_ROWS:
            raise ValueError(f"{self.key}: at most {LIST_MAX_ROWS} rows")
        if self.rows and not self.list_button:
            raise ValueError(f"{self.key}: a list needs 'list_button'")
        for tone in TONES:
            body = self.body(tone)
            if len(body) > SESSION_BODY_MAX:
                raise ValueError(f"{self.key}: longer than {SESSION_BODY_MAX} characters")
            used = sorted(set(variables_in(body)))
            if used != sorted(self.variables):
                raise ValueError(f"{self.key} ({tone}): variables {used} != {self.variables}")
        return self

    def body(self, tone: Tone) -> str:
        if self.text is not None:
            return self.text
        return (self.tu if tone == "tu" else self.usted) or ""

    def render(self, tone: Tone, params: dict[str, str] | None = None) -> str:
        return render(self.body(tone), params or {})


class AssistedPhrases(_Strict):
    """Pieces that read the same in both tones."""

    debt: str
    debt_partial: str
    debt_other: str
    account_own: str
    account_other: str
    savings: str
    checking: str
    greeting: str

    @model_validator(mode="after")
    def _variables(self) -> "AssistedPhrases":
        debt, account = {"unidad", "monto"}, {"banco", "tipo", "numero", "titular"}
        expected = {
            "debt": debt,
            "debt_partial": debt,
            "debt_other": debt,
            "account_own": account,
            "account_other": account,
            "greeting": {"nombre", "apartamento"},
        }
        for name in type(self).model_fields:
            check_phrase(f"assisted.{name}", getattr(self, name), expected.get(name, set()))
        return self


class AssistedTone(_Strict):
    """What the texts add after their own sentence."""

    pay_one: str
    pay_many: str
    receipt: str
    stop: str

    @model_validator(mode="after")
    def _variables(self) -> "AssistedTone":
        for name in type(self).model_fields:
            expected = {"cuenta"} if name == "pay_one" else set()
            check_phrase(f"assisted.{name}", getattr(self, name), expected)
        return self


class AssistedTexts(_Strict):
    phrases: AssistedPhrases
    tu: AssistedTone
    usted: AssistedTone

    def for_tone(self, tone: Tone) -> AssistedTone:
        return self.tu if tone == "tu" else self.usted


class TemplatesFile(_Strict):
    language: str
    category: Literal["UTILITY"]
    footer: dict[Tone, str]
    assisted: AssistedTexts
    templates: dict[str, TemplateDef]

    @model_validator(mode="before")
    @classmethod
    def _inject_keys(cls, data: Any) -> Any:
        for key, value in (data.get("templates") or {}).items():
            value.setdefault("key", key)
        return data

    @model_validator(mode="after")
    def _footers(self) -> "TemplatesFile":
        for tone in TONES:
            text = self.footer.get(tone)
            if not text:
                raise ValueError(f"Missing footer for tone {tone!r}")
            if len(text) > TEMPLATE_FOOTER_MAX:
                raise ValueError(f"Footer ({tone}) is longer than {TEMPLATE_FOOTER_MAX}")
            if variables_in(text):
                raise ValueError("Footers cannot have variables")
        return self


class MessagesFile(_Strict):
    labels: dict[str, str]
    messages: dict[str, SessionMessageDef]

    @model_validator(mode="before")
    @classmethod
    def _inject_keys(cls, data: Any) -> Any:
        for key, value in (data.get("messages") or {}).items():
            value.setdefault("key", key)
        return data


def portal_base_url() -> str:
    """Fixed part of the portal link; Meta approves it, so the domain must be final first."""
    return f"{get_settings().PORTAL_URL.rstrip('/')}/i/"


def _button_for_meta(button: TemplateButton) -> dict[str, Any]:
    if button.url is None:
        return {"type": "QUICK_REPLY", "text": button.text}
    base = portal_base_url()
    return {
        "type": "URL",
        "text": button.text,
        "url": f"{base}{{{{1}}}}",
        "example": [f"{base}EJEMPLO"],
    }


class Catalog:
    """Templates and session messages, validated."""

    def __init__(self, templates: TemplatesFile, messages: MessagesFile) -> None:
        self._templates = templates
        self._messages = messages

    @property
    def language(self) -> str:
        return self._templates.language

    @property
    def templates(self) -> dict[str, TemplateDef]:
        return self._templates.templates

    def template(self, key: str) -> TemplateDef:
        try:
            return self._templates.templates[key]
        except KeyError:
            raise TemplateError(f"Unknown WhatsApp template {key!r}") from None

    def link_button(self, definition: TemplateDef) -> TemplateButton | None:
        """The button to the tenant's portal, only while the portal is on."""
        return definition.link_button if get_settings().PORTAL_ENABLED else None

    def footer(self, tone: Tone) -> str:
        return self._templates.footer[tone]

    def message(self, key: str) -> SessionMessageDef:
        try:
            return self._messages.messages[key]
        except KeyError:
            raise TemplateError(f"Unknown WhatsApp session message {key!r}") from None

    def label(self, key: str) -> str:
        return self._messages.labels[key]

    def render_template(self, key: str, tone: Tone, params: dict[str, str]) -> str:
        definition = self.template(key)
        missing = set(definition.variables) - set(params)
        if missing:
            raise TemplateError(f"{key}: missing values for {sorted(missing)}")
        return render(definition.body(tone), params)

    @property
    def phrases(self) -> AssistedPhrases:
        return self._templates.assisted.phrases

    def render_assisted(
        self, key: str, tone: Tone, params: dict[str, str], accounts: Sequence[str] = ()
    ) -> str:
        """The text the owner sends from their own WhatsApp.

        ``accounts`` are already written (``channels.assisted.account_text``). Without any, the
        sentence about where to pay is simply not there.
        """
        definition = self.template(key)
        body = definition.assisted_body(tone)
        if body is None:
            raise TemplateError(f"{key} has no text for assisted mode")
        pieces = self._templates.assisted.for_tone(tone)
        text = render(body, params)
        if definition.assisted_payment:
            if len(accounts) > 1:
                listed = "\n".join([pieces.pay_many, *(f"- {account}" for account in accounts)])
                text += f"\n\n{listed}\n\n"
            elif accounts:
                account = accounts[0].removesuffix(".")  # "S.R.L." already closes the sentence
                text += " " + render(pieces.pay_one, {"cuenta": account}) + " "
            else:
                text += " "
            text += pieces.receipt
        if definition.footer:
            text += " " + pieces.stop
        return text

    def export_for_meta(self, language: str | None = None) -> list[dict[str, Any]]:
        """Template definitions in the shape of Meta's "create message template" request."""
        result: list[dict[str, Any]] = []
        for definition in self.templates.values():
            for tone in TONES:
                components: list[dict[str, Any]] = []
                if definition.header == "document":
                    components.append(
                        {
                            "type": "HEADER",
                            "format": "DOCUMENT",
                            # Meta needs a sample uploaded with the Resumable Upload API.
                            "example": {"header_handle": ["<HANDLE_DE_UN_PDF_DE_EJEMPLO>"]},
                        }
                    )
                body = definition.body(tone)
                components.append(
                    {
                        "type": "BODY",
                        "text": body,
                        "example": {
                            "body_text_named_params": [
                                {"param_name": name, "example": definition.example[name]}
                                for name in dict.fromkeys(variables_in(body))
                            ]
                        },
                    }
                )
                if definition.footer:
                    components.append({"type": "FOOTER", "text": self.footer(tone)})
                link = self.link_button(definition)
                buttons = [*definition.quick_replies, *([link] if link else [])]
                if buttons:
                    components.append(
                        {"type": "BUTTONS", "buttons": [_button_for_meta(b) for b in buttons]}
                    )
                result.append(
                    {
                        "name": definition.meta_name(tone),
                        "language": language or self.language,
                        "category": self._templates.category,
                        "parameter_format": "NAMED",
                        "components": components,
                    }
                )
        return result


def load_catalog(
    templates_path: Path = TEMPLATES_FILE, messages_path: Path = MESSAGES_FILE
) -> Catalog:
    with templates_path.open("rb") as fh:
        templates = TemplatesFile.model_validate(tomllib.load(fh))
    with messages_path.open("rb") as fh:
        messages = MessagesFile.model_validate(tomllib.load(fh))
    return Catalog(templates, messages)


@lru_cache
def catalog() -> Catalog:
    return load_catalog()

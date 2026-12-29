"""The three kinds of property and how their units are called. Pure functions, no I/O.

A single house has exactly one unit, created with it, and no screen or notice ever calls it a
"unit": its name is the property's name.
"""

from enum import StrEnum


class PropertyType(StrEnum):
    APARTMENTS = "apartments"
    HOUSES = "houses"
    SINGLE_HOUSE = "single_house"


TYPE_NAMES = {
    PropertyType.APARTMENTS: "Residencial de apartamentos",
    PropertyType.HOUSES: "Residencial de casas",
    PropertyType.SINGLE_HOUSE: "Casa individual",
}

# The code of the only unit of a single house. It is never shown.
SINGLE_HOUSE_UNIT_CODE = "Casa"

# Codes that already say what they are: "Casa 5" is never "Apto Casa 5".
_NAMED = ("apto", "apt", "apartamento", "casa", "local", "estudio", "ph")
_PREFIX = {PropertyType.APARTMENTS: "Apto", PropertyType.HOUSES: "Casa"}


def unit_name(type_: PropertyType, property_name: str, code: str) -> str:
    """ "Apto 302", "Casa 5", or the property's own name for a single house."""
    if type_ == PropertyType.SINGLE_HOUSE:
        return property_name
    code = code.strip()
    return code if code.lower().startswith(_NAMED) else f"{_PREFIX[type_]} {code}"


def full_unit_name(type_: PropertyType, property_name: str, code: str) -> str:
    """ "Apto 302, Torre Mirador"; a single house needs nothing else."""
    name = unit_name(type_, property_name, code)
    return name if type_ == PropertyType.SINGLE_HOUSE else f"{name}, {property_name}"

"""Teléfonos de Colombia: 10 dígitos sin el indicativo 57."""

import re
from urllib.parse import unquote

_INDICATIVO = re.compile(r"^\s*(?:\+|00)\s*(\d{1,3})")
_INTERNACIONAL = re.compile(
    r"(?:(?<![\w+.,$])\+|(?<![\w.,$])00)\s?\d[\d\s().-]{6,}\d"
)


def _texto_telefono(texto):
    return re.sub(r"(?i)\btel:\s*", " ", unquote(str(texto or "")))


def _digitos_indicativo(crudo):
    digitos = re.sub(r"\D", "", crudo)
    if re.match(r"^\s*00", crudo) and digitos.startswith("00"):
        digitos = digitos[2:]
    return digitos


def _celular_colombiano_con_1(digitos):
    return len(digitos) == 11 and digitos.startswith("1") and digitos[1] == "3"


def telefono_colombia(texto):
    """Devuelve (telefono, extranjero). Si el número no es de Colombia, el teléfono queda vacío."""
    crudo = _texto_telefono(texto).strip()
    if not crudo:
        return "", False
    digitos = _digitos_indicativo(crudo)
    if not digitos:
        return "", False
    if _celular_colombiano_con_1(digitos):
        return digitos[1:], False
    indicativo = _INDICATIVO.match(crudo)
    if indicativo and not digitos.startswith("57"):
        return "", True
    if len(digitos) == 12 and digitos.startswith("57"):
        digitos = digitos[2:]
    if len(digitos) == 10:
        return digitos, False
    return "", False


def tiene_telefono_extranjero(texto):
    """True si hay un indicativo de otro país. +57 y +1 delante de un celular de Colombia (10 dígitos que empiezan por 3) no cuentan."""
    for hallado in _INTERNACIONAL.finditer(_texto_telefono(texto)):
        crudo = hallado.group(0).strip()
        digitos = _digitos_indicativo(crudo)
        if len(digitos) < 8:
            continue
        if digitos.startswith("57") or _celular_colombiano_con_1(digitos):
            continue
        return True
    return False

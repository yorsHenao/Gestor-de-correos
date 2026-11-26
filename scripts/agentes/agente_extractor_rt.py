"""Subagente para extraer datos de un correo de rappitendero."""

from typing import Any
import os
import re
import sys
import unicodedata

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(BASE_DIR))
SCRIPTS_DIR = os.path.join(PROJECT_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from ia_cliente import llamar_json
from utils.schemas import validar_extraccion_rt


class AgenteExtractorRT:
    """Extrae datos estructurados necesarios para crear un caso RTS."""

    def extraer(self, asunto: str, cuerpo: str) -> dict[str, Any]:
        """Extrae petición, identidad y datos de búsqueda del rappitendero."""
        system = (
            "Eres un asistente que analiza correos y responde "
            "ÚNICAMENTE con JSON válido, sin texto adicional."
        )
        prompt = f"""
Analiza el siguiente correo y extrae la información del rappitendero.
Responde SOLO con un JSON con esta estructura:
{{
    "peticion": "Resumen en una sola línea, máximo 120 caracteres, de lo que pide el rappitendero (sin texto legal ni saludos).",
    "correo_rt": "Correo Soy Rappi (u otro correo de la cuenta del rappitendero) si aparece en el escrito del rappitendero o en un PDF; nunca un correo @rappi.com; si no, vacío.",
    "correo_peticionario": "Correo de quien envió físicamente el Gmail, no el Soy Rappi del PDF; nunca un correo @rappi.com.",
    "nombre_peticionario": "Nombre o apodo de quien envió el Gmail.",
    "nombre_rt": "Nombre del rappitendero en el cuerpo o PDF, cuya cuenta se pide; nunca el de quien reenvía, asigna o firma desde un correo @rappi.com.",
    "numero_documento": "Cédula del rappitendero del cuerpo o PDF; si no, vacío.",
    "id_rt": "Identificador numérico de la cuenta RT, tomado del asunto, del cuerpo o del PDF; no teléfono, cédula, IMEI, tarjeta, pedido ni orden.",
    "ids_rt": ["Todos los IDs de cuenta RT distintos del asunto, el cuerpo o el PDF, solo dígitos, sin repetidos; [] si no hay ninguno."],
    "telefono": "Teléfono del rappitendero si aparece; no confundir con datos técnicos.",
    "tipo_representacion": "rt"
}}

Reglas:
- En correos reenviados, el peticionario es quien aparece en From: del mensaje reenviado.
- La petición debe ser breve (máx. 120 caracteres): acción concreta del rappitendero, sin intro del intermediario.
- nombre_rt, correo_rt, numero_documento y telefono salen del cuerpo o del PDF; id_rt también puede salir del asunto. Son del rappitendero cuya cuenta se pide. Nunca copies ahí el apodo ni el Gmail de quien envió.
- Nunca tomes datos del reenvío interno de Rappi: remitente, destinatarios (Para/CC), menciones con @ ni firmas de correos @rappi.com. Son del equipo (abogado, QA o Legal), no del rappitendero ni del peticionario.
- Para id_rt, toma solo los dígitos que siguen a id, ID, id:, id cuenta, id RT, ID Soy Rappi o identificador de repartidor, aunque vengan pegados a otra palabra o signo. Ejemplos: "id 1607441cuenta" -> 1607441; "ID:404811." -> 404811. No uses números precedidos de cédula, CC, PPT, teléfono, pedido u orden. Si el asunto y el cuerpo traen IDs distintos, usa el del cuerpo o PDF.
- ids_rt es una lista con TODOS los IDs de cuenta RT distintos que aparezcan en el asunto, el cuerpo o el PDF, como strings de solo dígitos y sin repetidos, con las mismas reglas de id_rt (nunca cédula, CC, PPT, teléfono, pedido ni orden). Si hay uno, ids_rt es [ese ID]; si no hay ninguno, []. id_rt no cambia. Ejemplo: "ID de cuenta 1319376" y "mi cuenta ID 1002252" -> ["1319376", "1002252"].
- Si el escrito nombra a una persona (por ejemplo Hugo) y el From es otra (por ejemplo Yisel), nombre_rt es Hugo.
- Si el From y el cuerpo son la misma persona, nombre_rt puede ser ese nombre.
- tipo_representacion es rt_rl solo si el escrito dice que quien pide es una firma, un abogado o un representante legal acreditado. Un Gmail de intermediario o un apodo no lo vuelve rt_rl.
- Quien escribe en primera persona ("mi cuenta", "mi ID", "quiero repartir") es rt, aunque el Gmail sea de otra persona.
- tipo_representacion es rt si el rappitendero pide por su propia cuenta.
- correo_rt es el correo de la cuenta del rappitendero (casi siempre Soy Rappi) si está en el escrito del rappitendero o en el PDF. Nunca lo dejes vacío si aparece ahí. Nunca uses un correo @rappi.com. El Soy Rappi del PDF no va en correo_peticionario.
- Si un dato no aparece, devuelve una cadena vacía.

ASUNTO: {asunto}
CUERPO: {cuerpo}
"""
        resultado = llamar_json(prompt, system, operacion="extracción de correo")
        nombres_internos = nombres_internos_de(cuerpo)
        validar_extraccion_rt(resultado)
        peticion = " ".join(str(resultado.get("peticion", "")).split())
        if len(peticion) > 200:
            resultado["peticion"] = peticion[:199].rstrip() + "…"
        else:
            resultado["peticion"] = peticion

        # Si la IA devolvió un número u otro dato en lugar de email, moverlo al campo correcto
        correo_pet = resultado.get("correo_peticionario", "")
        if correo_pet and "@" not in correo_pet:
            # Si no tiene @, probablemente es un número o documento
            # Moverlo al campo correcto (preferir telefono, luego numero_documento)
            if not resultado.get("telefono") and correo_pet.isdigit():
                resultado["telefono"] = correo_pet
            elif not resultado.get("numero_documento") and len(correo_pet) > 5:
                resultado["numero_documento"] = correo_pet
            # Limpiar correo_peticionario dejarlo vacío
            resultado["correo_peticionario"] = ""

        correo_rt = str(resultado.get("correo_rt") or "").strip()
        if correo_rt and "@" not in correo_rt:
            resultado["correo_rt"] = ""
        else:
            resultado["correo_rt"] = correo_rt.lower()

        resultado["nombre_rt"] = " ".join(str(resultado.get("nombre_rt") or "").split())
        depurar_datos_internos(resultado, nombres_internos)

        return resultado


DOMINIO_INTERNO = "@rappi.com"
_PALABRA_NOMBRE = r"[^\W\d_][\w.'-]*"
_CORREO_INTERNO = re.compile(r"[\w.+-]+@rappi\.com\b", re.IGNORECASE)
_NOMBRE_Y_CORREO_INTERNO = re.compile(
    rf"\"?((?:{_PALABRA_NOMBRE}[ \t]+){{0,4}}{_PALABRA_NOMBRE})?\"?[ \t]*"
    r"<\s*(?:mailto:)?([\w.+-]+@rappi\.com)\s*>",
    re.IGNORECASE,
)
_MENCION = re.compile(rf"(?<![\w.@])@({_PALABRA_NOMBRE}(?:[ \t]+{_PALABRA_NOMBRE}){{0,3}})")
_MARCA_REENVIO = re.compile(
    r"(?im)-{2,}\s*(?:forwarded message|mensaje reenviado)\s*-{2,}"
    r"|^\s*(?:forwarded message|mensaje reenviado)\s*$"
    r"|(?:inicio del mensaje reenviado|begin forwarded message)\s*:"
)


def es_correo_interno(valor):
    """Correo del equipo de Rappi: nunca es dato de la usuaria."""
    return str(valor or "").strip().lower().endswith(DOMINIO_INTERNO)


def _normalizar_nombre(texto):
    texto = unicodedata.normalize("NFD", str(texto or "").lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    return " ".join(re.findall(r"[a-z0-9]+", texto))


def nombres_internos_de(texto):
    """Nombres del equipo que aparecen junto a un correo @rappi.com o mencionados con @."""
    texto = str(texto or "")
    nombres = set()
    for nombre, correo in _NOMBRE_Y_CORREO_INTERNO.findall(texto):
        if nombre:
            nombres.add(_normalizar_nombre(nombre))
        nombres.add(_normalizar_nombre(correo.split("@", 1)[0].replace(".", " ")))
    for correo in _CORREO_INTERNO.findall(texto):
        nombres.add(_normalizar_nombre(correo.split("@", 1)[0].replace(".", " ")))
    for mencion in _MENCION.findall(texto):
        nombres.add(_normalizar_nombre(mencion))
    nombres.discard("")
    return nombres


def limpiar_reenvio_interno(texto, remitente=""):
    """Quita el bloque del reenvío interno: correos @rappi.com con su nombre, menciones con @
    y, si el correo lo reenvía alguien de Rappi, la nota y la firma antes del primer reenvío.

    Devuelve (texto_limpio, nombres_internos).
    """
    texto = str(texto or "")
    nombres = nombres_internos_de(texto)
    if es_correo_interno(_correo_de(remitente)):
        marca = _MARCA_REENVIO.search(texto)
        if marca:
            texto = texto[marca.start():]
    texto = _NOMBRE_Y_CORREO_INTERNO.sub(" ", texto)
    texto = _CORREO_INTERNO.sub(" ", texto)
    texto = _MENCION.sub(" ", texto)
    for nombre in sorted(nombres, key=len, reverse=True):
        if len(nombre.split()) < 2:
            continue
        patron = r"\b" + r"[\W_]+".join(_patron_palabra(p) for p in nombre.split()) + r"\b"
        texto = re.sub(patron, " ", texto, flags=re.IGNORECASE)
    return texto, nombres


def _patron_palabra(palabra):
    equivalentes = {"a": "[aá]", "e": "[eé]", "i": "[ií]", "o": "[oó]", "u": "[uúü]", "n": "[nñ]"}
    return "".join(equivalentes.get(letra, re.escape(letra)) for letra in palabra)


def _correo_de(valor):
    hallado = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", str(valor or ""))
    return hallado.group(0).lower() if hallado else ""


def es_nombre_interno(nombre, nombres_internos):
    """True si el nombre es de alguien del equipo (remitente, destinatario o mención @rappi.com)."""
    normal = _normalizar_nombre(nombre)
    if not normal:
        return False
    palabras = normal.split()
    for interno in nombres_internos or ():
        if not interno:
            continue
        if f" {normal} " in f" {interno} ":
            return True
        partes = interno.split()
        if len(partes) >= 2 and f" {interno} " in f" {normal} ":
            return True
        if len(palabras) >= 2 and sum(1 for p in palabras if p in partes) >= 2:
            return True
    return False


def depurar_datos_internos(resultado, nombres_internos=()):
    """Vacía los datos que son del equipo de Rappi. Devuelve {campo: motivo} de lo descartado."""
    descartes = {}
    for campo in ("correo_rt", "correo_peticionario"):
        if es_correo_interno(resultado.get(campo)):
            resultado[campo] = ""
            descartes[campo] = "correo @rappi.com del reenvío interno"
    if es_nombre_interno(resultado.get("nombre_rt"), nombres_internos):
        resultado["nombre_rt"] = ""
        descartes["nombre_rt"] = "nombre del abogado o QA del reenvío interno"
    previos = resultado.get("_descartes") or {}
    previos.update(descartes)
    if previos:
        resultado["_descartes"] = previos
    return descartes


CAMPOS_FUENTE = ("correo_rt", "correo_peticionario", "nombre_rt", "numero_documento", "telefono", "id_rt")


def fuentes_datos(resultado, asunto="", cuerpo="", adjuntos=""):
    """De dónde salió cada dato extraído: asunto, cuerpo, adjunto, vacío o descartado."""
    descartes = resultado.get("_descartes") or {}
    textos = (("asunto", str(asunto or "")), ("cuerpo", str(cuerpo or "")), ("adjunto", str(adjuntos or "")))
    fuentes = {}
    for campo in CAMPOS_FUENTE:
        valor = " ".join(str(resultado.get(campo) or "").split())
        if campo in descartes and not valor:
            fuentes[campo] = f"descartado ({descartes[campo]})"
            continue
        if not valor:
            fuentes[campo] = "vacío"
            continue
        origen = ""
        digitos = re.sub(r"\D", "", valor)
        for nombre, texto in textos:
            if campo in ("numero_documento", "telefono", "id_rt") and digitos:
                if digitos in re.sub(r"\D", "", texto):
                    origen = nombre
                    break
            elif _normalizar_nombre(valor) and _normalizar_nombre(valor) in _normalizar_nombre(texto):
                origen = nombre
                break
        fuentes[campo] = origen or "IA (no aparece literal en el texto)"
    return fuentes


def texto_fuentes(fuentes):
    return ", ".join(f"{campo}={origen}" for campo, origen in fuentes.items())
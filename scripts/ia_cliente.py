import json
import time

from google import genai
from google.genai import types
from groq import Groq

from config import (
    GEMINI_API_KEY,
    GEMINI_MODEL,
    GEMINI_THINKING_BUDGET,
    GEMINI_TIMEOUT_SEG,
    GROQ_API_KEY,
    GROQ_API_KEY2,
    GROQ_MAX_COMPLETION_TOKENS,
    GROQ_MODEL,
    GROQ_REASONING_EFFORT,
    IA_PROVIDER,
)
from utils.exceptions import es_falla_de_red
from utils.logger import obtener_log, segundos_reintento

log = obtener_log()


_GEMINI_MODEL = GEMINI_MODEL
_GROQ_MODEL = GROQ_MODEL
_ESPERAS_LIMITE = (1, 2, 4)
_TOPE_ESPERA = 20
_cliente_gemini = (
    genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_SEG * 1000),
    )
    if GEMINI_API_KEY
    else None
)
_cliente_groq = Groq(api_key=GROQ_API_KEY2 or GROQ_API_KEY) if (GROQ_API_KEY2 or GROQ_API_KEY) else None


def _parsear_json(texto):
    texto = texto.strip().replace("```json", "").replace("```", "")
    return json.loads(texto)


def _entero(valor):
    if valor is None:
        return None
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def _campo(obj, *nombres):
    for nombre in nombres:
        if obj is None:
            return None
        valor = obj.get(nombre) if isinstance(obj, dict) else getattr(obj, nombre, None)
        if valor is not None:
            return _entero(valor)
    return None


def _registrar_tokens(proveedor, operacion, **campos):
    partes = [f"{clave}={valor if valor is not None else '-'}" for clave, valor in campos.items()]
    log.info("IA %s tokens [%s]: %s", proveedor, operacion, " ".join(partes))


def _uso_groq(respuesta, operacion):
    usage = getattr(respuesta, "usage", None)
    detalles = _campo_obj(usage, "completion_tokens_details")
    _registrar_tokens(
        "groq",
        operacion,
        prompt=_campo(usage, "prompt_tokens"),
        completion=_campo(usage, "completion_tokens"),
        reasoning=_campo(detalles, "reasoning_tokens"),
        total=_campo(usage, "total_tokens"),
    )


def _uso_gemini(respuesta, operacion):
    usage = getattr(respuesta, "usage_metadata", None)
    _registrar_tokens(
        "gemini",
        operacion,
        prompt=_campo(usage, "prompt_token_count"),
        completion=_campo(usage, "response_token_count", "candidates_token_count"),
        thoughts=_campo(usage, "thoughts_token_count"),
        total=_campo(usage, "total_token_count"),
    )


def _campo_obj(obj, nombre):
    if obj is None:
        return None
    return obj.get(nombre) if isinstance(obj, dict) else getattr(obj, nombre, None)


def _soporta_razonamiento(modelo):
    return "gpt-oss" in (modelo or "").lower()


def _config_gemini(system=None, json_mime=False):
    kwargs = {"temperature": 0}
    if system is not None:
        kwargs["system_instruction"] = system
    if json_mime:
        kwargs["response_mime_type"] = "application/json"
    if GEMINI_THINKING_BUDGET is not None:
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=GEMINI_THINKING_BUDGET)
    return types.GenerateContentConfig(**kwargs)


def _llamar_gemini(prompt, system, operacion="IA"):
    if _cliente_gemini is None:
        raise RuntimeError("GEMINI_API_KEY no está configurada")
    respuesta = _cliente_gemini.models.generate_content(
        model=_GEMINI_MODEL,
        contents=prompt,
        config=_config_gemini(system, json_mime=True),
    )
    _uso_gemini(respuesta, operacion)
    return _parsear_json(respuesta.text)


def _llamar_groq(prompt, system, operacion="IA"):
    if _cliente_groq is None:
        raise RuntimeError("GROQ_API_KEY no está configurada")
    parametros = {
        "model": _GROQ_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "max_completion_tokens": GROQ_MAX_COMPLETION_TOKENS,
    }
    if _soporta_razonamiento(_GROQ_MODEL) and GROQ_REASONING_EFFORT:
        parametros["reasoning_effort"] = GROQ_REASONING_EFFORT
    respuesta = _cliente_groq.chat.completions.create(**parametros)
    eleccion = respuesta.choices[0]
    if getattr(eleccion, "finish_reason", None) == "length":
        raise RuntimeError(
            "IA Groq truncó la respuesta (finish_reason=length, "
            f"tope {GROQ_MAX_COMPLETION_TOKENS} tokens); no se obtuvo un JSON completo."
        )
    _uso_groq(respuesta, operacion)
    return _parsear_json(eleccion.message.content)


def _codigo_limite(error):
    codigo = getattr(error, "status_code", None) or getattr(error, "code", None)
    texto = str(error)
    # Groq marca el 413 como rate_limit_exceeded, pero el prompt nunca cabrá: no se reintenta.
    if codigo == 413 or "request too large" in texto.lower():
        return 0
    if codigo in (429, 503, 504):
        return codigo
    if "429" in texto or "rate_limit" in texto.lower():
        return 429
    if "503" in texto or "UNAVAILABLE" in texto:
        return 503
    if "DEADLINE_EXCEEDED" in texto:
        return 504
    return 0


def _espera_limite(error, intento):
    segundos = segundos_reintento(error)
    if segundos is None:
        return _ESPERAS_LIMITE[min(intento, len(_ESPERAS_LIMITE) - 1)]
    return segundos


def llamar_json(prompt, system, operacion="IA", anunciar=True):
    proveedores = ["gemini", "groq"] if IA_PROVIDER == "gemini" else ["groq", "gemini"]
    errores = []

    for indice, proveedor in enumerate(proveedores):
        anunciado = False
        for intento in range(len(_ESPERAS_LIMITE) + 1):
            try:
                if anunciar and not anunciado:
                    log.debug("IA para %s: %s", operacion, proveedor.title())
                    anunciado = True
                if proveedor == "gemini":
                    return _llamar_gemini(prompt, system, operacion)
                return _llamar_groq(prompt, system, operacion)
            except Exception as error:
                sin_conexion = es_falla_de_red(error)
                if not (sin_conexion or _codigo_limite(error)) or intento == len(_ESPERAS_LIMITE):
                    errores.append(f"{proveedor}: {error}")
                    break
                if sin_conexion:
                    espera = _ESPERAS_LIMITE[intento]
                    log.info("IA %s sin conexión; reintento en %.1f s", proveedor.title(), espera)
                    time.sleep(espera)
                    continue
                espera = _espera_limite(error, intento)
                if espera > _TOPE_ESPERA:
                    errores.append(f"{proveedor}: {error}")
                    break
                log.info("IA %s limitada; reintento en %.1f s", proveedor.title(), espera)
                time.sleep(espera)
        if indice < len(proveedores) - 1 and errores:
            siguiente = proveedores[indice + 1].title()
            log.warning(
                "IA %s falló (%s); se usa %s como respaldo",
                proveedor.title(),
                errores[-1].split(": ", 1)[-1][:200],
                siguiente,
            )

    raise RuntimeError("Todos los proveedores de IA fallaron: " + " | ".join(errores))


def llamar_gemini_vision(contenido, instruccion, mime_type="application/pdf"):
    if _cliente_gemini is None:
        raise RuntimeError("GEMINI_API_KEY no está configurada")
    config_vision = _config_gemini() if GEMINI_THINKING_BUDGET is not None else None
    for intento in range(2):
        try:
            parametros = {
                "model": _GEMINI_MODEL,
                "contents": [
                    types.Part.from_bytes(data=contenido, mime_type=mime_type),
                    instruccion,
                ],
            }
            if config_vision is not None:
                parametros["config"] = config_vision
            respuesta = _cliente_gemini.models.generate_content(**parametros)
            _uso_gemini(respuesta, "visión")
            return respuesta.text.strip()
        except Exception as error:
            if not _codigo_limite(error) or intento:
                raise
            espera = _espera_limite(error, intento)
            if espera > _TOPE_ESPERA:
                raise
            log.info("IA Gemini Vision limitada; reintento en %.1f s", espera)
            time.sleep(espera)

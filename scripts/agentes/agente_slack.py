"""Interpreta la decisión de OPS en el hilo de Slack."""

import os
import re
import sys
import logging

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(BASE_DIR))
SCRIPTS_DIR = os.path.join(PROJECT_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from ia_cliente import llamar_json
from utils.schemas import validar_decision_slack

log = logging.getLogger("proyecto_e")
_RE_SECRETO = re.compile(
    r"\b(token|access_token|refresh_token|api_key|password|secret|authorization)\s*[:=]\s*\S+",
    re.I,
)


def _campo_log(valor):
    if valor is None or valor == "":
        return "-"
    texto = " ".join(str(valor).split())
    texto = re.sub(r"https?://\S+", "[URL omitida]", texto, flags=re.I)
    texto = re.sub(r"\bBearer\s+\S+", "Bearer [oculto]", texto, flags=re.I)
    return _RE_SECRETO.sub(r"\1=[oculto]", texto)


def _registrar_respuesta_ia(id_rt, resultado, clog=None):
    if isinstance(resultado, dict):
        decision = resultado.get("decision")
        motivo = resultado.get("motivo")
    else:
        decision = None
        motivo = resultado
    (clog or log).info(
        "IA Slack RT %s respuesta cruda: decisión=%s motivo=%s",
        id_rt or "-",
        _campo_log(decision),
        _campo_log(motivo),
    )


class AgenteSlack:
    """Lee el hilo de OPS y devuelve la decisión sobre la cuenta."""

    def interpretar_respuesta(self, texto: str, id_rt: str = "", clog=None) -> dict:
        """Interpreta una respuesta de operador usando el prompt de Slack."""
        system = (
            "Eres un asistente que analiza respuestas de Slack y responde "
            "ÚNICAMENTE con JSON válido, sin texto adicional."
        )
        prompt = f"""
Analiza el hilo de Slack de operaciones sobre un rappitendero bloqueado.
Puede haber varios mensajes (confirmaciones, delegaciones, cierres como "gracias").
Responde SOLO con este JSON:
{{"decision": "mantener_bloqueo" | "liberar" | "segunda_oportunidad"}}

Reglas:
- Extrae la decisión operativa sobre la cuenta en CUALQUIER mensaje del hilo, no solo el último.
- Ignora saludos, agradecimientos ("gracias", "ok", "listo") y mensajes que no definan bloqueo o liberación.
- Lo que decide es el estado final de la cuenta: si queda activa o si queda bloqueada. Los comentarios sobre la revisión ("se revisó", "sin hallazgos", "no veo ONAS claros", dudas, lo que se encontró o no) son contexto del proceso y por sí solos no deciden nada.
- Si en el hilo se mezclan una duda o un comentario de revisión con una acción sobre la cuenta, gana la acción final.
- Si hay contradicción, prevalece la ÚLTIMA afirmación explícita sobre mantener bloqueo, liberar/habilitar o segunda oportunidad (no el último mensaje genérico).
- mantener_bloqueo: la cuenta sigue bloqueada o no se reactiva, o se confirma fraude o incumplimiento.
- liberar: la cuenta queda activa (se libera, habilita, reactiva o desbloquea), aunque sea con condiciones como seguimiento, monitoreo, observación o activación vigilada. Que la cuenta quede vigilada no significa que siga bloqueada.
- segunda_oportunidad: se da explícitamente otra oportunidad, con advertencia o con la condición de que, si reincide, se bloquea.

Ejemplos (entiende la intención, no busques frases iguales):
- "Revisé el historial y no encontré nada concluyente; la dejo habilitada y en monitoreo unas semanas" -> liberar
- "No tengo claro lo de algunas órdenes, por ahora no se reactiva" -> mantener_bloqueo
- "Se validaron los pedidos y sí hay entregas marcadas sin hacerse; continúa bloqueado" -> mantener_bloqueo
- "Se habilita por esta única vez; se le advierte que si vuelve a pasar el bloqueo es definitivo" -> segunda_oportunidad.

Hilo de operaciones (orden cronológico):
{texto}
"""
        resultado = llamar_json(prompt, system, operacion="respuesta de Slack")
        _registrar_respuesta_ia(id_rt, resultado, clog)
        validar_decision_slack(resultado)
        return resultado

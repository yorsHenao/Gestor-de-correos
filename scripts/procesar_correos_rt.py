import json
import os
import sys
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
import storage
BASE_DIR = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent.parent
load_dotenv(BASE_DIR / ".env")
from email.utils import parseaddr
from app.alertas import alertar
from autenticar import autenticar, servicio_google
from agentes.agente_extractor_rt import (
    AgenteExtractorRT,
    depurar_datos_internos,
    es_correo_interno,
    fuentes_datos,
    limpiar_reenvio_interno,
    texto_fuentes,
)
from config import GMAIL_REPLY_TO
from consultar_lupe import consultar_lupe
from clasificar_correos_gmail import (
    LABEL_MANUAL,
    LABEL_RT,
    _es_cuenta_desactivada_o_eliminada,
    _es_recepcion_hub,
    _es_reclamo_aliado_operativo,
    _obtener_peticionario,
    razon_revision_fija,
)
from entes.correo import _fecha_peticion
from gmail_cuerpo import extraer_contenido, mensaje_tiene_pdf_o_word
from flow_control import DetenerFlujo, comprobar_detener, salir_por_red
from lupe_navegador import SesionLupe, salir_por_lupe
from utils.exceptions import LupeOcupado, LupeSesionRequerida, es_falla_de_red, es_infraestructura
from utils.logger import log_caso, obtener_log, resumen, resumir_error
import logging
logging.getLogger("pdfminer").setLevel(logging.ERROR)

log = obtener_log("rt")

def _fecha_ddmmaaaa(iso):
    if not iso:
        return "Sin fecha"
    anio, mes, dia = (int(parte) for parte in iso.split("-"))
    return f"{dia:02d}/{mes:02d}/{anio}"


def _truncar(texto, max_len=100):
    texto = " ".join(str(texto or "").split())
    if len(texto) <= max_len:
        return texto
    return texto[: max_len - 1].rstrip() + "…"


def _es_rt_operable(asunto, cuerpo, adjuntos="", remitente=""):
    """False solo ante un falso positivo claro de las reglas sin IA; si no, sigue como RT."""
    texto = f"{asunto}\n{cuerpo}\n{adjuntos}"
    razon_fija = razon_revision_fija(asunto, cuerpo, remitente)
    if razon_fija:
        return False, razon_fija
    if _es_cuenta_desactivada_o_eliminada(texto):
        return False, "cuenta desactivada o eliminada — revisión manual"
    if _es_reclamo_aliado_operativo(texto):
        return False, "aliado operativo — reclamo_aliado"
    return True, ""


def _buscar_duplicado(id_rt, vistos):
    """Caso del mismo RT ya gestionado: (nombre, estado, regla). None si hay que procesarlo."""
    if not id_rt:
        return None
    if id_rt in vistos:
        return vistos[id_rt]
    try:
        return storage.buscar_duplicado_rt(id_rt)
    except Exception:
        log.warning("No se pudo revisar duplicados del RT %s; sigue el flujo normal", id_rt)
        return None


def _recordar_caso(nombre_archivo, vistos):
    """Recuerda el caso recién gestionado por si otra petición del mismo RT llega en la ronda."""
    try:
        referencia = storage.referencia_duplicado_rt(nombre_archivo)
    except Exception:
        return
    if referencia:
        id_rt, estado, regla = referencia
        vistos[id_rt] = (nombre_archivo, estado, regla)


def _filas_sheet(estado_sheet):
    if not estado_sheet["leido"]:
        estado_sheet["leido"] = True
        try:
            estado_sheet["filas"] = storage.leer_filas_sheet_rt()
        except Exception as error:
            estado_sheet["filas"] = None
            log.warning(
                "No se pudo leer el Sheet para cruzar peticionarios; se usa solo la base local: %s",
                error,
            )
            alertar(
                "rt_sheet",
                "Paso RT sin lectura del Sheet",
                f"{resumir_error(error)}. El cruce de peticionarios usa solo la base local en esta ronda.",
            )
    return estado_sheet["filas"]


def _registrado_por_otro_equipo(gmail_id, estado_sheet):
    filas = _filas_sheet(estado_sheet)
    if not filas:
        return False
    if not any(len(fila) > 6 and str(fila[6]).strip() == gmail_id for fila in filas):
        return False
    try:
        storage.leer_caso(gmail_id)
    except FileNotFoundError:
        return True
    except Exception:
        return False
    return False


def _buscar_peticion_previa(datos, gmail_id, thread_id, estado_sheet, ids_ronda):
    try:
        return storage.buscar_peticion_previa(
            datos["correo"],
            gmail_id,
            thread_id,
            filas_sheet=_filas_sheet(estado_sheet),
            ids_ronda=ids_ronda,
        )
    except Exception as error:
        log.warning("No se pudo cruzar el peticionario; sigue el flujo normal: %s", error)
        return None


def _anotar_duplicado(nombre_referencia, datos_correo):
    """Deja el correo repetido en el expediente del caso que ya cubre a ese RT."""
    informacion = storage.leer_caso(nombre_referencia)
    duplicados = informacion["correo"].setdefault("duplicados", [])
    if any(d.get("message_id") == datos_correo["message_id"] for d in duplicados):
        return
    duplicados.append({
        "message_id": datos_correo["message_id"],
        "thread_id_gmail": datos_correo["thread_id_gmail"],
        "asunto": datos_correo["asunto"],
        "fecha_recibido": datos_correo["fecha_recibido"],
    })
    storage.guardar_caso(nombre_referencia, informacion)


def _enviar_a_revision_manual(servicio, gmail_id, razon, correo):
    body = {"removeLabelIds": [LABEL_RT]}
    if LABEL_MANUAL:
        body["addLabelIds"] = [LABEL_MANUAL]
    servicio.users().messages().modify(
        userId="me",
        id=gmail_id,
        body=body,
    ).execute()
    log_caso(log, correo).warning(
        "No es RT operable (%s): a revisión manual, sigue sin leer", razon
    )


CAMPOS_DATOS_NUEVOS = ("id_rt", "numero_documento", "telefono", "correo_rt")
RETOMADO = "retomados"
MANUAL = "revision_manual"
ERROR = "errores"


def _es_envio_propio(remitente_email):
    """Correo que sale de nuestro lado (Legal o notificaciones), no una respuesta de la peticionaria."""
    correo = str(remitente_email or "").strip().lower()
    if not es_correo_interno(correo):
        return False
    _, respuesta = parseaddr(GMAIL_REPLY_TO or "")
    if respuesta and correo == respuesta.strip().lower():
        return True
    return correo.split("@", 1)[0].startswith("notificaciones")


def _valor_comparable(campo, valor):
    if campo == "correo_rt":
        correo = str(valor or "").strip().lower()
        return "" if "@" not in correo or es_correo_interno(correo) else correo
    if campo == "telefono":
        return storage.llave_telefono(valor)
    if campo == "numero_documento":
        return storage.llave_documento(valor)
    return "".join(c for c in str(valor or "") if c.isdigit())


def _datos_conocidos(datos):
    correo = datos.get("correo") or {}
    lupe = datos.get("lupe") or {}
    conocidos = set()
    for campo in CAMPOS_DATOS_NUEVOS:
        conocidos.add(_valor_comparable(campo, correo.get(campo)))
    conocidos.add(_valor_comparable("id_rt", lupe.get("id")))
    conocidos.add(_valor_comparable("correo_rt", correo.get("correo_peticionario")))
    for continuacion in correo.get("continuaciones") or []:
        for campo, valor in (continuacion.get("datos") or {}).items():
            conocidos.add(_valor_comparable(campo, valor))
    conocidos.discard("")
    return conocidos


def _datos_nuevos(resultado_ia, datos):
    conocidos = _datos_conocidos(datos)
    nuevos = {}
    for campo in CAMPOS_DATOS_NUEVOS:
        valor = str(resultado_ia.get(campo) or "").strip()
        comparable = _valor_comparable(campo, valor)
        if comparable and comparable not in conocidos:
            nuevos[campo] = valor
    return nuevos


def _continuar_hilo(contexto, caso, gmail_id, thread_id, asunto, remitente, remitente_email, cuerpo, adjuntos, fecha):
    """Correo nuevo en un hilo que ya tiene caso RT. Devuelve RETOMADO, MANUAL o ERROR."""
    servicio = contexto["servicio"]
    base_id = caso["mensaje_id"]
    estado = caso["estado"]
    datos = caso["datos"]
    clog = log_caso(log, base_id)

    def a_manual(razon):
        clog.warning(
            "Hilo %s, gmail_id %s: decisión manual (caso %s, %s) — %s",
            thread_id, gmail_id, base_id, estado, razon,
        )
        _enviar_a_revision_manual(
            servicio, gmail_id, f"{razon} (caso {base_id}, hilo {thread_id})", base_id
        )
        return MANUAL

    if estado != storage.ESTADO_SIN_CUENTA_PENDIENTE_INFO:
        return a_manual(f"correo nuevo en un hilo con caso RT «{estado}»")
    if _es_envio_propio(remitente_email):
        return a_manual("envío propio de Legal o notificaciones, no es respuesta de la peticionaria")

    _, correo_extraido = _obtener_peticionario(remitente, f"{cuerpo}\n{adjuntos}")
    correo_hilo = storage.llave_correo(correo_extraido)
    correo_caso = storage.llave_correo((datos.get("correo") or {}).get("correo_peticionario"))
    if correo_hilo and correo_caso and correo_hilo != correo_caso:
        return a_manual("los datos son de otra persona (correo de peticionaria distinto al del caso)")

    cuerpo_limpio, nombres_internos = limpiar_reenvio_interno(cuerpo, remitente)
    resultado_ia = contexto["extractor"].extraer(asunto, f"{cuerpo_limpio} {adjuntos}".strip())
    depurar_datos_internos(resultado_ia, nombres_internos)
    clog.info(
        "Hilo %s, gmail_id %s: datos del correo de continuación: %s",
        thread_id, gmail_id, texto_fuentes(fuentes_datos(resultado_ia, asunto, cuerpo_limpio, adjuntos)),
    )
    correo_ia = storage.llave_correo(resultado_ia.get("correo_peticionario"))
    if not correo_hilo and correo_ia and correo_caso and correo_ia != correo_caso:
        return a_manual("los datos son de otra persona (correo de peticionaria distinto al del caso)")

    nuevos = _datos_nuevos(resultado_ia, datos)
    if not nuevos:
        return a_manual("no trae datos nuevos de la peticionaria")

    original = json.loads(json.dumps(datos))
    correo = datos.setdefault("correo", {})
    correo.update(nuevos)
    correo["fecha_recibido"] = fecha
    correo.setdefault("continuaciones", []).append({
        "gmail_id": gmail_id,
        "thread_id_gmail": thread_id,
        "fecha_recibido": fecha,
        "datos": dict(nuevos),
    })
    datos["cuenta_no_encontrada"] = False
    datos["completado"] = False
    datos["pendiente_informacion"] = False
    datos.pop("estado", None)
    original.pop("estado", None)
    storage.guardar_caso(base_id, datos)
    clog.info(
        "Hilo %s, gmail_id %s: decisión retomado; el caso %s vuelve a Lupe con %s",
        thread_id, gmail_id, base_id, ", ".join(sorted(nuevos)),
    )
    try:
        resultado_lupe = consultar_lupe(base_id, page=contexto["lupe"].pagina())
    except (DetenerFlujo, LupeSesionRequerida, LupeOcupado):
        storage.guardar_caso(base_id, original)
        raise
    except Exception:
        storage.guardar_caso(base_id, original)
        clog.exception(
            "Falló Lupe al retomar el caso; vuelve a «%s» y el correo %s sigue sin leer",
            storage.ESTADO_SIN_CUENTA_PENDIENTE_INFO, gmail_id,
        )
        return ERROR
    if resultado_lupe == "revision_manual":
        _enviar_a_revision_manual(
            servicio, gmail_id, f"caso {base_id} retomado y enviado a revisión manual por Lupe", base_id
        )
        return MANUAL
    storage.marcar_leido(gmail_id, servicio)
    return RETOMADO


def procesar_correos_rt():
    """Procesa la cola RT con un solo navegador de Lupe. Devuelve los casos con error."""
    with SesionLupe(paso="rt") as lupe:
        return _procesar_cola(lupe)


def _pausar_ronda(contadores, total, error, caso):
    """Corta la ronda por IA o red caída: el correo actual y los que siguen quedan sin leer."""
    contadores["procesados"] -= 1
    contadores["pausa_ia"] = total - contadores["procesados"]
    detalle = resumir_error(error)
    log_caso(log, caso).warning(
        "Paso RT en pausa por infraestructura; %d correo(s) siguen sin leer: %s",
        contadores["pausa_ia"],
        detalle,
    )
    alertar(
        "rt_infra",
        "Paso RT pausado por infraestructura",
        f"{detalle}. Los correos se reintentarán en la siguiente ronda.",
    )


def _procesar_cola(lupe):
    try:
        storage.sincronizar_cierres_qa()
    except Exception as error:
        log.warning("No se pudo leer el cierre de QA en el Sheet: %s", error)
    extractor = AgenteExtractorRT()
    errores = 0
    creds = autenticar()
    servicio = servicio_google("gmail", "v1", creds)

    resultado = (
        servicio.users()
        .messages()
        .list(
            userId="me",
            labelIds=[os.getenv("GMAIL_LABEL_ID"), "UNREAD"],
        )
        .execute()
    )

    mensajes = resultado.get(
        "messages", []
    )

    log.info("Cola RT: %d correo(s) sin leer", len(mensajes))
    contadores = {
        "procesados": 0,
        "completados": 0,
        "revision_manual": 0,
        "errores": 0,
        "duplicados": 0,
        RETOMADO: 0,
        "pausa_ia": 0,
    }
    duplicados_vistos = {}
    estado_sheet = {"leido": False, "filas": None}
    ids_ronda = set()
    if not mensajes:
        resumen(log, **contadores)
        return 0

    for mensaje in mensajes:
        comprobar_detener("Parada antes del siguiente correo RT.")
        contadores["procesados"] += 1
        try:
            msg = (
                servicio.users()
                .messages()
                .get(
                    userId="me",
                    id=mensaje["id"],
                    format="full",
                )
                .execute()
            )
        except Exception as error:
            if es_infraestructura(error):
                _pausar_ronda(contadores, len(mensajes), error, mensaje["id"])
                break
            errores += 1
            log.error("No se pudo leer el correo %s; queda sin leer para la siguiente ronda: %s", mensaje["id"], error)
            continue

        headers = msg["payload"]["headers"]
        message_id = next((h["value"] for h in headers if h["name"] == "Message-ID"), "")
        thread_id_gmail = msg["threadId"]
        asunto = next(
            (h["value"] for h in headers if h["name"] == "Subject"), "Sin asunto"
        )
        remitente = next(
            (h["value"] for h in headers if h["name"] == "From"), "Desconocido"
        )
        remitente_nombre, remitente_email = parseaddr(remitente)
        if not remitente_email:
            remitente_email = remitente
        if not remitente_nombre:
            remitente_nombre = remitente_email
        if _es_recepcion_hub(remitente_email):
            _enviar_a_revision_manual(
                servicio,
                mensaje["id"],
                "recepción hub — revisión manual",
                remitente_email,
            )
            continue
        fecha_raw = next((h["value"] for h in headers if h["name"] == "Date"), None)

        try:
            cuerpo, adjuntos = extraer_contenido(
                msg, servicio, incluir_adjuntos=mensaje_tiene_pdf_o_word(msg)
            )
        except Exception as error:
            if es_infraestructura(error):
                _pausar_ronda(contadores, len(mensajes), error, remitente_email)
                break
            errores += 1
            log_caso(log, remitente_email).error("No se pudo leer el contenido del correo; queda sin leer: %s", error)
            continue
        fecha = _fecha_ddmmaaaa(_fecha_peticion(cuerpo, fecha_raw))

        try:
            caso_hilo = storage.caso_rt_del_hilo(thread_id_gmail)
        except Exception as error:
            errores += 1
            log_caso(log, remitente_email).error(
                "No se pudo revisar si el hilo %s ya tiene caso RT; el correo %s sigue sin leer: %s",
                thread_id_gmail, mensaje["id"], error,
            )
            continue
        if caso_hilo and caso_hilo["mensaje_id"] != mensaje["id"]:
            try:
                decision = _continuar_hilo(
                    {"servicio": servicio, "extractor": extractor, "lupe": lupe},
                    caso_hilo, mensaje["id"], thread_id_gmail, asunto, remitente,
                    remitente_email, cuerpo, adjuntos, fecha,
                )
            except (DetenerFlujo, LupeSesionRequerida, LupeOcupado):
                raise
            except Exception as error:
                if es_infraestructura(error):
                    _pausar_ronda(contadores, len(mensajes), error, caso_hilo["mensaje_id"])
                    break
                errores += 1
                log_caso(log, caso_hilo["mensaje_id"]).error(
                    "No se pudo revisar la continuación del hilo %s (gmail_id %s); sigue sin leer: %s",
                    thread_id_gmail, mensaje["id"], error,
                )
                continue
            if decision == RETOMADO:
                contadores[RETOMADO] += 1
            elif decision == ERROR:
                errores += 1
            continue

        _, correo_peticionario = _obtener_peticionario(
            remitente, f"{cuerpo}\n{adjuntos}"
        )
        if _es_recepcion_hub(correo_peticionario):
            _enviar_a_revision_manual(
                servicio,
                mensaje["id"],
                "recepción hub — revisión manual",
                correo_peticionario,
            )
            continue
        es_rt, razon = _es_rt_operable(asunto, cuerpo, adjuntos, remitente_email)
        if not es_rt:
            _enviar_a_revision_manual(
                servicio, mensaje["id"], razon, correo_peticionario
            )
            continue
        if _registrado_por_otro_equipo(mensaje["id"], estado_sheet):
            _enviar_a_revision_manual(
                servicio,
                mensaje["id"],
                "ya registrado en el Sheet por otro equipo — revisión manual",
                correo_peticionario,
            )
            continue

        cuerpo_limpio, nombres_internos = limpiar_reenvio_interno(cuerpo, remitente)
        texto_extraer = f"{cuerpo_limpio} {adjuntos}".strip()

        try:
            resultado_ia = extractor.extraer(asunto, texto_extraer)
            depurar_datos_internos(resultado_ia, nombres_internos)
        except Exception as error:
            if es_infraestructura(error):
                _pausar_ronda(
                    contadores, len(mensajes), error, correo_peticionario or remitente_email
                )
                break
            errores += 1
            log_caso(log, correo_peticionario or remitente_email).error(
                "IA no disponible para extraer el caso; el correo sigue sin leer para la siguiente ronda: %s", error
            )
            continue

        log_caso(log, correo_peticionario or remitente_email).info(
            "Datos extraídos (gmail_id %s, hilo %s): %s",
            mensaje["id"],
            thread_id_gmail,
            texto_fuentes(fuentes_datos(resultado_ia, asunto, cuerpo_limpio, adjuntos)),
        )

        datos = {
            "completado": False,
            "creado": datetime.now().isoformat(timespec="seconds"),
            "correo": {
                "asunto": asunto,
                "correo_rt": resultado_ia.get("correo_rt", ""),
                "correo_peticionario": resultado_ia.get("correo_peticionario") or "",
                "nombre_peticionario": resultado_ia.get("nombre_peticionario") or remitente_nombre,
                "nombre_rt": resultado_ia.get("nombre_rt", ""),
                "remitente_email": remitente_email,
                "fecha_recibido": fecha,
                "peticion": _truncar(resultado_ia.get("peticion") or "", 200),
                "telefono": resultado_ia.get("telefono", ""),
                "id_rt": resultado_ia.get("id_rt", ""),
                "numero_documento": resultado_ia.get("numero_documento", ""),
                "tipo_representacion": resultado_ia.get("tipo_representacion", ""),
                "message_id": message_id,
                "thread_id_gmail": thread_id_gmail,
            },
            "lupe": {"nombre": "", "id": "", "regla_bloqueo": ""},
            "slack": {
                "decision": "",
                "causal_elegida": "",
                "foto_prueba": {"aplica": False},
                "thread_id": "",
                "estado": "",
            },
        }

        ids_cuenta = storage.ids_cuenta(resultado_ia)
        if len(ids_cuenta) > 1:
            mensaje_id = mensaje["id"]
            datos["correo"]["gmail_id"] = mensaje_id
            try:
                storage.registrar_dos_ids(mensaje_id, datos, ids_cuenta)
            except Exception as error:
                errores += 1
                log_caso(log, correo_peticionario or mensaje_id).error(
                    "Dos IDs en la petición: no se pudo registrar en Sheet; el correo sigue sin leer: %s",
                    error,
                )
                continue
            _enviar_a_revision_manual(
                servicio,
                mensaje_id,
                f"dos IDs en la petición ({', '.join(ids_cuenta)}) — revisión manual",
                correo_peticionario,
            )
            continue

        # Otra petición del mismo RT con la regla de bloqueo ya conocida: ni Lupe ni respuesta de nuevo.
        id_rt = str(datos["correo"]["id_rt"] or "").strip()
        duplicado = _buscar_duplicado(id_rt, duplicados_vistos)
        if duplicado:
            nombre_referencia, estado_referencia, regla_referencia = duplicado
            duplicados_vistos[id_rt] = duplicado
            mensaje_id = mensaje["id"]
            datos["correo"]["gmail_id"] = mensaje_id
            _anotar_duplicado(nombre_referencia, datos["correo"])
            try:
                storage.registrar_peticion_repetida(
                    mensaje_id, datos, estado_referencia
                )
            except Exception as error:
                errores += 1
                log_caso(log, nombre_referencia).error(
                    "Duplicado del RT %s: no se pudo registrar en Sheet; el correo sigue sin leer: %s",
                    id_rt,
                    error,
                )
                continue
            storage.marcar_leido(mensaje_id, servicio)
            log_caso(log, nombre_referencia).info(
                "Duplicado del RT %s (%s, regla %s): no se repite la gestión; correo marcado leído",
                id_rt,
                estado_referencia,
                regla_referencia,
            )
            contadores["duplicados"] += 1
            continue

        previa = _buscar_peticion_previa(
            datos, mensaje["id"], thread_id_gmail, estado_sheet, ids_ronda
        )
        if previa:
            mensaje_id = mensaje["id"]
            datos["correo"]["gmail_id"] = mensaje_id
            try:
                storage.registrar_peticion_revisar(mensaje_id, datos, previa)
            except Exception as error:
                errores += 1
                log_caso(log, correo_peticionario or mensaje_id).error(
                    "Petición repetida del peticionario: no se pudo registrar en Sheet; el correo sigue sin leer: %s",
                    error,
                )
                continue
            if previa["origen"] == "db":
                try:
                    _anotar_duplicado(previa["mensaje_id"], datos["correo"])
                except Exception as error:
                    log.warning("No se pudo anotar la petición en el caso %s: %s", previa["mensaje_id"], error)
            _enviar_a_revision_manual(
                servicio,
                mensaje_id,
                f"petición repetida por {previa['llave']} (caso {previa['mensaje_id']}, {previa['estado']}) — revisión manual",
                correo_peticionario,
            )
            continue

        mensaje_id = mensaje["id"]
        correo_para_nombre = resultado_ia.get("correo_peticionario") or resultado_ia.get("correo_rt") or remitente_email
        datos["correo"]["gmail_id"] = mensaje_id

        page = lupe.pagina()
        storage.guardar_caso(mensaje_id, datos)
        ids_ronda.add(mensaje_id)

        if datos["correo"].get("id_rt"):
            search_by = "ID RT"
            search_value = datos["correo"]["id_rt"]
        elif datos["correo"].get("numero_documento"):
            search_by = "Cédula"
            search_value = datos["correo"]["numero_documento"]
        elif datos["correo"].get("correo_peticionario"):
            search_by = "Correo"
            search_value = datos["correo"]["correo_peticionario"]
        elif datos["correo"].get("telefono"):
            search_by = "Teléfono"
            search_value = datos["correo"]["telefono"]
        else:
            search_by = None
            search_value = ""

        clog = log_caso(log, correo_para_nombre or mensaje_id)
        clog.info("Caso creado; búsqueda en Lupe por %s", search_by or "ningún dato")

        try:
            resultado_lupe = consultar_lupe(mensaje_id, page=page)
        except (DetenerFlujo, LupeSesionRequerida, LupeOcupado):
            raise
        except Exception:
            errores += 1
            clog.exception("Falló la consulta en Lupe; el correo sigue sin leer para la siguiente ronda")
            continue

        if resultado_lupe == "revision_manual":
            _enviar_a_revision_manual(
                servicio,
                mensaje["id"],
                "cuenta anonimizada en Lupe",
                correo_peticionario,
            )
            continue

        servicio.users().messages().modify(
            userId="me",
            id=mensaje["id"],
            body={"removeLabelIds": ["UNREAD"]}
        ).execute()
        contadores["completados"] += 1
        _recordar_caso(mensaje_id, duplicados_vistos)

    contadores["errores"] = errores
    contadores["revision_manual"] = (
        contadores["procesados"]
        - contadores["completados"]
        - contadores["duplicados"]
        - contadores[RETOMADO]
        - errores
    )
    resumen(log, **contadores)
    return errores


if __name__ == "__main__":
    try:
        if procesar_correos_rt():
            sys.exit(1)
    except DetenerFlujo:
        pass
    except (LupeSesionRequerida, LupeOcupado) as error:
        salir_por_lupe(error)
    except Exception as error:
        if es_falla_de_red(error):
            salir_por_red(error)
        raise

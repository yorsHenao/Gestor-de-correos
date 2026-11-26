import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from filelock import FileLock, Timeout

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
for ruta in (str(SCRIPTS), str(ROOT)):
    if ruta not in sys.path:
        sys.path.insert(0, ruta)

import storage
from agentes.agente_entes import AgenteEntes
from app import registro
from app.alertas import alertar
from autenticar import servicio_google
from config import (
    ENTES_CANDADO,
    ENTES_MAX_CORREOS,
    ENTES_MAX_FALLOS_RONDA,
    ENTES_MAX_INTENTOS,
    GMAIL_LABEL_ENTES,
    GMAIL_LABEL_REVISION_MANUAL,
)
from entes import formulario, hoja
from entes.correo import correo_agente, etiquetas_mensaje, leer_mensaje, listar_ids_entes
from entes.imagenes import completar_con_imagenes
from entes.lupe import consultar_cuenta
from flow_control import DetenerFlujo, comprobar_detener, salir_por_red
from gmail_cuerpo import bytes_parte
from lupe_navegador import SesionLupe, salir_por_lupe
from utils.exceptions import (
    ErrorInfraestructura,
    LupeOcupado,
    LupeSesionRequerida,
    es_falla_de_red,
    es_infraestructura,
)
from utils.logger import (
    log_caso,
    log_separador,
    obtener_log,
    resumir_error,
    resumen,
)

log = obtener_log("entes")

_NO_CAPTURAR = (DetenerFlujo, LupeSesionRequerida, LupeOcupado)

COMPLETADO = "completados"
REVISION = "revision_manual"
ERROR = "errores"
SIN_CORREO = "sin_correo"
OMITIDO = "omitido"
EXTRANJERO = "extranjero"
MOTIVO_ENVIANDO = "enviando"
MOTIVO_ENVIADO = "enviado"


def procesar_entes():
    bloqueo = formulario.bloqueo_envio_real()
    if bloqueo:
        log.warning("Envío real a Entes bloqueado (%s); la ronda no procesa correos", bloqueo)
        return resumen(log)
    candado = _tomar_candado()
    if candado is None:
        return resumen(log)
    try:
        return _ronda()
    finally:
        _soltar_candado(candado)


def _info_candado():
    return ENTES_CANDADO.with_name(ENTES_CANDADO.name + ".json")


def _leer_info_candado():
    try:
        return json.loads(_info_candado().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _tomar_candado():
    ENTES_CANDADO.parent.mkdir(parents=True, exist_ok=True)
    candado = FileLock(str(ENTES_CANDADO))
    try:
        candado.acquire(timeout=0)
    except Timeout:
        dueno = _leer_info_candado()
        log.warning(
            "Entes ya está corriendo en otro proceso (PID %s desde %s); esta ronda no hace nada "
            "para no enviar dos veces",
            dueno.get("pid", "?"),
            dueno.get("inicio", "?"),
        )
        return None
    previo = _leer_info_candado()
    if previo.get("pid") and previo.get("pid") != os.getpid():
        log.warning(
            "Candado de Entes recuperado: el proceso anterior (PID %s desde %s) ya no está",
            previo.get("pid"),
            previo.get("inicio", "?"),
        )
    try:
        _info_candado().write_text(
            json.dumps({"pid": os.getpid(), "inicio": datetime.now().isoformat(timespec="seconds")}),
            encoding="utf-8",
        )
    except OSError as error:
        log.warning("No se pudo anotar el dueño del candado de Entes: %s", error)
    return candado


def _soltar_candado(candado):
    if _leer_info_candado().get("pid") == os.getpid():
        _info_candado().unlink(missing_ok=True)
    candado.release()


def _ronda():
    servicio = servicio_google("gmail", "v1")
    ids = listar_ids_entes(servicio, ENTES_MAX_CORREOS)
    log.info("Cola entes: %d correo(s) sin leer", len(ids))
    contadores = {
        "procesados": 0,
        COMPLETADO: 0,
        REVISION: 0,
        ERROR: 0,
        SIN_CORREO: 0,
        EXTRANJERO: 0,
        OMITIDO: 0,
    }
    if not ids:
        return resumen(log, **contadores)

    contexto = {
        "servicio": servicio,
        "agente": AgenteEntes(),
        "correo_agente": correo_agente(servicio),
    }
    fallos_ronda = 0
    try:
        indice = hoja.indice()
    except Exception as error:
        detalle = resumir_error(error)
        log.warning(
            "No se pudo leer el Sheet de Entes; la ronda no envía nada para no duplicar y "
            "los %d correo(s) siguen sin leer: %s",
            len(ids),
            detalle,
        )
        alertar(
            "entes_infra",
            "Entes pausado: no se pudo leer el Sheet",
            f"{detalle}. Los correos se reintentarán en la siguiente ronda.",
        )
        contadores[ERROR] += 1
        return resumen(log, **contadores)
    with SesionLupe(paso="entes") as lupe, tempfile.TemporaryDirectory() as carpeta:
        contexto["lupe"] = lupe
        contexto["indice"] = indice
        for mensaje_id in ids:
            comprobar_detener("Parada solicitada entre casos de Entes.")
            log_separador(log)
            contadores["procesados"] += 1
            carpeta_caso = Path(carpeta) / mensaje_id
            carpeta_caso.mkdir(parents=True, exist_ok=True)
            try:
                resultado = _procesar_mensaje(
                    contexto, mensaje_id, carpeta_caso, indice.get(mensaje_id)
                )
            except ErrorInfraestructura as error:
                contadores[ERROR] += 1
                detalle = error.details or resumir_error(error.__cause__ or error)
                log.warning(
                    "Entes en pausa por infraestructura; los correos siguen sin leer: %s",
                    detalle,
                )
                alertar(
                    "entes_infra",
                    "Entes pausado por infraestructura",
                    f"{detalle}. Los correos se reintentarán en la siguiente ronda.",
                )
                break
            if resultado in contadores:
                contadores[resultado] += 1
            if resultado in (ERROR, REVISION):
                fallos_ronda += 1
            if fallos_ronda > ENTES_MAX_FALLOS_RONDA:
                pendientes = len(ids) - contadores["procesados"]
                log.warning(
                    "Entes en pausa por esta ronda: %d fallos; %d correo(s) quedan para la siguiente",
                    fallos_ronda,
                    pendientes,
                )
                alertar(
                    "entes_pausa",
                    "Entes pausado en esta ronda",
                    f"{fallos_ronda} fallos en la ronda. Quedan {pendientes} correo(s) sin procesar.",
                )
                break
    return resumen(log, **contadores)


def _procesar_mensaje(contexto, mensaje_id, carpeta, fila):
    clog = log_caso(log, mensaje_id)
    hueco = registro.leer_hueco(mensaje_id)
    if hueco:
        return _cerrar_hueco(contexto, mensaje_id, hueco, clog)
    if fila:
        accion = hoja.accion_fila(fila.get("estado"), fila.get("completado"))
        if accion == "cerrar":
            storage.marcar_leido(mensaje_id)
            clog.info("El Sheet ya cerró el caso; correo marcado leído")
            return COMPLETADO
        if accion == "quieto":
            clog.info("Estado «%s» en el Sheet; no se vuelve a procesar", fila.get("estado"))
            return OMITIDO

    servicio = contexto["servicio"]
    try:
        mensaje = leer_mensaje(servicio, mensaje_id, clog)
        previo_hilo = _envio_previo_del_hilo(contexto, mensaje_id, mensaje.get("thread_id"), clog)
        if previo_hilo is not None:
            return previo_hilo
        datos = contexto["agente"].extraer(**_para_agente(mensaje))
    except _NO_CAPTURAR:
        raise
    except Exception as error:
        _elevar_si_infra(error)
        clog.exception("No se pudo leer o extraer el correo; sigue sin leer")
        return _fallo(contexto, mensaje_id, {"mensaje_id": mensaje_id}, f"Extracción: {error}", clog)

    correo = str(datos.get("correo_peticionario") or "").strip()
    clog = log_caso(log, correo or mensaje_id)
    if not correo:
        registro_caso = _registro(datos, _lupe_vacio("sin_correo"), mensaje)
        if hoja.cerrar_caso(registro_caso, hoja.ESTADO_SIN_CORREO, clog):
            clog.warning("Sin correo del peticionario: queda leído para gestión manual")
            return SIN_CORREO
        return ERROR

    if datos.get("busqueda") == "orden" and not _esencial(datos):
        completar_con_imagenes(servicio, mensaje, datos, clog)

    lupe = _resolver_busqueda(contexto["lupe"], datos, clog)
    registro_caso = _registro(datos, lupe, mensaje)
    if lupe.get("rama") == "error":
        return _fallo(contexto, mensaje_id, registro_caso, f"Lupe: {lupe.get('detalle')}", clog)
    if lupe.get("rama") == "extranjero":
        # Salvaguarda: el clasificador ya los manda a manual; si alguno llega, no se envía.
        _a_revision(
            contexto, mensaje_id, registro_caso, "Teléfono de otro país: no se gestiona en Entes", clog
        )
        return EXTRANJERO

    campos = formulario.armar_formulario(
        datos, lupe, mensaje.get("pdfs") or [], contexto["correo_agente"]
    )
    if lupe.get("rama") == "sin_info":
        clog.info("Sin información de la cuenta: formulario con ID Orden e ID Usuario en 0")
        registro_caso["id_usuario"] = "0"
    else:
        registro_caso["id_usuario"] = lupe.get("id_usuario") or campos.get("id_usuario") or "0"

    playwright = contexto["lupe"].playwright()
    try:
        elegidos, omitidos = formulario.preparar_anexos(
            playwright,
            mensaje,
            datos,
            carpeta,
            lambda parte: bytes_parte(servicio, mensaje_id, parte),
        )
    except Exception as error:
        _elevar_si_infra(error)
        clog.exception("No se pudieron preparar los anexos")
        return _fallo(contexto, mensaje_id, registro_caso, f"Anexos: {error}", clog)
    campos["archivos"] = elegidos
    campos["archivos_omitidos"] = omitidos
    if omitidos:
        clog.warning("Anexos omitidos: %s", ", ".join(o["nombre"] for o in omitidos))

    clog.info(
        "Formulario: rama %s, orden %s, usuario %s, causal %s, %d anexo(s)",
        lupe.get("rama"),
        campos["id_orden"],
        campos["id_usuario"],
        registro_caso["causal"],
        len(elegidos),
    )
    previo = _verificar_antes_de_enviar(contexto, mensaje_id, registro_caso, clog)
    if previo is not None:
        return previo
    registro.guardar_hueco(mensaje_id, registro_caso, MOTIVO_ENVIANDO)
    try:
        envio = _enviar_con_reintento(playwright, campos, clog)
    except ErrorInfraestructura:
        registro.borrar_hueco(mensaje_id)
        raise
    if envio["estado"] == formulario.ENVIO_OK:
        radicado = envio.get("radicado") or ""
        clog.info(
            "Formulario aceptado por Entes: gmail_id %s, radicado %s",
            mensaje_id,
            radicado or "sin número en la respuesta",
        )
        try:
            registro.guardar_envio_entes(
                mensaje_id,
                registro_caso.get("correo"),
                radicado,
                envio.get("detalle"),
                thread_id=mensaje.get("thread_id") or "",
            )
        except Exception as error:
            clog.error("No se pudo anotar el envío en runs.db: %s", error)
        registro.guardar_hueco(mensaje_id, registro_caso, MOTIVO_ENVIADO)
        return _cerrar_enviado(mensaje_id, registro_caso, clog)
    if envio["estado"] == formulario.ENVIO_BLOQUEADO:
        registro.borrar_hueco(mensaje_id)
        clog.warning("%s; el correo sigue sin leer", envio["detalle"])
        return OMITIDO
    if envio["estado"] == formulario.ENVIO_INCIERTO:
        return _a_revision(
            contexto,
            mensaje_id,
            registro_caso,
            f"Envío incierto, no se reintenta para no duplicar: {envio['detalle']}",
            clog,
        )
    registro.borrar_hueco(mensaje_id)
    return _fallo(contexto, mensaje_id, registro_caso, envio["detalle"], clog)


def _envio_previo_del_hilo(contexto, mensaje_id, thread_id, clog):
    """Un hilo es un caso: si otro correo del hilo ya generó el formulario, este no se envía."""
    previo = registro.envio_entes_del_hilo(thread_id, mensaje_id)
    if not previo:
        return None
    try:
        storage.cambiar_etiquetas(
            mensaje_id,
            agregar=[GMAIL_LABEL_REVISION_MANUAL],
            quitar=[GMAIL_LABEL_ENTES],
            servicio=contexto["servicio"],
        )
    except Exception as error:
        clog.error("No se pudo poner la etiqueta Revisión manual: %s", error)
    clog.warning(
        "Omitido: el hilo %s ya tiene formulario de Entes (gmail_id %s, %s); gmail_id %s no se envía "
        "y queda en revisión manual, sin leer",
        thread_id,
        previo.get("mensaje_id"),
        previo.get("enviado_en"),
        mensaje_id,
    )
    return OMITIDO


def _verificar_antes_de_enviar(contexto, mensaje_id, registro_caso, clog):
    try:
        etiquetas = etiquetas_mensaje(contexto["servicio"], mensaje_id)
        fila = hoja.fila_actual(mensaje_id)
        envio_previo = registro.leer_envio_entes(mensaje_id)
    except _NO_CAPTURAR:
        raise
    except Exception as error:
        _elevar_si_infra(error)
        detalle = resumir_error(error)
        clog.warning("No se pudo verificar Gmail/Sheet justo antes de enviar; no se envía: %s", detalle)
        return _fallo(contexto, mensaje_id, registro_caso, f"Verificación previa: {detalle}", clog)
    if "UNREAD" not in etiquetas or GMAIL_LABEL_ENTES not in etiquetas:
        clog.warning(
            "El correo ya no está sin leer en la cola de Entes (gmail_id %s); no se envía",
            mensaje_id,
        )
        return OMITIDO
    if fila:
        accion = hoja.accion_fila(fila.get("estado"), fila.get("completado"))
        if accion == "cerrar":
            clog.warning(
                "El Sheet ya marca el gmail_id %s como enviado/cerrado; no se reenvía", mensaje_id
            )
            try:
                storage.marcar_leido(mensaje_id)
            except Exception as error:
                clog.error("No se pudo marcar leído; sigue sin leer: %s", error)
                return OMITIDO
            return COMPLETADO
        if accion == "quieto":
            clog.warning(
                "Estado «%s» en el Sheet justo antes de enviar; no se envía", fila.get("estado")
            )
            return OMITIDO
    if envio_previo:
        return _a_revision(
            contexto,
            mensaje_id,
            registro_caso,
            f"Ya enviado a Entes el {envio_previo.get('enviado_en')} según runs.db; "
            "el correo volvió a la cola y no se reenvía",
            clog,
        )
    return None


def _enviar_con_reintento(playwright, campos, clog):
    """Un reintento inmediato solo si el fallo fue antes de enviar o el formulario lo rechazó."""
    envio = formulario.enviar_formulario(playwright, campos)
    if envio["estado"] == formulario.ENVIO_FALLO:
        _elevar_si_infra(envio["detalle"])
        clog.warning("Formulario falló (%s); reintento inmediato", envio["detalle"])
        envio = formulario.enviar_formulario(playwright, campos)
        if envio["estado"] == formulario.ENVIO_FALLO:
            _elevar_si_infra(envio["detalle"])
    return envio


def _cerrar_hueco(contexto, mensaje_id, hueco, clog):
    registro_caso = {
        "peticionario": hueco.get("peticionario") or "",
        "correo": hueco.get("correo") or "",
        "id_usuario": hueco.get("id_usuario") or "0",
        "fecha_peticion": hueco.get("fecha_peticion") or "",
        "causal": hueco.get("causal") or "Otro",
        "mensaje_id": mensaje_id,
    }
    motivo = hueco.get("motivo") or ""
    if motivo == MOTIVO_ENVIANDO:
        clog.warning("Envío a Entes interrumpido en una ronda anterior: no se reenvía")
        return _a_revision(
            contexto,
            mensaje_id,
            registro_caso,
            "Envío interrumpido: no se sabe si el formulario llegó a Entes; revisar antes de reenviar",
            clog,
        )
    if motivo != MOTIVO_ENVIADO:
        # Motivo desconocido: no se cierra como enviado ni se crea correo o formulario.
        clog.warning("Hueco con motivo desconocido %s: se borra y el caso va a revisión manual", motivo)
        return _a_revision(
            contexto, mensaje_id, registro_caso, f"Hueco con motivo desconocido ({motivo})", clog
        )
    if _cerrar_enviado(mensaje_id, registro_caso, clog) == COMPLETADO:
        return COMPLETADO
    return ERROR


def _cerrar_enviado(mensaje_id, registro_caso, clog):
    if hoja.cerrar_caso(registro_caso, hoja.ESTADO_ENVIADO_ENTES, clog):
        registro.borrar_hueco(mensaje_id)
        clog.info(
            "Formulario enviado a Entes (gmail_id %s); estado actualizado y correo leído", mensaje_id
        )
        return COMPLETADO
    clog.warning("Formulario enviado, pero falta cerrar el caso; se intentará en la próxima ronda")
    return ERROR


def _fallo(contexto, mensaje_id, registro_caso, detalle, clog):
    fila = (contexto.get("indice") or {}).get(mensaje_id) or {}
    intentos = hoja.numero_reintento(fila.get("estado")) + 1
    if intentos >= ENTES_MAX_INTENTOS:
        return _a_revision(
            contexto, mensaje_id, registro_caso, f"{intentos} intentos fallidos. Último: {detalle}", clog
        )
    if registro_caso.get("mensaje_id"):
        hoja.anotar_estado(registro_caso, hoja.estado_reintento(intentos), clog)
        indice = contexto.setdefault("indice", {})
        fila = dict(indice.get(mensaje_id) or {})
        fila["estado"] = hoja.estado_reintento(intentos)
        indice[mensaje_id] = fila
    clog.warning(
        "Fallo (intento %d de %d), sigue sin leer para la próxima ronda: %s",
        intentos,
        ENTES_MAX_INTENTOS,
        detalle,
    )
    return ERROR


def _a_revision(contexto, mensaje_id, registro_caso, motivo, clog):
    try:
        storage.cambiar_etiquetas(
            mensaje_id,
            agregar=[GMAIL_LABEL_REVISION_MANUAL],
            quitar=[GMAIL_LABEL_ENTES],
            servicio=contexto["servicio"],
        )
    except Exception as error:
        clog.error("No se pudo poner la etiqueta Revisión manual: %s", error)
    if registro_caso.get("correo"):
        hoja.anotar_estado(registro_caso, hoja.ESTADO_REVISION, clog)
    registro.borrar_hueco(mensaje_id)
    clog.warning("A revisión manual (sigue sin leer): %s", motivo)
    alertar(
        "entes_revision",
        "Caso de Entes a revisión manual",
        f"{registro_caso.get('correo') or mensaje_id}: {motivo}",
    )
    return REVISION


def _para_agente(mensaje):
    return {
        "asunto": mensaje["asunto"],
        "cuerpo": mensaje["cuerpo"],
        "remitente": mensaje["remitente"],
        "fecha_correo": mensaje["fecha_llegada_correo"],
        "adjuntos": mensaje["adjuntos"],
        "texto_pdf": mensaje.get("texto_pdf", ""),
    }


def _registro(datos, lupe, mensaje):
    return {
        "peticionario": datos.get("nombre_peticionario") or "",
        "correo": datos.get("correo_peticionario") or "",
        "id_usuario": (lupe or {}).get("id_usuario") or "0",
        "fecha_peticion": datos.get("fecha_llegada_correo") or "",
        "causal": datos.get("causal") or "Otro",
        "mensaje_id": mensaje["id"],
    }


def _esencial(datos):
    if str(datos.get("id_orden_en_peticion") or "").strip():
        return True
    return bool(
        str(datos.get("fecha_orden") or "").strip()
        and str(datos.get("nombre_comercio") or "").strip()
    )


def _resolver_busqueda(lupe, datos, clog):
    busqueda = datos.get("busqueda") or "cuenta"
    if busqueda == "ninguna":
        clog.info("Sin búsqueda en Lupe: dice no tener cuenta")
        return _lupe_vacio("no_usuario")
    if datos.get("telefono_extranjero"):
        clog.info("Teléfono extranjero: va a revisión manual")
        return _lupe_vacio("extranjero")
    def consultar():
        resultado = consultar_cuenta(
            lupe.pagina(),
            correo=datos.get("correo_peticionario") or "",
            telefono=datos.get("telefono") or "",
            id_orden=datos.get("id_orden_en_peticion") or "",
            nombre_comercio=datos.get("nombre_comercio") or "",
            fecha_orden=datos.get("fecha_orden") or "",
            nombre_peticionario=datos.get("nombre_peticionario") or "",
            abrir_ordenes=busqueda == "orden",
            caso_log=clog,
        )
        if busqueda == "orden" and resultado.get("rama") == "sin_cuenta":
            resultado["rama"] = "sin_info"
        return resultado

    try:
        return consultar()
    except _NO_CAPTURAR:
        raise
    except Exception as error:
        if _es_navegador_cerrado(error):
            clog.warning("Lupe: el navegador se cerró; reabierto y reintentando")
            try:
                lupe.reabrir()
                return consultar()
            except _NO_CAPTURAR:
                raise
            except Exception as segundo_error:
                _elevar_si_infra(segundo_error)
                clog.error("Error buscando en Lupe", exc_info=True)
                return {**_lupe_vacio("error"), "detalle": resumir_error(segundo_error)}
        _elevar_si_infra(error)
        clog.exception("Error buscando en Lupe")
        return {**_lupe_vacio("error"), "detalle": str(error)}


def _es_navegador_cerrado(error):
    texto = str(error).lower()
    return type(error).__name__ == "TargetClosedError" or (
        "target page, context or browser has been closed" in texto
    )


def _elevar_si_infra(error):
    if es_infraestructura(error):
        raise ErrorInfraestructura(details=resumir_error(error)) from (
            error if isinstance(error, BaseException) else None
        )


def _lupe_vacio(rama):
    return {"id_orden": "0", "id_usuario": "0", "valor_orden": "0", "rama": rama}


if __name__ == "__main__":
    try:
        procesar_entes()
    except (LupeSesionRequerida, LupeOcupado) as error:
        salir_por_lupe(error)
    except DetenerFlujo as error:
        log.warning("Paso detenido: %s", error)
        sys.exit(0)
    except Exception as error:
        if es_falla_de_red(error):
            salir_por_red(error)
        raise

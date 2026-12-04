#!/usr/bin/env python3
"""
Instalación:
    pip install playwright ddddocr
    python -m playwright install chromium

Uso:
    python ejemplo_final.py --tipo cedula --numero 1709687857 --fecha 20/01/2023 --correo tu@correo.com
    python ejemplo_final.py --tipo ruc --numero 1791435060001
    python ejemplo_final.py --tipo pasaporte --numero AB123456 --salida certificado.pdf

Códigos de salida:
    0    PDF guardado
    1    el sitio rechazó los datos (reintentar no sirve)
    2    argumentos no válidos
    3    fallaron todos los intentos
    130  cancelado con Ctrl+C
"""
from __future__ import annotations

import argparse
import functools
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from playwright.sync_api import Download, Page, sync_playwright
from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout
from playwright_recaptcha import recaptchav2
from playwright_recaptcha.errors import (
    RecaptchaNotFoundError,
    RecaptchaRateLimitError,
    RecaptchaSolveError,
)

log = logging.getLogger("sitio estudio pruebas")

# --- Sitio web ---
# --- Pagina certificados pdf de prueba para fines de estudio
URL = "https://sitio-estudio-pruebas.com"

# IDs de JSF: llevan ":", que en CSS es un pseudoselector; por eso se usan con sel().
F = "frmConsulta:frmUsuario:"
ID_TIPO = F + "tipoIden:socc"
ID_NUMERO = F + "nIden:itcc"
ID_CALENDARIO = F + "fCed"              # componente RichFaces Calendar
ID_FECHA_INPUT = F + "fCedInputDate"    # de solo lectura: se rellena con JS_FIJAR_FECHA
ID_CORREO = F + "nCorreo:itcc"
ID_CODIGO = F + "cap:itcc"
ID_DECLARACION = F + "cond:itcc"
ID_BOTON = F + "btnGuardar"
ID_ENLACE_PDF = F + "hLinkPdf"          # lo añade el servidor cuando el PDF está listo
ID_POPUP = F + "popup_container"        # respuesta alternativa: aviso "Estimado usuario"
ID_POPUP_IMPRIMIR = F + "hLinkInhaPdf"

SEL_IMG_CAPTCHA = "img.C_captcha"       # código de 4 dígitos (no es el reCAPTCHA)
SEL_AVISO_CERRAR = "#cerrar"            # aviso inicial
SEL_AVISO_FONDO = "#fndLB"
SEL_MENSAJES = "#frmConsulta .rf-msg, #frmConsulta .rf-msgs"


@dataclass(frozen=True)
class TipoId:
    valor: str      # value del <option>; más estable que el texto, que lleva tilde
    etiqueta: str   # solo para los mensajes del script


TIPOS = {
    "cedula": TipoId("C", "Cédula"),
    "ruc": TipoId("R", "RUC"),
    "pasaporte": TipoId("P", "Pasaporte"),
}

# --- Ajustes ---

CORREO_POR_DEFECTO = "mail@mail.com"
CARPETA_SALIDA = Path(__file__).resolve().parent / "certificados"  # junto al script
TIMEOUT_MS = 30_000
MAX_INTENTOS = 3             # intentos completos; cada uno pide resolver el reCAPTCHA
MAX_LECTURAS_OCR = 5         # recargas por lectura fallida del OCR; no piden reCAPTCHA
CONFIANZA_MIN_OCR = 0.90     # las lecturas correctas observadas rondan 0.97-0.99
ESPERA_RECAPTCHA_S = 180
ESPERA_PDF_S = 60

PATRON_CODIGO = re.compile(r"\d{4}")
# El código solo lleva dígitos: corrige letras que el OCR confunde con ellos
CORRECCIONES_OCR = str.maketrans({"o": "0", "O": "0", "D": "0", "l": "1", "I": "1", "i": "1",
                                  "|": "1", "z": "2", "Z": "2", "s": "5", "S": "5",
                                  "b": "6", "G": "6", "g": "9", "q": "9", "B": "8"})
# Mensajes del sitio que indican un captcha mal resuelto (se puede reintentar)
PATRON_ERROR_CAPTCHA = re.compile(r"captcha|c[óo]digo|verificaci[óo]n", re.IGNORECASE)

# --- JavaScript ---

# Cuenta los AJAX de JSF en curso. 'success' se emite después de aplicar la respuesta
# al DOM, así que con el contador en 0 la página ya está actualizada.
# No sirve wait_for_load_state("networkidle"): si la página ya estuvo en reposo,
# regresa al instante sin esperar el AJAX nuevo (por eso se vaciaba el campo del RUC).
JS_INSTALAR_CONTADOR_AJAX = """
() => {
  if (window.__ajaxHook) return;
  window.__ajaxPend = 0;
  const fin = () => { window.__ajaxPend = Math.max(0, window.__ajaxPend - 1); };
  jsf.ajax.addOnEvent(e => { if (e.status === 'begin') window.__ajaxPend++; else if (e.status === 'success') fin(); });
  jsf.ajax.addOnError(fin);
  window.__ajaxHook = true;
}
"""
# Tras una navegación completa __ajaxPend no existe, y eso también cuenta como "sin AJAX".
JS_SIN_AJAX_PENDIENTE = "() => !(window.__ajaxPend > 0)"
JS_HABILITADO = "id => { const e = document.getElementById(id); return !!e && !e.disabled; }"
JS_IMAGEN_CARGADA = "s => { const i = document.querySelector(s); return !!i && i.complete && i.naturalWidth > 0; }"
# Google escribe el token en este textarea oculto cuando el reCAPTCHA se resuelve
JS_TOKEN_RECAPTCHA = "() => document.getElementById('g-recaptcha-response')?.value || ''"
# El input del calendario es de solo lectura: se usa la API del componente. Meses 0-11 en JS.
JS_FIJAR_FECHA = """
([idCal, idInput, a, m, d]) => {
  RichFaces.$(idCal).setValue(new Date(a, m - 1, d));
  return document.getElementById(idInput).value;
}
"""

# --- Errores ---


class ErrorReintentable(Exception):
    """Fallo pasajero: se repite el intento completo."""


class ErrorOcr(ErrorReintentable):
    """Lectura del código fallida: basta con recargar, aún no se pidió el reCAPTCHA."""


class DatosRechazados(Exception):
    """El sitio rechazó los datos: reintentar no sirve."""


class IntentosAgotados(Exception):
    pass


# --- Datos de entrada ---


@dataclass(frozen=True)
class Solicitud:
    tipo: str               # clave de TIPOS
    numero: str             # ya normalizado (ver normalizar_numero)
    fecha: date | None      # fecha de expedición; obligatoria solo para cédula
    correo: str
    salida: Path

    @property
    def etiqueta(self) -> str:
        return TIPOS[self.tipo].etiqueta


def normalizar_numero(tipo: str, valor: str) -> str:
    """Quita separadores. El pasaporte admite letras; cédula y RUC, solo dígitos."""
    if tipo == "pasaporte":
        return re.sub(r"[^A-Za-z0-9]", "", valor).upper()
    return re.sub(r"\D", "", valor)


def _provincia_valida(numero: str) -> bool:
    provincia = int(numero[:2])
    return 1 <= provincia <= 24 or provincia == 30  # 30 = ecuatorianos registrados en el exterior


def cedula_valida(cedula: str) -> bool:
    """Cédula ecuatoriana: provincia, tercer dígito < 6 y dígito verificador (módulo 10)."""
    if not re.fullmatch(r"\d{10}", cedula) or not _provincia_valida(cedula) or int(cedula[2]) >= 6:
        return False
    # Módulo 10: coeficientes 2,1,2,1... sobre los 9 primeros dígitos; si un producto
    # pasa de 9 se le resta 9. El verificador completa la suma hasta la siguiente decena.
    suma = 0
    for i, digito in enumerate(cedula[:9]):
        producto = int(digito) * (2 if i % 2 == 0 else 1)
        suma += producto - 9 if producto > 9 else producto
    return (10 - suma % 10) % 10 == int(cedula[9])


def ruc_valido(ruc: str) -> bool:
    """Validación estructural del RUC (13 dígitos, no termina en 000).

    Tercer dígito 0-5 (persona natural): los 10 primeros deben ser una cédula válida.
    Tercer dígito 6 o 9 (pública o sociedad): no se comprueba el verificador porque
    hay RUC vigentes que no lo cumplen; ahí decide el sitio.
    """
    if not re.fullmatch(r"\d{13}", ruc) or ruc.endswith("000") or not _provincia_valida(ruc):
        return False
    tercero = int(ruc[2])
    return cedula_valida(ruc[:10]) if tercero < 6 else tercero in (6, 9)


def error_de_formato(tipo: str, numero: str) -> str | None:
    """Devuelve el motivo del error o None. Se comprueba siempre, incluso con --no-validar."""
    formato = {"cedula": (r"\d{10}", "La cédula debe tener 10 dígitos."),
               "ruc": (r"\d{13}", "El RUC debe tener 13 dígitos."),
               "pasaporte": (r"[A-Z0-9]+", "El número de pasaporte no puede estar vacío.")}
    patron, mensaje = formato[tipo]
    return None if re.fullmatch(patron, numero) else mensaje


def error_de_verificacion(tipo: str, numero: str) -> str | None:
    """Devuelve el motivo del error o None.

    Existe porque el sitio no valida el número al escribirlo: el error llegaría
    después de que la persona resolviera el reCAPTCHA.
    """
    if tipo == "cedula" and not cedula_valida(numero):
        return "La cédula no es válida (provincia o dígito verificador incorrecto)."
    if tipo == "ruc" and not ruc_valido(numero):
        return "El RUC no es válido (provincia, tercer dígito o establecimiento incorrecto)."
    return None


def leer_solicitud(argv: list[str] | None = None) -> Solicitud:
    """Lee y valida los argumentos. ap.error() muestra el motivo y sale con código 2."""
    ap = argparse.ArgumentParser(description="Alerta de inicio.")
    ap.add_argument("--tipo", choices=list(TIPOS), default="cedula",
                    help="Tipo de identificación (por defecto: cedula)")
    ap.add_argument("--numero", "--cedula", dest="numero", required=True,
                    help="Número de cédula (10 dígitos), RUC (13 dígitos) o pasaporte")
    ap.add_argument("--fecha", help="Fecha de expedición dd/mm/aaaa (obligatoria solo para cédula)")
    ap.add_argument("--correo", default=CORREO_POR_DEFECTO,
                    help=f"Correo del formulario (por defecto: {CORREO_POR_DEFECTO})")
    ap.add_argument("--salida", help="Ruta del PDF (por defecto: certificados/"
                                     "certificado_<tipo>_<numero>-<AAAAMMDD_HHMMSS>.pdf junto al script)")
    ap.add_argument("--no-validar", action="store_true",
                    help="No comprobar el dígito verificador de cédula/RUC (solo el formato)")
    args = ap.parse_args(argv)

    numero = normalizar_numero(args.tipo, args.numero)
    if motivo := error_de_formato(args.tipo, numero):
        ap.error(motivo)
    if not args.no_validar and (motivo := error_de_verificacion(args.tipo, numero)):
        ap.error(motivo + " Si estás seguro de que es correcto, usa --no-validar.")

    fecha = None
    if args.fecha:
        try:
            fecha = datetime.strptime(args.fecha, "%d/%m/%Y").date()
        except ValueError:
            ap.error("La fecha debe tener el formato dd/mm/aaaa.")
        if fecha > date.today():
            ap.error("La fecha de expedición no puede ser futura.")
    elif args.tipo == "cedula":
        ap.error("Para cédula debes indicar --fecha (fecha de expedición, dd/mm/aaaa).")

    if args.correo and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", args.correo):
        ap.error("El correo no parece válido.")

    if args.salida:
        salida = Path(args.salida)
    else:
        marca = datetime.now().strftime("%Y%m%d_%H%M%S")  # sin ":", que Windows no admite
        salida = CARPETA_SALIDA / f"certificado_{args.tipo}_{numero}-{marca}.pdf"
    return Solicitud(args.tipo, numero, fecha, args.correo, salida)


# --- OCR ---


@functools.cache
def motor_ocr():
    """Crea el lector una sola vez: cargar el modelo tarda unos segundos."""
    import ddddocr  # import diferido: solo se carga si se llega al OCR
    try:
        return ddddocr.DdddOcr(show_ad=False)
    except TypeError:  # versiones antiguas sin el parámetro show_ad
        return ddddocr.DdddOcr()


def reconocer(png: bytes) -> tuple[str, float | None]:
    """Devuelve (texto, confianza 0-1); confianza None si la versión de ddddocr no la da."""
    ocr = motor_ocr()
    try:
        r = ocr.classification(png, probability=True)
        if isinstance(r, dict) and "text" in r and "confidence" in r:  # ddddocr >= 1.6
            return r["text"], float(r["confidence"])
    except TypeError:
        pass
    return ocr.classification(png), None


# --- Página ---


def sel(id_: str) -> str:
    return f"[id='{id_}']"


def con_ajax(page: Page, accion, timeout_ms: int = TIMEOUT_MS) -> None:
    """Ejecuta una acción que dispara un AJAX de JSF y espera a que se aplique su respuesta.

    `accion` es un callable (p. ej. una lambda) para poder empezar a escuchar la
    respuesta antes de ejecutarla. Úsala en toda acción sobre un campo con
    onchange="RichFaces.ajax(...)".
    """
    with page.expect_response(lambda r: r.request.method == "POST" and "registro.jsf" in r.url,
                              timeout=timeout_ms):
        accion()
    page.wait_for_function(JS_SIN_AJAX_PENDIENTE, timeout=timeout_ms)


def mensajes_pagina(page: Page) -> str:
    """Mensajes que JSF muestra junto a los campos, sin vacíos ni duplicados."""
    textos = [re.sub(r"\s+", " ", t).strip() for t in page.locator(SEL_MENSAJES).all_inner_texts()]
    return " | ".join(dict.fromkeys(t for t in textos if t))


def cerrar_aviso_inicial(page: Page) -> None:
    """Cierra el aviso inicial si aparece; su fondo bloquea los clics en el formulario."""
    cerrar = page.locator(SEL_AVISO_CERRAR).first
    try:
        cerrar.wait_for(state="visible", timeout=5_000)
    except PWTimeout:
        return
    cerrar.click()
    try:
        page.locator(SEL_AVISO_FONDO).wait_for(state="hidden", timeout=5_000)
    except PWTimeout:
        pass


def abrir_formulario(page: Page) -> None:
    page.goto(URL, wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")  # aquí sí sirve: es una carga completa
    page.evaluate(JS_INSTALAR_CONTADOR_AJAX)
    cerrar_aviso_inicial(page)


def elegir_tipo(page: Page, sol: Solicitud) -> None:
    # Este AJAX redibuja el campo del número: si se escribe antes de que termine, se vacía.
    con_ajax(page, lambda: page.select_option(sel(ID_TIPO), value=TIPOS[sol.tipo].valor))
    if sol.tipo == "cedula":  # con cédula, el AJAX habilita el calendario
        page.wait_for_function(JS_HABILITADO, arg=ID_FECHA_INPUT)


def escribir_numero(page: Page, numero: str) -> None:
    campo = page.locator(sel(ID_NUMERO))
    campo.fill(numero)
    con_ajax(page, lambda: campo.press("Tab"))  # fill() no dispara 'change'; salir del campo sí
    if campo.input_value() != numero:
        raise ErrorReintentable("El campo de número se reinició tras el AJAX")


def fijar_fecha(page: Page, sol: Solicitud) -> None:
    """Con RUC/Pasaporte el calendario suele estar deshabilitado y la fecha se ignora."""
    if sol.fecha is None:
        return
    if not page.evaluate(JS_HABILITADO, ID_FECHA_INPUT):
        if sol.tipo == "cedula":
            raise ErrorReintentable("El calendario de fecha no está habilitado")
        log.warning("Con %s el calendario está deshabilitado; se ignora --fecha.", sol.etiqueta)
        return
    esperado =sol.fecha.strftime("%d/%m/%Y")
    puesto = page.evaluate(JS_FIJAR_FECHA, [ID_CALENDARIO, ID_FECHA_INPUT,
                                            sol.fecha.year, sol.fecha.month, sol.fecha.day])
    if puesto != esperado:
        raise ErrorReintentable(f"No se pudo fijar la fecha (quedó {puesto!r})")


def escribir_correo(page: Page, correo: str) -> None:
    if not correo:
        return
    page.fill(sel(ID_CORREO), correo)
    con_ajax(page, lambda: page.press(sel(ID_CORREO), "Tab"))  # igual que el número


def leer_codigo_imagen(page: Page) -> str:
    """Lee el código con OCR a partir de una captura del elemento.

    Se captura en vez de descargar el src porque pedir la imagen otra vez haría
    que el servidor generara un código nuevo.
    """
    img = page.locator(SEL_IMG_CAPTCHA).first
    img.wait_for(state="visible")
    page.wait_for_function(JS_IMAGEN_CARGADA, arg=SEL_IMG_CAPTCHA)
    texto, confianza = reconocer(img.screenshot())
    codigo = re.sub(r"\s+", "", texto).translate(CORRECCIONES_OCR)
    if not PATRON_CODIGO.fullmatch(codigo):
        raise ErrorOcr(f"El OCR no leyó 4 dígitos ({texto!r})")
    if confianza is not None and confianza < CONFIANZA_MIN_OCR:
        raise ErrorOcr(f"Lectura dudosa del código: {codigo} (confianza {confianza:.2f})")
    return codigo


def llenar_formulario(page: Page, sol: Solicitud) -> str:
    """Rellena todo menos el reCAPTCHA. Devuelve el código leído por OCR."""
    elegir_tipo(page, sol)
    escribir_numero(page, sol.numero)
    fijar_fecha(page, sol)
    escribir_correo(page, sol.correo)
    codigo = leer_codigo_imagen(page)  # al final, cuando ningún AJAX puede cambiar la imagen
    page.fill(sel(ID_CODIGO), codigo)
    page.check(sel(ID_DECLARACION))
    return codigo


def preparar_formulario(page: Page, sol: Solicitud) -> None:
    """Abre y rellena el formulario; si el OCR falla, recarga sin gastar un intento."""
    for lectura in range(1, MAX_LECTURAS_OCR + 1):
        abrir_formulario(page)
        try:
            codigo = llenar_formulario(page, sol)
        except ErrorOcr as e:
            log.warning("%s; recargando (%d/%d)", e, lectura, MAX_LECTURAS_OCR)
            continue
        log.info("Formulario listo: %s %s, código OCR %s", sol.etiqueta, sol.numero, codigo)
        return
    raise ErrorReintentable(f"El OCR no leyó el código en {MAX_LECTURAS_OCR} recargas")


def esperar_recaptcha(page: Page) -> None:
    """No toca el reCAPTCHA: espera a que una persona lo resuelva en la ventana."""
    page.bring_to_front()
    log.info(">>> Resuelve el reCAPTCHA en la ventana del navegador (tienes %d s)...", ESPERA_RECAPTCHA_S)
    try:
        print("Resolviendo reCAPTCHA v2 (reto de audio)...")
        with recaptchav2.SyncSolver(page, attempts=5) as solver:
            token = solver.solve_recaptcha(wait=True, wait_timeout=30)
        print(f"Token v2 (primeros 60 caracteres): {token[:60]}...")
        page.wait_for_function(JS_TOKEN_RECAPTCHA, timeout=ESPERA_RECAPTCHA_S * 1000, polling=1000)
    except PWTimeout:
        raise ErrorReintentable("Tiempo agotado esperando el reCAPTCHA") from None
    log.info("reCAPTCHA completado.")


def _es_error_de_navegacion(e: PWError) -> bool:
    """Errores esperables si la página se recarga mientras se la consulta."""
    texto = str(e)
    return "context was destroyed" in texto or "navigat" in texto


def enviar_y_descargar(page: Page, descargas: list[Download]) -> Download:
    """Pulsa Guardar y devuelve la descarga del PDF.

    Tras el AJAX de Guardar, el servidor responde con una de estas cosas:
      a) el enlace hLinkPdf: normalmente el propio sitio lo pulsa y empieza la descarga;
      b) el aviso "Estimado usuario", cuyo botón Imprimir descarga el PDF;
      c) mensajes de error junto a los campos.
    `descargas` la llena el listener page.on("download") de obtener_pdf_estudios().
    """
    descargas.clear()
    con_ajax(page, lambda: page.click(sel(ID_BOTON)), timeout_ms=ESPERA_PDF_S * 1000)
    log.info("Enviado; esperando el PDF...")
    enlace_pulsado = imprimir_pulsado = False
    limite = time.monotonic() + ESPERA_PDF_S
    while time.monotonic() < limite:
        if descargas:
            return descargas[-1]
        try:
            enlace = page.locator(sel(ID_ENLACE_PDF))
            popup = page.locator(sel(ID_POPUP))
            if enlace.count():
                if not enlace_pulsado:
                    page.wait_for_timeout(3_000)  # normalmente el sitio lo pulsa solo
                    if not descargas:
                        enlace.first.click()
                    enlace_pulsado = True
            elif popup.count() and popup.first.is_visible():
                if not imprimir_pulsado:
                    page.locator(sel(ID_POPUP_IMPRIMIR)).first.click()
                    imprimir_pulsado = True
            elif not (enlace_pulsado or imprimir_pulsado) and (msg := mensajes_pagina(page)):
                if PATRON_ERROR_CAPTCHA.search(msg):
                    raise ErrorReintentable(f"El sitio rechazó un captcha: {msg}")
                raise DatosRechazados(msg)
        except PWError as e:
            if not _es_error_de_navegacion(e):
                raise
        page.wait_for_timeout(500)  # no time.sleep: bloquearía los eventos, como 'download'
    if descargas:
        return descargas[-1]
    raise ErrorReintentable("No llegó el PDF")


def guardar_pdf(descarga: Download, destino: Path) -> None:
    """Guarda y comprueba la firma %PDF: el sitio podría devolver una página de error."""
    destino.parent.mkdir(parents=True, exist_ok=True)
    descarga.save_as(destino)
    if not destino.read_bytes().startswith(b"%PDF"):
        invalido = destino.replace(destino.with_suffix(".invalido"))
        raise ErrorReintentable(f"Lo descargado no es un PDF (guardado en {invalido})")


def guardar_captura(page: Page, nombre: str) -> None:
    try:
        page.screenshot(path=nombre, full_page=True)
        log.info("Captura del error: %s", nombre)
    except PWError:
        pass  # la captura es solo una ayuda; no debe tapar el error original


def _primera_linea(e: BaseException | None) -> str:
    return (str(e).splitlines() or [type(e).__name__])[0]


# --- Flujo principal ---


def obtener_pdf_estudios(sol: Solicitud) -> Path:
    """Flujo completo con reintentos. Devuelve la ruta absoluta del PDF.

    Lanza DatosRechazados o IntentosAgotados. Se puede importar y llamar desde otro
    script con una Solicitud construida a mano (sin la validación de leer_solicitud).
    """
    descargas: list[Download] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)  # visible: el reCAPTCHA lo resuelve una persona
        try:
            context = browser.new_context(accept_downloads=True, locale="es-EC",
                                          viewport={"width": 1366, "height": 900})
            page = context.new_page()
            page.set_default_timeout(TIMEOUT_MS)
            # Registra toda descarga de la página. Debe ser una lambda: Playwright guarda un
            # atributo en el handler y un método nativo como list.append no lo admite.
            page.on("download", lambda d: descargas.append(d))

            ultimo_error = None
            for intento in range(1, MAX_INTENTOS + 1):
                log.info("Intento %d/%d: cargando el formulario...", intento, MAX_INTENTOS)
                try:
                    preparar_formulario(page, sol)
                    esperar_recaptcha(page)  # justo antes de enviar: el token caduca a los 2 min
                    descarga = enviar_y_descargar(page, descargas)
                    guardar_pdf(descarga, sol.salida)
                    return sol.salida.resolve()
                except (ErrorReintentable, PWError) as e:  # PWTimeout es un PWError
                    ultimo_error = e
                    log.error("Intento %d falló: %s", intento, _primera_linea(e))
                    guardar_captura(page, f"error_intento{intento}.png")
            raise IntentosAgotados(f"Fallaron los {MAX_INTENTOS} intentos. Último error: "
                                   f"{_primera_linea(ultimo_error)}")
        except RecaptchaNotFoundError:
            print("No se encontro ningun reCAPTCHA en la pagina.")
        except RecaptchaRateLimitError:
            print("Google bloqueo temporalmente esta IP ('Try again later').")
        except RecaptchaSolveError as error:
            print(f"No se pudo resolver el reCAPTCHA: {error!r}")
        finally:
            try:
                browser.close()
            except PWError:
                pass


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="[%(asctime)s] %(message)s", datefmt="%H:%M:%S")
    sol = leer_solicitud(argv)
    try:
        ruta = obtener_pdf_estudios(sol)
    except DatosRechazados as e:
        log.error("RECHAZADO por el sitio (no se reintenta): %s", e)
        return 1
    except IntentosAgotados as e:
        log.error("%s", e)
        return 3
    except KeyboardInterrupt:
        log.warning("Cancelado por el usuario.")
        return 130
    log.info("Certificado guardado en %s", ruta)
    return 0


if __name__ == "__main__":
    sys.exit(main())

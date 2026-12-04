"""
Scraping de https://desarrollopruebas.vercel.app resolviendo su reCAPTCHA v2.

Con fines de estudio, sobre el sitio propio. Usa la misma lógica que
ejemplo_recaptcha.py (playwright-recaptcha, reto de audio + FFmpeg, Firefox):

  1. Extrae la estructura de la página (título, campos, estado del botón).
  2. Llena nombre y fecha de nacimiento.
  3. Resuelve el reCAPTCHA v2.
  4. Pulsa "Descargar PDF", guarda el archivo y muestra su texto.

Uso:
    py -3.12 scraper_desarrollopruebas.py [--nombre "Ana Pérez"] [--fecha 1990-05-12]
                                          [--salida carpeta] [--visible] [--debug]
"""

import argparse
import json
import shutil
import sys
from pathlib import Path

# Importar el ejemplo ejecuta refrescar_path_windows() y filtra el aviso de
# FFmpeg antes de que pydub se cargue (lo importa playwright_recaptcha).
from ejemplo_recaptcha import mostrar_peticiones_recaptcha

from playwright.sync_api import Page, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright_recaptcha import recaptchav2
from playwright_recaptcha.errors import (
    RecaptchaNotFoundError,
    RecaptchaRateLimitError,
    RecaptchaSolveError,
)

URL_SITIO = "https://desarrollopruebas.vercel.app/"
CARPETA_SALIDA = Path(__file__).resolve().parent / "descargas"


def extraer_estructura(page: Page, url: str) -> None:
    """Scraping: muestra cómo está construida la página antes de usarla."""
    page.goto(url)

    print("=== Estructura de la página ===")
    print(f"Título:  {page.title()}")
    print(f"Encabezado: {page.locator('h1').inner_text()}")

    for label in page.locator("form label").all():
        campo_id = label.get_attribute("for")
        tipo = page.locator(f"#{campo_id}").get_attribute("type")
        print(f"Campo:   {label.inner_text()!r} -> #{campo_id} (type={tipo})")

    boton = page.locator("#boton")
    estado = "deshabilitado" if boton.is_disabled() else "habilitado"
    print(f"Botón:   {boton.inner_text()!r} ({estado} antes del captcha)")

    # La página obtiene la clave pública del captcha desde /api/config
    config = json.loads(page.request.get(url.rstrip("/") + "/api/config").text())
    print(f"Site key pública: {config['siteKey'][:10]}...")
    print()


def llenar_y_descargar(page: Page, nombre: str, fecha: str, salida: Path) -> Path | None:
    """Llena el formulario, resuelve el reCAPTCHA v2 y descarga el PDF."""
    page.fill("#nombre", nombre)
    page.fill("#fecha", fecha)  # input type=date: formato AAAA-MM-DD

    # La página dibuja el captcha tras pedir /api/config: wait=True espera el iframe.
    print("Resolviendo reCAPTCHA v2 (reto de audio)...")
    with recaptchav2.SyncSolver(page, attempts=5) as solver:
        token = solver.solve_recaptcha(wait=True, wait_timeout=30)
    print(f"Token v2 (primeros 60 caracteres): {token[:60]}...")

    # El callback del widget habilita el botón cuando el captcha queda resuelto.
    page.wait_for_selector("#boton:not([disabled])", timeout=10_000)

    # El PDF llega como blob y se descarga con <a download>: se captura como descarga.
    try:
        with page.expect_download(timeout=30_000) as info:
            page.click("#boton")
    except PlaywrightTimeoutError:
        print(f"No hubo descarga. Mensaje de la página: {page.inner_text('#mensaje')!r}")
        return None

    descarga = info.value
    salida.mkdir(parents=True, exist_ok=True)
    destino = salida / descarga.suggested_filename
    descarga.save_as(destino)

    page.wait_for_selector("#mensaje.ok", timeout=10_000)
    print(f"Mensaje de la página: {page.inner_text('#mensaje')!r}")
    print(f"PDF guardado en: {destino}")
    return destino


def mostrar_pdf(ruta: Path, nombre: str) -> None:
    """Extrae el texto del PDF descargado y comprueba que contiene el nombre."""
    try:
        from pypdf import PdfReader
    except ImportError:
        print("(Instala pypdf para ver el contenido del PDF: pip install pypdf)")
        return

    texto = "\n".join(p.extract_text() for p in PdfReader(ruta).pages)
    print("\n=== Contenido del PDF ===")
    print(texto.strip())
    if nombre in texto:
        print("\nOK: el PDF contiene el nombre ingresado.")
    else:
        print("\nAVISO: el nombre ingresado no aparece en el PDF.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Scraping con reCAPTCHA v2 de desarrollopruebas")
    parser.add_argument("--nombre", default="Juan Pérez", help="nombre a ingresar")
    parser.add_argument("--fecha", default="1990-05-12", help="fecha de nacimiento AAAA-MM-DD")
    parser.add_argument("--url", default=URL_SITIO, help="URL del sitio")
    parser.add_argument("--salida", type=Path, default=CARPETA_SALIDA, help="carpeta para el PDF")
    parser.add_argument("--visible", action="store_true", help="mostrar el navegador")
    parser.add_argument("--debug", action="store_true", help="imprimir las peticiones de reCAPTCHA")
    args = parser.parse_args()

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        sys.exit(
            "v2 necesita FFmpeg (ffmpeg y ffprobe en el PATH) para el audio.\n"
            "Instalalo con:  winget install ffmpeg   y abre una terminal nueva."
        )

    with sync_playwright() as playwright:
        # Firefox: Google lo marca menos como bot que el Chromium de Playwright.
        browser = playwright.firefox.launch(headless=not args.visible)
        page = browser.new_page(accept_downloads=True)
        if args.debug:
            page.on("response", mostrar_peticiones_recaptcha)

        try:
            extraer_estructura(page, args.url)
            ruta = llenar_y_descargar(page, args.nombre, args.fecha, args.salida)
            if ruta:
                mostrar_pdf(ruta, args.nombre)
        except RecaptchaNotFoundError:
            print("No se encontro ningun reCAPTCHA en la pagina.")
        except RecaptchaRateLimitError:
            print("Google bloqueo temporalmente esta IP ('Try again later').")
        except RecaptchaSolveError as error:
            print(f"No se pudo resolver el reCAPTCHA: {error!r}")
        except OSError as error:
            # p. ej. TimeoutError al enviar el audio a la API de voz de Google
            print(f"Error de red al transcribir el audio, intenta de nuevo: {error!r}")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

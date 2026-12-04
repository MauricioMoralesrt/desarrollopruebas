"""
Ejemplo de playwright-recaptcha con las páginas de demostración de Google.

Uso:
    python ejemplo_recaptcha.py v2 [--visible] [--debug]
    python ejemplo_recaptcha.py v3 [--visible] [--debug]

    --visible  muestra el navegador
    --debug    imprime las respuestas de red de reCAPTCHA
"""

import argparse
import json
import os
import shutil
import sys
import warnings


def refrescar_path_windows() -> None:
    """
    Añade al PATH del proceso el PATH actual del registro de Windows.

    Si FFmpeg se instaló con la terminal o el editor ya abiertos, el proceso
    hereda el PATH antiguo y no lo encuentra.
    """
    if sys.platform != "win32" or shutil.which("ffmpeg"):
        return
    import winreg

    claves = [
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
    ]
    actuales = os.environ.get("PATH", "").split(os.pathsep)
    for raiz, subclave in claves:
        try:
            with winreg.OpenKey(raiz, subclave) as clave:
                valor, _ = winreg.QueryValueEx(clave, "Path")
        except OSError:
            continue
        for carpeta in os.path.expandvars(valor).split(os.pathsep):
            if carpeta and carpeta not in actuales:
                actuales.append(carpeta)
    os.environ["PATH"] = os.pathsep.join(actuales)


# Debe ir antes de importar playwright_recaptcha: pydub busca FFmpeg al importarse.
refrescar_path_windows()
# FFmpeg solo hace falta en v2, que lo comprueba con un mensaje propio.
warnings.filterwarnings("ignore", message="Couldn't find ffmpeg or avconv")

from playwright.sync_api import Page, Response, sync_playwright  # noqa: E402
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # noqa: E402
from playwright_recaptcha import recaptchav2, recaptchav3  # noqa: E402
from playwright_recaptcha.errors import (  # noqa: E402
    RecaptchaNotFoundError,
    RecaptchaRateLimitError,
    RecaptchaSolveError,
)

URL_DEMO_V2 = "https://www.google.com/recaptcha/api2/demo"
# La demo v3 del repositorio (antcpt.com/score_detector) está caída.
URL_DEMO_V3 = "https://recaptcha-demo.appspot.com/recaptcha-v3-request-scores.php"


def resolver_v2(page: Page) -> None:
    """
    Resuelve el reCAPTCHA v2 de la demo y envía el formulario.

    La librería marca la casilla, pide el reto de audio, lo transcribe con la
    API de voz de Google y escribe la respuesta. Requiere FFmpeg.
    """
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        sys.exit(
            "v2 necesita FFmpeg (ffmpeg y ffprobe en el PATH) para el audio.\n"
            "Instalalo con:  winget install ffmpeg   y abre una terminal nueva."
        )

    page.goto(URL_DEMO_V2)

    with recaptchav2.SyncSolver(page, attempts=5) as solver:
        token = solver.solve_recaptcha(wait=True, wait_timeout=30)

    print(f"Token v2 (primeros 60 caracteres): {token[:60]}...")

    # El token ya está en el <textarea name="g-recaptcha-response"> del formulario.
    # expect_navigation evita comprobar el resultado en la página anterior.
    with page.expect_navigation():
        page.click("#recaptcha-demo-submit")

    # Este mensaje solo aparece si el servidor verificó el token con Google.
    exito = page.get_by_text("Verification Success")
    try:
        exito.wait_for(state="visible", timeout=10_000)
        print("Formulario enviado: Verification Success... Hooray!")
    except PlaywrightTimeoutError:
        print("El formulario se envio, pero el servidor NO confirmo el token.")


def resolver_v3(page: Page) -> None:
    """
    Obtiene el token v3 de la demo y muestra la puntuación que asigna Google.

    En v3 no hay reto: el script de Google genera el token en el navegador y
    la librería lo captura de la respuesta de red .../recaptcha/api2/reload.
    """
    # El solver se crea antes de navegar para que ya esté escuchando la red.
    with recaptchav3.SyncSolver(page, timeout=30) as solver:
        # wait_until="commit": solve_recaptcha() descarta el token capturado
        # antes de llamarlo, y con la espera por defecto ("load") el token suele
        # llegar durante goto(), lo que provoca un RecaptchaTimeoutError.
        page.goto(URL_DEMO_V3, wait_until="commit")
        token = solver.solve_recaptcha()

    print(f"Token v3 (primeros 60 caracteres): {token[:60]}...")

    # La demo verifica el token en su servidor y muestra la respuesta JSON.
    page.locator(".step3").wait_for(state="visible", timeout=30_000)
    respuesta = json.loads(page.locator("pre.response").inner_text())
    print(f"Verificado por el servidor: success={respuesta.get('success')}")
    print(f"Puntuacion: {respuesta.get('score')}  (accion: {respuesta.get('action')})")


def mostrar_peticiones_recaptcha(response: Response) -> None:
    """Imprime las respuestas de red de reCAPTCHA (opción --debug)."""
    if "recaptcha" in response.url:
        print(f"[debug] {response.status} {response.url[:110]}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Ejemplo playwright-recaptcha")
    parser.add_argument("version", choices=["v2", "v3"], help="tipo de reCAPTCHA")
    parser.add_argument(
        "--visible", action="store_true", help="mostrar el navegador (no headless)"
    )
    parser.add_argument(
        "--debug", action="store_true", help="imprimir las peticiones de reCAPTCHA"
    )
    args = parser.parse_args()

    with sync_playwright() as playwright:
        # Firefox: Google lo marca menos como bot que el Chromium de Playwright.
        browser = playwright.firefox.launch(headless=not args.visible)
        page = browser.new_page()
        if args.debug:
            page.on("response", mostrar_peticiones_recaptcha)

        try:
            if args.version == "v2":
                resolver_v2(page)
            else:
                resolver_v3(page)
        except RecaptchaNotFoundError:
            print("No se encontro ningun reCAPTCHA en la pagina.")
        except RecaptchaRateLimitError:
            print("Google bloqueo temporalmente esta IP ('Try again later').")
        except RecaptchaSolveError as error:
            print(f"No se pudo resolver el reCAPTCHA: {error!r}")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

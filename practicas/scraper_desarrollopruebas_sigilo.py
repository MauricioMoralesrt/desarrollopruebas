"""
Scraping de https://desarrollopruebas.vercel.app intentando que el reCAPTCHA
v2 NO pida reto (sigilo + simulación humana). Solo si Google muestra el reto,
se resuelve como en scraper_desarrollopruebas.py (playwright-recaptcha, audio
+ FFmpeg).

Con fines de estudio, sobre el sitio propio. Diferencias con el script original:

  * Navegador: Chrome real (channel="chrome") en vez de Firefox de Playwright,
    con --disable-blink-features=AutomationControlled, sin --enable-automation
    y con navigator.webdriver oculto.
  * Perfil persistente (carpeta perfil_chrome/): cookies y reputación de Google
    se conservan entre ejecuciones, como un usuario que vuelve al sitio.
  * Comportamiento humano: pausas aleatorias, ratón en curvas, scroll, hover
    en elementos no esenciales, escritura tecla a tecla con ritmo variable.
  * La casilla "No soy un robot" se pulsa con el ratón simulado. Si Google la
    acepta sin reto, no se usa el solver de audio.

Uso:
    py -3.12 scraper_desarrollopruebas_sigilo.py [--nombre "Ana Pérez"] [--fecha 1990-05-12]
                                                 [--salida carpeta] [--visible] [--debug]
                                                 [--perfil carpeta] [--sin-perfil]
"""

import argparse
import math
import random
import shutil
import sys
import tempfile
from pathlib import Path

# Reutiliza el original: al importarlo se refresca el PATH (FFmpeg) y se
# filtra el aviso de pydub, igual que en scraper_desarrollopruebas.py.
from scraper_desarrollopruebas import CARPETA_SALIDA, URL_SITIO, extraer_estructura, mostrar_pdf
from ejemplo_recaptcha import mostrar_peticiones_recaptcha

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Locator, Page, Playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright
from playwright_recaptcha import recaptchav2
from playwright_recaptcha.errors import (
    RecaptchaNotFoundError,
    RecaptchaRateLimitError,
    RecaptchaSolveError,
)

CARPETA_PERFIL = Path(__file__).resolve().parent / "perfil_chrome"

ARGS_SIGILO = [
    # Quita la marca de automatización que lee navigator.webdriver
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]

# Respaldo por si la versión de Chrome ignora el flag anterior.
SCRIPT_SIGILO = """
Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => undefined });
"""


# ---------------------------------------------------------------------------
# Simulación humana
# ---------------------------------------------------------------------------

class Humano:
    """Ratón, teclado y pausas con variación aleatoria, como una persona."""

    def __init__(self, page: Page) -> None:
        self.page = page
        tam = page.viewport_size or page.evaluate(
            "({width: window.innerWidth, height: window.innerHeight})"
        )
        self.ancho, self.alto = tam["width"], tam["height"]
        # Playwright no expone la posición del ratón: se lleva aquí.
        self.x = random.uniform(0.2, 0.8) * self.ancho
        self.y = random.uniform(0.2, 0.8) * self.alto

    def pausa(self, minimo: float = 0.3, maximo: float = 1.2) -> None:
        """Pausa aleatoria en segundos (sesgada a valores bajos, como al leer)."""
        segundos = random.triangular(minimo, maximo, minimo + (maximo - minimo) * 0.3)
        self.page.wait_for_timeout(segundos * 1000)

    def mover(self, x: float, y: float) -> None:
        """Mueve el ratón hasta (x, y) por una curva de Bézier con velocidad variable."""
        x0, y0 = self.x, self.y
        distancia = math.hypot(x - x0, y - y0)
        # Dos puntos de control desviados de la recta: trayectoria curva.
        desvio = max(30.0, distancia * 0.3)
        c1 = (x0 + (x - x0) * 0.3 + random.uniform(-desvio, desvio),
              y0 + (y - y0) * 0.3 + random.uniform(-desvio, desvio))
        c2 = (x0 + (x - x0) * 0.7 + random.uniform(-desvio, desvio),
              y0 + (y - y0) * 0.7 + random.uniform(-desvio, desvio))

        pasos = max(12, int(distancia / random.uniform(8, 14)))
        for i in range(1, pasos + 1):
            t = i / pasos
            t = t * t * (3 - 2 * t)  # acelera al inicio y frena al llegar
            px = (1 - t) ** 3 * x0 + 3 * (1 - t) ** 2 * t * c1[0] + 3 * (1 - t) * t ** 2 * c2[0] + t ** 3 * x
            py = (1 - t) ** 3 * y0 + 3 * (1 - t) ** 2 * t * c1[1] + 3 * (1 - t) * t ** 2 * c2[1] + t ** 3 * y
            self.page.mouse.move(px, py)
            self.page.wait_for_timeout(random.uniform(4, 18))
        self.x, self.y = x, y

    def _punto_en(self, locator: Locator) -> tuple[float, float]:
        """Punto aleatorio dentro del elemento (no siempre el centro exacto)."""
        locator.wait_for(state="visible")
        caja = locator.bounding_box()
        if caja is None:
            raise RuntimeError(f"El elemento no tiene posición en pantalla: {locator}")
        x = caja["x"] + caja["width"] * random.uniform(0.25, 0.75)
        y = caja["y"] + caja["height"] * random.uniform(0.3, 0.7)
        return x, y

    def pasar_por(self, locator: Locator) -> None:
        """Hover sobre un elemento sin pulsarlo."""
        self.mover(*self._punto_en(locator))
        self.pausa(0.2, 0.8)

    def clic(self, locator: Locator) -> None:
        """Clic con el ratón real: acercarse, dudar un instante, pulsar y soltar."""
        locator.scroll_into_view_if_needed()
        self.mover(*self._punto_en(locator))
        self.pausa(0.08, 0.35)
        self.page.mouse.down()
        self.page.wait_for_timeout(random.uniform(50, 140))
        self.page.mouse.up()

    def escribir(self, locator: Locator, texto: str) -> None:
        """Escribe tecla a tecla con ritmo irregular y alguna pausa para "pensar"."""
        self.clic(locator)
        self.pausa(0.2, 0.6)
        for caracter in texto:
            self.page.keyboard.type(caracter)
            espera = random.uniform(60, 190)
            if caracter == " " or random.random() < 0.06:
                espera += random.uniform(150, 450)
            self.page.wait_for_timeout(espera)

    def desplazar(self) -> None:
        """Rueda del ratón hacia abajo y de vuelta, en pasos irregulares."""
        for delta in (random.randint(80, 200), random.randint(60, 160), -random.randint(140, 300)):
            self.page.mouse.wheel(0, delta)
            self.pausa(0.15, 0.5)

    def explorar(self) -> None:
        """Comportamiento de "lectura" antes de usar el formulario."""
        self.pausa(0.8, 2.0)
        for _ in range(random.randint(2, 4)):
            self.mover(random.uniform(0.1, 0.9) * self.ancho, random.uniform(0.1, 0.9) * self.alto)
            self.pausa(0.2, 0.7)
        self.desplazar()
        self.pasar_por(self.page.locator("h1"))


# ---------------------------------------------------------------------------
# reCAPTCHA: primero el clic humano, el reto de audio solo si aparece
# ---------------------------------------------------------------------------

class SolverSiHaceFalta(recaptchav2.SyncSolver):
    """
    SyncSolver de playwright-recaptcha cuyo clic en la casilla es humano.

    El solver llama a _click_checkbox() y, si después no hay reto visible,
    devuelve el token sin más; si Google muestra un reto, sigue con su flujo
    de audio de siempre. Se sobrescribe un método interno de la versión 0.5.x:
    revisar si se actualiza la librería.
    """

    def __init__(self, page: Page, humano: Humano, **kwargs) -> None:
        super().__init__(page, **kwargs)
        self._humano = humano
        self.hubo_reto = False

    def _click_checkbox(self, recaptcha_box) -> None:
        print("Pulsando 'No soy un robot' con el ratón simulado...")
        self._humano.clic(recaptcha_box.checkbox)

        while recaptcha_box.frames_are_attached() and self._token is None:
            if recaptcha_box.rate_limit_is_visible():
                raise RecaptchaRateLimitError

            if recaptcha_box.any_challenge_is_visible():
                self.hubo_reto = True
                print("Google pidió un reto: se resuelve con el audio (método v2 original).")
                if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
                    raise RecaptchaSolveError(
                        "Hace falta FFmpeg para el reto de audio: winget install ffmpeg"
                    )
                return

            if recaptcha_box.checkbox.is_checked():
                # Aceptado sin reto. Normalmente el token ya llegó por la red;
                # si no, se lee del textarea que rellena el widget.
                self._token = self._token or self._page.evaluate(
                    "document.querySelector('[name=g-recaptcha-response]')?.value || null"
                )
                if self._token:
                    print("Casilla aceptada SIN reto: no hizo falta resolver nada.")
                    return

            self._page.wait_for_timeout(250)


def resolver_captcha(page: Page, humano: Humano) -> str:
    """Devuelve el token v2, resolviendo el reto de audio solo si aparece."""
    with SolverSiHaceFalta(page, humano, attempts=5) as solver:
        token = solver.solve_recaptcha(wait=True, wait_timeout=30)
        modo = "con reto de audio" if solver.hubo_reto else "sin reto"
    print(f"Token v2 ({modo}, primeros 60 caracteres): {token[:60]}...")
    return token


# ---------------------------------------------------------------------------
# Flujo principal
# ---------------------------------------------------------------------------

def llenar_y_descargar(page: Page, humano: Humano, nombre: str, fecha: str, salida: Path) -> Path | None:
    """Llena el formulario como una persona, pasa el captcha y descarga el PDF."""
    humano.explorar()

    humano.escribir(page.locator("#nombre"), nombre)
    humano.pausa(0.4, 1.2)

    # input type=date: el orden de los segmentos al teclear depende del idioma
    # de Chrome, así que se pulsa como humano y se rellena en formato AAAA-MM-DD.
    humano.clic(page.locator("#fecha"))
    humano.pausa(0.5, 1.5)
    page.locator("#fecha").fill(fecha)
    humano.pausa(0.5, 1.3)

    resolver_captcha(page, humano)

    # El callback del widget habilita el botón cuando el captcha queda resuelto.
    page.wait_for_selector("#boton:not([disabled])", timeout=10_000)
    humano.pausa(0.4, 1.0)

    try:
        with page.expect_download(timeout=30_000) as info:
            humano.clic(page.locator("#boton"))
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


def user_agent_sin_headless(playwright: Playwright) -> str:
    """
    En headless, Chrome se anuncia como "HeadlessChrome": se construye un
    user agent normal con la versión mayor del Chrome instalado.
    """
    browser = playwright.chromium.launch(channel="chrome", headless=True)
    version = browser.version.split(".")[0]
    browser.close()
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{version}.0.0.0 Safari/537.36"
    )


def abrir_chrome_sigiloso(playwright: Playwright, perfil: Path, visible: bool) -> BrowserContext:
    """Chrome real, con perfil persistente y sin las marcas de automatización."""
    opciones = dict(
        channel="chrome",
        headless=not visible,
        args=ARGS_SIGILO,
        ignore_default_args=["--enable-automation"],
        accept_downloads=True,
        locale="es-ES",
    )
    if visible:
        opciones.update(no_viewport=True, args=ARGS_SIGILO + ["--start-maximized"])
    else:
        # Tamaño típico de portátil y user agent sin "HeadlessChrome".
        opciones.update(
            viewport={"width": random.choice([1366, 1440, 1536]), "height": random.choice([768, 800, 864])},
            user_agent=user_agent_sin_headless(playwright),
        )

    perfil.mkdir(parents=True, exist_ok=True)
    contexto = playwright.chromium.launch_persistent_context(str(perfil), **opciones)
    contexto.add_init_script(SCRIPT_SIGILO)
    return contexto


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scraping de desarrollopruebas con sigilo; reCAPTCHA v2 solo si hay reto"
    )
    parser.add_argument("--nombre", default="Juan Pérez", help="nombre a ingresar")
    parser.add_argument("--fecha", default="1990-05-12", help="fecha de nacimiento AAAA-MM-DD")
    parser.add_argument("--url", default=URL_SITIO, help="URL del sitio")
    parser.add_argument("--salida", type=Path, default=CARPETA_SALIDA, help="carpeta para el PDF")
    parser.add_argument("--perfil", type=Path, default=CARPETA_PERFIL,
                        help="carpeta del perfil persistente de Chrome")
    parser.add_argument("--sin-perfil", action="store_true",
                        help="usar un perfil temporal nuevo (sin reputación previa)")
    parser.add_argument("--visible", action="store_true",
                        help="mostrar el navegador (recomendado: headless se detecta más)")
    parser.add_argument("--debug", action="store_true", help="imprimir las peticiones de reCAPTCHA")
    args = parser.parse_args()

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("Aviso: sin FFmpeg no se podrá resolver el reto de audio si Google lo pide.\n")

    with tempfile.TemporaryDirectory(prefix="perfil_chrome_") as temporal, sync_playwright() as playwright:
        perfil = Path(temporal) if args.sin_perfil else args.perfil
        try:
            contexto = abrir_chrome_sigiloso(playwright, perfil, args.visible)
        except PlaywrightError as error:
            sys.exit(
                "No se pudo abrir Google Chrome. Instálalo o cierra otra ejecución "
                f"que use el mismo perfil ({perfil}).\n{error}"
            )

        page = contexto.pages[0] if contexto.pages else contexto.new_page()
        if args.debug:
            page.on("response", mostrar_peticiones_recaptcha)
            print(f"[debug] navigator.webdriver = {page.evaluate('navigator.webdriver')}")

        try:
            extraer_estructura(page, args.url)
            humano = Humano(page)
            ruta = llenar_y_descargar(page, humano, args.nombre, args.fecha, args.salida)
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
            contexto.close()


if __name__ == "__main__":
    main()

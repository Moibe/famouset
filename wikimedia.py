"""
Busca la foto de un famoso en Wikidata y Wikimedia Commons.

1. Wikidata: candidatos con ese nombre, solo personas y solo con foto.
2. Se elige al más famoso: el que tiene artículo en más idiomas de Wikipedia.
3. Commons: URL de la foto, autor y licencia.
"""

import html
import logging
import os
import re
from urllib.parse import urlsplit, urlunsplit

import httpx

from texto import normalizar

log = logging.getLogger("uvicorn.error")

WIKIDATA = "https://www.wikidata.org/w/api.php"
COMMONS = "https://commons.wikimedia.org/w/api.php"

HUMANO = "Q5"
ANCHO = 960  # Commons solo genera miniaturas en anchos fijos; este es uno de ellos.
IDIOMAS = ["es", "mul", "en"]  # "mul": nombre válido en todos los idiomas (p. ej. Luis Miguel).

# "Selena" es Selena Quintanilla, aunque Selena Gomez tenga más artículos: el nombre
# exacto pesa más, sin dejar que un desconocido homónimo le gane a alguien muy famoso.
PESO_NOMBRE_EXACTO = 3


class FuenteNoDisponible(Exception):
    """Wikimedia falló o nos limitó. `reintentar_en` son segundos, si los dijo."""

    def __init__(self, reintentar_en: int | None = None):
        super().__init__("Wikimedia no está disponible")
        self.reintentar_en = reintentar_en


def crear_cliente() -> httpx.AsyncClient:
    # Wikimedia pide identificarse con un contacto; sin él puede contestar 403.
    # https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy
    contacto = os.getenv("WIKIMEDIA_CONTACTO", "").strip()
    if not contacto:
        log.warning("Falta WIKIMEDIA_CONTACTO en .env: Wikimedia puede rechazar las búsquedas (403)")
    agente = "celebrity-photo-bot/0.1" + (f" ({contacto})" if contacto else "") + f" httpx/{httpx.__version__}"
    return httpx.AsyncClient(headers={"User-Agent": agente}, timeout=20, follow_redirects=True)


async def _get(cliente: httpx.AsyncClient, url: str, params: dict | None = None) -> httpx.Response:
    try:
        r = await cliente.get(url, params=params)
    except httpx.HTTPError as e:
        log.error("No se pudo conectar con Wikimedia: %r", e)
        raise FuenteNoDisponible() from e
    if r.status_code != 200:
        log.error("Wikimedia contestó %s: %s", r.status_code, r.text[:300])
        espera = r.headers.get("Retry-After", "")
        raise FuenteNoDisponible(int(espera) if espera.isdigit() else None)
    return r


async def _api(cliente: httpx.AsyncClient, url: str, **params) -> dict:
    r = await _get(cliente, url, {**params, "format": "json", "formatversion": 2})
    datos = r.json()
    if "error" in datos:  # la API reporta sus errores con un 200
        log.error("Error de la API de Wikimedia: %s", datos["error"])
        raise FuenteNoDisponible()
    return datos


async def _candidatos(cliente: httpx.AsyncClient, nombre: str) -> dict[str, str]:
    """{id de Wikidata: texto que coincidió con la búsqueda}"""
    d = await _api(
        cliente, WIKIDATA, action="wbsearchentities", search=nombre, language="es", uselang="es", limit=15
    )
    return {x["id"]: x.get("match", {}).get("text", "") for x in d["search"]}


async def _candidatos_texto_completo(cliente: httpx.AsyncClient, nombre: str) -> dict[str, str]:
    """Respaldo: encuentra nombres incompletos o en otro orden ("Hayek Salma")."""
    palabras = " ".join(re.findall(r"\w+", nombre))  # sin operadores de búsqueda
    if not palabras:
        return {}
    d = await _api(
        cliente,
        WIKIDATA,
        action="query",
        list="search",
        srsearch=f"{palabras} haswbstatement:P31={HUMANO} haswbstatement:P18",
        srlimit=15,
    )
    return {x["title"]: "" for x in d["query"]["search"]}


def _valores(entidad: dict, propiedad: str) -> list:
    """Valores de una propiedad, con los marcados como preferidos primero."""
    declaraciones = [
        s
        for s in entidad.get("claims", {}).get(propiedad, [])
        if s.get("rank") != "deprecated" and "datavalue" in s["mainsnak"]
    ]
    declaraciones.sort(key=lambda s: s.get("rank") != "preferred")
    return [s["mainsnak"]["datavalue"]["value"] for s in declaraciones]


def _en_espanol(textos: dict) -> str | None:
    return next((textos[i]["value"] for i in IDIOMAS if i in textos), None)


async def _mas_famoso(cliente: httpx.AsyncClient, nombre: str, candidatos: dict[str, str]) -> dict | None:
    if not candidatos:
        return None
    d = await _api(
        cliente,
        WIKIDATA,
        action="wbgetentities",
        ids="|".join(candidatos),
        props="claims|labels|descriptions|sitelinks",
        languages="|".join(IDIOMAS),
    )
    buscado = normalizar(nombre)
    mejor, mejor_puntaje = None, -1
    for id_, coincidencia in candidatos.items():
        e = d["entities"].get(id_, {})
        fotos = _valores(e, "P18")
        if not fotos or not any(v.get("id") == HUMANO for v in _valores(e, "P31")):
            continue
        puntaje = len(e.get("sitelinks", {}))
        if normalizar(coincidencia) == buscado:
            puntaje *= PESO_NOMBRE_EXACTO
        if puntaje > mejor_puntaje:
            mejor_puntaje = puntaje
            mejor = {
                "nombre": _en_espanol(e.get("labels", {})) or coincidencia or nombre,
                "descripcion": _en_espanol(e.get("descriptions", {})),
                "archivo": fotos[0],
            }
    return mejor


def _texto_plano(valor: str | None) -> str | None:
    """Commons manda el autor como HTML."""
    if not valor:
        return None
    # "Unknown author" viene repetido dentro de un <span> oculto.
    visible = re.sub(r"<(\w+)[^>]*display:\s*none[^>]*>.*?</\1>", "", valor, flags=re.DOTALL)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", visible)).split()) or None


async def _foto(cliente: httpx.AsyncClient, archivo: str) -> dict | None:
    d = await _api(
        cliente,
        COMMONS,
        action="query",
        titles=f"File:{archivo}",
        prop="imageinfo",
        iiprop="url|extmetadata",
        iiurlwidth=ANCHO,
    )
    info = (d["query"]["pages"][0].get("imageinfo") or [None])[0]
    if not info:
        return None
    meta = info.get("extmetadata", {})
    dato = lambda clave: _texto_plano(str(meta.get(clave, {}).get("value") or ""))
    url = urlsplit(info.get("thumburl") or info["url"])
    return {
        "foto_url": urlunsplit(url._replace(query="")),  # sin los utm_* que agrega Commons
        "autor": dato("Artist"),
        "licencia": dato("LicenseShortName"),
        "licencia_url": dato("LicenseUrl"),
        "fuente_url": info["descriptionurl"],
    }


async def buscar(cliente: httpx.AsyncClient, nombre: str) -> dict | None:
    """Ficha con la foto del famoso, o None si no hay nadie con ese nombre y foto."""
    persona = await _mas_famoso(cliente, nombre, await _candidatos(cliente, nombre))
    if not persona:
        persona = await _mas_famoso(cliente, nombre, await _candidatos_texto_completo(cliente, nombre))
    if not persona:
        return None
    foto = await _foto(cliente, persona.pop("archivo"))
    return {**persona, **foto} if foto else None


async def descargar(cliente: httpx.AsyncClient, url: str) -> tuple[bytes, str]:
    r = await _get(cliente, url)
    tipo = r.headers.get("Content-Type", "")
    if not tipo.startswith("image/"):
        raise FuenteNoDisponible()
    return r.content, tipo

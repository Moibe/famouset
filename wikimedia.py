"""
Busca la foto de un famoso en Wikidata y Wikimedia Commons.

1. Wikidata: candidatos con ese nombre. De las personas, solo las que tienen foto.
2. Se elige al más famoso: el más visitado en la Wikipedia en español. Si gana algo que no es una persona
   (un personaje, una película), aquí no sale nadie y le toca a la IA decir de quién se trata.
3. Commons: URL de la foto, autor y licencia.
"""

import asyncio
import html
import logging
import os
import re
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from texto import normalizar, sin_aclaracion

log = logging.getLogger("uvicorn.error")

WIKIDATA = "https://www.wikidata.org/w/api.php"
COMMONS = "https://commons.wikimedia.org/w/api.php"
WIKIPEDIA = "https://es.wikipedia.org/w/api.php"

HUMANO = "Q5"
ANCHO = 960  # Commons solo genera miniaturas en anchos fijos; este es uno de ellos.
IDIOMAS = ["es", "mul", "en"]  # "mul": nombre válido en todos los idiomas (p. ej. Luis Miguel).

# El nombre exacto pesa más que un apodo exacto, y el apodo más que un parecido: "El Santo" es el
# luchador, aunque también le digan así a Iker Casillas, que es más visitado. Con más peso, "Luismi"
# dejaría de ser Luis Miguel por un futbolista casi desconocido que se llama así.
PESO_NOMBRE = 10
PESO_APODO = 3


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
    for ultimo in (False, True):
        datos = (await _get(cliente, url, {**params, "format": "json", "formatversion": 2})).json()
        if "error" not in datos:  # la API reporta sus errores con un 200
            return datos
        log.error("Error de la API de Wikimedia: %s", datos["error"])
        if ultimo or datos["error"].get("code") != "cirrussearch-too-busy-error":
            raise FuenteNoDisponible()
        await asyncio.sleep(1)  # su buscador se satura por ratos y suele contestar al segundo intento


async def _candidatos(cliente: httpx.AsyncClient, nombre: str) -> dict[str, str]:
    """{id de Wikidata: texto que coincidió con la búsqueda}"""
    d = await _api(
        cliente, WIKIDATA, action="wbsearchentities", search=nombre, language="es", uselang="es", limit=15
    )
    return {x["id"]: x.get("match", {}).get("text", "") for x in d["search"]}


def _palabras(texto: str) -> str:
    """Sin los signos que el buscador toma como operadores."""
    return " ".join(re.findall(r"\w+", texto))


async def _candidatos_texto_completo(cliente: httpx.AsyncClient, nombre: str) -> dict[str, str]:
    """Encuentra nombres incompletos o en otro orden ("Hayek Salma")."""
    palabras = _palabras(nombre)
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


def _es_persona(e: dict) -> bool:
    return any(v.get("id") == HUMANO for v in _valores(e, "P31"))


def _en_espanol(textos: dict) -> str | None:
    return next((textos[i]["value"] for i in IDIOMAS if i in textos), None)


async def _visitas(cliente: httpx.AsyncClient, titulos: list[str]) -> dict[str, int]:
    """Visitas de los últimos 60 días a esos artículos de la Wikipedia en español."""
    visitas = {}
    sigue = {} if titulos else None
    while sigue is not None:  # la API los contesta en partes
        d = await _api(cliente, WIKIPEDIA, action="query", prop="pageviews", titles="|".join(titulos), **sigue)
        for p in d["query"]["pages"]:
            if p.get("pageviews"):
                visitas[p["title"]] = sum(v or 0 for v in p["pageviews"].values())
        sigue = d.get("continue")
    return visitas


async def _mas_famoso(
    cliente: httpx.AsyncClient, nombre: str, candidatos: dict[str, str], exacto: bool = False
) -> dict | None:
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
    entidades = [(d["entities"].get(id_, {}), coincidencia) for id_, coincidencia in candidatos.items()]
    personas = [(e, c) for e, c in entidades if _es_persona(e) and _valores(e, "P18")]
    lo_demas = [(e, c) for e, c in entidades if not _es_persona(e)]
    buscado = normalizar(nombre)

    def peso(candidato: tuple[dict, str]) -> int:
        e, coincidencia = candidato
        if any(normalizar(x["value"]) == buscado for x in e.get("labels", {}).values()):
            return PESO_NOMBRE
        return PESO_APODO if normalizar(coincidencia) == buscado else 1

    if exacto:
        personas, lo_demas = [p for p in personas if peso(p) > 1], []
    if not personas:
        return None
    compiten = personas + lo_demas
    articulo = lambda e: e.get("sitelinks", {}).get("eswiki", {}).get("title")
    visitas = await _visitas(cliente, [articulo(e) for e, _ in compiten if articulo(e)])

    def fama(candidato: tuple[dict, str]) -> tuple[int, int]:
        e, _ = candidato
        # Sin artículo en español deciden los idiomas en los que sí tiene.
        return visitas.get(articulo(e), 0) * peso(candidato), len(e.get("sitelinks", {})) * peso(candidato)

    e, coincidencia = max(compiten, key=fama)
    if not _es_persona(e):
        return None  # "James Bond" es antes el personaje que el ornitólogo
    return {
        # Primero el título de su artículo: el nombre en Wikidata lo cambia cualquiera, y Guillermo
        # Ochoa aparecía ahí como "El Arrebato".
        "nombre": sin_aclaracion(articulo(e) or "") or _en_espanol(e.get("labels", {})) or coincidencia or nombre,
        "descripcion": _en_espanol(e.get("descriptions", {})),
        "archivo": _valores(e, "P18")[0],
    }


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


async def sigue_publicada(cliente: httpx.AsyncClient, ficha: dict) -> bool:
    """Commons a veces borra fotos, casi siempre por derechos de autor."""
    return bool(await _foto(cliente, unquote(ficha["fuente_url"].partition("File:")[2])))


async def _ficha(
    cliente: httpx.AsyncClient, nombre: str, candidatos: dict[str, str], exacto: bool = False
) -> dict | None:
    persona = await _mas_famoso(cliente, nombre, candidatos, exacto)
    if not persona:
        return None
    foto = await _foto(cliente, persona.pop("archivo"))
    return {**persona, **foto} if foto else None


async def buscar(cliente: httpx.AsyncClient, nombre: str, exacto: bool = False) -> dict | None:
    """Ficha con la foto del famoso, o None si nadie con foto se llama así o si algo que no es persona es más famoso.

    Con `exacto` solo busca personas y no completa el nombre: que "Luis Rey" no sea "Luis Reyna".
    """
    ficha = await _ficha(cliente, nombre, await _candidatos(cliente, nombre), exacto)
    if not ficha and exacto:
        # A Benito Juárez lo tapan los municipios que se llaman como él; en esta búsqueda solo salen personas.
        ficha = await _ficha(cliente, nombre, await _candidatos_texto_completo(cliente, nombre), exacto)
    return ficha


async def pistas(cliente: httpx.AsyncClient, texto: str) -> str:
    """Lo primero que la Wikipedia encuentra con ese texto, para ayudarle a la IA. Vacío si no hay nada o si falla."""
    palabras = _palabras(texto)
    if not palabras:
        return ""
    try:
        d = await _api(
            cliente,
            WIKIPEDIA,
            action="query",
            list="search",
            srsearch=palabras,
            srlimit=5,
            srprop="snippet|redirecttitle",
        )
    except FuenteNoDisponible:
        return ""
    return "\n".join(
        f"- {x['title']}"
        + (f" (también: {x['redirecttitle']})" if x.get("redirecttitle") else "")
        + f": {_texto_plano(x['snippet']) or ''}"
        for x in d["query"]["search"]
    )


async def buscar_parecido(cliente: httpx.AsyncClient, nombre: str) -> dict | None:
    """Respaldo para cuando no hay IA. A veces da a otra persona: "El Potrillo" es un pianista uruguayo."""
    return await _ficha(cliente, nombre, await _candidatos_texto_completo(cliente, nombre))


async def descargar(cliente: httpx.AsyncClient, url: str) -> tuple[bytes, str]:
    r = await _get(cliente, url)
    tipo = r.headers.get("Content-Type", "")
    if not tipo.startswith("image/"):
        raise FuenteNoDisponible()
    return r.content, tipo

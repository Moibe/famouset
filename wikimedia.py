"""
Busca la foto de un famoso en Wikidata y Wikimedia Commons.

1. Wikidata: candidatos con ese nombre. De las personas, solo las que tienen foto.
2. Se elige al más famoso: el más visitado en la Wikipedia en español. Si gana algo que no es una persona
   (un personaje, una película), aquí no sale nadie y le toca a la IA decir de quién se trata.
3. Commons: URL de la foto, autor y licencia.

`reparto` da además, con un personaje, a los demás que lo interpretan o le dan la voz.
"""

import asyncio
import html
import logging
import os
import re
from collections.abc import Iterable
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx

from texto import normalizar, sin_aclaracion

log = logging.getLogger("uvicorn.error")

WIKIDATA = "https://www.wikidata.org/w/api.php"
COMMONS = "https://commons.wikimedia.org/w/api.php"
WIKIPEDIA = "https://es.wikipedia.org/w/api.php"

HUMANO = "Q5"
ACTOR_DE_VOZ = "Q2405480"
ANCHO = 960  # Commons solo genera miniaturas en anchos fijos; este es uno de ellos.
IDIOMAS = ["es", "mul", "en"]  # "mul": nombre válido en todos los idiomas (p. ej. Luis Miguel).

# El nombre exacto pesa más que un apodo exacto, y el apodo más que un parecido: "El Santo" es el
# luchador, aunque también le digan así a Iker Casillas, que es más visitado. Con más peso, "Luismi"
# dejaría de ser Luis Miguel por un futbolista casi desconocido que se llama así.
PESO_NOMBRE = 10
PESO_APODO = 3

OTROS = 8  # De los demás que interpretan a un personaje, cuántos se dan. A Superman lo han hecho más de 30.
MAXIMO = 50  # Lo más que la API acepta por consulta.

MINIATURA = 250  # También es de los anchos fijos. Así ve la IA las fotos entre las que escoge.
CANDIDATAS = 9
# Lo que se cuela entre las fotos de un actor sin ser una foto de él.
NO_ES_EL = re.compile(r"cosplay|wax|tussaud|statues?\b|poster|\blogo")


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


def _declaraciones(entidad: dict, propiedad: str) -> list[dict]:
    """Lo que Wikidata dice de una propiedad, con lo marcado como preferido primero."""
    declaraciones = [
        s
        for s in entidad.get("claims", {}).get(propiedad, [])
        if s.get("rank") != "deprecated" and "datavalue" in s["mainsnak"]
    ]
    return sorted(declaraciones, key=lambda s: s.get("rank") != "preferred")


def _valores(entidad: dict, propiedad: str) -> list:
    return [s["mainsnak"]["datavalue"]["value"] for s in _declaraciones(entidad, propiedad)]


def _interpretes(personaje: dict) -> dict[str, bool]:
    """{id de quien interpreta a ese personaje: si solo le da la voz}"""
    quienes = {}
    for s in _declaraciones(personaje, "P175"):
        papeles = [q.get("datavalue", {}).get("value", {}).get("id") for q in s.get("qualifiers", {}).get("P3831", [])]
        quienes[s["mainsnak"]["datavalue"]["value"]["id"]] = ACTOR_DE_VOZ in papeles
    return quienes | {v["id"]: True for v in _valores(personaje, "P725")}


def _es_persona(e: dict) -> bool:
    return any(v.get("id") == HUMANO for v in _valores(e, "P31"))


def _en_espanol(textos: dict) -> str | None:
    return next((textos[i]["value"] for i in IDIOMAS if i in textos), None)


def _articulo(e: dict) -> str | None:
    """Título de su artículo en la Wikipedia en español."""
    return e.get("sitelinks", {}).get("eswiki", {}).get("title")


def _nombre(e: dict) -> str | None:
    # Primero el título de su artículo: el nombre en Wikidata lo cambia cualquiera, y Guillermo
    # Ochoa aparecía ahí como "El Arrebato".
    return sin_aclaracion(_articulo(e) or "") or _en_espanol(e.get("labels", {}))


def _persona(e: dict, respaldo: str = "") -> dict:
    return {
        "id": e["id"],
        "nombre": _nombre(e) or respaldo,
        "descripcion": _en_espanol(e.get("descriptions", {})),
        "archivo": _valores(e, "P18")[0],
    }


async def _entidades(cliente: httpx.AsyncClient, ids: Iterable[str]) -> dict[str, dict]:
    d = await _api(
        cliente,
        WIKIDATA,
        action="wbgetentities",
        ids="|".join(ids),
        props="claims|labels|descriptions|sitelinks",
        languages="|".join(IDIOMAS),
    )
    return d["entities"]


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
    encontradas = await _entidades(cliente, candidatos)
    entidades = [(encontradas.get(id_, {}), coincidencia) for id_, coincidencia in candidatos.items()]
    personas = [(e, c) for e, c in entidades if _es_persona(e) and _valores(e, "P18")]
    lo_demas = [(e, c) for e, c in entidades if not _es_persona(e)]
    buscado = normalizar(nombre)
    nombres = lambda e: [normalizar(x["value"]) for x in e.get("labels", {}).values()]
    # Si nadie se llama así tal cual, sirve quien tiene más apellidos: "Karla Díaz" es Karla Díaz-Leal Arreguín.
    # Con palabras completas, que "Luis Rey" no es Luis Reyna; y no con una sola, que "Anahí" no es cualquier Anahí.
    con_mas_apellidos = re.compile(re.escape(buscado) + r"\b")
    se_completa = " " in buscado and not any(buscado in nombres(e) for e, _ in personas)

    def peso(candidato: tuple[dict, str]) -> int:
        e, coincidencia = candidato
        if buscado in nombres(e) or se_completa and _es_persona(e) and any(map(con_mas_apellidos.match, nombres(e))):
            return PESO_NOMBRE
        return PESO_APODO if normalizar(coincidencia) == buscado else 1

    if exacto:
        personas, lo_demas = [p for p in personas if peso(p) > 1], []
    if not personas:
        return None
    compiten = personas + lo_demas
    visitas = await _visitas(cliente, [_articulo(e) for e, _ in compiten if _articulo(e)])

    def fama(candidato: tuple[dict, str]) -> tuple[int, int]:
        e, _ = candidato
        # Sin artículo en español deciden los idiomas en los que sí tiene.
        return visitas.get(_articulo(e), 0) * peso(candidato), len(e.get("sitelinks", {})) * peso(candidato)

    e, coincidencia = max(compiten, key=fama)
    if not _es_persona(e):
        return None  # "James Bond" es antes el personaje que el ornitólogo
    return _persona(e, coincidencia or nombre)


def _dato(info: dict, clave: str) -> str | None:
    """Un dato de una foto de Commons. Si no tiene ninguno, en vez de un objeto manda una lista vacía."""
    return _texto_plano(str((info.get("extmetadata") or {}).get(clave, {}).get("value") or ""))


def _texto_plano(valor: str | None) -> str | None:
    """Commons manda el autor como HTML."""
    if not valor:
        return None
    # "Unknown author" viene repetido dentro de un <span> oculto.
    visible = re.sub(r"<(\w+)[^>]*display:\s*none[^>]*>.*?</\1>", "", valor, flags=re.DOTALL)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", visible)).split()) or None


def _anio(archivo: str, fecha: str | None) -> int | None:
    """El año de una foto. Si su título dice uno más reciente vale ese: hay fechas que son de otra cosa."""
    un_anio = r"(?<!\d)(?:19|20)\d\d(?!\d)"
    return max(map(int, re.findall(un_anio, fecha or "")[:1] + re.findall(un_anio, archivo)), default=None)


async def _fotos(cliente: httpx.AsyncClient, archivos: list[str]) -> dict[str, dict]:
    """{archivo: datos de la foto}, sin los que ya no están en Commons."""
    if not archivos:
        return {}
    d = await _api(
        cliente,
        COMMONS,
        action="query",
        titles="|".join(f"File:{a}" for a in archivos),
        prop="imageinfo",
        iiprop="url|extmetadata",
        iiurlwidth=ANCHO,
    )
    # Contesta en otro orden y con el título a su modo ("Foto_1.jpg" -> "Foto 1.jpg").
    pedido = {x["to"]: x["from"] for x in d["query"].get("normalized", [])}
    fotos = {}
    for p in d["query"]["pages"]:
        if not p.get("imageinfo"):
            continue
        info = p["imageinfo"][0]
        url = urlsplit(info.get("thumburl") or info["url"])
        archivo = pedido.get(p["title"], p["title"]).removeprefix("File:")
        fotos[archivo] = {
            "foto_url": urlunsplit(url._replace(query="")),  # sin los utm_* que agrega Commons
            "autor": _dato(info, "Artist"),
            "licencia": _dato(info, "LicenseShortName"),
            "licencia_url": _dato(info, "LicenseUrl"),
            "fuente_url": info["descriptionurl"],
            "foto_anio": _anio(archivo, _dato(info, "DateTimeOriginal")),
        }
    return fotos


async def foto(cliente: httpx.AsyncClient, archivo: str) -> dict | None:
    return next(iter((await _fotos(cliente, [archivo])).values()), None)


def _archivo(ficha: dict) -> str:
    return unquote(ficha["fuente_url"].partition("File:")[2])


async def sigue_publicada(cliente: httpx.AsyncClient, ficha: dict) -> bool:
    """Commons a veces borra fotos, casi siempre por derechos de autor."""
    return bool(await foto(cliente, _archivo(ficha)))


async def _ficha(
    cliente: httpx.AsyncClient, nombre: str, candidatos: dict[str, str], exacto: bool = False
) -> dict | None:
    persona = await _mas_famoso(cliente, nombre, candidatos, exacto)
    if not persona:
        return None
    suya = await foto(cliente, persona.pop("archivo"))
    return {**persona, **suya} if suya else None


async def buscar(cliente: httpx.AsyncClient, nombre: str, exacto: bool = False) -> dict | None:
    """Ficha con la foto del famoso, o None si nadie con foto se llama así o si algo que no es persona es más famoso.

    Con `exacto` solo busca personas y no completa el nombre: que "Luis Rey" no sea "Luis Reyna".
    """
    ficha = await _ficha(cliente, nombre, await _candidatos(cliente, nombre), exacto)
    if not ficha and exacto:
        # A Benito Juárez lo tapan los municipios que se llaman como él; en esta búsqueda solo salen personas.
        ficha = await _ficha(cliente, nombre, await _candidatos_texto_completo(cliente, nombre), exacto)
    return ficha


async def reparto(cliente: httpx.AsyncClient, personaje: str, voz: bool | None, actor: dict) -> dict:
    """Los demás que interpretan a `personaje` o le dan la voz, los más visitados primero.

    `voz` dice si `actor` solo le da la voz: antes que nadie van los que hacen lo mismo que él.
    Vacío si Wikidata no conoce a nadie con ese nombre, para no decir que alguien interpreta a algo inventado.
    Sin `voz` tampoco se sabe si `personaje` lo es ("Terminator") o es un apodo ("Luismi"): debe estar en su reparto.
    """
    palabras = _palabras(re.sub(r"^(el|la|los|las) ", "", personaje, flags=re.IGNORECASE))
    if not palabras:
        return {}
    # Es el que tenga a `actor` en su lista, y no otro que se llame igual. Las películas también traen lista de
    # voces, pero de todos sus personajes: solo un personaje "aparece en" una obra (P1441). A un apodo se le busca
    # nada más en los nombres: "Sly" también sale en las descripciones de los personajes de Stallone.
    cuales = palabras if voz is not None else f'inlabel:"{palabras}"'
    d = await _api(
        cliente,
        WIKIDATA,
        action="query",
        list="search",
        srsearch=f"{cuales} haswbstatement:P1441 haswbstatement:P175={actor['id']}|P725={actor['id']}",
        srlimit=1,
    )
    hallado = [x["title"] for x in d["query"]["search"]]
    if not hallado and (voz is None or not await _candidatos(cliente, personaje)):
        return {}
    e = (await _entidades(cliente, hallado))[hallado[0]] if hallado else {}
    es_voz = _interpretes(e)
    if voz is None:
        personaje, voz = _nombre(e) or personaje, es_voz.get(actor["id"], False)
    otros = [id_ for id_ in es_voz if id_ != actor["id"]][:MAXIMO]
    gente = (await _entidades(cliente, otros)).values() if otros else []
    # Sin artículo en español casi todos son voces de otros idiomas, que aquí nadie conoce.
    gente = [x for x in gente if _es_persona(x) and _valores(x, "P18") and _articulo(x)]
    visitas = await _visitas(cliente, [_articulo(x) for x in gente])
    gente.sort(key=lambda x: (es_voz[x["id"]] == voz, visitas.get(_articulo(x), 0)), reverse=True)
    gente = [_persona(x) for x in gente[:OTROS]]
    fotos = await _fotos(cliente, [x["archivo"] for x in gente])
    articulo = _articulo(e)
    return {
        "personaje": personaje,
        "voz": voz,
        "articulo_url": articulo and "https://es.wikipedia.org/wiki/" + quote(articulo.replace(" ", "_"), safe="/:(),"),
        "otros": [{**x, **fotos[x["archivo"]], "voz": es_voz[x["id"]]} for x in gente if x["archivo"] in fotos],
    }


async def fotos_de_su_epoca(cliente: httpx.AsyncClient, actor: dict, personaje: str, anio: int) -> list[dict]:
    """Las fotos de `actor` en Commons más cercanas a `anio`, para escoger en cuál se parece más al personaje.

    La primera es la que ya tiene, y luego las que mencionan al personaje. Vacío si no hay otras.
    """
    e = (await _entidades(cliente, [actor["id"]]))[actor["id"]]
    categoria = next(iter(_valores(e, "P373")), None)
    if not categoria:
        return []
    nombres = re.findall(r"\w{3,}", normalizar(actor["nombre"]))
    apellidos = nombres[-1:] + [n for n in nombres[1:] if len(n) > 3]
    papel = re.findall(r"\w{4,}", normalizar(personaje))
    menciona = lambda rotulos: any(x in r for x in papel for r in rotulos)
    archivo = _archivo(actor).replace("_", " ")
    la_de_siempre = {
        "archivo": archivo,
        "anio": actor.get("foto_anio"),
        "miniatura": actor["foto_url"].replace(f"/{ANCHO}px-", f"/{MINIATURA}px-"),
        "lo_menciona": menciona([normalizar(archivo)]),
    }
    fotos = {}
    for anios in (range(anio - 3, anio + 9), range(anio + 9, anio + 29)):
        d = await _api(
            cliente,
            COMMONS,
            action="query",
            generator="search",
            gsrnamespace=6,
            gsrsearch=f'deepcat:"{categoria}" filetype:bitmap ({" OR ".join(map(str, anios))})',
            gsrlimit=MAXIMO,
            prop="imageinfo|categories",
            iiprop="url|size|mime|extmetadata",
            iiextmetadatafilter="DateTimeOriginal",
            iiurlwidth=MINIATURA,
            clshow="!hidden",
            cllimit="max",
        )
        for p in d.get("query", {}).get("pages", []):
            info = p["imageinfo"][0]
            archivo = p["title"].removeprefix("File:")
            if archivo == la_de_siempre["archivo"] or info["width"] < MINIATURA or info["mime"] == "image/tiff":
                continue
            # Sus categorías dicen mejor que el título quién sale, de qué año es y si va caracterizado:
            # "Harrison Ford in 2007", "Harrison Ford as Indiana Jones".
            rotulos = [normalizar(x) for x in (archivo, *(c["title"] for c in p.get("categories", [])))]
            suyos = [r for r in rotulos if any(a in r for a in apellidos)]
            if not suyos or any(map(NO_ES_EL.search, rotulos)):
                continue
            fechado = next(filter(None, (re.search(r" in (\d{4})\b", r) for r in suyos)), None)
            tomada = int(fechado[1]) if fechado else _anio(archivo, _dato(info, "DateTimeOriginal"))
            if tomada in anios:
                fotos[archivo] = {
                    "archivo": archivo,
                    "anio": tomada,
                    "miniatura": info["thumburl"],
                    "lo_menciona": menciona(rotulos),
                }
        if len(fotos) >= 3:
            break
    sin_recortar = {a.replace(" (cropped)", "") for a in fotos if " (cropped)" in a}  # basta con su recorte
    otras = [f for a, f in fotos.items() if a not in sin_recortar]
    otras.sort(key=lambda f: (not f["lo_menciona"], abs(f["anio"] - anio)))
    return [la_de_siempre, *otras[:CANDIDATAS]] if otras else []


async def miniaturas(cliente: httpx.AsyncClient, fotos: list[dict]) -> list[dict]:
    """Las mismas fotos con su `contenido` y `tipo`, sin las que no se puedan bajar. La primera no puede faltar."""
    bajadas = []
    for f in fotos:
        try:
            contenido, tipo = await descargar(cliente, f["miniatura"])
        except FuenteNoDisponible as e:
            if e.reintentar_en or not bajadas:
                raise  # nos limitó, o falta la de siempre y no hay con qué comparar
            continue
        bajadas.append({**f, "contenido": contenido, "tipo": tipo})
    return bajadas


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

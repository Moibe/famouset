"""
API de famouset: le das el nombre de un famoso y te regresa su foto.

Arranca con:        uvicorn main:app --reload --port 8009
Docs interactivas:  http://127.0.0.1:8009/docs
"""

import asyncio
from contextlib import asynccontextmanager
from typing import Annotated

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import cache
import ia
import wikimedia
from texto import normalizar

load_dotenv()


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI):
    cache.iniciar()
    # Wikimedia pide no hacerle peticiones en paralelo: van de una en una.
    app.state.turno = asyncio.Lock()
    async with wikimedia.crear_cliente() as cliente:
        app.state.cliente = cliente
        app.state.ia = ia.crear_cliente()
        yield


app = FastAPI(title="famouset", lifespan=ciclo_de_vida)

# Desde el navegador solo la puede leer famouset.splashmix.ink. (Hoy esa página pregunta desde su servidor.)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://famouset.splashmix.ink"],
    allow_methods=["GET"],
)


class Personaje(BaseModel):
    nombre: str
    voz: bool = Field(description="True si le da la voz; False si lo interpreta")
    articulo_url: str | None
    otros: list[str] = Field(description="Los demás que lo interpretan o le dan la voz. Se piden con `actor`.")


class Foto(BaseModel):
    nombre: str
    descripcion: str | None
    foto_url: str
    autor: str | None
    licencia: str | None
    licencia_url: str | None
    fuente_url: str
    personaje: Personaje | None = Field(None, description="Solo si se buscó a un personaje")


Nombre = Annotated[str, Query(min_length=1, max_length=100, description="Nombre del famoso", examples=["Salma Hayek"])]
Actor = Annotated[
    str | None,
    Query(max_length=100, description="Con un personaje, cuál de los `otros` que lo interpretan. Sin esto, el más famoso."),
]


@app.exception_handler(wikimedia.FuenteNoDisponible)
async def fuente_no_disponible(_: Request, e: wikimedia.FuenteNoDisponible):
    return JSONResponse(
        status_code=503,
        content={"detail": "Wikimedia no está disponible en este momento, intenta de nuevo en un rato"},
        headers={"Retry-After": str(e.reintentar_en or 30)},
    )


async def _quien_y_su_foto(nombre: str) -> tuple[dict | None, bool]:
    """(ficha, es provisional). Si nadie se llama así, o es más famoso un personaje, la IA dice de quién se trata.

    Lo provisional se vuelve a buscar al día siguiente: lo que contestó el respaldo y lo que no se encontró.
    """
    cliente = app.state.cliente
    ficha = await wikimedia.buscar(cliente, nombre)
    if ficha:
        return ficha, False
    try:
        quien = await ia.quien_es(app.state.ia, nombre, await wikimedia.pistas(cliente, nombre))
    except ia.NoDisponible:
        return await wikimedia.buscar_parecido(cliente, nombre), True
    # Si la IA no reconoce a nadie, queda quien de verdad se llame así aunque no sea lo más famoso.
    ficha = await wikimedia.buscar(cliente, quien.nombre or nombre, exacto=True)
    if ficha and quien.nombre and quien.personaje:
        try:
            ficha |= await wikimedia.reparto(cliente, quien.personaje, quien.voz, ficha)
        except wikimedia.FuenteNoDisponible:
            return ficha, True  # la foto ya está; mañana se vuelve a buscar con su personaje
    return ficha, ficha is None


async def _revisar(clave: str, nombre: str, ficha: dict) -> None:
    """Vuelve a buscar algo guardado hace 30 días, ya que se contestó, para que nadie espere.

    Si no sale nadie seguro se queda como está, salvo que hayan borrado su foto de Commons.
    """
    if app.state.turno.locked():
        return  # primero quien está esperando una foto; esta se revisa mañana
    async with app.state.turno:
        try:
            nueva, provisional = await _quien_y_su_foto(nombre)
            if not provisional or not await wikimedia.sigue_publicada(app.state.cliente, ficha):
                cache.guardar_ficha(clave, nueva, provisional)
        except wikimedia.FuenteNoDisponible:
            pass  # ya quedó en la bitácora; se intenta mañana


def _elegir(ficha: dict, actor: str) -> dict | None:
    """Con un personaje se guardan juntos todos los que lo interpretan: da al que se pida, o al más famoso."""
    todos = [ficha, *ficha.get("otros", [])]
    elegido = next((x for x in todos if normalizar(x["nombre"]) == actor), None) if actor else ficha
    if not elegido or not ficha.get("personaje"):
        return elegido
    return {
        **elegido,
        "personaje": {
            "nombre": ficha["personaje"],
            "voz": elegido["voz"],
            "articulo_url": ficha["articulo_url"],
            "otros": [x["nombre"] for x in todos if x is not elegido],
        },
    }


async def _buscar(nombre: str, actor: str | None, despues: BackgroundTasks) -> dict:
    clave = normalizar(nombre)
    if not clave:
        raise HTTPException(422, "Falta el nombre")
    nombre = " ".join(nombre.split())
    en_cache, ficha = cache.leer_ficha(clave)
    if not en_cache:
        async with app.state.turno:
            # Otra petición pudo haberlo buscado mientras esta esperaba su turno.
            en_cache, ficha = cache.leer_ficha(clave)
            if not en_cache:
                ficha, provisional = await _quien_y_su_foto(nombre)
                cache.guardar_ficha(clave, ficha, provisional)
    elif cache.toca_revisar(clave):
        despues.add_task(_revisar, clave, nombre, ficha)
    if not ficha:
        raise HTTPException(404, f"No encontré una foto de «{nombre}»")
    elegido = _elegir(ficha, normalizar(actor or ""))
    if not elegido:
        raise HTTPException(404, f"No encontré a «{actor}» entre quienes interpretan a «{nombre}»")
    return elegido


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/foto", response_model=Foto)
async def foto(nombre: Nombre, despues: BackgroundTasks, actor: Actor = None):
    """Datos de la foto en JSON. Si hay homónimos, regresa al más famoso."""
    return await _buscar(nombre, actor, despues)


@app.get("/foto/imagen", response_class=Response, responses={200: {"content": {"image/*": {}}}})
async def foto_imagen(nombre: Nombre, despues: BackgroundTasks, actor: Actor = None):
    """La pura imagen, lista para usarse en un `<img src>`."""
    url = (await _buscar(nombre, actor, despues))["foto_url"]
    imagen = cache.leer_imagen(url)
    if not imagen:
        async with app.state.turno:
            imagen = cache.leer_imagen(url)
            if not imagen:
                imagen = await wikimedia.descargar(app.state.cliente, url)
                cache.guardar_imagen(url, *imagen)
    contenido, tipo = imagen
    return Response(contenido, media_type=tipo, headers={"Cache-Control": "public, max-age=86400"})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8009, reload=True)

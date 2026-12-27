"""
Caché en SQLite (famouset.db): Wikimedia limita a quien pregunta muy seguido.

Se puede borrar el archivo cuando sea; se vuelve a llenar solo.
"""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

RUTA = Path(__file__).with_name("famouset.db")

DIA = 24 * 60 * 60
VIGENCIA = 30 * DIA
VIGENCIA_SIN_RESULTADO = DIA

# Súbelo cuando cambie la forma de elegir a la persona: así se vuelve a buscar lo guardado con la anterior.
REGLAS = 2


def _conectar() -> sqlite3.Connection:
    return sqlite3.connect(RUTA)


def iniciar() -> None:
    with closing(_conectar()) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS fichas (nombre TEXT PRIMARY KEY, ficha TEXT, guardado REAL NOT NULL)")
        con.execute(
            "CREATE TABLE IF NOT EXISTS imagenes (url TEXT PRIMARY KEY, contenido BLOB NOT NULL, tipo TEXT NOT NULL)"
        )
        if con.execute("PRAGMA user_version").fetchone()[0] != REGLAS:
            con.execute("DELETE FROM fichas")
            con.execute(f"PRAGMA user_version = {REGLAS}")


def leer_ficha(nombre: str) -> tuple[bool, dict | None]:
    """(está en caché, ficha). Una ficha None en caché significa "ya se buscó y no hay"."""
    with closing(_conectar()) as con:
        fila = con.execute("SELECT ficha, guardado FROM fichas WHERE nombre = ?", (nombre,)).fetchone()
    if not fila:
        return False, None
    ficha = json.loads(fila[0]) if fila[0] else None
    vigencia = VIGENCIA if ficha else VIGENCIA_SIN_RESULTADO
    if time.time() - fila[1] > vigencia:
        return False, None
    return True, ficha


def guardar_ficha(nombre: str, ficha: dict | None) -> None:
    texto = json.dumps(ficha, ensure_ascii=False) if ficha else None
    with closing(_conectar()) as con, con:
        con.execute("INSERT OR REPLACE INTO fichas VALUES (?, ?, ?)", (nombre, texto, time.time()))


def leer_imagen(url: str) -> tuple[bytes, str] | None:
    with closing(_conectar()) as con:
        return con.execute("SELECT contenido, tipo FROM imagenes WHERE url = ?", (url,)).fetchone()


def guardar_imagen(url: str, contenido: bytes, tipo: str) -> None:
    with closing(_conectar()) as con, con:
        con.execute("INSERT OR REPLACE INTO imagenes VALUES (?, ?, ?)", (url, contenido, tipo))

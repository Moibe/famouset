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
VIGENCIA_PROVISIONAL = DIA

# Súbelo cuando cambie la forma de elegir a la persona: así se vuelve a buscar lo guardado con la anterior.
REGLAS = 3


def _conectar() -> sqlite3.Connection:
    return sqlite3.connect(RUTA)


def iniciar() -> None:
    with closing(_conectar()) as con, con:
        if con.execute("PRAGMA user_version").fetchone()[0] != REGLAS:
            con.execute("DROP TABLE IF EXISTS fichas")
            con.execute(f"PRAGMA user_version = {REGLAS}")
        con.execute("CREATE TABLE IF NOT EXISTS fichas (nombre TEXT PRIMARY KEY, ficha TEXT, vence REAL NOT NULL)")
        con.execute(
            "CREATE TABLE IF NOT EXISTS imagenes (url TEXT PRIMARY KEY, contenido BLOB NOT NULL, tipo TEXT NOT NULL)"
        )
        con.execute("CREATE TABLE IF NOT EXISTS consultas_ia (dia TEXT PRIMARY KEY, cuantas INTEGER NOT NULL)")


def leer_ficha(nombre: str) -> tuple[bool, dict | None]:
    """(está en caché, ficha). Una ficha None en caché significa "ya se buscó y no hay"."""
    with closing(_conectar()) as con:
        fila = con.execute("SELECT ficha, vence FROM fichas WHERE nombre = ?", (nombre,)).fetchone()
    if not fila or time.time() > fila[1]:
        return False, None
    return True, json.loads(fila[0]) if fila[0] else None


def guardar_ficha(nombre: str, ficha: dict | None, provisional: bool) -> None:
    texto = json.dumps(ficha, ensure_ascii=False) if ficha else None
    vence = time.time() + (VIGENCIA_PROVISIONAL if provisional else VIGENCIA)
    with closing(_conectar()) as con, con:
        con.execute("INSERT OR REPLACE INTO fichas VALUES (?, ?, ?)", (nombre, texto, vence))


def contar_consulta_ia(maximo: int) -> bool:
    """Suma una consulta a las de hoy. False si ya se llegó al máximo."""
    hoy = time.strftime("%Y-%m-%d")
    with closing(_conectar()) as con, con:
        con.execute("INSERT OR IGNORE INTO consultas_ia VALUES (?, 0)", (hoy,))
        suma = "UPDATE consultas_ia SET cuantas = cuantas + 1 WHERE dia = ? AND cuantas < ?"
        return con.execute(suma, (hoy, maximo)).rowcount == 1


def leer_imagen(url: str) -> tuple[bytes, str] | None:
    with closing(_conectar()) as con:
        return con.execute("SELECT contenido, tipo FROM imagenes WHERE url = ?", (url,)).fetchone()


def guardar_imagen(url: str, contenido: bytes, tipo: str) -> None:
    with closing(_conectar()) as con, con:
        con.execute("INSERT OR REPLACE INTO imagenes VALUES (?, ?, ?)", (url, contenido, tipo))

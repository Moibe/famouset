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
# Lo encontrado se queda para siempre; cada 30 días se revisa si la persona o su foto cambiaron.
REVISION = 30 * DIA
# Lo provisional (lo que no se encontró o contestó el respaldo) solo sirve un día.
VIGENCIA_PROVISIONAL = DIA

# Súbelo cuando cambie la tabla o la forma de elegir a la persona: borra lo guardado para que se vuelva a buscar.
REGLAS = 5


def _conectar() -> sqlite3.Connection:
    return sqlite3.connect(RUTA)


def iniciar() -> None:
    with closing(_conectar()) as con, con:
        if con.execute("PRAGMA user_version").fetchone()[0] != REGLAS:
            con.execute("DROP TABLE IF EXISTS fichas")
            con.execute(f"PRAGMA user_version = {REGLAS}")
        con.execute(
            "CREATE TABLE IF NOT EXISTS fichas"
            " (nombre TEXT PRIMARY KEY, ficha TEXT, vence REAL NOT NULL, provisional INTEGER NOT NULL)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS imagenes (url TEXT PRIMARY KEY, contenido BLOB NOT NULL, tipo TEXT NOT NULL)"
        )
        con.execute("CREATE TABLE IF NOT EXISTS consultas_ia (dia TEXT PRIMARY KEY, cuantas INTEGER NOT NULL)")


def leer_ficha(nombre: str) -> tuple[bool, dict | None]:
    """(está en caché, ficha). Una ficha None en caché significa "ya se buscó y no hay"."""
    vigente = "SELECT ficha FROM fichas WHERE nombre = ? AND (NOT provisional OR vence > ?)"
    with closing(_conectar()) as con:
        fila = con.execute(vigente, (nombre, time.time())).fetchone()
    if not fila:
        return False, None
    return True, json.loads(fila[0]) if fila[0] else None


def guardar_ficha(nombre: str, ficha: dict | None, provisional: bool) -> None:
    texto = json.dumps(ficha, ensure_ascii=False) if ficha else None
    vence = time.time() + (VIGENCIA_PROVISIONAL if provisional else REVISION)
    with closing(_conectar()) as con, con:
        con.execute("INSERT OR REPLACE INTO fichas VALUES (?, ?, ?, ?)", (nombre, texto, vence, provisional))


def actualizar_ficha(nombre: str, ficha: dict) -> None:
    """Cambia lo guardado sin mover cuándo se revisa ni si es provisional."""
    with closing(_conectar()) as con, con:
        con.execute("UPDATE fichas SET ficha = ? WHERE nombre = ?", (json.dumps(ficha, ensure_ascii=False), nombre))


def toca_revisar(nombre: str) -> bool:
    """True si lo encontrado ya cumplió 30 días. De una vez deja la siguiente revisión para mañana, por si esta falla."""
    ahora = time.time()
    aplaza = "UPDATE fichas SET vence = ? WHERE nombre = ? AND NOT provisional AND vence < ?"
    with closing(_conectar()) as con, con:
        return con.execute(aplaza, (ahora + DIA, nombre, ahora)).rowcount == 1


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

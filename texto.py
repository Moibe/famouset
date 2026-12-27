import re
import unicodedata


def normalizar(texto: str) -> str:
    """ "  José  JOSÉ " -> "jose jose": sin acentos, mayúsculas ni espacios de más."""
    sin_acentos = "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c))
    return " ".join(sin_acentos.casefold().split())


def sin_aclaracion(titulo: str) -> str:
    """ "Belinda (cantante)" -> "Belinda": así distingue Wikipedia a los homónimos."""
    return re.sub(r"\s*\([^)]*\)$", "", titulo.strip())

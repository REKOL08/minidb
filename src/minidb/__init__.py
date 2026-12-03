"""minidb: un motor de base de datos relacional escrito desde cero para aprender cómo funcionan por dentro."""

from .engine import Database, Result
from .sql import SQLError

__version__ = "0.1.0"
__all__ = ["Database", "Result", "SQLError", "connect"]


def connect(path: str = ":memory:", cache_pages: int = 256) -> Database:
    """Abre (o crea) una base minidb. Sin argumentos vive solo en memoria."""
    return Database(path, cache_pages)

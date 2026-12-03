"""Paginador: el archivo es una secuencia de páginas de 4 KB con una caché LRU encima.

Política *no-steal*: las páginas modificadas quedan en memoria hasta el ``commit``. Así un ``rollback``
solo tiene que descartarlas, y el archivo en disco nunca contiene cambios sin confirmar.

Páginas libres: las páginas que se dejan de usar (una tabla eliminada, un nodo fusionado) forman una lista
enlazada cuyo inicio está en el encabezado. ``allocate()`` toma de ahí antes de agrandar el archivo.
Cada página libre guarda ``b"FREE"`` y el número de la siguiente.
"""

from __future__ import annotations

import io
import os
import struct
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

PAGE_SIZE = 4096
MAGIC = b"MINIDB01"
# magic, cantidad de páginas, raíz del catálogo, primera página libre, cantidad de páginas libres.
# Los archivos de la v0.1 tienen ceros en los dos últimos campos: lista libre vacía.
_HEADER = struct.Struct("<8sIIII")
_FREE = struct.Struct("<4sI")


@dataclass
class Stats:
    """Contadores que alimentan el modo explicación."""

    disk_reads: int = 0
    cache_hits: int = 0
    disk_writes: int = 0
    nodes_visited: int = 0

    def copy(self) -> Stats:
        return Stats(self.disk_reads, self.cache_hits, self.disk_writes, self.nodes_visited)

    def __sub__(self, other: Stats) -> Stats:
        return Stats(self.disk_reads - other.disk_reads, self.cache_hits - other.cache_hits,
                     self.disk_writes - other.disk_writes, self.nodes_visited - other.nodes_visited)


class Pager:
    def __init__(self, path: str | Path = ":memory:", cache_pages: int = 256):
        self.path = str(path)
        self.cache_pages = max(cache_pages, 8)
        self.stats = Stats()
        self.wal = None  # se conecta desde storage.wal cuando el archivo está en disco
        self._cache: OrderedDict[int, bytearray] = OrderedDict()
        self._dirty: set[int] = set()
        self.nodes: dict[int, object] = {}  # nodos ya decodificados por el árbol B+ (se invalidan al escribir)
        if self.path == ":memory:":
            self.file = io.BytesIO()
            nuevo = True
        else:
            nuevo = not os.path.exists(self.path) or os.path.getsize(self.path) == 0
            self.file = open(self.path, "w+b" if nuevo else "r+b")  # noqa: SIM115 - vive con el Pager
        if nuevo:
            self.page_count = 1
            self.catalog_root = 0
            self.free_head = 0
            self.free_count = 0
            self.file.write(self._header_page())
            self.file.flush()
        else:
            self._load_header()

    # ------------------------------------------------------------------ encabezado
    def _header_page(self) -> bytes:
        return _HEADER.pack(MAGIC, self.page_count, self.catalog_root, self.free_head, self.free_count).ljust(PAGE_SIZE, b"\0")

    def _load_header(self) -> None:
        self.file.seek(0)
        raw = self.file.read(PAGE_SIZE)
        if len(raw) < _HEADER.size:
            raise ValueError(f"{self.path} no es una base minidb (archivo truncado)")
        magic, self.page_count, self.catalog_root, self.free_head, self.free_count = _HEADER.unpack_from(raw)
        if magic != MAGIC:
            raise ValueError(f"{self.path} no es una base minidb")

    def set_catalog_root(self, page_no: int) -> None:
        self.catalog_root = page_no
        self._write_header()

    def _write_header(self) -> None:
        self.write(0, self._header_page())

    # ------------------------------------------------------------------ páginas
    def read(self, page_no: int) -> bytearray:
        if not 0 <= page_no < self.page_count:
            raise IndexError(f"Página {page_no} fuera de rango (hay {self.page_count})")
        page = self._cache.get(page_no)
        if page is not None:
            self._cache.move_to_end(page_no)
            self.stats.cache_hits += 1
            return page
        self.file.seek(page_no * PAGE_SIZE)
        page = bytearray(self.file.read(PAGE_SIZE).ljust(PAGE_SIZE, b"\0"))
        self.stats.disk_reads += 1
        self._put(page_no, page)
        return page

    def write(self, page_no: int, data: bytes | bytearray) -> None:
        if len(data) != PAGE_SIZE:
            raise ValueError("Una página debe medir exactamente PAGE_SIZE bytes")
        self._dirty.add(page_no)  # antes de _put: una página sucia nunca se expulsa
        self.nodes.pop(page_no, None)
        self._put(page_no, bytearray(data))

    def allocate(self) -> int:
        """Entrega una página en blanco: primero reutiliza una libre y solo si no hay agranda el archivo."""
        if self.free_head:
            page_no = self.free_head
            tag, nxt = _FREE.unpack_from(self.read(page_no))
            if tag != b"FREE":
                raise ValueError(f"Lista de páginas libres dañada en la página {page_no}")
            self.free_head = nxt
            self.free_count -= 1
        else:
            page_no = self.page_count
            self.page_count += 1
        self.write(page_no, bytes(PAGE_SIZE))
        self._write_header()
        return page_no

    def free(self, page_no: int) -> None:
        """Devuelve una página a la lista libre para que ``allocate()`` la reutilice."""
        if not 0 < page_no < self.page_count:
            raise IndexError(f"No se puede liberar la página {page_no}")
        self.write(page_no, _FREE.pack(b"FREE", self.free_head).ljust(PAGE_SIZE, b"\0"))
        self.free_head = page_no
        self.free_count += 1
        self._write_header()

    def _put(self, page_no: int, page: bytearray) -> None:
        self._cache[page_no] = page
        self._cache.move_to_end(page_no)
        # Expulsa páginas limpias (las sucias están fijas hasta el commit).
        while len(self._cache) > self.cache_pages:
            victima = next((p for p in self._cache if p not in self._dirty and p != page_no), None)
            if victima is None:
                break
            del self._cache[victima]
            self.nodes.pop(victima, None)

    @property
    def dirty_pages(self) -> int:
        return len(self._dirty)

    # ------------------------------------------------------------------ transacciones
    def commit(self) -> None:
        if not self._dirty:
            return
        pages = {p: bytes(self._cache[p]) for p in sorted(self._dirty)}
        if self.wal is not None:
            self.wal.append_commit(pages)  # 1) primero el registro, con fsync
        for page_no, data in pages.items():  # 2) luego el archivo de datos
            self.file.seek(page_no * PAGE_SIZE)
            self.file.write(data)
            self.stats.disk_writes += 1
        self.file.flush()
        if not isinstance(self.file, io.BytesIO):
            os.fsync(self.file.fileno())
        if self.wal is not None:
            self.wal.checkpoint()  # 3) ya está en el archivo: el registro se puede vaciar
        self._dirty.clear()

    def rollback(self) -> None:
        for page_no in self._dirty:
            self._cache.pop(page_no, None)
            self.nodes.pop(page_no, None)
        self._dirty.clear()
        self._load_header()

    def reload(self) -> None:
        """Olvida la caché y vuelve a leer el encabezado (tras una recuperación)."""
        self._cache.clear()
        self.nodes.clear()
        self._dirty.clear()
        self._load_header()

    def close(self) -> None:
        if self.wal is not None:
            self.wal.close()
        if not self.file.closed:
            self.file.close()

"""Registro de escritura anticipada (WAL, *write-ahead log*).

Regla de oro: **ninguna página confirmada llega al archivo de datos sin estar antes, completa, en el
registro**. El commit sigue tres pasos:

1. Se agregan al archivo ``<base>-wal`` las imágenes completas de las páginas modificadas, cada una con su
   suma de verificación CRC32, y al final un registro ``CMIT``. Luego ``fsync``.
2. Se escriben esas páginas en el archivo de datos y se hace ``fsync``.
3. Se vacía el registro (*checkpoint*).

Si el proceso muere en el paso 2, el archivo de datos puede quedar a medias, pero al abrir la base se
**rehacen** (redo) las transacciones que tienen su ``CMIT`` en el registro. Si muere en el paso 1, el
registro termina en un marco incompleto o sin ``CMIT``: esa transacción nunca se confirmó y se descarta.

Formato:
    marco:   b"PAGE" + página:I + crc32:I + 4096 bytes
    commit:  b"CMIT" + cantidad de marcos:I + crc32 de los crc anteriores:I
"""

from __future__ import annotations

import os
import struct
import zlib

from .pager import PAGE_SIZE

_FRAME = struct.Struct("<4sII")


class WAL:
    def __init__(self, path: str):
        self.path = path
        self.file = open(path, "a+b")  # noqa: SIM115 - vive mientras la base esté abierta

    def append_commit(self, pages: dict[int, bytes]) -> None:
        out = bytearray()
        crcs = []
        for page_no, data in pages.items():
            crc = zlib.crc32(data)
            crcs.append(crc)
            out += _FRAME.pack(b"PAGE", page_no, crc) + data
        out += _FRAME.pack(b"CMIT", len(pages), zlib.crc32(struct.pack(f"<{len(crcs)}I", *crcs)))
        self.file.seek(0, os.SEEK_END)
        self.file.write(out)
        self.file.flush()
        os.fsync(self.file.fileno())

    def checkpoint(self) -> None:
        self.file.truncate(0)
        self.file.flush()
        os.fsync(self.file.fileno())

    def committed_transactions(self) -> list[dict[int, bytes]]:
        """Lee el registro y devuelve las transacciones completas; ignora una cola rota o sin confirmar."""
        self.file.seek(0)
        raw = self.file.read()
        txs: list[dict[int, bytes]] = []
        pending: dict[int, bytes] = {}
        crcs: list[int] = []
        frames = 0
        off = 0
        while off + _FRAME.size <= len(raw):
            tag, a, b = _FRAME.unpack_from(raw, off)
            off += _FRAME.size
            if tag == b"PAGE":
                data = raw[off:off + PAGE_SIZE]
                if len(data) < PAGE_SIZE or zlib.crc32(data) != b:
                    break  # marco incompleto o dañado: aquí termina lo confiable
                pending[a] = data
                crcs.append(b)
                frames += 1
                off += PAGE_SIZE
            elif tag == b"CMIT":
                if a != frames or zlib.crc32(struct.pack(f"<{len(crcs)}I", *crcs)) != b:
                    break
                txs.append(pending)
                pending, crcs, frames = {}, [], 0
            else:
                break
        return txs

    def recover(self, data_file) -> tuple[int, int]:
        """Rehace en ``data_file`` las transacciones confirmadas. Devuelve (transacciones, páginas)."""
        txs = self.committed_transactions()
        pages: dict[int, bytes] = {}
        for tx in txs:
            pages.update(tx)
        for page_no, data in sorted(pages.items()):
            data_file.seek(page_no * PAGE_SIZE)
            data_file.write(data)
        if pages:
            data_file.flush()
            os.fsync(data_file.fileno())
        self.checkpoint()
        return len(txs), len(pages)

    def close(self) -> None:
        if not self.file.closed:
            self.file.close()

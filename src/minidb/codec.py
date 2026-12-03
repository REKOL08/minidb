"""Codificación binaria de tuplas (llaves y filas) y orden total entre valores.

Formato: 1 byte con la cantidad de valores y, por cada valor, 1 byte de tipo seguido de su contenido.
"""

from __future__ import annotations

import struct

_NULL, _INT, _REAL, _TEXT = 0, 1, 2, 3


def encode(values: tuple) -> bytes:
    if len(values) > 255:
        raise ValueError("Una tupla admite como máximo 255 valores")
    out = bytearray([len(values)])
    for v in values:
        if v is None:
            out.append(_NULL)
        elif isinstance(v, int):
            if not -(2**63) <= int(v) < 2**63:
                raise ValueError(f"Entero fuera de rango (64 bits): {v}")
            out.append(_INT)
            out += struct.pack("<q", int(v))
        elif isinstance(v, float):
            out.append(_REAL)
            out += struct.pack("<d", v)
        elif isinstance(v, str):
            data = v.encode("utf-8")
            if len(data) > 65535:
                raise ValueError("Texto demasiado largo (máximo 64 KB)")
            out.append(_TEXT)
            out += struct.pack("<H", len(data)) + data
        else:
            raise TypeError(f"Tipo no soportado: {type(v).__name__}")
    return bytes(out)


def decode(data: bytes | memoryview, offset: int = 0) -> tuple[tuple, int]:
    """Decodifica una tupla desde ``offset``. Devuelve (tupla, offset siguiente)."""
    n = data[offset]
    offset += 1
    values = []
    for _ in range(n):
        tag = data[offset]
        offset += 1
        if tag == _NULL:
            values.append(None)
        elif tag == _INT:
            values.append(struct.unpack_from("<q", data, offset)[0])
            offset += 8
        elif tag == _REAL:
            values.append(struct.unpack_from("<d", data, offset)[0])
            offset += 8
        elif tag == _TEXT:
            (length,) = struct.unpack_from("<H", data, offset)
            offset += 2
            values.append(bytes(data[offset:offset + length]).decode("utf-8"))
            offset += length
        else:
            raise ValueError(f"Byte de tipo desconocido: {tag}")
    return tuple(values), offset


def sort_key(values: tuple) -> tuple:
    """Llave de orden total: NULL va antes que cualquier valor; números y textos no se mezclan en una columna."""
    return tuple((0, 0) if v is None else (1, v) for v in values)

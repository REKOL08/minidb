"""Árbol B+ persistente sobre páginas.

- Las hojas guardan (llave, valor) ordenados y apuntan a la hoja siguiente: los recorridos por rango
  son secuenciales.
- Los nodos internos guardan llaves separadoras y punteros a hijos.
- Los nodos se dividen por tamaño en bytes (no por cantidad), así filas de distinto tamaño caben bien.
- La página raíz nunca cambia: cuando la raíz se divide, su contenido se mueve a páginas nuevas y la
  raíz pasa a ser un nodo interno. Así el catálogo solo guarda un número de página por árbol.
- Borrar no reequilibra (como muchos motores reales con borrado perezoso): las hojas pueden quedar
  medio vacías, pero el árbol sigue siendo correcto.

Página de un nodo:
    hoja:    [1][n:H][siguiente:I] + n x (llave codificada, largo:H, valor)
    interno: [2][n:H][hijo0:I]     + n x (llave codificada, hijo:I)
"""

from __future__ import annotations

import bisect
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field

from .codec import decode, encode, sort_key
from .pager import PAGE_SIZE, Pager

LEAF, INTERNAL = 1, 2
_HEAD = struct.Struct("<BHI")
MAX_ENTRY = PAGE_SIZE // 4  # garantiza que un nodo dividido siempre quepa en dos páginas


class DuplicateKeyError(KeyError):
    pass


@dataclass
class Node:
    kind: int
    keys: list[tuple] = field(default_factory=list)
    values: list[bytes] = field(default_factory=list)  # hojas
    children: list[int] = field(default_factory=list)  # internos
    next_leaf: int = 0

    @property
    def is_leaf(self) -> bool:
        return self.kind == LEAF

    def size(self) -> int:
        total = _HEAD.size
        if self.is_leaf:
            for k, v in zip(self.keys, self.values):
                total += len(encode(k)) + 2 + len(v)
        else:
            total += sum(len(encode(k)) + 4 for k in self.keys)
        return total

    def to_page(self) -> bytes:
        out = bytearray()
        if self.is_leaf:
            out += _HEAD.pack(LEAF, len(self.keys), self.next_leaf)
            for k, v in zip(self.keys, self.values):
                out += encode(k) + struct.pack("<H", len(v)) + v
        else:
            out += _HEAD.pack(INTERNAL, len(self.keys), self.children[0])
            for k, c in zip(self.keys, self.children[1:]):
                out += encode(k) + struct.pack("<I", c)
        if len(out) > PAGE_SIZE:  # pragma: no cover - lo evita la división por tamaño
            raise ValueError("El nodo no cabe en una página")
        return bytes(out.ljust(PAGE_SIZE, b"\0"))

    @classmethod
    def from_page(cls, page: bytes | bytearray) -> Node:
        kind, n, ptr = _HEAD.unpack_from(page)
        if kind not in (LEAF, INTERNAL):
            raise ValueError(f"Página corrupta: tipo de nodo {kind}")
        node = cls(kind)
        off = _HEAD.size
        if kind == LEAF:
            node.next_leaf = ptr
            for _ in range(n):
                k, off = decode(page, off)
                (length,) = struct.unpack_from("<H", page, off)
                off += 2
                node.keys.append(k)
                node.values.append(bytes(page[off:off + length]))
                off += length
        else:
            node.children.append(ptr)
            for _ in range(n):
                k, off = decode(page, off)
                (child,) = struct.unpack_from("<I", page, off)
                off += 4
                node.keys.append(k)
                node.children.append(child)
        return node


class BTree:
    def __init__(self, pager: Pager, root: int):
        self.pager = pager
        self.root = root

    @classmethod
    def create(cls, pager: Pager) -> BTree:
        root = pager.allocate()
        pager.write(root, Node(LEAF).to_page())
        return cls(pager, root)

    # ------------------------------------------------------------------ E/S de nodos
    def _load(self, page_no: int) -> Node:
        self.pager.stats.nodes_visited += 1
        page = self.pager.read(page_no)  # cuenta la lectura (disco o caché) aunque el nodo ya esté decodificado
        node = self.pager.nodes.get(page_no)
        if node is None:
            node = Node.from_page(page)
            self.pager.nodes[page_no] = node
        return node

    def _store(self, page_no: int, node: Node) -> None:
        self.pager.write(page_no, node.to_page())

    @staticmethod
    def _child_index(node: Node, key: tuple) -> int:
        return bisect.bisect_right(node.keys, sort_key(key), key=sort_key)

    # ------------------------------------------------------------------ búsqueda
    def _find_leaf(self, key: tuple | None) -> tuple[int, Node]:
        page_no = self.root
        node = self._load(page_no)
        while not node.is_leaf:
            idx = 0 if key is None else self._child_index(node, key)
            page_no = node.children[idx]
            node = self._load(page_no)
        return page_no, node

    def get(self, key: tuple) -> bytes | None:
        _, leaf = self._find_leaf(key)
        i = bisect.bisect_left(leaf.keys, sort_key(key), key=sort_key)
        if i < len(leaf.keys) and leaf.keys[i] == key:
            return leaf.values[i]
        return None

    def scan(self, start: tuple | None = None, end: tuple | None = None,
             include_start: bool = True, include_end: bool = True) -> Iterator[tuple[tuple, bytes]]:
        """Recorre en orden las llaves entre ``start`` y ``end`` (None = sin límite)."""
        _, leaf = self._find_leaf(start)
        i = 0
        if start is not None:
            sk = sort_key(start)
            i = (bisect.bisect_left if include_start else bisect.bisect_right)(leaf.keys, sk, key=sort_key)
        end_key = sort_key(end) if end is not None else None
        while True:
            while i < len(leaf.keys):
                k = leaf.keys[i]
                if end_key is not None:
                    ks = sort_key(k[:len(end)])
                    if ks > end_key or (ks == end_key and not include_end):
                        return
                yield k, leaf.values[i]
                i += 1
            if not leaf.next_leaf:
                return
            leaf = self._load(leaf.next_leaf)
            i = 0

    def scan_prefix(self, prefix: tuple) -> Iterator[tuple[tuple, bytes]]:
        """Todas las llaves que empiezan por ``prefix`` (usado por los índices secundarios)."""
        for k, v in self.scan(prefix):
            if k[:len(prefix)] != prefix:
                return
            yield k, v

    def pages(self) -> list[int]:
        """Todas las páginas del árbol (raíz incluida)."""
        out, pending = [], [self.root]
        while pending:
            page_no = pending.pop()
            out.append(page_no)
            node = self._load(page_no)
            if not node.is_leaf:
                pending.extend(node.children)
        return out

    def drop(self) -> int:
        """Libera todas las páginas del árbol. Devuelve cuántas quedaron libres."""
        pages = self.pages()
        for page_no in pages:
            self.pager.free(page_no)
        return len(pages)

    def height(self) -> int:
        h, node = 1, self._load(self.root)
        while not node.is_leaf:
            node = self._load(node.children[0])
            h += 1
        return h

    def shape(self) -> dict:
        """Forma del árbol: altura, hojas, nodos internos, entradas y llenado promedio de las páginas."""
        stats = {"height": self.height(), "leaves": 0, "internal": 0, "entries": 0}
        used = 0
        pending = [self.root]
        while pending:
            node = self._load(pending.pop())
            used += node.size()
            if node.is_leaf:
                stats["leaves"] += 1
                stats["entries"] += len(node.keys)
            else:
                stats["internal"] += 1
                pending.extend(node.children)
        stats["fill"] = 100 * used / ((stats["leaves"] + stats["internal"]) * PAGE_SIZE)
        return stats

    # ------------------------------------------------------------------ inserción
    def insert(self, key: tuple, value: bytes, replace: bool = False) -> None:
        if len(encode(key)) + len(value) + 2 > MAX_ENTRY:
            raise ValueError(f"La fila es demasiado grande (máximo {MAX_ENTRY} bytes por fila)")
        split = self._insert(self.root, key, value, replace)
        if split is None:
            return
        # La raíz se dividió: su mitad izquierda pasa a una página nueva y la raíz queda como interno.
        sep, right_page = split
        left_page = self.pager.allocate()
        self.pager.write(left_page, self.pager.read(self.root))
        root = Node(INTERNAL, keys=[sep], children=[left_page, right_page])
        self._store(self.root, root)

    def _insert(self, page_no: int, key: tuple, value: bytes, replace: bool):
        node = self._load(page_no)
        if node.is_leaf:
            sk = sort_key(key)
            i = bisect.bisect_left(node.keys, sk, key=sort_key)
            if i < len(node.keys) and node.keys[i] == key:
                if not replace:
                    raise DuplicateKeyError(key)
                node.values[i] = value
            else:
                node.keys.insert(i, key)
                node.values.insert(i, value)
            return self._maybe_split(page_no, node)
        idx = self._child_index(node, key)
        split = self._insert(node.children[idx], key, value, replace)
        if split is None:
            return None
        sep, new_page = split
        node.keys.insert(idx, sep)
        node.children.insert(idx + 1, new_page)
        return self._maybe_split(page_no, node)

    def _maybe_split(self, page_no: int, node: Node):
        if node.size() <= PAGE_SIZE:
            self._store(page_no, node)
            return None
        mid = len(node.keys) // 2
        right_page = self.pager.allocate()
        if node.is_leaf:
            right = Node(LEAF, node.keys[mid:], node.values[mid:], next_leaf=node.next_leaf)
            node.keys, node.values, node.next_leaf = node.keys[:mid], node.values[:mid], right_page
            sep = right.keys[0]
        else:
            sep = node.keys[mid]
            right = Node(INTERNAL, node.keys[mid + 1:], children=node.children[mid + 1:])
            node.keys, node.children = node.keys[:mid], node.children[:mid + 1]
        self._store(page_no, node)
        self._store(right_page, right)
        return sep, right_page

    # ------------------------------------------------------------------ borrado
    def delete(self, key: tuple) -> bool:
        page_no, leaf = self._find_leaf(key)
        i = bisect.bisect_left(leaf.keys, sort_key(key), key=sort_key)
        if i < len(leaf.keys) and leaf.keys[i] == key:
            del leaf.keys[i]
            del leaf.values[i]
            self._store(page_no, leaf)
            return True
        return False

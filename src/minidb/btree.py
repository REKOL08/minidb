"""Árbol B+ persistente sobre páginas.

- Las hojas guardan (llave, valor) ordenados y apuntan a la hoja siguiente: los recorridos por rango
  son secuenciales.
- Los nodos internos guardan llaves separadoras y punteros a hijos.
- Los nodos se dividen por tamaño en bytes (no por cantidad), así filas de distinto tamaño caben bien.
- La página raíz nunca cambia: cuando la raíz se divide, su contenido se mueve a páginas nuevas y la
  raíz pasa a ser un nodo interno. Así el catálogo solo guarda un número de página por árbol.
- Al borrar, un nodo que queda a menos de la mitad se fusiona con sus vecinos si caben juntos en una
  página (la que sobra vuelve a la lista de páginas libres); si no caben y bajó del 25 % de llenado, pide
  llaves prestadas a un hermano. Si la raíz queda con un solo hijo, ese hijo
  sube a la raíz y el árbol pierde un nivel.

- Una entrada que no cabe en un cuarto de página (por ejemplo, una fila con un texto largo) guarda en la
  hoja solo el inicio del valor y un puntero a una cadena de páginas de desbordamiento (*overflow*) con
  el resto. En la página, el bit alto del largo marca esas entradas.

Página de un nodo:
    hoja:    [1][n:H][siguiente:I] + n x (llave codificada, largo:H, valor)
    interno: [2][n:H][hijo0:I]     + n x (llave codificada, hijo:I)
Entrada desbordada (largo con el bit 0x8000): [largo total:I][primera página:I] + inicio del valor
Página de desbordamiento: [siguiente:I][bytes:H] + trozo del valor
"""

from __future__ import annotations

import bisect
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache

from .codec import decode, encode, sort_key
from .pager import PAGE_SIZE, Pager

LEAF, INTERNAL = 1, 2
_HEAD = struct.Struct("<BHI")
MAX_ENTRY = PAGE_SIZE // 4  # garantiza que un nodo dividido siempre quepa en dos páginas
MIN_FILL = PAGE_SIZE // 4  # por debajo de este llenado un nodo pide llaves prestadas a un hermano
OVERFLOW_FLAG = 0x8000
OVERFLOW_PREFIX = 100  # bytes del valor que se quedan en la hoja
_OVF_STUB = struct.Struct("<II")  # largo total, primera página de la cadena
_OVF_PAGE = struct.Struct("<IH")  # siguiente página, bytes útiles
OVERFLOW_CHUNK = PAGE_SIZE - _OVF_PAGE.size
MERGE_FILL = PAGE_SIZE // 2  # por debajo de este llenado un nodo intenta fusionarse con un vecino si caben juntos


class DuplicateKeyError(KeyError):
    pass


class Overflow(bytes):
    """Valor guardado en la hoja cuando la entrada se desborda: largo total, primera página e inicio."""

    @property
    def total(self) -> int:
        return _OVF_STUB.unpack_from(self)[0]

    @property
    def first_page(self) -> int:
        return _OVF_STUB.unpack_from(self)[1]


@lru_cache(maxsize=1 << 16)
def _encoded_len(key: tuple) -> int:
    # Seguro aunque (1,) == (1.0,) == (True,) compartan entrada: enteros y reales ocupan lo mismo (9 bytes).
    return len(encode(key))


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
                total += _encoded_len(k) + 2 + len(v)
        else:
            total += sum(_encoded_len(k) + 4 for k in self.keys)
        return total

    def to_page(self) -> bytes:
        out = bytearray()
        if self.is_leaf:
            out += _HEAD.pack(LEAF, len(self.keys), self.next_leaf)
            for k, v in zip(self.keys, self.values):
                out += encode(k) + struct.pack("<H", len(v) | (OVERFLOW_FLAG if isinstance(v, Overflow) else 0)) + v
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
                spilled = bool(length & OVERFLOW_FLAG)
                length &= ~OVERFLOW_FLAG
                raw = bytes(page[off:off + length])
                node.keys.append(k)
                node.values.append(Overflow(raw) if spilled else raw)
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
            return self._value(leaf.values[i])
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
                yield k, self._value(leaf.values[i])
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
            if node.is_leaf:
                for v in node.values:
                    if isinstance(v, Overflow):
                        out.extend(self._chain(v))
            else:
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
        stats = {"height": self.height(), "leaves": 0, "internal": 0, "entries": 0, "overflow": 0}
        used = 0
        pending = [self.root]
        while pending:
            node = self._load(pending.pop())
            used += node.size()
            if node.is_leaf:
                stats["leaves"] += 1
                stats["entries"] += len(node.keys)
                stats["overflow"] += sum(len(self._chain(v)) for v in node.values if isinstance(v, Overflow))
            else:
                stats["internal"] += 1
                pending.extend(node.children)
        stats["fill"] = 100 * used / ((stats["leaves"] + stats["internal"]) * PAGE_SIZE)
        return stats

    # ------------------------------------------------------------------ desbordamiento
    def _value(self, v: bytes) -> bytes:
        """El valor completo de una entrada: si se desbordó, se reúne leyendo su cadena de páginas."""
        if not isinstance(v, Overflow):
            return v
        out = bytearray(v[_OVF_STUB.size:])
        page_no = v.first_page
        while page_no:
            page = self.pager.read(page_no)
            page_no, n = _OVF_PAGE.unpack_from(page)
            out += page[_OVF_PAGE.size:_OVF_PAGE.size + n]
        if len(out) != v.total:
            raise ValueError("Cadena de desbordamiento dañada")
        return bytes(out)

    def _chain(self, v: Overflow) -> list[int]:
        pages, page_no = [], v.first_page
        while page_no:
            pages.append(page_no)
            page_no = _OVF_PAGE.unpack_from(self.pager.read(page_no))[0]
        return pages

    def _spill(self, value: bytes) -> Overflow:
        """Guarda el resto del valor en páginas de desbordamiento y devuelve lo que queda en la hoja."""
        rest = value[OVERFLOW_PREFIX:]
        chunks = [rest[i:i + OVERFLOW_CHUNK] for i in range(0, len(rest), OVERFLOW_CHUNK)]
        pages = [self.pager.allocate() for _ in chunks]
        for n, (page_no, chunk) in enumerate(zip(pages, chunks)):
            nxt = pages[n + 1] if n + 1 < len(pages) else 0
            self.pager.write(page_no, (_OVF_PAGE.pack(nxt, len(chunk)) + chunk).ljust(PAGE_SIZE, b"\0"))
        return Overflow(_OVF_STUB.pack(len(value), pages[0]) + value[:OVERFLOW_PREFIX])

    def _release(self, v: bytes) -> None:
        if isinstance(v, Overflow):
            for page_no in self._chain(v):
                self.pager.free(page_no)

    # ------------------------------------------------------------------ inserción
    def insert(self, key: tuple, value: bytes, replace: bool = False) -> None:
        klen = len(encode(key))
        if klen + len(value) + 2 > MAX_ENTRY:
            if klen + 2 + _OVF_STUB.size + OVERFLOW_PREFIX > MAX_ENTRY:
                raise ValueError(f"La llave es demasiado grande (máximo unos {MAX_ENTRY - 110} bytes por llave)")
            if not replace and self.get(key) is not None:
                raise DuplicateKeyError(key)  # antes de reservar páginas para la cadena
            value = self._spill(value)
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
                    self._release(value)
                    raise DuplicateKeyError(key)
                self._release(node.values[i])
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
        found, _ = self._delete(self.root, key)
        if found:
            # La raíz interna que se quedó con un solo hijo absorbe a ese hijo: el árbol baja un nivel.
            root = self._load(self.root)
            while not root.is_leaf and not root.keys:
                child = root.children[0]
                self.pager.write(self.root, self.pager.read(child))
                self.pager.free(child)
                root = self._load(self.root)
        return found

    def _delete(self, page_no: int, key: tuple) -> tuple[bool, bool]:
        """Borra ``key`` del subárbol. Devuelve (encontrada, el nodo quedó por debajo del mínimo)."""
        node = self._load(page_no)
        if node.is_leaf:
            i = bisect.bisect_left(node.keys, sort_key(key), key=sort_key)
            if i >= len(node.keys) or node.keys[i] != key:
                return False, False
            del node.keys[i]
            self._release(node.values.pop(i))
            self._store(page_no, node)
            return True, node.size() < MERGE_FILL
        idx = self._child_index(node, key)
        found, under = self._delete(node.children[idx], key)
        if under and self._rebalance(node, idx):
            self._store(page_no, node)
        return found, node.size() < MERGE_FILL

    def _merge(self, parent: Node, li: int) -> bool:
        """Fusiona los hijos ``li`` y ``li + 1`` de ``parent`` si juntos caben en una página."""
        lp, rp = parent.children[li], parent.children[li + 1]
        left, right = self._load(lp), self._load(rp)
        if left.is_leaf:
            merged = Node(LEAF, left.keys + right.keys, left.values + right.values, next_leaf=right.next_leaf)
        else:
            merged = Node(INTERNAL, left.keys + [parent.keys[li]] + right.keys, children=left.children + right.children)
        if merged.size() > PAGE_SIZE:
            return False
        self._store(lp, merged)
        self.pager.free(rp)
        del parent.keys[li]
        del parent.children[li + 1]
        return True

    def _rebalance(self, parent: Node, idx: int) -> bool:
        """Reequilibra el hijo ``idx``, que quedó a menos de la mitad. Devuelve True si cambió ``parent``.

        Primero lo fusiona con sus vecinos mientras quepan en una página (así el llenado sube). Si ninguna
        fusión cabe y el hijo bajó del 25 %, le pasa llaves del hermano para que ambos queden con la mitad
        de los bytes.
        """
        merged = False
        while len(parent.children) > 1:
            for li in (idx - 1, idx):
                if 0 <= li < len(parent.children) - 1 and self._merge(parent, li):
                    idx, merged = li, True
                    break
            else:
                break
        if merged or len(parent.children) < 2:
            return merged
        if self._load(parent.children[idx]).size() >= MIN_FILL:
            return False
        li = idx - 1 if idx > 0 else idx
        lp, rp = parent.children[li], parent.children[li + 1]
        left, right = self._load(lp), self._load(rp)
        if left.is_leaf:
            keys, values, children = left.keys + right.keys, left.values + right.values, []
        else:
            keys, values, children = left.keys + [parent.keys[li]] + right.keys, [], left.children + right.children
        # No cabe: se reparten las entradas para que cada lado quede con la mitad de los bytes.
        sizes = [_encoded_len(k) + (2 + len(v) if left.is_leaf else 4) for k, v in zip(keys, values or keys)]
        half, acc, m = sum(sizes) / 2, 0, 0
        while m < len(keys) - 1 and acc + sizes[m] <= half:
            acc += sizes[m]
            m += 1
        m = max(m, 1)
        if left.is_leaf:
            new_left = Node(LEAF, keys[:m], values[:m], next_leaf=rp)
            new_right = Node(LEAF, keys[m:], values[m:], next_leaf=right.next_leaf)
            new_sep = keys[m]
        else:
            new_left = Node(INTERNAL, keys[:m], children=children[:m + 1])
            new_right = Node(INTERNAL, keys[m + 1:], children=children[m + 1:])
            new_sep = keys[m]
        new_keys = parent.keys[:li] + [new_sep] + parent.keys[li + 1:]
        if Node(INTERNAL, new_keys, children=parent.children).size() > PAGE_SIZE:  # pragma: no cover - llaves enormes
            return False
        self._store(lp, new_left)
        self._store(rp, new_right)
        parent.keys = new_keys
        return True

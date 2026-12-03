import random

import pytest

from minidb.btree import BTree, DuplicateKeyError, Node
from minidb.codec import decode, encode, sort_key
from minidb.pager import PAGE_SIZE, Pager


def test_codec_ida_y_vuelta():
    t = (1, -5, 3.25, "ñandú €", None, True, 2**62)
    data = encode(t)
    back, off = decode(data)
    assert back == (1, -5, 3.25, "ñandú €", None, 1, 2**62) and off == len(data)
    with pytest.raises(TypeError):
        encode((object(),))
    with pytest.raises(ValueError):
        encode((2**63,))


def test_orden_con_nulos():
    vals = [(3,), (None,), (1,), (2, "b"), (2, "a")]
    assert sorted(vals, key=sort_key) == [(None,), (1,), (2, "a"), (2, "b"), (3,)]


def test_pager_cache_y_estadisticas(tmp_path):
    p = Pager(tmp_path / "a.db", cache_pages=8)
    pages = [p.allocate() for _ in range(20)]
    p.commit()
    p.close()
    p = Pager(tmp_path / "a.db", cache_pages=8)
    assert p.page_count == 21
    p.read(pages[0])
    p.read(pages[0])
    assert (p.stats.disk_reads, p.stats.cache_hits) == (1, 1)
    for n in pages:
        p.read(n)
    assert len(p._cache) <= 8  # la caché respeta su límite con páginas limpias
    with pytest.raises(IndexError):
        p.read(999)


def test_rollback_descarta_cambios(tmp_path):
    p = Pager(tmp_path / "b.db")
    n = p.allocate()
    p.write(n, b"x" * PAGE_SIZE)
    p.commit()
    p.write(n, b"y" * PAGE_SIZE)
    p.allocate()
    p.rollback()
    assert p.read(n)[:1] == b"x" and p.page_count == 2


def test_archivo_invalido(tmp_path):
    f = tmp_path / "otro.db"
    f.write_bytes(b"no soy una base de datos" * 200)
    with pytest.raises(ValueError, match="no es una base minidb"):
        Pager(f)


def test_btree_muchas_llaves_ordenadas_y_persistentes(tmp_path):
    p = Pager(tmp_path / "t.db")
    tree = BTree.create(p)
    keys = list(range(5000))
    random.Random(7).shuffle(keys)
    for k in keys:
        tree.insert((k,), f"valor-{k}".encode() * 3)
    assert tree.height() >= 2  # hubo divisiones
    assert tree.get((1234,)) == b"valor-1234" * 3
    assert tree.get((99999,)) is None
    assert [k for (k,), _ in tree.scan()] == list(range(5000))
    root = tree.root
    p.commit()
    p.close()
    tree = BTree(Pager(tmp_path / "t.db"), root)
    assert [k for (k,), _ in tree.scan((10,), (15,), include_end=False)] == [10, 11, 12, 13, 14]
    assert [k for (k,), _ in tree.scan((4997,), include_start=False)] == [4998, 4999]


def test_btree_duplicados_reemplazo_y_borrado():
    tree = BTree.create(Pager())
    tree.insert((1,), b"a")
    with pytest.raises(DuplicateKeyError):
        tree.insert((1,), b"b")
    tree.insert((1,), b"c", replace=True)
    assert tree.get((1,)) == b"c"
    for k in range(2, 2000):
        tree.insert((k,), b"z" * 50)
    for k in range(2, 2000, 2):
        assert tree.delete((k,))
    assert not tree.delete((2,))
    assert [k for (k,), _ in tree.scan()] == [1] + list(range(3, 2000, 2))


def test_btree_prefijo_para_indices():
    tree = BTree.create(Pager())
    for pk, ciudad in enumerate(["Cali", "Bogotá", "Cali", None, "Pasto", "Cali"] * 300):
        tree.insert((ciudad, pk), b"")
    cali = [k for k, _ in tree.scan_prefix(("Cali",))]
    assert len(cali) == 900 and all(k[0] == "Cali" for k in cali)
    assert [k[1] for k in cali] == sorted(k[1] for k in cali)
    assert len(list(tree.scan_prefix((None,)))) == 300


def test_llave_demasiado_grande():
    tree = BTree.create(Pager())
    with pytest.raises(ValueError, match="llave es demasiado grande"):
        tree.insert(("x" * PAGE_SIZE,), b"")


def test_nodo_serializa():
    n = Node(1, keys=[(1,), (2,)], values=[b"a", b"bc"], next_leaf=9)
    m = Node.from_page(n.to_page())
    assert (m.keys, m.values, m.next_leaf) == (n.keys, n.values, 9)
    with pytest.raises(ValueError):
        Node.from_page(bytes(PAGE_SIZE))

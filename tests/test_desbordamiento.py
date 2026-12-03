import os

import pytest

from minidb import SQLError, connect
from minidb.btree import OVERFLOW_CHUNK, BTree, Node, Overflow
from minidb.cli import Shell
from minidb.pager import PAGE_SIZE, Pager


def test_valores_grandes_ida_y_vuelta():
    p = Pager()
    tree = BTree.create(p)
    grandes = {k: bytes([k]) * (k * 997 + 1500) for k in range(1, 30)}
    for k, v in grandes.items():
        tree.insert((k,), v)
    for k in range(100, 400):
        tree.insert((k,), b"chico")
    for k, v in grandes.items():
        assert tree.get((k,)) == v
    assert [v for (k,), v in tree.scan() if k < 100] == list(grandes.values())
    shape = tree.shape()
    assert shape["overflow"] > 0 and shape["entries"] == 329
    # La hoja guarda solo el inicio y el puntero
    _, leaf = tree._find_leaf((5,))
    stub = leaf.values[leaf.keys.index((5,))]
    assert isinstance(stub, Overflow) and stub.total == len(grandes[5]) and len(stub) < 200


def test_borrar_y_reemplazar_libera_la_cadena():
    p = Pager()
    tree = BTree.create(p)
    tree.insert((1,), b"a" * (3 * OVERFLOW_CHUNK))
    ocupadas = p.page_count
    assert len(tree.pages()) == 1 + 3  # la raíz y la cadena (el inicio del valor queda en la hoja)
    tree.insert((1,), b"b" * 10, replace=True)
    assert p.free_count == 3 and tree.get((1,)) == b"b" * 10
    tree.insert((1,), b"c" * (2 * OVERFLOW_CHUNK), replace=True)
    assert p.page_count == ocupadas and p.free_count == 1  # reutilizó las páginas libres
    with pytest.raises(KeyError):
        tree.insert((1,), b"d" * 5000)  # repetida: no deja páginas huérfanas
    assert p.free_count == 1
    assert tree.delete((1,))
    assert p.free_count == 3
    assert tree.drop() == 1 and p.free_count == 4


def test_nodo_marca_las_entradas_desbordadas():
    n = Node(1, keys=[(1,), (2,)], values=[Overflow(b"\x10\x00\x00\x00\x07\x00\x00\x00ini"), b"normal"])
    m = Node.from_page(n.to_page())
    assert isinstance(m.values[0], Overflow) and not isinstance(m.values[1], Overflow)
    assert (m.values[0].total, m.values[0].first_page) == (16, 7)


def test_cadena_danada():
    p = Pager()
    tree = BTree.create(p)
    tree.insert((1,), b"z" * 5000)
    _, leaf = tree._find_leaf((1,))
    page = bytearray(p.read(leaf.values[0].first_page))
    page[4:6] = (1).to_bytes(2, "little")  # el trozo dice tener 1 byte
    p.write(leaf.values[0].first_page, page)
    with pytest.raises(ValueError, match="dañada"):
        tree.get((1,))


def test_textos_largos_en_sql(tmp_path):
    ruta = str(tmp_path / "largo.db")
    largo = "Érase una vez un árbol B+ " * 900  # ~23 KB
    with connect(ruta) as db:
        db.execute("CREATE TABLE notas (id INTEGER PRIMARY KEY, titulo TEXT, cuerpo TEXT)")
        db.execute("CREATE INDEX idx_notas_titulo ON notas(titulo)")
        for i in range(20):
            db.execute("INSERT INTO notas (titulo, cuerpo) VALUES (?, ?)", (f"nota {i}", largo + str(i)))
        assert db.query("SELECT LENGTH(cuerpo) FROM notas WHERE titulo = 'nota 7'") == [(len(largo) + 1,)]
        tamano = os.path.getsize(ruta)
    with connect(ruta) as db:
        assert db.query("SELECT cuerpo FROM notas WHERE id = 20")[0][0] == largo + "19"
        db.execute("UPDATE notas SET cuerpo = 'corto' WHERE id <= 10")
        db.execute("UPDATE notas SET cuerpo = cuerpo || '!' WHERE id > 10")
        assert os.path.getsize(ruta) == tamano  # el UPDATE reutiliza las páginas que liberó
        assert db.query("SELECT COUNT(*) FROM notas WHERE cuerpo LIKE '%19!'") == [(1,)]
        db.execute("DELETE FROM notas WHERE id > 10")
        assert db.pager.free_count > 50
        db.execute("BEGIN")
        db.execute("INSERT INTO notas (titulo, cuerpo) VALUES ('x', ?)", (largo,))
        db.execute("ROLLBACK")
        assert db.query("SELECT COUNT(*) FROM notas") == [(10,)]


def test_llave_de_indice_muy_larga_da_error_en_espanol():
    db = connect()
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
    db.execute("CREATE INDEX idx_t_x ON t(x)")
    with pytest.raises(SQLError, match="llave es demasiado grande"):
        db.execute("INSERT INTO t (x) VALUES (?)", ("y" * 2000,))
    assert db.query("SELECT COUNT(*) FROM t") == [(0,)]


def test_arbol_muestra_desbordamiento(tmp_path):
    import io

    db = connect()
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
    db.execute("INSERT INTO t (x) VALUES (?)", ("q" * (PAGE_SIZE * 2),))
    out = io.StringIO()
    Shell(db, out).tree("t")
    assert "2 páginas de desbordamiento" in out.getvalue()

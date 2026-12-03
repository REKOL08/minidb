import os

import pytest

from minidb import connect
from minidb.btree import BTree
from minidb.cli import main
from minidb.pager import PAGE_SIZE, Pager


def _ciclo(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, nombre TEXT, ciudad TEXT)")
    db.execute("CREATE INDEX idx_t_ciudad ON t(ciudad)")
    db.execute("BEGIN")
    for i in range(400):
        db.execute("INSERT INTO t (nombre, ciudad) VALUES (?, ?)", (f"persona número {i}" * 3, f"ciudad {i % 17}"))
    db.execute("COMMIT")
    r = db.execute("DROP TABLE t")
    assert "libres para reutilizarse" in r.message


def test_crear_y_borrar_no_agranda_el_archivo(tmp_path):
    ruta = tmp_path / "libres.db"
    with connect(str(ruta)) as db:
        _ciclo(db)
        tamano = os.path.getsize(ruta)
        libres = db.pager.free_count
        assert libres > 10
        for _ in range(4):
            _ciclo(db)
            assert os.path.getsize(ruta) == tamano
        assert db.pager.free_count == libres
    with connect(str(ruta)) as db:  # la lista libre sobrevive al cierre
        assert db.pager.free_count == libres
        db.execute("CREATE TABLE otra (x INTEGER)")
        assert db.pager.free_count == libres - 1
        assert os.path.getsize(ruta) == tamano


def test_allocate_reutiliza_en_orden_lifo():
    p = Pager()
    a, b = p.allocate(), p.allocate()
    p.write(a, b"x" * PAGE_SIZE)
    p.free(a)
    p.free(b)
    assert (p.free_head, p.free_count) == (b, 2)
    assert p.allocate() == b
    nueva = p.allocate()
    assert nueva == a and p.read(nueva) == bytes(PAGE_SIZE)  # se entrega en blanco
    assert p.allocate() == 3 and p.free_count == 0
    with pytest.raises(IndexError):
        p.free(0)  # el encabezado nunca se libera


def test_rollback_restaura_la_lista_libre(tmp_path):
    db = connect(str(tmp_path / "r.db"))
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
    db.execute("BEGIN")
    db.execute("DROP TABLE t")
    assert db.pager.free_count >= 1
    db.execute("ROLLBACK")
    assert db.pager.free_count == 0
    assert db.query("SELECT COUNT(*) FROM t") == [(0,)]
    db.close()


def test_lista_libre_danada():
    p = Pager()
    n = p.allocate()
    p.free(n)
    p.write(n, b"basura".ljust(PAGE_SIZE, b"\0"))
    with pytest.raises(ValueError, match="dañada"):
        p.allocate()


def test_paginas_del_arbol():
    p = Pager()
    tree = BTree.create(p)
    for k in range(3000):
        tree.insert((k,), b"v" * 40)
    paginas = tree.pages()
    assert tree.root in paginas and len(paginas) == len(set(paginas)) > 3
    assert tree.drop() == len(paginas) and p.free_count == len(paginas)


def test_tablas_muestra_paginas_libres(tmp_path, capsys, monkeypatch):
    import io

    ruta = str(tmp_path / "c.db")
    main([ruta, "-c", "CREATE TABLE a (x INTEGER); DROP TABLE a;"])
    monkeypatch.setattr("sys.stdin", io.StringIO(".tablas\n"))
    assert main([ruta]) == 0
    assert "1 libre para reutilizar" in capsys.readouterr().out

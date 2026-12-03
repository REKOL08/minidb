import os

import pytest

from minidb import SQLError, connect
from minidb.pager import PAGE_SIZE


class Caida(Exception):
    """Simula que el proceso muere a mitad de un commit."""


def abandonar(db):
    """Cierra los archivos sin confirmar nada, como si el proceso hubiera muerto."""
    db.pager.wal.close()
    db.pager.file.close()


def test_persistencia_al_reabrir(tmp_path):
    f = str(tmp_path / "a.db")
    with connect(f) as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        db.execute("CREATE INDEX idx_v ON t(v)")
        db.execute("BEGIN")  # un solo commit: cada commit hace fsync, que en Windows es lento
        for i in range(300):
            db.execute("INSERT INTO t VALUES (?, ?)", (i, f"valor {i % 7}"))
        db.execute("COMMIT")
    with connect(f) as db:
        assert db.query("SELECT COUNT(*) FROM t WHERE v = 'valor 3'") == [(43,)]
        assert db.execute("SELECT * FROM t WHERE v = 'valor 3'").plan[0].kind == "index_eq"
        assert os.path.getsize(f + "-wal") == 0  # tras cada commit el registro queda vacío


def test_rollback_y_commit(tmp_path):
    f = str(tmp_path / "b.db")
    db = connect(f)
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (1), (2)")
    assert db.query("SELECT COUNT(*) FROM t") == [(2,)]  # la transacción ve sus propios cambios
    db.execute("ROLLBACK")
    assert db.query("SELECT COUNT(*) FROM t") == [(0,)]
    db.execute("BEGIN; INSERT INTO t VALUES (3); COMMIT")
    db.close()
    assert connect(f).query("SELECT id FROM t") == [(3,)]


def test_error_dentro_de_transaccion_la_revierte(tmp_path):
    db = connect(str(tmp_path / "c.db"))
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(SQLError, match="revirtió"):
        db.execute("INSERT INTO t VALUES (1)")
    assert not db.in_transaction
    assert db.query("SELECT COUNT(*) FROM t") == [(0,)]
    with pytest.raises(SQLError, match="No hay una transacción"):
        db.execute("COMMIT")


def test_transaccion_sin_confirmar_se_pierde_al_caer(tmp_path):
    f = str(tmp_path / "d.db")
    db = connect(f)
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    db.execute("BEGIN; INSERT INTO t VALUES (1)")
    abandonar(db)  # nunca hubo COMMIT
    assert connect(f).query("SELECT COUNT(*) FROM t") == [(0,)]


def test_caida_despues_del_registro_se_rehace(tmp_path):
    f = str(tmp_path / "e.db")
    db = connect(f)
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    db.execute("INSERT INTO t VALUES (1, 'antes')")
    wal = db.pager.wal
    original = wal.append_commit

    def registrar_y_morir(pages):
        original(pages)  # el commit ya está, completo, en el registro...
        raise Caida()  # ...pero el proceso muere antes de tocar el archivo de datos

    wal.append_commit = registrar_y_morir
    with pytest.raises(Caida):
        db.execute("INSERT INTO t VALUES (2, 'confirmada en el WAL')")
    abandonar(db)
    assert os.path.getsize(f + "-wal") > 0
    db = connect(f)
    assert db.recovered[0] == 1
    assert db.query("SELECT v FROM t ORDER BY id") == [("antes",), ("confirmada en el WAL",)]
    assert os.path.getsize(f + "-wal") == 0


def test_cola_rota_del_registro_se_ignora(tmp_path):
    f = str(tmp_path / "g.db")
    with connect(f) as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO t VALUES (1)")
    # un marco a medio escribir (la luz se fue durante el paso 1)
    with open(f + "-wal", "wb") as w:
        w.write(b"PAGE" + (1).to_bytes(4, "little") + b"\0\0\0\0" + b"x" * (PAGE_SIZE // 2))
    with connect(f) as db:
        assert db.recovered == (0, 0)
        assert db.query("SELECT id FROM t") == [(1,)]


def test_pagina_danada_en_el_registro_detiene_la_recuperacion(tmp_path):
    f = str(tmp_path / "h.db")
    db = connect(f)
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    wal = db.pager.wal
    original = wal.append_commit
    wal.append_commit = lambda pages: (original(pages), (_ for _ in ()).throw(Caida()))
    with pytest.raises(Caida):
        db.execute("INSERT INTO t VALUES (7)")
    abandonar(db)
    wal_path = tmp_path / "h.db-wal"
    raw = bytearray(wal_path.read_bytes())
    raw[20] ^= 0xFF  # un bit cambiado dentro de la primera página: el CRC ya no coincide
    wal_path.write_bytes(bytes(raw))
    db = connect(f)
    assert db.recovered == (0, 0) and db.query("SELECT COUNT(*) FROM t") == [(0,)]

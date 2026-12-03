import pytest

from minidb import SQLError, connect


@pytest.fixture
def db():
    d = connect()
    d.execute("CREATE TABLE p (id INTEGER PRIMARY KEY, nombre TEXT, activo INTEGER, edad INTEGER, ciudad TEXT)")
    d.execute("CREATE INDEX idx_p_activo ON p(activo)")
    d.execute("CREATE INDEX idx_p_edad ON p(edad)")
    d.execute("CREATE INDEX idx_p_ciudad_edad ON p(ciudad, edad)")
    d.execute("BEGIN")
    for i in range(3000):
        d.execute("INSERT INTO p (nombre, activo, edad, ciudad) VALUES (?, ?, ?, ?)",
                  (f"persona número {i} " * 3, int(i % 10 != 0), 18 + (i // 30) % 60, f"ciudad {i % 30}"))
    d.execute("COMMIT")
    return d


def kinds(r):
    return [s.kind for s in r.plan]


def test_sin_analyze_se_usa_la_regla(db):
    r = db.execute("EXPLAIN ANALYZE SELECT * FROM p WHERE activo = 1")
    assert kinds(r)[0] == "index_eq"
    texto = r.explain()
    assert "poco selectivo" not in texto or "Ejecute ANALYZE" in texto
    assert "Estimación" not in texto


def test_analyze_guarda_estadisticas_y_cambia_el_plan(db):
    r = db.execute("ANALYZE")
    assert "p: 3000 filas" in r.message and "idx_p_activo (activo): 2 valores distintos" in r.message
    st = db.table("p").stats
    assert st["rows"] == 3000 and st["indexes"]["idx_p_ciudad_edad"]["distinct"] == [30, 1800]
    assert (st["indexes"]["idx_p_edad"]["min"], st["indexes"]["idx_p_edad"]["max"]) == (18, 77)
    # activo = 1 devuelve el 90 % de la tabla: ahora conviene recorrerla completa
    r = db.execute("EXPLAIN ANALYZE SELECT * FROM p WHERE activo = 1")
    assert kinds(r)[0] == "full_scan"
    paso = r.plan[0]
    assert "según ANALYZE" in paso.reason and paso.estimate == 3000
    texto = r.explain()
    assert "Estimación: ~3000 filas" in texto and "Estimado frente a real" in texto
    # Una igualdad selectiva sigue usando el índice y muestra su estimación
    r = db.execute("EXPLAIN ANALYZE SELECT * FROM p WHERE ciudad = 'ciudad 4' AND edad = 22")
    assert kinds(r)[0] == "index_eq" and r.plan[0].index == "idx_p_ciudad_edad"
    assert r.plan[0].estimate == 2 and r.rowcount == 2
    assert "esperaba ~2 filas y se examinaron 2" in r.explain()


def test_rangos_estimados_con_minimo_y_maximo(db):
    db.execute("ANALYZE p")
    r = db.execute("EXPLAIN ANALYZE SELECT * FROM p WHERE edad > 76")
    assert kinds(r)[0] == "index_range" and r.plan[0].estimate == 51 and r.rowcount == 30
    r = db.execute("EXPLAIN ANALYZE SELECT * FROM p WHERE edad >= 20")
    assert kinds(r)[0] == "full_scan"
    assert db.query("SELECT COUNT(*) FROM p WHERE edad >= 20") == [(2880,)]


def test_estadisticas_persisten_y_escalan(tmp_path):
    ruta = str(tmp_path / "a.db")
    with connect(ruta) as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g TEXT)")
        db.execute("CREATE INDEX idx_t_g ON t(g)")
        for i in range(50):
            db.execute("INSERT INTO t (g) VALUES (?)", (f"g{i % 2}",))
        db.execute("ANALYZE t")
    with connect(ruta) as db:
        assert db.table("t").stats["indexes"]["idx_t_g"]["distinct"] == [2]
        r = db.execute("EXPLAIN SELECT * FROM t WHERE g = 'g1'")
        assert r.plan[0].estimate is not None
        # Un índice creado después del último ANALYZE se usa por regla
        db.execute("CREATE INDEX idx_t_g2 ON t(g, id)")
        db.execute("DROP TABLE t")
        assert db.execute("ANALYZE").message == "No hay tablas que analizar"


def test_analyze_errores(db):
    with pytest.raises(SQLError, match="no existe"):
        db.execute("ANALYZE nada")
    db.execute("BEGIN")
    db.execute("ANALYZE p")
    db.execute("ROLLBACK")
    assert db.table("p").stats is None


def test_update_y_delete_usan_el_costo(db):
    db.execute("ANALYZE")
    r = db.execute("EXPLAIN ANALYZE UPDATE p SET nombre = 'x' WHERE activo = 1")
    assert kinds(r)[0] == "full_scan" and r.rowcount == 2700
    r = db.execute("EXPLAIN DELETE FROM p WHERE edad = 30")
    assert kinds(r)[0] == "index_eq" and r.plan[0].estimate == 50
    assert "Ojo: se leyeron" not in db.execute("EXPLAIN ANALYZE SELECT * FROM p WHERE activo = 1").explain()

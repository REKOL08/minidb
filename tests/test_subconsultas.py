import pytest

from minidb import SQLError, connect
from minidb.sql import parse


@pytest.fixture
def db():
    d = connect()
    d.execute("""
        CREATE TABLE ciudades (id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, region TEXT);
        CREATE TABLE personas (id INTEGER PRIMARY KEY, nombre TEXT, edad INTEGER, ciudad_id INTEGER);
        INSERT INTO ciudades VALUES (1, 'Bogotá', 'Andina'), (2, 'Cali', 'Pacífica'), (3, 'Pasto', 'Andina'),
                                    (4, 'Leticia', 'Amazonía');
        INSERT INTO personas (nombre, edad, ciudad_id) VALUES
            ('Ana', 30, 1), ('Luis', 25, 2), ('Marta', 41, 1), ('Juan', NULL, 3), ('Sofía', 35, NULL);
    """)
    return d


def kinds(r):
    return [s.kind for s in r.plan]


def test_in_select(db):
    q = "SELECT nombre FROM personas WHERE ciudad_id IN (SELECT id FROM ciudades WHERE region = 'Andina') ORDER BY nombre"
    assert db.query(q) == [("Ana",), ("Juan",), ("Marta",)]
    q = "SELECT nombre FROM ciudades WHERE id NOT IN (SELECT ciudad_id FROM personas WHERE ciudad_id IS NOT NULL)"
    assert db.query(q) == [("Leticia",)]
    # NOT IN con un NULL en la lista no devuelve nada (lógica de tres valores, como en SQL estándar)
    assert db.query("SELECT nombre FROM ciudades WHERE id NOT IN (SELECT ciudad_id FROM personas)") == []
    assert db.query("SELECT COUNT(*) FROM personas WHERE edad IN (SELECT edad FROM personas WHERE edad > 100)") == [(0,)]


def test_in_select_usa_la_llave_primaria(db):
    r = db.execute("EXPLAIN ANALYZE SELECT nombre FROM ciudades WHERE id IN (SELECT ciudad_id FROM personas WHERE edad > 28)")
    assert kinds(r)[:3] == ["subquery", "full_scan", "filter"]
    assert r.plan[1].level == 1 and r.plan[3].kind == "pk_in" and r.plan[3].level == 0
    texto = r.explain()
    assert "Subconsulta (SELECT ciudad_id FROM personas WHERE edad > 28)" in texto
    assert "se ejecuta una sola vez antes; devolvió 3 valores" in texto
    assert "\n       2. Recorrido completo de personas" in texto  # los pasos internos van sangrados


def test_exists(db):
    assert db.query("SELECT COUNT(*) FROM ciudades WHERE EXISTS (SELECT 1 FROM personas WHERE edad > 40)") == [(4,)]
    assert db.query("SELECT COUNT(*) FROM ciudades WHERE NOT EXISTS (SELECT 1 FROM personas WHERE edad > 90)") == [(4,)]
    r = db.execute("EXPLAIN ANALYZE SELECT * FROM ciudades WHERE EXISTS (SELECT * FROM personas)")
    assert "se detuvo en la primera" in r.explain()
    r = db.execute("SELECT 1 WHERE EXISTS (SELECT * FROM personas WHERE edad > 90)")
    assert r.rows == [] and "no encontró filas" in r.plan[0].reason


def test_escalares(db):
    q = "SELECT nombre, edad - (SELECT AVG(edad) FROM personas) AS dif FROM personas WHERE edad > (SELECT AVG(edad) FROM personas)"
    assert db.query(q + " ORDER BY dif") == [("Sofía", 2.25), ("Marta", 8.25)]
    assert db.query("SELECT (SELECT nombre FROM ciudades WHERE id = 3), (SELECT MAX(edad) FROM personas WHERE edad > 99)") == [
        ("Pasto", None)]
    db.execute("INSERT INTO ciudades VALUES ((SELECT MAX(id) FROM ciudades) + 1, 'Tunja', 'Andina')")
    assert db.query("SELECT id FROM ciudades WHERE nombre = 'Tunja'") == [(5,)]
    db.execute("UPDATE personas SET ciudad_id = (SELECT id FROM ciudades WHERE nombre = 'Tunja') WHERE ciudad_id IS NULL")
    assert db.query("SELECT ciudad_id FROM personas WHERE nombre = 'Sofía'") == [(5,)]
    db.execute("DELETE FROM personas WHERE ciudad_id IN (SELECT id FROM ciudades WHERE region = 'Andina')")
    assert db.query("SELECT nombre FROM personas") == [("Luis",)]


def test_anidadas_y_parametros(db):
    q = ("SELECT nombre FROM personas WHERE ciudad_id IN "
         "(SELECT id FROM ciudades WHERE region IN (SELECT region FROM ciudades WHERE nombre = ?)) AND edad > ?")
    assert db.query(q, ("Pasto", 26)) == [("Ana",), ("Marta",)]
    r = db.execute("EXPLAIN " + q, ("Pasto", 26))
    assert [s.level for s in r.plan if s.kind == "subquery"] == [0, 1]
    with pytest.raises(SQLError, match="2 parámetros"):
        db.execute(q, ("Pasto",))


def test_agregados_y_having(db):
    q = ("SELECT ciudad_id, COUNT(*) FROM personas GROUP BY ciudad_id "
         "HAVING COUNT(*) >= (SELECT COUNT(*) FROM ciudades WHERE region = 'Pacífica') + 1")
    assert db.query(q) == [(1, 2)]


def test_errores(db):
    with pytest.raises(SQLError, match="una sola columna"):
        db.execute("SELECT * FROM personas WHERE id IN (SELECT id, nombre FROM ciudades)")
    with pytest.raises(SQLError, match="devolvió 4 filas"):
        db.execute("SELECT (SELECT id FROM ciudades)")
    with pytest.raises(SQLError, match="correlacionadas"):
        db.execute("SELECT nombre FROM ciudades c WHERE EXISTS (SELECT 1 FROM personas p WHERE p.ciudad_id = c.id)")
    with pytest.raises(SQLError, match="no existe"):
        db.execute("SELECT 1 WHERE 1 IN (SELECT x FROM nada)")


def test_texto_de_la_subconsulta():
    (s,) = parse("SELECT * FROM t WHERE a IN (SELECT  b\n FROM u) AND EXISTS (SELECT 1) AND c = (SELECT 2)")
    from minidb.sql import expr_sql

    assert expr_sql(s.where) == "a IN (SELECT b FROM u) AND EXISTS (SELECT 1) AND c = (SELECT 2)"

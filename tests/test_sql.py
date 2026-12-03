import pytest

from minidb import SQLError, connect
from minidb.sql import parse


@pytest.fixture
def db():
    d = connect()
    d.execute("""
        CREATE TABLE ciudades (id INTEGER PRIMARY KEY, nombre TEXT NOT NULL UNIQUE, poblacion INTEGER);
        CREATE TABLE personas (id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, edad INTEGER, ciudad_id INTEGER, sueldo REAL);
        INSERT INTO ciudades VALUES (1, 'Bogotá', 7900000), (2, 'Cali', 2300000), (3, 'Pasto', 400000);
        INSERT INTO personas (nombre, edad, ciudad_id, sueldo) VALUES
            ('Ana', 30, 1, 4500.5), ('Luis', 25, 2, 3000), ('Marta', 41, 1, 7000),
            ('Juan', NULL, 3, 2500), ('Sofía', 35, NULL, 5200);
    """)
    return d


def kinds(result):
    return [s.kind for s in result.plan]


def test_parser_errores_con_posicion():
    with pytest.raises(SQLError, match="posición"):
        parse("SELEC * FROM t")
    with pytest.raises(SQLError, match="Se esperaba"):
        parse("SELECT * FROM")
    with pytest.raises(SQLError, match="Carácter inesperado"):
        parse("SELECT # FROM t")
    assert len(parse("SELECT 1; SELECT 2;")) == 2


def test_select_basico_y_expresiones(db):
    assert db.query("SELECT 1 + 2 * 3, 'a' || 'b', 7 / 2, 7.0 / 2, -(-4)") == [(7, "ab", 3, 3.5, 4)]
    r = db.execute("SELECT nombre, edad FROM personas WHERE edad >= 30 ORDER BY edad DESC")
    assert r.columns == ["nombre", "edad"]
    assert r.rows == [("Marta", 41), ("Sofía", 35), ("Ana", 30)]
    assert db.query("SELECT nombre FROM personas WHERE nombre LIKE '%a' ORDER BY 1") == [("Ana",), ("Marta",), ("Sofía",)]
    assert db.query("SELECT COUNT(*) FROM personas WHERE edad IS NULL") == [(1,)]
    assert db.query("SELECT nombre FROM personas WHERE edad BETWEEN 26 AND 35 AND id NOT IN (1)") == [("Sofía",)]
    assert db.query("SELECT UPPER(nombre), LENGTH(nombre), COALESCE(edad, 0) FROM personas WHERE id = 4") == [("JUAN", 4, 0)]


def test_logica_de_tres_valores(db):
    # edad NULL no cumple ni "edad > 30" ni "NOT edad > 30"
    a = db.query("SELECT COUNT(*) FROM personas WHERE edad > 30")[0][0]
    b = db.query("SELECT COUNT(*) FROM personas WHERE NOT edad > 30")[0][0]
    assert (a, b) == (2, 2)
    assert db.query("SELECT NULL = NULL, NULL OR 1, NULL AND 0") == [(None, 1, 0)]


def test_agregados_y_group_by(db):
    r = db.query("""SELECT ciudad_id, COUNT(*) AS n, AVG(edad), MAX(sueldo) FROM personas
                    GROUP BY ciudad_id HAVING COUNT(*) >= 1 ORDER BY n DESC, ciudad_id""")
    assert r[0] == (1, 2, 35.5, 7000.0)
    assert (None, 1, 35.0, 5200.0) in r
    assert db.query("SELECT COUNT(*), SUM(edad), MIN(nombre) FROM personas WHERE id > 100") == [(0, None, None)]
    assert db.query("SELECT COUNT(DISTINCT ciudad_id) FROM personas") == [(3,)]
    with pytest.raises(SQLError, match="HAVING"):
        db.execute("SELECT * FROM personas WHERE COUNT(*) > 1")


def test_joins(db):
    r = db.execute("""SELECT p.nombre, c.nombre AS ciudad FROM personas p JOIN ciudades c ON c.id = p.ciudad_id
                      ORDER BY p.nombre""")
    assert r.rows == [("Ana", "Bogotá"), ("Juan", "Pasto"), ("Luis", "Cali"), ("Marta", "Bogotá")]
    assert "join_index" in kinds(r)  # busca cada ciudad por su llave primaria
    left = db.query("SELECT p.nombre, c.nombre FROM personas p LEFT JOIN ciudades c ON c.id = p.ciudad_id WHERE p.id = 5")
    assert left == [("Sofía", None)]
    with pytest.raises(SQLError, match="ambigua"):
        db.execute("SELECT nombre FROM personas JOIN ciudades ON ciudades.id = personas.ciudad_id")


def test_distinct_limit_offset(db):
    assert db.query("SELECT DISTINCT ciudad_id FROM personas WHERE ciudad_id IS NOT NULL ORDER BY ciudad_id") == [(1,), (2,), (3,)]
    assert db.query("SELECT id FROM personas ORDER BY id LIMIT 2 OFFSET 1") == [(2,), (3,)]


def test_planificador_elige_camino(db):
    assert kinds(db.execute("SELECT * FROM personas WHERE id = 3"))[0] == "pk_eq"
    assert kinds(db.execute("SELECT * FROM personas WHERE id IN (1, 3)"))[0] == "pk_in"
    assert kinds(db.execute("SELECT * FROM personas WHERE id > 3"))[0] == "pk_range"
    r = db.execute("SELECT * FROM personas WHERE edad = 30")
    assert r.plan[0].kind == "full_scan"
    assert r.plan[0].suggestion == "CREATE INDEX idx_personas_edad ON personas(edad);"
    db.execute("CREATE INDEX idx_edad ON personas(edad)")
    r = db.execute("SELECT nombre FROM personas WHERE edad = 30")
    assert r.plan[0].kind == "index_eq" and r.plan[0].index == "idx_edad" and r.rows == [("Ana",)]
    r = db.execute("SELECT nombre FROM personas WHERE edad > 30 ORDER BY nombre")
    assert r.plan[0].kind == "index_range" and r.rows == [("Marta",), ("Sofía",)]
    u = db.execute("SELECT id FROM ciudades WHERE nombre = 'Cali'")
    assert u.plan[0].kind == "index_eq" and u.rows == [(2,)]  # índice automático por UNIQUE


def test_orden_por_llave_no_ordena_y_limit_corta_temprano():
    db = connect()
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    for i in range(500):
        db.execute("INSERT INTO t VALUES (?, ?)", (i, f"v{i}"))
    r = db.execute("SELECT id FROM t ORDER BY id LIMIT 3")
    assert r.rows == [(0,), (1,), (2,)]
    assert "sort_free" in kinds(r) and "sort" not in kinds(r)
    assert r.rows_examined <= 4  # no lee las 500 filas


def test_insert_update_delete_con_indices(db):
    db.execute("CREATE INDEX idx_ciudad ON personas(ciudad_id)")
    assert db.execute("UPDATE personas SET ciudad_id = 2, sueldo = sueldo * 2 WHERE nombre = 'Ana'").rowcount == 1
    assert db.query("SELECT nombre, sueldo FROM personas WHERE ciudad_id = 2 ORDER BY nombre") == [("Ana", 9001.0), ("Luis", 3000.0)]
    assert db.execute("UPDATE personas SET id = id + 1").rowcount == 5  # no choca consigo misma
    assert db.query("SELECT MIN(id), MAX(id) FROM personas") == [(2, 6)]
    assert db.execute("DELETE FROM personas WHERE ciudad_id = 1").rowcount == 1
    assert db.query("SELECT COUNT(*) FROM personas WHERE ciudad_id = 1") == [(0,)]
    assert db.tables["personas"].rows == 4


def test_restricciones_y_tipos(db):
    with pytest.raises(SQLError, match="Llave primaria repetida"):
        db.execute("INSERT INTO ciudades VALUES (1, 'Otra', 1)")
    with pytest.raises(SQLError, match="UNIQUE"):
        db.execute("INSERT INTO ciudades VALUES (9, 'Cali', 1)")
    with pytest.raises(SQLError, match="no admite NULL"):
        db.execute("INSERT INTO personas (edad) VALUES (3)")
    with pytest.raises(SQLError, match="es INTEGER y recibió"):
        db.execute("INSERT INTO personas (nombre, edad) VALUES ('x', 'treinta')")
    with pytest.raises(SQLError, match="no existe"):
        db.execute("SELECT * FROM nada")
    with pytest.raises(SQLError, match="Columna desconocida"):
        db.execute("SELECT apellido FROM personas")
    with pytest.raises(SQLError, match="comparar"):
        db.execute("SELECT * FROM personas WHERE edad = 'x'")
    with pytest.raises(SQLError, match="División por cero"):
        db.execute("SELECT 1 / 0")
    # el error deshizo la sentencia: no quedó ninguna fila a medias
    assert db.query("SELECT COUNT(*) FROM ciudades") == [(3,)]


def test_parametros(db):
    assert db.query("SELECT nombre FROM personas WHERE edad > ? AND ciudad_id = ?", (26, 1)) == [("Ana",), ("Marta",)]
    with pytest.raises(SQLError, match="parámetros"):
        db.execute("SELECT ?", ())


def test_explain_no_ejecuta(db):
    r = db.execute("EXPLAIN DELETE FROM personas WHERE id = 1")
    assert not r.executed and kinds(r)[0] == "pk_eq"
    assert db.query("SELECT COUNT(*) FROM personas") == [(5,)]
    r = db.execute("EXPLAIN ANALYZE SELECT * FROM personas WHERE id = 1")
    assert r.executed and r.rows_examined == 1 and r.stats.nodes_visited >= 1


def test_drop_table_y_if_exists(db):
    db.execute("CREATE TABLE IF NOT EXISTS ciudades (x INTEGER)")
    db.execute("DROP TABLE personas")
    with pytest.raises(SQLError):
        db.execute("SELECT * FROM personas")
    db.execute("DROP TABLE IF EXISTS personas")


def test_tabla_sin_llave_y_muchas_filas():
    db = connect()
    db.execute("CREATE TABLE log (nivel TEXT, msg TEXT)")
    db.execute("BEGIN")
    for i in range(3000):
        db.execute("INSERT INTO log VALUES (?, ?)", ("ERROR" if i % 10 == 0 else "INFO", f"mensaje {i}"))
    db.execute("COMMIT")
    assert db.query("SELECT nivel, COUNT(*) FROM log GROUP BY nivel ORDER BY nivel") == [("ERROR", 300), ("INFO", 2700)]

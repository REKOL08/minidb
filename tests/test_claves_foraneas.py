import io

import pytest

from minidb import SQLError, connect
from minidb.cli import Shell
from minidb.sql import parse


@pytest.fixture
def db():
    d = connect()
    d.execute("""
        CREATE TABLE ciudades (id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, codigo TEXT UNIQUE);
        CREATE TABLE personas (
            id INTEGER PRIMARY KEY,
            nombre TEXT,
            ciudad_id INTEGER REFERENCES ciudades(id),
            ciudad_codigo TEXT,
            FOREIGN KEY (ciudad_codigo) REFERENCES ciudades(codigo)
        );
        INSERT INTO ciudades VALUES (1, 'Bogotá', 'BOG'), (2, 'Cali', 'CLO'), (3, 'Pasto', 'PSO');
        INSERT INTO personas (nombre, ciudad_id, ciudad_codigo) VALUES ('Ana', 1, 'BOG'), ('Luis', 2, NULL), ('Sofía', NULL, NULL);
    """)
    return d


def test_parser_references():
    (s,) = parse("CREATE TABLE t (a INTEGER REFERENCES p, b TEXT NOT NULL REFERENCES q(c), FOREIGN KEY (a) REFERENCES r(x))")
    assert [c.references for c in s.columns] == [("r", "x"), ("q", "c")]
    with pytest.raises(SQLError, match="una columna"):
        parse("CREATE TABLE t (a INTEGER, b INTEGER, FOREIGN KEY (a, b) REFERENCES p(x, y))")
    with pytest.raises(SQLError, match="desconocida"):
        parse("CREATE TABLE t (a INTEGER, FOREIGN KEY (z) REFERENCES p(x))")


def test_insert_verifica_la_tabla_referenciada(db):
    with pytest.raises(SQLError, match=r"Clave foránea violada: personas.ciudad_id = 9 no existe en ciudades\(id\)"):
        db.execute("INSERT INTO personas (nombre, ciudad_id) VALUES ('Marta', 9)")
    with pytest.raises(SQLError, match=r"ciudad_codigo = 'XXX' no existe en ciudades\(codigo\)"):
        db.execute("INSERT INTO personas (nombre, ciudad_codigo) VALUES ('Marta', 'XXX')")
    r = db.execute("INSERT INTO personas (nombre, ciudad_id, ciudad_codigo) VALUES ('Marta', 3, 'PSO')")
    assert [s.kind for s in r.plan] == ["insert", "fk_check"]
    assert "se hicieron 2 búsquedas" in r.explain() and "se modificaron 1" not in r.explain()
    assert db.query("SELECT COUNT(*) FROM personas") == [(4,)]


def test_update_verifica_ambos_lados(db):
    with pytest.raises(SQLError, match="no existe en ciudades"):
        db.execute("UPDATE personas SET ciudad_id = 7 WHERE nombre = 'Sofía'")
    db.execute("UPDATE personas SET ciudad_id = 3 WHERE nombre = 'Sofía'")
    with pytest.raises(SQLError, match=r"No se puede modificar ciudades\(id\) = 1: personas.ciudad_id todavía lo referencia"):
        db.execute("UPDATE ciudades SET id = 10 WHERE id = 1")
    db.execute("UPDATE ciudades SET nombre = 'Santiago de Cali' WHERE id = 2")  # no toca la columna referida
    db.execute("UPDATE personas SET ciudad_id = NULL WHERE nombre = 'Luis'")
    db.execute("UPDATE ciudades SET id = id + 1 WHERE id = 3 OR id = 2")  # 2->3 y 3->4: el 3 sigue existiendo
    assert db.query("SELECT id FROM ciudades ORDER BY id") == [(1,), (3,), (4,)]


def test_delete_restringido(db):
    with pytest.raises(SQLError, match=r"No se puede borrar ciudades\(id\) = 1"):
        db.execute("DELETE FROM ciudades WHERE id = 1")
    db.execute("DELETE FROM ciudades WHERE id = 3")  # nadie la referencia
    db.execute("BEGIN")
    db.execute("DELETE FROM personas WHERE ciudad_id = 2")
    r = db.execute("DELETE FROM ciudades WHERE id = 2")
    assert r.plan[-1].kind == "fk_check"
    db.execute("COMMIT")
    assert db.query("SELECT nombre FROM ciudades") == [("Bogotá",)]


def test_tabla_que_se_referencia_a_si_misma():
    db = connect()
    db.execute("CREATE TABLE empleados (id INTEGER PRIMARY KEY, nombre TEXT, jefe INTEGER REFERENCES empleados)")
    db.execute("INSERT INTO empleados VALUES (1, 'Directora', NULL), (2, 'Ana', 1), (3, 'Luis', 2)")
    db.execute("INSERT INTO empleados VALUES (4, 'Sí misma', 4)")
    with pytest.raises(SQLError, match="no existe en empleados"):
        db.execute("INSERT INTO empleados VALUES (5, 'Nadie', 99)")
    with pytest.raises(SQLError, match="empleados.jefe todavía lo referencia"):
        db.execute("DELETE FROM empleados WHERE id = 1")
    db.execute("DELETE FROM empleados WHERE id >= 1")  # se borra toda la cadena a la vez
    assert db.query("SELECT COUNT(*) FROM empleados") == [(0,)]
    db.execute("DROP TABLE empleados")  # referenciarse a sí misma no impide eliminarla


def test_errores_al_crear(db):
    with pytest.raises(SQLError, match="'nada', que no existe"):
        db.execute("CREATE TABLE t (x INTEGER REFERENCES nada(id))")
    with pytest.raises(SQLError, match="debe ser PRIMARY KEY o UNIQUE"):
        db.execute("CREATE TABLE t (x TEXT REFERENCES ciudades(nombre))")
    with pytest.raises(SQLError, match="mismo tipo"):
        db.execute("CREATE TABLE t (x TEXT REFERENCES ciudades(id))")
    with pytest.raises(SQLError, match="no tiene la columna 'zzz'"):
        db.execute("CREATE TABLE t (x INTEGER REFERENCES ciudades(zzz))")
    db.execute("CREATE TABLE sin_pk (a INTEGER)")
    with pytest.raises(SQLError, match="no tiene llave primaria"):
        db.execute("CREATE TABLE t (x INTEGER REFERENCES sin_pk)")
    with pytest.raises(SQLError, match="debe ser PRIMARY KEY o UNIQUE"):
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x INTEGER REFERENCES t(x))")
    with pytest.raises(SQLError, match="No se puede eliminar la tabla ciudades: personas.ciudad_id la referencia"):
        db.execute("DROP TABLE ciudades")


def test_hijo_con_indice_y_persistencia(tmp_path):
    ruta = str(tmp_path / "fk.db")
    with connect(ruta) as db:
        db.execute("CREATE TABLE p (id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE h (id INTEGER PRIMARY KEY, p_id INTEGER REFERENCES p)")
        db.execute("CREATE INDEX idx_h_p ON h(p_id)")
        db.execute("INSERT INTO p VALUES (1), (2)")
        db.execute("INSERT INTO h (p_id) VALUES (1), (1)")
    with connect(ruta) as db:
        with pytest.raises(SQLError, match="h.p_id todavía lo referencia"):
            db.execute("DELETE FROM p")
        r = db.execute("DELETE FROM p WHERE id = 2")
        assert r.rowcount == 1 and r.rows_examined == 1  # el índice evitó recorrer h
        out = io.StringIO()
        Shell(db, out).command(".esquema h")
        assert "p_id INTEGER REFERENCES p(id)" in out.getvalue()


def test_hijo_que_referencia_su_llave_primaria():
    db = connect()
    db.execute("CREATE TABLE persona (id INTEGER PRIMARY KEY)")
    db.execute("CREATE TABLE perfil (id INTEGER PRIMARY KEY REFERENCES persona)")
    db.execute("INSERT INTO persona VALUES (1)")
    db.execute("INSERT INTO perfil VALUES (1)")
    with pytest.raises(SQLError, match="perfil.id todavía lo referencia"):
        db.execute("DELETE FROM persona")

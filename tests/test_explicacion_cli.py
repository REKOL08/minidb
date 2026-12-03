import io

import pytest

from minidb import connect
from minidb.cli import Shell, format_table, main, repl


@pytest.fixture
def db():
    d = connect()
    d.execute("CREATE TABLE p (id INTEGER PRIMARY KEY, ciudad TEXT, edad INTEGER)")
    d.execute("BEGIN")
    for i in range(400):
        d.execute("INSERT INTO p (ciudad, edad) VALUES (?, ?)", (["Cali", "Pasto"][i % 2], i % 50))
    d.execute("COMMIT")
    return d


def test_explicacion_recorrido_completo_sugiere_indice(db):
    texto = db.execute("EXPLAIN ANALYZE SELECT * FROM p WHERE edad = 7").explain()
    assert "Recorrido completo de p (400 filas)" in texto
    assert "Se examinaron 400 filas de las 400 que hay y se devolvieron 8" in texto
    assert "falta un índice" in texto
    assert "Sugerencia: CREATE INDEX idx_p_edad ON p(edad);" in texto
    assert "bajaría 2 niveles del árbol" in texto


def test_explicacion_con_indice(db):
    db.execute("CREATE INDEX idx_edad ON p(edad)")
    r = db.execute("SELECT * FROM p WHERE edad = 7")
    texto = r.explain()
    assert "Búsqueda en el índice «idx_edad» de p" in texto
    assert "Por qué: el índice «idx_edad» empieza por «edad»" in texto
    assert "Sugerencia" not in texto and len(r.rows) == 8
    assert "Se examinaron 8 filas" in texto


def test_explain_sin_analyze_avisa(db):
    texto = db.execute("EXPLAIN SELECT ciudad, COUNT(*) FROM p GROUP BY ciudad ORDER BY 2 DESC").explain()
    assert "Agrupación: GROUP BY ciudad" in texto and "Ordenamiento en memoria" in texto
    assert "no se ejecutó" in texto


def test_explicacion_de_join_y_ddl(db):
    db.execute("CREATE TABLE c (nombre TEXT PRIMARY KEY, depto TEXT)")
    db.execute("INSERT INTO c VALUES ('Cali', 'Valle'), ('Pasto', 'Nariño')")
    texto = db.execute("SELECT c.depto, COUNT(*) FROM p JOIN c ON c.nombre = p.ciudad GROUP BY c.depto").explain()
    assert "JOIN con c usando su llave primaria" in texto
    assert db.execute("CREATE TABLE z (a INTEGER)").explain() == "Tabla z creada"


def test_format_table():
    t = format_table(["a", "b"], [(1, None), (22, "x")])
    assert t.splitlines()[1] == "| a  | b    |"
    assert t.splitlines()[3] == "|  1 | NULL |"


def test_shell_comandos(db):
    out = io.StringIO()
    sh = Shell(db, out)
    db.execute("CREATE UNIQUE INDEX idx_c ON p(edad, id)")
    entrada = io.StringIO(".tablas\n.esquema p\n.arbol p\n.explicar on\nSELECT edad\nFROM p WHERE id = 1;\n"
                          ".esquema nada\n.otro\nSELEC 1;\n.salir\nSELECT 2;\n")
    repl(sh, entrada)
    s = out.getvalue()
    assert "p  (400 filas, 1 índice)" in s
    assert "CREATE UNIQUE INDEX idx_c ON p(edad, id);" in s
    assert "tabla p: altura 2" in s
    assert "Modo explicación: activado" in s
    assert "Búsqueda por llave primaria en p" in s
    assert "Error: La tabla 'nada' no existe" in s
    assert "Comando desconocido: .otro" in s
    assert "Error: Sentencia desconocida" in s
    assert "| 2 |" not in s  # después de .salir no se ejecuta nada


def test_main_con_archivo(tmp_path, capsys):
    f = str(tmp_path / "m.db")
    assert main([f, "-c", "CREATE TABLE t (id INTEGER PRIMARY KEY, n TEXT); INSERT INTO t VALUES (1, 'ñ');"]) == 0
    assert main([f, "-e", "-c", "SELECT n FROM t WHERE id = 1"]) == 0
    out = capsys.readouterr().out
    assert "| ñ |" in out and "Plan elegido" in out
    assert main([f, "-c", "SELECT * FROM nada"]) == 1
    (tmp_path / "x.db").write_bytes(b"esto no es una base" * 300)
    assert main([str(tmp_path / "x.db"), "-c", "SELECT 1"]) == 2

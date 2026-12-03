import random

from minidb import connect
from minidb.btree import MIN_FILL, BTree, Node
from minidb.pager import PAGE_SIZE, Pager


def _hojas(tree):
    """Recorre la cadena de hojas desde la primera y devuelve sus llaves."""
    _, leaf = tree._find_leaf(None)
    keys = list(leaf.keys)
    while leaf.next_leaf:
        leaf = tree._load(leaf.next_leaf)
        keys.extend(leaf.keys)
    return keys


def _validar(tree, esperado):
    assert [k for (k,), _ in tree.scan()] == sorted(esperado)
    assert [k for (k,) in _hojas(tree)] == sorted(esperado)
    for k in list(esperado)[:50]:
        assert tree.get((k,)) == esperado[k]


def test_borrado_aleatorio_mantiene_el_arbol_correcto():
    rnd = random.Random(42)
    p = Pager()
    tree = BTree.create(p)
    esperado = {}
    for k in rnd.sample(range(100_000), 15000):
        v = bytes([k % 251]) * rnd.randint(100, 250)
        tree.insert((k,), v)
        esperado[k] = v
    alto = tree.height()
    assert alto >= 3
    for k in rnd.sample(sorted(esperado), 14900):
        assert tree.delete((k,))
        del esperado[k]
    assert not tree.delete((-1,))
    _validar(tree, esperado)
    assert tree.height() < alto  # la raíz absorbió a su único hijo
    assert p.free_count > 0
    # Las páginas liberadas se reutilizan al volver a insertar
    antes = p.page_count
    for k in range(200_000, 200_500):
        tree.insert((k,), b"x" * 60)
    assert p.page_count == antes


def test_borrar_todo_deja_una_hoja_vacia():
    p = Pager()
    tree = BTree.create(p)
    for k in range(3000):
        tree.insert((k,), b"v" * 30)
    for k in range(3000):
        tree.delete((k,))
    assert tree.height() == 1 and list(tree.scan()) == []
    assert tree.shape()["leaves"] == 1
    assert p.free_count == p.page_count - 2  # solo quedan en uso el encabezado y la raíz
    tree.insert((7,), b"otra vez")
    assert tree.get((7,)) == b"otra vez"


def test_prestamo_entre_hermanos_que_no_caben_juntos():
    p = Pager()
    tree = BTree.create(p)
    for k in range(400):
        tree.insert((k,), b"z" * 200)  # unas 19 filas por hoja
    shape = tree.shape()
    # Se vacía casi toda una hoja del medio: sus vecinas están llenas y no cabe una fusión
    for k in range(100, 117):
        tree.delete((k,))
    esperado = {k: b"z" * 200 for k in range(400) if not 100 <= k < 117}
    _validar(tree, esperado)
    root = tree._load(tree.root)
    for child in root.children:
        assert tree._load(child).size() >= MIN_FILL or len(root.children) == 1
    assert tree.shape()["leaves"] <= shape["leaves"]


def test_llenado_tras_borrar_el_90_por_ciento():
    db = connect()
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, nombre TEXT, n INTEGER)")
    db.execute("CREATE INDEX idx_t_n ON t(n)")
    db.execute("BEGIN")
    for i in range(10_000):
        db.execute("INSERT INTO t (nombre, n) VALUES (?, ?)", (f"persona {i}", i * 7 % 1000))
    db.execute("COMMIT")
    t = db.table("t")
    assert BTree(db.pager, t.root).shape()["fill"] < 51
    r = db.execute("DELETE FROM t WHERE id % 10 != 0")
    assert r.rowcount == 9000
    assert BTree(db.pager, t.root).shape()["fill"] > 50
    assert BTree(db.pager, t.indexes[0]["root"]).shape()["fill"] > 50
    assert db.query("SELECT COUNT(*) FROM t") == [(1000,)]
    assert db.query("SELECT id FROM t WHERE n = 63 ORDER BY id") == [(10,), (1010,), (2010,), (3010,), (4010,),
                                                                    (5010,), (6010,), (7010,), (8010,), (9010,)]


def test_reequilibrio_persiste_y_se_revierte(tmp_path):
    ruta = str(tmp_path / "r.db")
    with connect(ruta) as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
        db.execute("BEGIN")
        for i in range(2000):
            db.execute("INSERT INTO t (x) VALUES (?)", ("texto " * 5,))
        db.execute("COMMIT")
        db.execute("BEGIN")
        db.execute("DELETE FROM t WHERE id > 10")
        db.execute("ROLLBACK")
        assert db.query("SELECT COUNT(*) FROM t") == [(2000,)]
        db.execute("DELETE FROM t WHERE id > 10")
    with connect(ruta) as db:
        assert db.query("SELECT COUNT(*), MAX(id) FROM t") == [(10, 10)]
        assert BTree(db.pager, db.table("t").root).height() == 1


def test_tamano_de_nodo_interno():
    n = Node(2, keys=[(1,)], children=[3, 4])
    assert n.size() < PAGE_SIZE

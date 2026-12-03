"""Motor: catálogo, planificador y ejecutor de SQL sobre los árboles B+.

Cada tabla es un árbol B+ cuya llave es la llave primaria (o un ``rowid`` oculto) y cuyo valor es la fila
codificada. Cada índice secundario es otro árbol B+ con llaves ``(columnas indexadas..., llave primaria)``.
El catálogo también es un árbol B+: nombre de tabla -> esquema en JSON.

El planificador elige, para cada tabla, el camino de acceso más barato que permite el WHERE y deja
registrados los pasos (con el motivo de cada decisión) para el modo explicación.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from .btree import BTree, DuplicateKeyError
from .codec import decode, encode
from .pager import Pager, Stats
from .sql import (
    AGGREGATES,
    Analyze,
    Begin,
    Between,
    Bin,
    Col,
    Commit,
    CreateIndex,
    CreateTable,
    Delete,
    DropTable,
    Exists,
    Explain,
    Func,
    InList,
    Insert,
    InSubquery,
    IsNull,
    Like,
    Lit,
    Param,
    Rollback,
    Select,
    SQLError,
    Subquery,
    Unary,
    Update,
    expr_sql,
    parse,
)
from .wal import WAL


# ---------------------------------------------------------------------- catálogo
@dataclass
class Table:
    name: str
    columns: list[dict]  # {"name", "type", "not_null"}
    pk: int | None  # posición de la columna llave primaria; None = rowid oculto
    root: int
    next_rowid: int = 1
    rows: int = 0
    indexes: list[dict] = field(default_factory=list)  # {"name", "columns": [pos], "unique", "root"}
    # Estadísticas de ANALYZE: {"rows", "leaves", "height", "indexes": {nombre: {"height", "distinct", "min", "max"}}}
    stats: dict | None = None

    def col_index(self, name: str) -> int | None:
        low = name.lower()
        for i, c in enumerate(self.columns):
            if c["name"].lower() == low:
                return i
        return None

    def col_name(self, i: int) -> str:
        return self.columns[i]["name"]

    def to_json(self) -> bytes:
        data = {"name": self.name, "columns": self.columns, "pk": self.pk, "root": self.root,
                "next_rowid": self.next_rowid, "rows": self.rows, "indexes": self.indexes}
        if self.stats is not None:
            data["stats"] = self.stats
        return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()

    @classmethod
    def from_json(cls, raw: bytes) -> Table:
        return cls(**json.loads(raw))


@dataclass
class Step:
    """Un paso del plan, con el motivo de la decisión (lo usa el modo explicación)."""

    kind: str
    table: str | None = None
    alias: str | None = None
    index: str | None = None
    condition: str | None = None
    reason: str = ""
    suggestion: str | None = None
    table_rows: int | None = None
    level: int = 0  # 1 para los pasos de una subconsulta
    estimate: int | None = None  # filas que el planificador espera leer (solo con ANALYZE)
    cost: int | None = None  # páginas que espera leer (solo con ANALYZE)


@dataclass
class Result:
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    message: str = ""
    rowcount: int = 0
    plan: list[Step] = field(default_factory=list)
    stats: Stats = field(default_factory=Stats)
    rows_examined: int = 0
    elapsed_ms: float = 0.0
    executed: bool = True  # False en EXPLAIN sin ANALYZE
    statement: str = ""

    def __iter__(self):
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.rows)

    def explain(self) -> str:
        from .explain import narrate

        return narrate(self)


# ---------------------------------------------------------------------- evaluación de expresiones
def truthy(v: Any) -> bool:
    return v is not None and bool(v)


def _type_name(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, int):
        return "INTEGER"
    if isinstance(v, float):
        return "REAL"
    return "TEXT"


def _compare(op: str, a: Any, b: Any) -> Any:
    if a is None or b is None:
        return None
    if isinstance(a, str) != isinstance(b, str):
        raise SQLError(f"No se puede comparar {_type_name(a)} con {_type_name(b)} ({a!r} {op} {b!r})")
    if op == "=":
        r = a == b
    elif op == "!=":
        r = a != b
    elif op == "<":
        r = a < b
    elif op == "<=":
        r = a <= b
    elif op == ">":
        r = a > b
    else:
        r = a >= b
    return int(r)


def _like_regex(pattern: str) -> re.Pattern:
    out = []
    for ch in pattern:
        out.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
    return re.compile("".join(out), re.IGNORECASE | re.DOTALL)


class Scope:
    """Columnas visibles en una consulta: (alias, columna) -> posición en la fila combinada."""

    def __init__(self, sources: list[tuple[str, Table]]):
        self.sources = sources
        self.cols: list[tuple[str, str]] = []
        for alias, table in sources:
            for c in table.columns:
                self.cols.append((alias.lower(), c["name"].lower()))
        self._cache: dict[int, int] = {}

    def resolve(self, col: Col) -> int:
        hit = self._cache.get(id(col))
        if hit is not None:
            return hit
        name = col.name.lower()
        if col.table:
            t = col.table.lower()
            matches = [i for i, (a, c) in enumerate(self.cols) if a == t and c == name]
            if not matches:
                if not any(a == t for a, _ in self.cols):
                    raise SQLError(f"Tabla o alias desconocido: {col.table!r}")
                raise SQLError(f"La tabla {col.table!r} no tiene la columna {col.name!r}")
        else:
            matches = [i for i, (_, c) in enumerate(self.cols) if c == name]
            if not matches:
                raise SQLError(f"Columna desconocida: {col.name!r}")
            if len(matches) > 1:
                raise SQLError(f"La columna {col.name!r} es ambigua: indique la tabla (por ejemplo t.{col.name})")
        self._cache[id(col)] = matches[0]
        return matches[0]


EMPTY_SCOPE = Scope([])


class Evaluator:
    def __init__(self, scope: Scope, params: tuple, aggs: dict[int, Any] | None = None):
        self.scope = scope
        self.params = params
        self.aggs = aggs

    def ev(self, e, row: tuple) -> Any:
        if isinstance(e, Lit):
            return e.value
        if isinstance(e, Col):
            return row[self.scope.resolve(e)]
        if isinstance(e, Param):
            return self.params[e.index]
        if isinstance(e, Bin):
            op = e.op
            if op == "AND":
                a = self.ev(e.left, row)
                if a is not None and not a:
                    return 0
                b = self.ev(e.right, row)
                if b is not None and not b:
                    return 0
                return None if a is None or b is None else 1
            if op == "OR":
                a = self.ev(e.left, row)
                if truthy(a):
                    return 1
                b = self.ev(e.right, row)
                if truthy(b):
                    return 1
                return None if a is None or b is None else 0
            a, b = self.ev(e.left, row), self.ev(e.right, row)
            if op in ("=", "!=", "<", "<=", ">", ">="):
                return _compare(op, a, b)
            if a is None or b is None:
                return None
            if op == "||":
                return f"{a}{b}"
            if isinstance(a, str) or isinstance(b, str):
                raise SQLError(f"El operador {op} no admite texto ({a!r} {op} {b!r})")
            if op == "+":
                return a + b
            if op == "-":
                return a - b
            if op == "*":
                return a * b
            if b == 0:
                raise SQLError("División por cero")
            if op == "/":
                return a // b if isinstance(a, int) and isinstance(b, int) else a / b
            return a % b
        if isinstance(e, Unary):
            v = self.ev(e.expr, row)
            if v is None:
                return None
            if e.op == "NOT":
                return int(not v)
            if isinstance(v, str):
                raise SQLError(f"No se puede negar un texto: {v!r}")
            return -v
        if isinstance(e, IsNull):
            return int((self.ev(e.expr, row) is None) != e.negated)
        if isinstance(e, Between):
            v = self.ev(e.expr, row)
            r = self._and(_compare(">=", v, self.ev(e.low, row)), _compare("<=", v, self.ev(e.high, row)))
            return None if r is None else int(bool(r) != e.negated)
        if isinstance(e, InList):
            v = self.ev(e.expr, row)
            if v is None:
                return None
            saw_null = False
            for item in e.items:
                r = _compare("=", v, self.ev(item, row))
                if r:
                    return int(not e.negated)
                saw_null |= r is None
            return None if saw_null else int(e.negated)
        if isinstance(e, Like):
            v, p = self.ev(e.expr, row), self.ev(e.pattern, row)
            if v is None or p is None:
                return None
            return int(bool(_like_regex(str(p)).fullmatch(str(v))) != e.negated)
        if isinstance(e, Func):
            return self.func(e, row)
        if isinstance(e, Subquery):
            return e.value
        if isinstance(e, InSubquery):
            v = self.ev(e.expr, row)
            if v is None:
                return None
            saw_null = False
            for item in e.sub.value:
                r = _compare("=", v, item)
                if r:
                    return int(not e.negated)
                saw_null |= r is None
            return None if saw_null else int(e.negated)
        if isinstance(e, Exists):
            return int(e.sub.value)
        raise SQLError(f"Expresión no soportada: {e!r}")  # pragma: no cover

    @staticmethod
    def _and(a, b):
        if a == 0 or b == 0:
            return 0
        return None if a is None or b is None else 1

    def func(self, e: Func, row: tuple) -> Any:
        if e.name in AGGREGATES:
            if self.aggs is None or id(e) not in self.aggs:
                raise SQLError(f"{e.name}() solo puede usarse en SELECT, HAVING u ORDER BY de una consulta agregada")
            return self.aggs[id(e)]
        args = [self.ev(a, row) for a in e.args]
        name = e.name

        def need(n_min: int, n_max: int | None = None) -> None:
            if not n_min <= len(args) <= (n_max if n_max is not None else n_min):
                raise SQLError(f"{name}() recibió {len(args)} argumentos")

        if name in ("COALESCE", "IFNULL"):
            if not args:
                raise SQLError(f"{name}() necesita al menos un argumento")
            return next((a for a in args if a is not None), None)
        if name in ("LOWER", "UPPER", "LENGTH", "ABS"):
            need(1)
            v = args[0]
            if v is None:
                return None
            if name == "LOWER":
                return str(v).lower()
            if name == "UPPER":
                return str(v).upper()
            if name == "LENGTH":
                return len(str(v))
            if isinstance(v, str):
                raise SQLError("ABS() no admite texto")
            return abs(v)
        if name == "ROUND":
            need(1, 2)
            if args[0] is None:
                return None
            return round(float(args[0]), int(args[1]) if len(args) == 2 and args[1] is not None else 0)
        if name == "SUBSTR":
            need(2, 3)
            if args[0] is None or args[1] is None:
                return None
            s, start = str(args[0]), int(args[1])
            begin = start - 1 if start > 0 else max(len(s) + start, 0)
            return s[begin:] if len(args) == 2 or args[2] is None else s[begin:begin + int(args[2])]
        raise SQLError(f"Función desconocida: {name}()")


def contains_aggregate(e) -> bool:
    return any(isinstance(n, Func) and n.name in AGGREGATES for n in walk(e))


def walk(e) -> Iterator:
    """Recorre todos los nodos de una expresión."""
    if e is None:
        return
    yield e
    if isinstance(e, Bin):
        yield from walk(e.left)
        yield from walk(e.right)
    elif isinstance(e, (Unary, IsNull)):
        yield from walk(e.expr)
    elif isinstance(e, Between):
        yield from walk(e.expr)
        yield from walk(e.low)
        yield from walk(e.high)
    elif isinstance(e, InList):
        yield from walk(e.expr)
        for i in e.items:
            yield from walk(i)
    elif isinstance(e, Like):
        yield from walk(e.expr)
        yield from walk(e.pattern)
    elif isinstance(e, Func):
        for a in e.args:
            yield from walk(a)
    elif isinstance(e, InSubquery):
        yield from walk(e.expr)
        yield e.sub
    elif isinstance(e, Exists):
        yield e.sub
    # Una Subquery no se recorre por dentro: sus columnas pertenecen a su propia consulta.


def is_constant(e) -> bool:
    return not any(isinstance(n, Col) or (isinstance(n, Func) and n.name in AGGREGATES) for n in walk(e))


def conjuncts(e) -> list:
    if e is None:
        return []
    if isinstance(e, Bin) and e.op == "AND":
        return conjuncts(e.left) + conjuncts(e.right)
    return [e]


_FLIP = {"=": "=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}


def _fits(column: dict, value: Any) -> bool:
    """¿Se puede usar ``value`` para buscar en un árbol ordenado por esta columna?"""
    if value is None:
        return False
    if column["type"] == "TEXT":
        return isinstance(value, str)
    return isinstance(value, (int, float))


# ---------------------------------------------------------------------- caminos de acceso
@dataclass
class Access:
    kind: str  # pk_eq, pk_in, index_eq, pk_range, index_range, full_scan
    index: dict | None = None
    keys: list[tuple] = field(default_factory=list)
    low: tuple | None = None  # (valor, inclusivo)
    high: tuple | None = None
    condition: str | None = None


class Database:
    """Una base minidb. ``Database()`` vive en memoria; ``Database("archivo.db")`` en disco."""

    def __init__(self, path: str = ":memory:", cache_pages: int = 256):
        self.pager = Pager(path, cache_pages)
        self._open_storage()
        if self.pager.catalog_root == 0:
            tree = BTree.create(self.pager)
            self.pager.set_catalog_root(tree.root)
            self.pager.commit()
        self.catalog = BTree(self.pager, self.pager.catalog_root)
        self.tables = self._load_tables()
        self.in_transaction = False
        self._dirty_tables: set[str] = set()
        self._examined = 0
        self._fk_checks = 0

    def _open_storage(self) -> None:
        """Conecta el registro WAL y rehace las transacciones que quedaron confirmadas solo en él."""
        self.recovered = (0, 0)
        if self.pager.path == ":memory:":
            return
        wal = WAL(self.pager.path + "-wal")
        self.recovered = wal.recover(self.pager.file)
        if self.recovered[1]:
            self.pager.reload()
        self.pager.wal = wal

    # ------------------------------------------------------------------ API pública
    def execute(self, sql: str, params: tuple | list = ()) -> Result:
        """Ejecuta una o varias sentencias y devuelve el resultado de la última."""
        results = self.execute_script(sql, params)
        return results[-1] if results else Result(message="(sin sentencias)")

    def execute_script(self, sql: str, params: tuple | list = ()) -> list[Result]:
        """Ejecuta una o varias sentencias y devuelve el resultado de cada una."""
        stmts = parse(sql)
        params = tuple(params)
        used = sum(1 for s in stmts for n in _stmt_nodes(s) if isinstance(n, Param))
        if used != len(params):
            raise SQLError(f"La consulta tiene {used} parámetros '?' y se entregaron {len(params)}")
        return [self._run(stmt, params) for stmt in stmts]

    def query(self, sql: str, params: tuple | list = ()) -> list[tuple]:
        return self.execute(sql, params).rows

    def close(self) -> None:
        if self.in_transaction:
            self._rollback()
        self.pager.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ transacciones
    def _run(self, stmt, params: tuple) -> Result:
        before = self.pager.stats.copy()
        start = time.perf_counter()
        self._examined = 0
        self._fk_checks = 0
        try:
            if isinstance(stmt, Begin):
                if self.in_transaction:
                    raise SQLError("Ya hay una transacción abierta")
                self.in_transaction = True
                result = Result(message="Transacción iniciada")
            elif isinstance(stmt, Commit):
                if not self.in_transaction:
                    raise SQLError("No hay una transacción abierta")
                self._commit()
                self.in_transaction = False
                result = Result(message="Transacción confirmada")
            elif isinstance(stmt, Rollback):
                if not self.in_transaction:
                    raise SQLError("No hay una transacción abierta")
                self._rollback()
                self.in_transaction = False
                result = Result(message="Transacción revertida")
            else:
                result = self._dispatch(stmt, params)
                self._save_tables()
                if not self.in_transaction:
                    self._commit()
        except Exception as exc:
            had_tx = self.in_transaction
            self._rollback()
            self.in_transaction = False
            if isinstance(exc, (DuplicateKeyError, ValueError, TypeError, OverflowError)) and not isinstance(exc, SQLError):
                exc = SQLError(str(exc))
            if had_tx and isinstance(exc, SQLError):
                exc = SQLError(f"{exc}\n(la transacción se revirtió completa)")
            raise exc from None
        result.stats = self.pager.stats - before
        result.elapsed_ms = (time.perf_counter() - start) * 1000
        result.rows_examined = self._examined
        result.statement = type(stmt).__name__
        return result

    def _commit(self) -> None:
        self.pager.commit()

    def _rollback(self) -> None:
        self.pager.rollback()
        self._dirty_tables.clear()
        self.tables = self._load_tables()

    def _load_tables(self) -> dict[str, Table]:
        return {k[0]: Table.from_json(v) for k, v in self.catalog.scan()}

    def _save_tables(self) -> None:
        for name in sorted(self._dirty_tables):
            if name in self.tables:
                raw = self.tables[name].to_json()
                try:
                    self.catalog.insert((name,), raw, replace=True)
                except ValueError:
                    raise SQLError(f"El esquema de la tabla {name!r} es demasiado grande para el catálogo") from None
        self._dirty_tables.clear()

    def _touch(self, table: Table) -> None:
        self._dirty_tables.add(table.name.lower())

    def table(self, name: str) -> Table:
        t = self.tables.get(name.lower())
        if t is None:
            raise SQLError(f"La tabla {name!r} no existe")
        return t

    # ------------------------------------------------------------------ despacho
    def _dispatch(self, stmt, params: tuple) -> Result:
        target = stmt.statement if isinstance(stmt, Explain) and not stmt.analyze else stmt
        if isinstance(target, (Select, Insert, Update, Delete)):
            sub_plan = self._subqueries(target, params)
            result = self._dispatch_stmt(stmt, params)
            result.plan = sub_plan + result.plan
            return result
        return self._dispatch_stmt(stmt, params)

    def _subqueries(self, stmt, params: tuple) -> list[Step]:
        """Ejecuta una vez, antes de la sentencia, cada subconsulta (no correlacionada) que contiene."""
        plan: list[Step] = []
        for node in _stmt_nodes(stmt, deep=False):
            if isinstance(node, Subquery) and not node.done:
                self._run_subquery(node, params, plan)
        return plan

    def _run_subquery(self, sub: Subquery, params: tuple, plan: list[Step]) -> None:
        inner_plan = self._subqueries(sub.select, params)
        try:
            steps, rows, columns = self._prepare_select(sub.select, params)
            rows = list(itertools.islice(rows, 1)) if sub.mode == "exists" else list(rows)
        except SQLError as exc:
            msg = str(exc)
            if msg.startswith(("Columna desconocida", "Tabla o alias desconocido")):
                msg += ("\n(en la subconsulta «" + sub.text + "»; minidb aún no admite subconsultas correlacionadas, "
                        "que usan columnas de la consulta externa)")
            raise SQLError(msg) from None
        if sub.mode != "exists" and len(columns) != 1:
            raise SQLError(f"La subconsulta «{sub.text}» debe devolver una sola columna y devuelve {len(columns)}")
        if sub.mode == "scalar":
            if len(rows) > 1:
                raise SQLError(f"La subconsulta escalar «{sub.text}» devolvió {len(rows)} filas; debe devolver como máximo una")
            sub.value = rows[0][0] if rows else None
            got = f"devolvió {sub.value!r}" if rows else "no devolvió filas (vale NULL)"
        elif sub.mode == "in":
            sub.value = [r[0] for r in rows]
            got = f"devolvió {len(rows)} valor{'es' * (len(rows) != 1)} para comparar"
        else:
            sub.value = bool(rows)
            got = "encontró al menos una fila (se detuvo en la primera)" if rows else "no encontró filas"
        sub.done = True
        plan.append(Step("subquery", condition=sub.text,
                         reason=f"no depende de las filas de la consulta externa, así que se ejecuta una sola vez antes; {got}"))
        for st in inner_plan + steps:
            st.level += 1
            plan.append(st)

    def _dispatch_stmt(self, stmt, params: tuple) -> Result:
        if isinstance(stmt, Select):
            return self._select(stmt, params)
        if isinstance(stmt, Insert):
            return self._insert(stmt, params)
        if isinstance(stmt, Update):
            return self._update(stmt, params)
        if isinstance(stmt, Delete):
            return self._delete(stmt, params)
        if isinstance(stmt, CreateTable):
            return self._create_table(stmt)
        if isinstance(stmt, CreateIndex):
            return self._create_index(stmt)
        if isinstance(stmt, DropTable):
            return self._drop_table(stmt)
        if isinstance(stmt, Analyze):
            return self._analyze(stmt)
        if isinstance(stmt, Explain):
            if stmt.analyze:
                inner = self._dispatch(stmt.statement, params)
                inner.columns, inner.rows = [], []
                return inner
            return self._plan_only(stmt.statement, params)
        raise SQLError(f"Sentencia no soportada: {type(stmt).__name__}")  # pragma: no cover

    # ------------------------------------------------------------------ DDL
    def _create_table(self, s: CreateTable) -> Result:
        if s.name.lower() in self.tables:
            if s.if_not_exists:
                return Result(message=f"La tabla {s.name} ya existía")
            raise SQLError(f"La tabla {s.name!r} ya existe")
        names = [c.name.lower() for c in s.columns]
        if len(set(names)) != len(names):
            raise SQLError("Hay columnas repetidas en la definición")
        pks = [i for i, c in enumerate(s.columns) if c.primary_key]
        if len(pks) > 1:
            raise SQLError("Solo se admite una columna como llave primaria")
        cols = [{"name": c.name, "type": c.type, "not_null": c.not_null or c.primary_key} for c in s.columns]
        for c, col in zip(s.columns, cols):
            if c.references:
                col["references"] = self._check_reference(s, c, pks)
        tree = BTree.create(self.pager)
        table = Table(s.name, cols, pks[0] if pks else None, tree.root)
        self.tables[s.name.lower()] = table
        self._touch(table)
        for i, c in enumerate(s.columns):
            if c.unique and not c.primary_key:
                self._build_index(table, f"{s.name}_{c.name}_unico", [i], unique=True)
        return Result(message=f"Tabla {s.name} creada")

    def _check_reference(self, s: CreateTable, c, pks: list[int]) -> dict:
        """Valida ``REFERENCES tabla(columna)``: la columna referida debe ser PRIMARY KEY o UNIQUE y del mismo tipo."""
        ref_table, ref_col = c.references
        if ref_table.lower() == s.name.lower():  # se refiere a sí misma
            names = [x.name for x in s.columns]
            types = [x.type for x in s.columns]
            pk = pks[0] if pks else None
            unique = {i for i, x in enumerate(s.columns) if x.unique}
            parent_name = s.name
        else:
            parent = self.tables.get(ref_table.lower())
            if parent is None:
                raise SQLError(f"La columna {s.name}.{c.name} referencia la tabla {ref_table!r}, que no existe")
            names = [x["name"] for x in parent.columns]
            types = [x["type"] for x in parent.columns]
            pk = parent.pk
            unique = {ix["columns"][0] for ix in parent.indexes if ix["unique"] and len(ix["columns"]) == 1}
            parent_name = parent.name
        if ref_col is None:
            if pk is None:
                raise SQLError(f"La tabla {parent_name} no tiene llave primaria: indique la columna, REFERENCES {parent_name}(columna)")
            pos = pk
        else:
            low = [n.lower() for n in names]
            if ref_col.lower() not in low:
                raise SQLError(f"La tabla {parent_name} no tiene la columna {ref_col!r}")
            pos = low.index(ref_col.lower())
        if pos != pk and pos not in unique:
            raise SQLError(f"La columna referenciada {parent_name}.{names[pos]} debe ser PRIMARY KEY o UNIQUE")
        if types[pos] != c.type:
            raise SQLError(f"La columna {s.name}.{c.name} es {c.type} y {parent_name}.{names[pos]} es {types[pos]}: "
                           "una clave foránea debe tener el mismo tipo que la columna referenciada")
        return {"table": parent_name, "column": names[pos]}

    # ------------------------------------------------------------------ claves foráneas
    def _parent_has(self, parent: Table, pos: int, value: Any) -> bool:
        self._fk_checks += 1
        if pos == parent.pk:
            return BTree(self.pager, parent.root).get((value,)) is not None
        ix = next(ix for ix in parent.indexes if ix["unique"] and ix["columns"] == [pos])
        return next(iter(BTree(self.pager, ix["root"]).scan_prefix((value,))), None) is not None

    def _check_fk_out(self, table: Table, row: tuple) -> None:
        """Cada valor de una columna con REFERENCES debe existir en la tabla referenciada."""
        for i, c in enumerate(table.columns):
            ref = c.get("references")
            if ref is None or row[i] is None:
                continue
            parent = self.table(ref["table"])
            pos = parent.col_index(ref["column"])
            if not self._parent_has(parent, pos, row[i]):
                raise SQLError(f"Clave foránea violada: {table.name}.{c['name']} = {row[i]!r} no existe en "
                               f"{parent.name}({ref['column']})")

    def _check_fk_in(self, table: Table, old_rows: list[tuple], verb: str) -> None:
        """Ninguna fila de otra tabla puede quedar apuntando a un valor que ya no existe (RESTRICT)."""
        for child in self.tables.values():
            for ci, c in enumerate(child.columns):
                ref = c.get("references")
                if ref is None or ref["table"].lower() != table.name.lower():
                    continue
                pos = table.col_index(ref["column"])
                for v in {r[pos] for r in old_rows if r[pos] is not None}:
                    if self._parent_has(table, pos, v):  # el valor sigue existiendo (p. ej. un UPDATE que no lo cambió)
                        continue
                    if self._child_uses(child, ci, v):
                        raise SQLError(f"No se puede {verb} {table.name}({ref['column']}) = {v!r}: "
                                       f"{child.name}.{c['name']} todavía lo referencia")

    def _child_uses(self, child: Table, pos: int, value: Any) -> bool:
        self._fk_checks += 1
        ix = next((ix for ix in child.indexes if ix["columns"][0] == pos), None)
        if pos == child.pk:
            return BTree(self.pager, child.root).get((value,)) is not None
        if ix is not None:
            return next(iter(BTree(self.pager, ix["root"]).scan_prefix((value,))), None) is not None
        return any(row[pos] == value for _, row in self._scan_table(child))

    def _fk_step(self, plan: list[Step], table: Table) -> None:
        if self._fk_checks:
            plan.append(Step("fk_check", table.name, reason=f"se hicieron {_plural_es(self._fk_checks, 'búsqueda')} para "
                             "comprobar que ninguna clave foránea apunte a una fila inexistente"))

    def _create_index(self, s: CreateIndex) -> Result:
        table = self.table(s.table)
        if any(ix["name"].lower() == s.name.lower() for t in self.tables.values() for ix in t.indexes):
            if s.if_not_exists:
                return Result(message=f"El índice {s.name} ya existía")
            raise SQLError(f"El índice {s.name!r} ya existe")
        positions = []
        for c in s.columns:
            i = table.col_index(c)
            if i is None:
                raise SQLError(f"La tabla {table.name!r} no tiene la columna {c!r}")
            positions.append(i)
        self._build_index(table, s.name, positions, s.unique)
        return Result(message=f"Índice {s.name} creado sobre {table.name}({', '.join(s.columns)}) con {table.rows} filas")

    def _build_index(self, table: Table, name: str, positions: list[int], unique: bool) -> None:
        tree = BTree.create(self.pager)
        index = {"name": name, "columns": positions, "unique": unique, "root": tree.root}
        for key, row in self._scan_table(table):
            self._index_insert(table, index, tree, row, key)
        table.indexes.append(index)
        self._touch(table)

    def _drop_table(self, s: DropTable) -> Result:
        if s.name.lower() not in self.tables:
            if s.if_exists:
                return Result(message=f"La tabla {s.name} no existía")
            raise SQLError(f"La tabla {s.name!r} no existe")
        for child in self.tables.values():
            if child.name.lower() == s.name.lower():
                continue
            for c in child.columns:
                if c.get("references", {}).get("table", "").lower() == s.name.lower():
                    raise SQLError(f"No se puede eliminar la tabla {s.name}: {child.name}.{c['name']} la referencia")
        table = self.tables.pop(s.name.lower())
        self.catalog.delete((s.name.lower(),))
        freed = BTree(self.pager, table.root).drop()
        for ix in table.indexes:
            freed += BTree(self.pager, ix["root"]).drop()
        return Result(message=f"Tabla {s.name} eliminada ({freed} página{'s' * (freed != 1)} quedan libres para reutilizarse)")

    def _analyze(self, s: Analyze) -> Result:
        """Guarda en el catálogo cuántas filas y valores distintos hay, para que el planificador estime costos."""
        tables = [self.table(s.table)] if s.table else list(self.tables.values())
        lines = []
        for t in tables:
            tree = BTree(self.pager, t.root)
            shape = tree.shape()
            stats = {"rows": shape["entries"], "leaves": shape["leaves"], "height": shape["height"], "indexes": {}}
            for ix in t.indexes:
                itree = BTree(self.pager, ix["root"])
                width = len(ix["columns"])
                distinct = [0] * width
                last: tuple | None = None
                lo = hi = None
                for key, _ in itree.scan():
                    first = key[0]
                    if isinstance(first, (int, float)):
                        lo = first if lo is None else min(lo, first)
                        hi = first if hi is None else max(hi, first)
                    for n in range(width):
                        if last is None or key[:n + 1] != last[:n + 1]:
                            distinct[n] += 1
                    last = key
                stats["indexes"][ix["name"]] = {"height": itree.height(), "distinct": distinct, "min": lo, "max": hi}
                cols = ", ".join(t.col_name(c) for c in ix["columns"])
                lines.append(f"  {t.name}.{ix['name']} ({cols}): {distinct[0]} valores distintos")
            t.stats = stats
            self._touch(t)
            lines.insert(len(lines) - len(t.indexes), f"  {t.name}: {stats['rows']} filas en {stats['leaves']} hojas")
        msg = "Estadísticas actualizadas:\n" + "\n".join(lines) if lines else "No hay tablas que analizar"
        return Result(message=msg)

    # ------------------------------------------------------------------ filas e índices
    def _scan_table(self, table: Table) -> Iterator[tuple[tuple, tuple]]:
        for key, raw in BTree(self.pager, table.root).scan():
            self._examined += 1
            yield key, decode(raw)[0]

    def _get_row(self, table: Table, key: tuple) -> tuple | None:
        raw = BTree(self.pager, table.root).get(key)
        if raw is None:
            return None
        self._examined += 1
        return decode(raw)[0]

    @staticmethod
    def _index_key(index: dict, row: tuple, key: tuple) -> tuple:
        return tuple(row[i] for i in index["columns"]) + key

    def _index_insert(self, table: Table, index: dict, tree: BTree, row: tuple, key: tuple) -> None:
        values = tuple(row[i] for i in index["columns"])
        if index["unique"] and None not in values:
            for _ in tree.scan_prefix(values):
                cols = ", ".join(table.col_name(i) for i in index["columns"])
                shown = values[0] if len(values) == 1 else values
                raise SQLError(f"Valor repetido {shown!r} en {table.name}({cols}), que es UNIQUE")
        tree.insert(values + key, b"")

    def _coerce(self, table: Table, i: int, v: Any) -> Any:
        col = table.columns[i]
        if v is None:
            return None
        t = col["type"]
        if t == "INTEGER":
            if isinstance(v, int):
                return int(v)
            if isinstance(v, float) and v.is_integer():
                return int(v)
        elif t == "REAL":
            if isinstance(v, (int, float)):
                return float(v)
        elif isinstance(v, str):
            return v
        raise SQLError(f"La columna {table.name}.{col['name']} es {t} y recibió {v!r} ({_type_name(v)})")

    def _store_row(self, table: Table, row: list) -> tuple:
        """Valida y guarda una fila nueva con sus entradas de índice. Devuelve su llave."""
        if table.pk is not None:
            if row[table.pk] is None and table.columns[table.pk]["type"] == "INTEGER":
                row[table.pk] = table.next_rowid
            pkv = row[table.pk]
            if isinstance(pkv, int):
                table.next_rowid = max(table.next_rowid, pkv + 1)
            key = (pkv,)
        else:
            key = (table.next_rowid,)
            table.next_rowid += 1
        for i, c in enumerate(table.columns):
            if c["not_null"] and row[i] is None:
                raise SQLError(f"La columna {table.name}.{c['name']} no admite NULL")
        tup = tuple(row)
        try:
            BTree(self.pager, table.root).insert(key, encode(tup))
        except DuplicateKeyError:
            raise SQLError(f"Llave primaria repetida en {table.name}: {key[0]!r}") from None
        except ValueError as exc:
            raise SQLError(str(exc)) from None
        for index in table.indexes:
            self._index_insert(table, index, BTree(self.pager, index["root"]), tup, key)
        table.rows += 1
        self._touch(table)
        return key

    def _remove_row(self, table: Table, key: tuple, row: tuple) -> None:
        BTree(self.pager, table.root).delete(key)
        for index in table.indexes:
            BTree(self.pager, index["root"]).delete(self._index_key(index, row, key))
        table.rows -= 1
        self._touch(table)

    # ------------------------------------------------------------------ DML
    def _insert(self, s: Insert, params: tuple) -> Result:
        table = self.table(s.table)
        if s.columns is None:
            positions = list(range(len(table.columns)))
        else:
            positions = []
            for c in s.columns:
                i = table.col_index(c)
                if i is None:
                    raise SQLError(f"La tabla {table.name!r} no tiene la columna {c!r}")
                if i in positions:
                    raise SQLError(f"La columna {c!r} aparece dos veces")
                positions.append(i)
        ev = Evaluator(EMPTY_SCOPE, params)
        for values in s.rows:
            if len(values) != len(positions):
                raise SQLError(f"Se esperaban {len(positions)} valores y llegaron {len(values)}")
            row: list = [None] * len(table.columns)
            for i, e in zip(positions, values):
                if not is_constant(e):
                    raise SQLError("VALUES solo admite valores constantes")
                row[i] = self._coerce(table, i, ev.ev(e, ()))
            self._store_row(table, row)
            self._check_fk_out(table, tuple(row))
        n = len(s.rows)
        plan = [Step("insert", table.name, reason=f"{n} fila(s) nuevas en el árbol de la tabla y en "
                     f"{len(table.indexes)} índice(s)")]
        self._fk_step(plan, table)
        return Result(message=f"{n} fila{'s' if n != 1 else ''} insertada{'s' if n != 1 else ''}", rowcount=n, plan=plan)

    def _targets(self, table: Table, where, params: tuple, plan: list[Step]) -> list[tuple[tuple, tuple]]:
        scope = Scope([(table.name, table)])
        access = self._choose_access(table, table.name, conjuncts(where), params, plan)
        ev = Evaluator(scope, params)
        if where is not None:
            plan.append(Step("filter", table.name, condition=expr_sql(where)))
        return [(k, r) for k, r in self._fetch(table, access) if where is None or truthy(ev.ev(where, r))]

    def _update(self, s: Update, params: tuple) -> Result:
        table = self.table(s.table)
        plan: list[Step] = []
        assigns = []
        for c, e in s.assignments:
            i = table.col_index(c)
            if i is None:
                raise SQLError(f"La tabla {table.name!r} no tiene la columna {c!r}")
            assigns.append((i, e))
        targets = self._targets(table, s.where, params, plan)
        ev = Evaluator(Scope([(table.name, table)]), params)
        new_rows = []
        for _key, row in targets:
            new = list(row)
            for i, e in assigns:
                new[i] = self._coerce(table, i, ev.ev(e, row))
            new_rows.append(new)
        # Primero se quitan todas las filas viejas y luego se guardan las nuevas: así
        # "SET id = id + 1" no choca con la fila siguiente.
        for key, row in targets:
            self._remove_row(table, key, row)
        for new in new_rows:
            self._store_row(table, new)
        for new in new_rows:
            self._check_fk_out(table, tuple(new))
        self._check_fk_in(table, [r for _, r in targets], "modificar")
        n = len(targets)
        plan.append(Step("update", table.name, reason=f"{n} fila(s) modificadas"))
        self._fk_step(plan, table)
        return Result(message=f"{n} fila{'s' if n != 1 else ''} actualizada{'s' if n != 1 else ''}", rowcount=n, plan=plan)

    def _delete(self, s: Delete, params: tuple) -> Result:
        table = self.table(s.table)
        plan: list[Step] = []
        targets = self._targets(table, s.where, params, plan)
        for key, row in targets:
            self._remove_row(table, key, row)
        self._check_fk_in(table, [r for _, r in targets], "borrar")
        n = len(targets)
        plan.append(Step("delete", table.name, reason=f"{n} fila(s) borradas"))
        self._fk_step(plan, table)
        return Result(message=f"{n} fila{'s' if n != 1 else ''} borrada{'s' if n != 1 else ''}", rowcount=n, plan=plan)

    # ------------------------------------------------------------------ planificador: una tabla
    def _choose_access(self, table: Table, alias: str, conds: list, params: tuple, plan: list[Step]) -> Access:
        ev = Evaluator(EMPTY_SCOPE, params)
        eq: dict[int, tuple[Any, str]] = {}
        ins: dict[int, tuple[list, str]] = {}
        low: dict[int, tuple[tuple, str]] = {}
        high: dict[int, tuple[tuple, str]] = {}
        mentioned: list[int] = []

        def column_of(e) -> int | None:
            if isinstance(e, Col) and (e.table is None or e.table.lower() == alias.lower()):
                return table.col_index(e.name)
            return None

        for c in conds:
            text = expr_sql(c)
            if isinstance(c, Bin) and c.op in _FLIP:
                col, other, op = column_of(c.left), c.right, c.op
                if col is None:
                    col, other, op = column_of(c.right), c.left, _FLIP[c.op]
                if col is None or not is_constant(other):
                    continue
                v = ev.ev(other, ())
                mentioned.append(col)
                if not _fits(table.columns[col], v):
                    continue
                if op == "=":
                    eq.setdefault(col, (v, text))
                elif op in (">", ">="):
                    low.setdefault(col, ((v, op == ">="), text))
                else:
                    high.setdefault(col, ((v, op == "<="), text))
            elif isinstance(c, Between) and not c.negated:
                col = column_of(c.expr)
                if col is None or not (is_constant(c.low) and is_constant(c.high)):
                    continue
                mentioned.append(col)
                lo, hi = ev.ev(c.low, ()), ev.ev(c.high, ())
                if _fits(table.columns[col], lo) and _fits(table.columns[col], hi):
                    low.setdefault(col, ((lo, True), text))
                    high.setdefault(col, ((hi, True), text))
            elif isinstance(c, (InList, InSubquery)) and not c.negated:
                col = column_of(c.expr)
                if col is None or (isinstance(c, InList) and not all(is_constant(i) for i in c.items)):
                    continue
                mentioned.append(col)
                vals = [ev.ev(i, ()) for i in c.items] if isinstance(c, InList) else list(c.sub.value)
                vals = [v for v in vals if v is not None]  # un NULL de la lista nunca es igual a nada
                if all(_fits(table.columns[col], v) for v in vals):
                    ins.setdefault(col, (vals, text))
            else:
                for n in walk(c):
                    col = column_of(n)
                    if col is not None:
                        mentioned.append(col)

        pk = table.pk
        by_first = {ix["columns"][0]: ix for ix in sorted(table.indexes, key=lambda ix: (not ix["unique"], len(ix["columns"])))}
        best = None  # (columnas iniciales del índice fijadas por igualdades, índice)
        for ix in table.indexes:
            n = 0
            while n < len(ix["columns"]) and ix["columns"][n] in eq:
                n += 1
            if n and (best is None or (n, ix["unique"]) > (best[0], best[1]["unique"])):
                best = (n, ix)
        name = table.name
        step = Step("full_scan", name, alias if alias != name else None, table_rows=table.rows)

        def ranged(col: int) -> str:
            texts = {t for t in (low.get(col, (None, None))[1], high.get(col, (None, None))[1]) if t}
            return " AND ".join(sorted(texts))

        access: Access
        if pk is not None and pk in eq:
            v, text = eq[pk]
            access = Access("pk_eq", keys=[(v,)], condition=text)
            step.reason = f"la condición «{text}» fija la llave primaria: basta bajar por el árbol B+ hasta una hoja"
        elif best and best[1]["unique"] and best[0] == len(best[1]["columns"]):
            ix, n = best[1], best[0]
            v, text = self._prefix(ix, n, eq)
            access = Access("index_eq", ix, keys=[v], condition=text)
            step.reason = f"el índice único «{ix['name']}» encuentra la fila de «{text}» sin recorrer la tabla"
        elif pk is not None and pk in ins:
            vals, text = ins[pk]
            access = Access("pk_in", keys=sorted({(v,) for v in vals}), condition=text)
            step.reason = f"«{text}» es una lista de valores de la llave primaria: una búsqueda en el árbol por cada uno"
        elif best:
            ix, n = best[1], best[0]
            v, text = self._prefix(ix, n, eq)
            access = Access("index_eq", ix, keys=[v], condition=text)
            cols = ", ".join(table.col_name(c) for c in ix["columns"][:n])
            step.reason = (f"el índice «{ix['name']}» empieza por «{cols}», que el WHERE compara con "
                           f"igualdad en «{text}»")
        elif pk is not None and (pk in low or pk in high):
            text = ranged(pk)
            access = Access("pk_range", low=low.get(pk, (None,))[0], high=high.get(pk, (None,))[0], condition=text)
            step.reason = (f"«{text}» es un rango de la llave primaria: se baja a la primera hoja del rango y se "
                           "avanza por las hojas enlazadas hasta salir de él")
        elif (col := next((c for c in list(low) + list(high) if c in by_first), None)) is not None:
            ix = by_first[col]
            text = ranged(col)
            access = Access("index_range", ix, low=low.get(col, (None,))[0], high=high.get(col, (None,))[0], condition=text)
            step.reason = f"«{text}» es un rango sobre «{table.col_name(col)}», la primera columna del índice «{ix['name']}»"
        else:
            access = Access("full_scan")
            if not conds:
                step.reason = "no hay condiciones sobre esta tabla: hay que leer todas sus filas"
            else:
                step.reason = "ninguna condición del WHERE puede usar la llave primaria ni un índice"
                candidates = [c for c in itertools.chain(eq, low, high, ins, mentioned) if c != pk and c not in by_first]
                if candidates:
                    cname = table.col_name(candidates[0])
                    step.suggestion = f"CREATE INDEX idx_{table.name}_{cname} ON {table.name}({cname});"
        if table.stats and access.kind in ("index_eq", "index_range", "full_scan"):
            access = self._by_cost(table, access, step, eq, low, high)
        step.kind = access.kind
        step.index = access.index["name"] if access.index else None
        step.condition = access.condition
        plan.append(step)
        return access

    def _by_cost(self, table: Table, access: Access, step: Step, eq: dict, low: dict, high: dict) -> Access:
        """Con estadísticas de ANALYZE, compara el costo (páginas a leer) del índice con el de leer toda la tabla."""
        st = table.stats
        scale = table.rows / st["rows"] if st["rows"] else 1.0
        rows = table.rows
        full_cost = max(1, round(st["leaves"] * scale))
        if access.kind == "full_scan":
            step.estimate, step.cost = rows, full_cost
            return access
        ix = access.index
        ist = st["indexes"].get(ix["name"])
        if ist is None:  # índice creado después del último ANALYZE
            return access
        if access.kind == "index_eq":
            n = len(access.keys[0])
            if ix["unique"] and n == len(ix["columns"]):
                est = 1.0
            else:
                est = rows / max(ist["distinct"][n - 1], 1)
            what = f"«{access.condition}» devolvería ~{math.ceil(est)} de {rows} filas"
        else:
            fraction = 1 / 3  # sin datos, la regla clásica: un rango deja pasar un tercio
            lo_v, hi_v = ist["min"], ist["max"]
            if lo_v is not None and hi_v is not None and hi_v > lo_v:
                a = access.low[0] if access.low else lo_v
                b = access.high[0] if access.high else hi_v
                fraction = min(max((min(b, hi_v) - max(a, lo_v)) / (hi_v - lo_v), 0.0), 1.0)
            est = rows * fraction
            what = f"el rango «{access.condition}» abarcaría ~{math.ceil(est)} de {rows} filas"
        index_cost = ist["height"] + math.ceil(est) * st["height"]  # bajar por el índice y luego una búsqueda por fila
        if index_cost > full_cost:
            step.estimate, step.cost = rows, full_cost
            step.reason = (f"según ANALYZE, {what}: usar el índice «{ix['name']}» costaría ~{index_cost} páginas "
                           f"(una búsqueda en la tabla por cada fila) y recorrer la tabla completa cuesta ~{full_cost}")
            return Access("full_scan", condition=None)
        step.estimate, step.cost = math.ceil(est), index_cost
        step.reason += f"; según ANALYZE, {what} (~{index_cost} páginas frente a ~{full_cost} de la tabla completa)"
        return access

    @staticmethod
    def _prefix(ix: dict, n: int, eq: dict) -> tuple[tuple, str]:
        cols = ix["columns"][:n]
        return tuple(eq[c][0] for c in cols), " AND ".join(eq[c][1] for c in cols)

    def _fetch(self, table: Table, a: Access) -> Iterator[tuple[tuple, tuple]]:
        tree = BTree(self.pager, table.root)
        if a.kind in ("pk_eq", "pk_in"):
            for key in a.keys:
                row = self._get_row(table, key)
                if row is not None:
                    yield key, row
        elif a.kind == "pk_range":
            start = (a.low[0],) if a.low else None
            end = (a.high[0],) if a.high else None
            for key, raw in tree.scan(start, end, a.low[1] if a.low else True, a.high[1] if a.high else True):
                self._examined += 1
                yield key, decode(raw)[0]
        elif a.kind in ("index_eq", "index_range"):
            ix = a.index
            itree = BTree(self.pager, ix["root"])
            width = len(ix["columns"])
            if a.kind == "index_eq":
                entries = itree.scan_prefix(a.keys[0])
            else:
                start = (a.low[0],) if a.low else None
                end = (a.high[0],) if a.high else None
                entries = itree.scan(start, end, True, a.high[1] if a.high else True)
            for ikey, _ in entries:
                if a.kind == "index_range" and ikey[0] is None:
                    continue
                key = ikey[width:]
                row = self._get_row(table, key)
                if row is not None:
                    yield key, row
        else:
            yield from self._scan_table(table)

    # ------------------------------------------------------------------ SELECT
    def _plan_only(self, stmt, params: tuple) -> Result:
        if isinstance(stmt, Select):
            plan, _, _ = self._prepare_select(stmt, params)
            return Result(columns=[], plan=plan, executed=False, message="Plan (sin ejecutar)")
        table = self.table(stmt.table)
        plan: list[Step] = []
        self._choose_access(table, table.name, conjuncts(stmt.where), params, plan)
        if stmt.where is not None:
            plan.append(Step("filter", table.name, condition=expr_sql(stmt.where)))
        plan.append(Step("update" if isinstance(stmt, Update) else "delete", table.name, reason="(sin ejecutar)"))
        return Result(plan=plan, executed=False, message="Plan (sin ejecutar)")

    def _select(self, s: Select, params: tuple) -> Result:
        plan, rows, columns = self._prepare_select(s, params)
        out = list(rows)
        return Result(columns=columns, rows=out, rowcount=len(out), plan=plan,
                      message=f"{len(out)} fila{'s' if len(out) != 1 else ''}")

    def _prepare_select(self, s: Select, params: tuple):
        plan: list[Step] = []
        sources: list[tuple[str, Table]] = []
        if s.from_ is not None:
            sources.append((s.from_.alias, self.table(s.from_.name)))
            for j in s.joins:
                sources.append((j.table.alias, self.table(j.table.name)))
        aliases = [a.lower() for a, _ in sources]
        if len(set(aliases)) != len(aliases):
            raise SQLError("Hay dos tablas con el mismo alias; use AS para distinguirlas")
        scope = Scope(sources)
        ev = Evaluator(scope, params)
        where_conds = conjuncts(s.where)

        # ¿Qué condiciones del WHERE tocan solo una tabla?
        def only_alias(cond, idx: int) -> bool:
            a, t = sources[idx]
            for n in walk(cond):
                if isinstance(n, Col):
                    if n.table is not None:
                        if n.table.lower() != a.lower():
                            return False
                    elif t.col_index(n.name) is None or any(
                            ot.col_index(n.name) is not None for k, (_, ot) in enumerate(sources) if k != idx):
                        return False
            return True

        if s.where is not None and contains_aggregate(s.where):
            raise SQLError("El WHERE no admite funciones de agregado; use HAVING")

        if sources:
            first_alias, first = sources[0]
            access = self._choose_access(first, first_alias, [c for c in where_conds if only_alias(c, 0)], params, plan)
            rows: Iterator[tuple] = (r for _, r in self._fetch(first, access))
        else:
            access = None
            rows = iter([()])
            plan.append(Step("no_table", reason="la consulta no lee ninguna tabla"))

        for idx, j in enumerate(s.joins, start=1):
            rows = self._join(rows, sources, idx, j, where_conds, params, plan)

        if s.where is not None:
            cond = s.where
            plan.append(Step("filter", condition=expr_sql(cond)))
            rows = (r for r in rows if truthy(ev.ev(cond, r)))

        # Expansión de * y nombres de columnas
        items: list[tuple[Any, str]] = []
        for it in s.items:
            if it.expr is None:
                for k, (a, t) in enumerate(sources):
                    if it.star_table and it.star_table.lower() != a.lower():
                        continue
                    for c in t.columns:
                        items.append((Col(a, c["name"]), c["name"]))
                if it.star_table and not any(a.lower() == it.star_table.lower() for a, _ in sources):
                    raise SQLError(f"Tabla o alias desconocido: {it.star_table!r}")
                if not sources:
                    raise SQLError("SELECT * necesita un FROM")
            else:
                name = it.alias or (it.expr.name if isinstance(it.expr, Col) else expr_sql(it.expr))
                items.append((it.expr, name))
        columns = [n for _, n in items]
        for e, _ in items:
            for n in walk(e):
                if isinstance(n, Col):
                    scope.resolve(n)  # errores de columnas antes de ejecutar

        aggregate = bool(s.group_by) or s.having is not None or any(contains_aggregate(e) for e, _ in items) or any(
            contains_aggregate(e) for e, _ in s.order_by)

        # ORDER BY: posición, alias o expresión
        alias_pos = {n.lower(): i for i, (_, n) in enumerate(items)}
        order: list[tuple[str, Any, bool]] = []
        for e, desc in s.order_by:
            if isinstance(e, Lit) and isinstance(e.value, int):
                if not 1 <= e.value <= len(items):
                    raise SQLError(f"ORDER BY {e.value} está fuera de rango (hay {len(items)} columnas)")
                order.append(("pos", e.value - 1, desc))
            elif isinstance(e, Col) and e.table is None and e.name.lower() in alias_pos and not _is_source_col(scope, e):
                order.append(("pos", alias_pos[e.name.lower()], desc))
            else:
                order.append(("expr", e, desc))

        if aggregate:
            rows = self._aggregate(rows, s, items, order, scope, params, plan)
        else:
            rows = ((tuple(ev.ev(e, r) for e, _ in items), tuple(ev.ev(x, r) for k, x, _ in order if k == "expr"))
                    for r in rows)

        if s.distinct:
            plan.append(Step("distinct", reason="se descartan filas repetidas del resultado"))
            rows = _distinct(rows)

        free_order = (order and not aggregate and not s.joins and access is not None and len(order) == 1
                      and order[0][0] == "expr" and not order[0][2] and isinstance(order[0][1], Col)
                      and sources[0][1].pk is not None
                      and scope.resolve(order[0][1]) == sources[0][1].pk
                      and access.kind in ("full_scan", "pk_range", "pk_in"))
        if order and free_order:
            plan.append(Step("sort_free", condition=expr_sql(order[0][1]),
                             reason="las filas ya salen del árbol B+ ordenadas por la llave primaria: no hace falta ordenar"))
        elif order:
            plan.append(Step("sort", condition=", ".join(
                (columns[x] if k == "pos" else expr_sql(x)) + (" DESC" if d else "") for k, x, d in order),
                reason="se ordenan en memoria todas las filas del resultado"))
            rows = iter(_sort(list(rows), order))

        projected = (p for p, _ in rows)
        if s.limit is not None:
            limit = self._int_const(s.limit, params, "LIMIT")
            offset = self._int_const(s.offset, params, "OFFSET") if s.offset is not None else 0
            early = not order or free_order
            plan.append(Step("limit", condition=f"{limit}" + (f" OFFSET {offset}" if offset else ""),
                             reason="se deja de leer en cuanto se juntan las filas pedidas" if early and not aggregate
                             and not s.distinct else "se recorta el resultado ya calculado"))
            projected = itertools.islice(projected, offset, offset + limit)
        return plan, projected, columns

    def _int_const(self, e, params: tuple, what: str) -> int:
        if not is_constant(e):
            raise SQLError(f"{what} debe ser un número constante")
        v = Evaluator(EMPTY_SCOPE, params).ev(e, ())
        if not isinstance(v, int) or v < 0:
            raise SQLError(f"{what} debe ser un entero no negativo")
        return v

    def _join(self, rows, sources, idx, j, where_conds, params, plan):
        alias, table = sources[idx]
        prefix = Scope(sources[:idx])
        scope = Scope(sources[:idx + 1])
        width = len(table.columns)
        ev_on = Evaluator(scope, params)
        ev_outer = Evaluator(prefix, params)
        candidates = conjuncts(j.on) + (where_conds if j.kind == "INNER" else [])

        def refers_only_outer(e) -> bool:
            for n in walk(e):
                if isinstance(n, Col):
                    if n.table is not None:
                        if n.table.lower() == alias.lower() or n.table.lower() not in {a.lower() for a, _ in sources[:idx]}:
                            return False
                    elif table.col_index(n.name) is not None:
                        return False
            return True

        lookup = None  # (columna de la tabla interna, expresión externa, índice o None, texto)
        eq_cols: list[int] = []
        for c in candidates:
            if not (isinstance(c, Bin) and c.op == "="):
                continue
            for mine, other in ((c.left, c.right), (c.right, c.left)):
                if not (isinstance(mine, Col) and (mine.table or "").lower() in (alias.lower(), "")):
                    continue
                col = table.col_index(mine.name)
                if col is None or (mine.table is None and any(t.col_index(mine.name) is not None for _, t in sources[:idx])):
                    continue
                if not refers_only_outer(other):
                    continue
                eq_cols.append(col)
                if col == table.pk:
                    lookup = lookup if lookup and lookup[2] is None else (col, other, None, expr_sql(c))
                else:
                    ix = next((ix for ix in table.indexes if ix["columns"][0] == col), None)
                    if ix is not None and lookup is None:
                        lookup = (col, other, ix, expr_sql(c))
        on_text = expr_sql(j.on) if j.on is not None else None
        step = Step("join_index" if lookup else "join_scan", table.name, alias if alias != table.name else None,
                    condition=on_text, table_rows=table.rows)
        kind_text = "LEFT JOIN" if j.kind == "LEFT" else "JOIN"
        if lookup:
            col, other, ix, text = lookup
            step.index = ix["name"] if ix else None
            where = f"el índice «{ix['name']}»" if ix else "la llave primaria"
            step.reason = (f"{kind_text} con bucle anidado por índice: por cada fila de la izquierda se calcula "
                           f"{expr_sql(other)} y se busca en {table.name} usando {where} («{text}»)")
        else:
            step.reason = (f"{kind_text} con bucle anidado: no hay índice útil, así que {table.name} se lee completa una "
                           "vez y cada fila de la izquierda se compara con todas sus filas")
            if eq_cols:
                cname = table.col_name(eq_cols[0])
                step.suggestion = f"CREATE INDEX idx_{table.name}_{cname} ON {table.name}({cname});"
        plan.append(step)

        def generate():
            cached = None
            for outer in rows:
                if lookup:
                    col, other, ix, _ = lookup
                    v = ev_outer.ev(other, outer)
                    if not _fits(table.columns[col], v):
                        inner_rows = []
                    elif ix is None:
                        r = self._get_row(table, (v,))
                        inner_rows = [r] if r is not None else []
                    else:
                        inner_rows = [r for _, r in self._fetch(table, Access("index_eq", ix, keys=[(v,)]))]
                else:
                    if cached is None:
                        cached = [r for _, r in self._scan_table(table)]
                    inner_rows = cached
                matched = False
                for inner in inner_rows:
                    combined = outer + inner
                    if j.on is None or truthy(ev_on.ev(j.on, combined)):
                        matched = True
                        yield combined
                if not matched and j.kind == "LEFT":
                    yield outer + (None,) * width

        return generate()

    def _aggregate(self, rows, s: Select, items, order, scope: Scope, params: tuple, plan: list[Step]):
        aggs: list[Func] = []
        for e in [e for e, _ in items] + [x for k, x, _ in order if k == "expr"] + [s.having]:
            for n in walk(e):
                if isinstance(n, Func) and n.name in AGGREGATES:
                    if any(contains_aggregate(a) for a in n.args):
                        raise SQLError("No se pueden anidar funciones de agregado")
                    if n.name != "COUNT" and len(n.args) != 1:
                        raise SQLError(f"{n.name}() recibe exactamente un argumento")
                    aggs.append(n)
        for g in s.group_by:
            if contains_aggregate(g):
                raise SQLError("GROUP BY no admite funciones de agregado")
        what = f"GROUP BY {', '.join(expr_sql(g) for g in s.group_by)}" if s.group_by else "una sola fila de totales"
        plan.append(Step("aggregate", condition=what,
                         reason=f"se agrupan las filas en memoria ({', '.join(expr_sql(a) for a in aggs) or 'sin agregados'})"))
        if s.having is not None:
            plan.append(Step("having", condition=expr_sql(s.having)))
        return self._emit_groups(rows, aggs, s, items, order, scope, params)

    def _emit_groups(self, rows, aggs, s: Select, items, order, scope: Scope, params: tuple):
        ev = Evaluator(scope, params)
        groups: dict[tuple, list[tuple]] = {}
        for r in rows:
            groups.setdefault(tuple(ev.ev(g, r) for g in s.group_by), []).append(r)
        if not s.group_by and not groups:
            groups[()] = []
        null_row = (None,) * len(scope.cols)
        for members in groups.values():
            values: dict[int, Any] = {}
            for a in aggs:
                values[id(a)] = _compute_aggregate(a, members, ev)
            gev = Evaluator(scope, params, values)
            rep = members[0] if members else null_row
            if s.having is not None and not truthy(gev.ev(s.having, rep)):
                continue
            yield (tuple(gev.ev(e, rep) for e, _ in items), tuple(gev.ev(x, rep) for k, x, _ in order if k == "expr"))


def _plural_es(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n != 1 else ''}"


def _is_source_col(scope: Scope, col: Col) -> bool:
    try:
        scope.resolve(col)
        return True
    except SQLError:
        return False


def _compute_aggregate(a: Func, members: list[tuple], ev: Evaluator) -> Any:
    if a.star:
        return len(members)
    vals = [v for v in (ev.ev(a.args[0], r) for r in members) if v is not None]
    if a.distinct:
        vals = list(dict.fromkeys(vals))
    if a.name == "COUNT":
        return len(vals)
    if not vals:
        return None
    if a.name in ("SUM", "AVG") and any(isinstance(v, str) for v in vals):
        raise SQLError(f"{a.name}() no admite texto")
    if a.name == "SUM":
        return sum(vals)
    if a.name == "AVG":
        return sum(vals) / len(vals)
    try:
        return min(vals) if a.name == "MIN" else max(vals)
    except TypeError:
        raise SQLError(f"{a.name}() recibió valores de tipos mezclados") from None


def _distinct(rows):
    seen = set()
    for proj, keys in rows:
        if proj not in seen:
            seen.add(proj)
            yield proj, keys


def _null_first(v):
    return (0, 0) if v is None else (1, v)


def _sort(rows: list, order: list) -> list:
    expr_slots = []
    n = 0
    for k, _, _ in order:
        expr_slots.append(n if k == "expr" else None)
        n += k == "expr"
    for (k, x, desc), slot in reversed(list(zip(order, expr_slots))):
        if k == "pos":
            rows.sort(key=lambda r, x=x: _null_first(r[0][x]), reverse=desc)
        else:
            rows.sort(key=lambda r, s=slot: _null_first(r[1][s]), reverse=desc)
    return rows


def _stmt_nodes(stmt, deep: bool = True) -> Iterator:
    """Todos los nodos de expresión de una sentencia. Con ``deep`` entra también en las subconsultas."""
    for node in _shallow_nodes(stmt):
        yield node
        if deep and isinstance(node, Subquery):
            yield from _stmt_nodes(node.select)


def _shallow_nodes(stmt) -> Iterator:
    if isinstance(stmt, Explain):
        yield from _shallow_nodes(stmt.statement)
    elif isinstance(stmt, Insert):
        for row in stmt.rows:
            for e in row:
                yield from walk(e)
    elif isinstance(stmt, Update):
        for _, e in stmt.assignments:
            yield from walk(e)
        yield from walk(stmt.where)
    elif isinstance(stmt, Delete):
        yield from walk(stmt.where)
    elif isinstance(stmt, Select):
        for it in stmt.items:
            yield from walk(it.expr)
        for j in stmt.joins:
            yield from walk(j.on)
        yield from walk(stmt.where)
        for g in stmt.group_by:
            yield from walk(g)
        yield from walk(stmt.having)
        for e, _ in stmt.order_by:
            yield from walk(e)
        yield from walk(stmt.limit)
        yield from walk(stmt.offset)


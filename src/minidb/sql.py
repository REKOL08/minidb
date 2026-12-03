"""Analizador de SQL: tokenizador con expresiones regulares y parser de descenso recursivo.

Produce un árbol de sintaxis (dataclasses) que el planificador recorre. Los errores indican la posición y
muestran el fragmento de la consulta donde ocurrieron.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


class SQLError(Exception):
    """Error de sintaxis o de ejecución con un mensaje en español."""


KEYWORDS = {
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "NULL", "IS", "IN", "LIKE", "BETWEEN", "AS", "DISTINCT",
    "ORDER", "BY", "ASC", "DESC", "LIMIT", "OFFSET", "GROUP", "HAVING", "JOIN", "INNER", "LEFT", "OUTER", "ON",
    "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE", "CREATE", "TABLE", "INDEX", "UNIQUE", "PRIMARY",
    "KEY", "DROP", "IF", "EXISTS", "BEGIN", "COMMIT", "ROLLBACK", "TRANSACTION", "EXPLAIN", "ANALYZE", "TRUE",
    "FALSE", "REFERENCES", "FOREIGN",
}

TYPES = {"INTEGER": "INTEGER", "INT": "INTEGER", "BIGINT": "INTEGER", "BOOLEAN": "INTEGER", "REAL": "REAL",
         "FLOAT": "REAL", "DOUBLE": "REAL", "NUMERIC": "REAL", "DECIMAL": "REAL", "TEXT": "TEXT",
         "VARCHAR": "TEXT", "CHAR": "TEXT", "STRING": "TEXT"}

_TOKEN = re.compile(r"""
    (?P<ws>\s+|--[^\n]*)
  | (?P<num>(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?)
  | (?P<str>'(?:[^']|'')*')
  | (?P<qid>"(?:[^"]|"")+")
  | (?P<id>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op><=|>=|<>|!=|\|\||[-+*/%=<>(),.;?])
""", re.VERBOSE)


@dataclass
class Token:
    kind: str  # num, str, id, kw, op, eof
    value: Any
    pos: int


def tokenize(sql: str) -> list[Token]:
    tokens: list[Token] = []
    pos = 0
    while pos < len(sql):
        m = _TOKEN.match(sql, pos)
        if not m:
            raise SQLError(f"Carácter inesperado {sql[pos]!r} en la posición {pos + 1}{_context(sql, pos)}")
        kind = m.lastgroup
        text = m.group()
        if kind == "num":
            value = float(text) if any(c in text for c in ".eE") else int(text)
            tokens.append(Token("num", value, pos))
        elif kind == "str":
            tokens.append(Token("str", text[1:-1].replace("''", "'"), pos))
        elif kind == "qid":
            tokens.append(Token("id", text[1:-1].replace('""', '"'), pos))
        elif kind == "id":
            up = text.upper()
            tokens.append(Token("kw", up, pos) if up in KEYWORDS else Token("id", text, pos))
        elif kind == "op":
            tokens.append(Token("op", text, pos))
        pos = m.end()
    tokens.append(Token("eof", None, len(sql)))
    return tokens


def _context(sql: str, pos: int) -> str:
    start = max(0, pos - 20)
    frag = sql[start:pos + 20].replace("\n", " ")
    return f"\n  {frag}\n  {' ' * (pos - start)}^"


# ---------------------------------------------------------------------- árbol de sintaxis: expresiones
@dataclass(eq=False)
class Lit:
    value: Any


@dataclass(eq=False)
class Param:
    index: int


@dataclass(eq=False)
class Col:
    table: str | None
    name: str


@dataclass(eq=False)
class Bin:
    op: str
    left: Any
    right: Any


@dataclass(eq=False)
class Unary:
    op: str  # '-' o 'NOT'
    expr: Any


@dataclass(eq=False)
class IsNull:
    expr: Any
    negated: bool = False


@dataclass(eq=False)
class Between:
    expr: Any
    low: Any
    high: Any
    negated: bool = False


@dataclass(eq=False)
class InList:
    expr: Any
    items: list
    negated: bool = False


@dataclass(eq=False)
class Like:
    expr: Any
    pattern: Any
    negated: bool = False


@dataclass(eq=False)
class Func:
    name: str
    args: list
    star: bool = False
    distinct: bool = False


@dataclass(eq=False)
class Subquery:
    """Un SELECT dentro de una expresión. ``mode``: scalar, in o exists.

    minidb solo admite subconsultas no correlacionadas: el motor las ejecuta una vez antes de la consulta
    externa y guarda aquí su resultado (``value``).
    """

    select: Any
    text: str
    mode: str = "scalar"
    value: Any = None
    done: bool = False


@dataclass(eq=False)
class InSubquery:
    expr: Any
    sub: Subquery
    negated: bool = False


@dataclass(eq=False)
class Exists:
    sub: Subquery


AGGREGATES = {"COUNT", "SUM", "AVG", "MIN", "MAX"}


# ---------------------------------------------------------------------- árbol de sintaxis: sentencias
@dataclass
class ColumnDef:
    name: str
    type: str
    primary_key: bool = False
    not_null: bool = False
    unique: bool = False
    references: tuple[str, str | None] | None = None  # (tabla, columna); columna None = su llave primaria


@dataclass
class CreateTable:
    name: str
    columns: list[ColumnDef]
    if_not_exists: bool = False


@dataclass
class CreateIndex:
    name: str
    table: str
    columns: list[str]
    unique: bool = False
    if_not_exists: bool = False


@dataclass
class DropTable:
    name: str
    if_exists: bool = False


@dataclass
class Insert:
    table: str
    columns: list[str] | None
    rows: list[list]


@dataclass
class TableRef:
    name: str
    alias: str


@dataclass
class Join:
    kind: str  # INNER o LEFT
    table: TableRef
    on: Any


@dataclass
class SelectItem:
    expr: Any = None  # None cuando es *
    alias: str | None = None
    star_table: str | None = None


@dataclass
class Select:
    items: list[SelectItem]
    from_: TableRef | None = None
    joins: list[Join] = field(default_factory=list)
    where: Any = None
    group_by: list = field(default_factory=list)
    having: Any = None
    order_by: list[tuple[Any, bool]] = field(default_factory=list)  # (expresión, descendente)
    limit: Any = None
    offset: Any = None
    distinct: bool = False


@dataclass
class Update:
    table: str
    assignments: list[tuple[str, Any]]
    where: Any = None


@dataclass
class Delete:
    table: str
    where: Any = None


@dataclass
class Begin:
    pass


@dataclass
class Commit:
    pass


@dataclass
class Rollback:
    pass


@dataclass
class Analyze:
    table: str | None = None  # None = todas las tablas


@dataclass
class Explain:
    statement: Any
    analyze: bool = False


# ---------------------------------------------------------------------- parser
class Parser:
    def __init__(self, sql: str):
        self.sql = sql
        self.tokens = tokenize(sql)
        self.i = 0
        self.params = 0

    # utilidades
    @property
    def tok(self) -> Token:
        return self.tokens[self.i]

    def error(self, msg: str | None = None) -> SQLError:
        t = self.tok
        cerca = "el final de la consulta" if t.kind == "eof" else repr(self.sql[t.pos:t.pos + 15].split()[0])
        return SQLError(f"{msg or 'Error de sintaxis'} cerca de {cerca} (posición {t.pos + 1}){_context(self.sql, t.pos)}")

    def next(self) -> Token:
        t = self.tok
        self.i += 1
        return t

    def at_kw(self, *words: str) -> bool:
        return self.tok.kind == "kw" and self.tok.value in words

    def at_op(self, *ops: str) -> bool:
        return self.tok.kind == "op" and self.tok.value in ops

    def accept_kw(self, *words: str) -> bool:
        if self.at_kw(*words):
            self.i += 1
            return True
        return False

    def accept_op(self, op: str) -> bool:
        if self.at_op(op):
            self.i += 1
            return True
        return False

    def expect_kw(self, word: str) -> None:
        if not self.accept_kw(word):
            raise self.error(f"Se esperaba {word}")

    def expect_op(self, op: str) -> None:
        if not self.accept_op(op):
            raise self.error(f"Se esperaba '{op}'")

    def ident(self, what: str = "un nombre") -> str:
        if self.tok.kind != "id":
            raise self.error(f"Se esperaba {what}")
        return self.next().value

    # entrada
    def parse_script(self) -> list:
        stmts = []
        while self.tok.kind != "eof":
            if self.accept_op(";"):
                continue
            stmts.append(self.statement())
            if self.tok.kind != "eof" and not self.at_op(";"):
                raise self.error()
        return stmts

    def statement(self):
        if self.accept_kw("EXPLAIN"):
            analyze = self.accept_kw("ANALYZE")
            inner = self.statement()
            if not isinstance(inner, (Select, Update, Delete)):
                raise SQLError("EXPLAIN solo admite SELECT, UPDATE y DELETE")
            return Explain(inner, analyze)
        if self.at_kw("SELECT"):
            return self.select()
        if self.accept_kw("INSERT"):
            return self.insert()
        if self.accept_kw("UPDATE"):
            return self.update()
        if self.accept_kw("DELETE"):
            return self.delete()
        if self.accept_kw("CREATE"):
            return self.create()
        if self.accept_kw("DROP"):
            self.expect_kw("TABLE")
            if_exists = False
            if self.accept_kw("IF"):
                self.expect_kw("EXISTS")
                if_exists = True
            return DropTable(self.ident("el nombre de la tabla"), if_exists)
        if self.accept_kw("ANALYZE"):
            return Analyze(self.ident("el nombre de la tabla") if self.tok.kind == "id" else None)
        if self.accept_kw("BEGIN"):
            self.accept_kw("TRANSACTION")
            return Begin()
        if self.accept_kw("COMMIT"):
            return Commit()
        if self.accept_kw("ROLLBACK"):
            return Rollback()
        raise self.error("Sentencia desconocida")

    def create(self):
        unique = self.accept_kw("UNIQUE")
        if self.accept_kw("INDEX"):
            ine = self._if_not_exists()
            name = self.ident("el nombre del índice")
            self.expect_kw("ON")
            table = self.ident("el nombre de la tabla")
            self.expect_op("(")
            cols = [self.ident("una columna")]
            while self.accept_op(","):
                cols.append(self.ident("una columna"))
            self.expect_op(")")
            return CreateIndex(name, table, cols, unique, ine)
        if unique:
            raise self.error("Se esperaba INDEX")
        self.expect_kw("TABLE")
        ine = self._if_not_exists()
        name = self.ident("el nombre de la tabla")
        self.expect_op("(")
        columns: list[ColumnDef] = []
        table_pk: list[str] = []
        table_fk: list[tuple[str, tuple]] = []
        while True:
            if self.accept_kw("PRIMARY"):
                self.expect_kw("KEY")
                self.expect_op("(")
                table_pk.append(self.ident("una columna"))
                if self.at_op(","):
                    raise self.error("minidb solo admite llaves primarias de una columna")
                self.expect_op(")")
            elif self.accept_kw("FOREIGN"):
                self.expect_kw("KEY")
                self.expect_op("(")
                fk_col = self.ident("una columna")
                if self.at_op(","):
                    raise self.error("minidb solo admite claves foráneas de una columna")
                self.expect_op(")")
                self.expect_kw("REFERENCES")
                table_fk.append((fk_col, self.reference()))
            else:
                columns.append(self.column_def())
            if not self.accept_op(","):
                break
        self.expect_op(")")
        for fk_col, ref in table_fk:
            match = [c for c in columns if c.name.lower() == fk_col.lower()]
            if not match:
                raise SQLError(f"La clave foránea usa la columna desconocida {fk_col!r}")
            match[0].references = ref
        for pk in table_pk:
            match = [c for c in columns if c.name.lower() == pk.lower()]
            if not match:
                raise SQLError(f"La llave primaria usa la columna desconocida {pk!r}")
            match[0].primary_key = True
        return CreateTable(name, columns, ine)

    def _if_not_exists(self) -> bool:
        if self.accept_kw("IF"):
            self.expect_kw("NOT")
            self.expect_kw("EXISTS")
            return True
        return False

    def column_def(self) -> ColumnDef:
        name = self.ident("el nombre de una columna")
        if self.tok.kind != "id" or self.tok.value.upper() not in TYPES:
            raise self.error("Se esperaba un tipo (INTEGER, REAL o TEXT)")
        col = ColumnDef(name, TYPES[self.next().value.upper()])
        if self.accept_op("("):  # VARCHAR(80): el largo se acepta y se ignora
            while not self.accept_op(")"):
                if self.tok.kind == "eof":
                    raise self.error()
                self.next()
        while True:
            if self.accept_kw("PRIMARY"):
                self.expect_kw("KEY")
                col.primary_key = True
            elif self.accept_kw("NOT"):
                self.expect_kw("NULL")
                col.not_null = True
            elif self.accept_kw("UNIQUE"):
                col.unique = True
            elif self.accept_kw("NULL"):
                pass
            elif self.accept_kw("REFERENCES"):
                col.references = self.reference()
            else:
                return col

    def reference(self) -> tuple[str, str | None]:
        """``tabla`` o ``tabla(columna)`` después de REFERENCES."""
        table = self.ident("el nombre de la tabla referenciada")
        column = None
        if self.accept_op("("):
            column = self.ident("la columna referenciada")
            if self.at_op(","):
                raise self.error("minidb solo admite claves foráneas de una columna")
            self.expect_op(")")
        return table, column

    def insert(self) -> Insert:
        self.expect_kw("INTO")
        table = self.ident("el nombre de la tabla")
        cols = None
        if self.accept_op("("):
            cols = [self.ident("una columna")]
            while self.accept_op(","):
                cols.append(self.ident("una columna"))
            self.expect_op(")")
        self.expect_kw("VALUES")
        rows = []
        while True:
            self.expect_op("(")
            row = [self.expr()]
            while self.accept_op(","):
                row.append(self.expr())
            self.expect_op(")")
            rows.append(row)
            if not self.accept_op(","):
                break
        return Insert(table, cols, rows)

    def update(self) -> Update:
        table = self.ident("el nombre de la tabla")
        self.expect_kw("SET")
        assigns = []
        while True:
            col = self.ident("una columna")
            self.expect_op("=")
            assigns.append((col, self.expr()))
            if not self.accept_op(","):
                break
        where = self.expr() if self.accept_kw("WHERE") else None
        return Update(table, assigns, where)

    def delete(self) -> Delete:
        self.expect_kw("FROM")
        table = self.ident("el nombre de la tabla")
        where = self.expr() if self.accept_kw("WHERE") else None
        return Delete(table, where)

    def table_ref(self) -> TableRef:
        name = self.ident("el nombre de una tabla")
        alias = name
        if self.accept_kw("AS"):
            alias = self.ident("un alias")
        elif self.tok.kind == "id":
            alias = self.next().value
        return TableRef(name, alias)

    def select(self) -> Select:
        self.expect_kw("SELECT")
        s = Select(items=[])
        s.distinct = self.accept_kw("DISTINCT")
        while True:
            s.items.append(self.select_item())
            if not self.accept_op(","):
                break
        if self.accept_kw("FROM"):
            s.from_ = self.table_ref()
            while self.at_kw("JOIN", "INNER", "LEFT") or self.at_op(","):
                if self.accept_op(","):
                    s.joins.append(Join("INNER", self.table_ref(), None))
                    continue
                kind = "LEFT" if self.accept_kw("LEFT") else "INNER"
                self.accept_kw("INNER", "OUTER")
                self.expect_kw("JOIN")
                ref = self.table_ref()
                self.expect_kw("ON")
                s.joins.append(Join(kind, ref, self.expr()))
        if self.accept_kw("WHERE"):
            s.where = self.expr()
        if self.accept_kw("GROUP"):
            self.expect_kw("BY")
            s.group_by.append(self.expr())
            while self.accept_op(","):
                s.group_by.append(self.expr())
        if self.accept_kw("HAVING"):
            s.having = self.expr()
        if self.accept_kw("ORDER"):
            self.expect_kw("BY")
            while True:
                e = self.expr()
                desc = self.accept_kw("DESC")
                if not desc:
                    self.accept_kw("ASC")
                s.order_by.append((e, desc))
                if not self.accept_op(","):
                    break
        if self.accept_kw("LIMIT"):
            s.limit = self.expr()
            if self.accept_kw("OFFSET"):
                s.offset = self.expr()
        return s

    def select_item(self) -> SelectItem:
        if self.accept_op("*"):
            return SelectItem()
        if self.tok.kind == "id" and self.tokens[self.i + 1].value == "." and self.tokens[self.i + 2].value == "*":
            table = self.next().value
            self.i += 2
            return SelectItem(star_table=table)
        e = self.expr()
        alias = None
        if self.accept_kw("AS"):
            alias = self.ident("un alias")
        elif self.tok.kind == "id":
            alias = self.next().value
        return SelectItem(e, alias)

    # expresiones, de menor a mayor precedencia
    def expr(self):
        left = self.and_expr()
        while self.accept_kw("OR"):
            left = Bin("OR", left, self.and_expr())
        return left

    def and_expr(self):
        left = self.not_expr()
        while self.accept_kw("AND"):
            left = Bin("AND", left, self.not_expr())
        return left

    def not_expr(self):
        if self.accept_kw("NOT"):
            return Unary("NOT", self.not_expr())
        return self.predicate()

    def predicate(self):
        left = self.additive()
        if self.at_op("=", "!=", "<>", "<", "<=", ">", ">="):
            op = self.next().value
            return Bin("!=" if op == "<>" else op, left, self.additive())
        if self.accept_kw("IS"):
            neg = self.accept_kw("NOT")
            self.expect_kw("NULL")
            return IsNull(left, neg)
        neg = self.accept_kw("NOT")
        if self.accept_kw("BETWEEN"):
            low = self.additive()
            self.expect_kw("AND")
            return Between(left, low, self.additive(), neg)
        if self.accept_kw("IN"):
            self.expect_op("(")
            if self.at_kw("SELECT"):
                return InSubquery(left, self.subquery("in"), neg)
            items = [self.expr()]
            while self.accept_op(","):
                items.append(self.expr())
            self.expect_op(")")
            return InList(left, items, neg)
        if self.accept_kw("LIKE"):
            return Like(left, self.additive(), neg)
        if neg:
            raise self.error("Se esperaba BETWEEN, IN o LIKE")
        return left

    def additive(self):
        left = self.multiplicative()
        while self.at_op("+", "-", "||"):
            op = self.next().value
            left = Bin(op, left, self.multiplicative())
        return left

    def multiplicative(self):
        left = self.unary()
        while self.at_op("*", "/", "%"):
            op = self.next().value
            left = Bin(op, left, self.unary())
        return left

    def unary(self):
        if self.accept_op("-"):
            inner = self.unary()
            if isinstance(inner, Lit) and isinstance(inner.value, (int, float)) and not isinstance(inner.value, bool):
                return Lit(-inner.value)
            return Unary("-", inner)
        if self.accept_op("+"):
            return self.unary()
        return self.primary()

    def primary(self):
        t = self.tok
        if t.kind in ("num", "str"):
            self.i += 1
            return Lit(t.value)
        if self.accept_kw("NULL"):
            return Lit(None)
        if self.accept_kw("TRUE"):
            return Lit(1)
        if self.accept_kw("FALSE"):
            return Lit(0)
        if self.accept_op("?"):
            self.params += 1
            return Param(self.params - 1)
        if self.accept_kw("EXISTS"):
            self.expect_op("(")
            return Exists(self.subquery("exists"))
        if self.accept_op("("):
            if self.at_kw("SELECT"):
                return self.subquery("scalar")
            e = self.expr()
            self.expect_op(")")
            return e
        if t.kind == "id":
            self.i += 1
            if self.accept_op("("):
                return self.function(t.value.upper())
            if self.accept_op("."):
                return Col(t.value, self.ident("una columna"))
            return Col(None, t.value)
        raise self.error("Se esperaba una expresión")

    def subquery(self, mode: str) -> Subquery:
        """Lee ``SELECT ... )`` (el paréntesis de apertura ya se consumió)."""
        start = self.tok.pos
        select = self.select()
        end = self.tok.pos
        self.expect_op(")")
        return Subquery(select, " ".join(self.sql[start:end].split()), mode)

    def function(self, name: str) -> Func:
        if self.accept_op("*"):
            self.expect_op(")")
            if name != "COUNT":
                raise SQLError(f"{name}(*) no existe; solo COUNT(*)")
            return Func(name, [], star=True)
        distinct = self.accept_kw("DISTINCT")
        args = []
        if not self.at_op(")"):
            args.append(self.expr())
            while self.accept_op(","):
                args.append(self.expr())
        self.expect_op(")")
        return Func(name, args, distinct=distinct)


def parse(sql: str) -> list:
    """Convierte un texto con una o varias sentencias en su árbol de sintaxis."""
    return Parser(sql).parse_script()


def count_params(sql: str) -> int:
    p = Parser(sql)
    p.parse_script()
    return p.params


def expr_sql(e) -> str:
    """Texto legible de una expresión (nombre de columnas calculadas y explicaciones)."""
    if isinstance(e, Lit):
        if e.value is None:
            return "NULL"
        if isinstance(e.value, str):
            return "'" + e.value.replace("'", "''") + "'"
        return repr(e.value)
    if isinstance(e, Param):
        return "?"
    if isinstance(e, Col):
        return f"{e.table}.{e.name}" if e.table else e.name
    if isinstance(e, Bin):
        return f"{expr_sql(e.left)} {e.op} {expr_sql(e.right)}"
    if isinstance(e, Unary):
        return f"NOT {expr_sql(e.expr)}" if e.op == "NOT" else f"-{expr_sql(e.expr)}"
    if isinstance(e, IsNull):
        return f"{expr_sql(e.expr)} IS {'NOT ' if e.negated else ''}NULL"
    if isinstance(e, Between):
        return f"{expr_sql(e.expr)} {'NOT ' if e.negated else ''}BETWEEN {expr_sql(e.low)} AND {expr_sql(e.high)}"
    if isinstance(e, InList):
        return f"{expr_sql(e.expr)} {'NOT ' if e.negated else ''}IN ({', '.join(expr_sql(i) for i in e.items)})"
    if isinstance(e, Like):
        return f"{expr_sql(e.expr)} {'NOT ' if e.negated else ''}LIKE {expr_sql(e.pattern)}"
    if isinstance(e, Subquery):
        return f"({e.text})"
    if isinstance(e, InSubquery):
        return f"{expr_sql(e.expr)} {'NOT ' if e.negated else ''}IN ({e.sub.text})"
    if isinstance(e, Exists):
        return f"EXISTS ({e.sub.text})"
    if isinstance(e, Func):
        inner = "*" if e.star else ("DISTINCT " if e.distinct else "") + ", ".join(expr_sql(a) for a in e.args)
        return f"{e.name}({inner})"
    return str(e)  # pragma: no cover

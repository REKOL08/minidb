"""Consola de minidb: ``minidb archivo.db`` abre una sesión interactiva; ``-c`` ejecuta SQL y sale."""

from __future__ import annotations

import argparse
import sys
from typing import TextIO

from . import __version__
from .btree import BTree
from .engine import Database, Result
from .sql import SQLError

AYUDA = """Comandos:
  .tablas              lista las tablas con su cantidad de filas
  .esquema [tabla]     muestra el CREATE TABLE y los índices
  .arbol tabla         forma del árbol B+ de la tabla y de sus índices
  .explicar on|off     explica cada consulta después de su resultado
  .ayuda               esta ayuda
  .salir               termina la sesión
Las sentencias SQL terminan en ';'. EXPLAIN y EXPLAIN ANALYZE muestran el plan."""


def format_table(columns: list[str], rows: list[tuple]) -> str:
    def cell(v) -> str:
        if v is None:
            return "NULL"
        if isinstance(v, float):
            return f"{v:g}" if abs(v) < 1e15 else repr(v)
        return str(v)

    data = [[cell(v) for v in r] for r in rows]
    widths = [len(c) for c in columns]
    for r in data:
        widths = [max(w, len(v)) for w, v in zip(widths, r)]
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    out = [sep, "| " + " | ".join(c.ljust(w) for c, w in zip(columns, widths)) + " |", sep]
    for r, orig in zip(data, rows):
        out.append("| " + " | ".join(v.rjust(w) if isinstance(o, (int, float)) else v.ljust(w)
                                      for v, w, o in zip(r, widths, orig)) + " |")
    out.append(sep)
    return "\n".join(out)


class Shell:
    def __init__(self, db: Database, out: TextIO, explain: bool = False):
        self.db = db
        self.out = out
        self.explain = explain

    def say(self, text: str = "") -> None:
        print(text, file=self.out)

    def run_sql(self, sql: str) -> bool:
        try:
            results = self.db.execute_script(sql)
        except SQLError as exc:
            msg = str(exc)
            self.say(msg if msg.startswith("Error") else f"Error: {msg}")
            return False
        for r in results:
            self.show(r)
        return True

    def show(self, r: Result) -> None:
        if r.columns:
            self.say(format_table(r.columns, r.rows))
            self.say(f"({r.message}, {r.elapsed_ms:.2f} ms)")
        else:
            self.say(r.message)
        explained = r.statement == "Explain"
        if r.plan and (explained or (self.explain and not any(st.kind == "insert" for st in r.plan))):
            self.say()
            self.say(r.explain())

    def command(self, line: str) -> bool:
        """Ejecuta un comando con punto. Devuelve False si hay que salir."""
        parts = line.split()
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in (".salir", ".exit", ".quit"):
            return False
        if cmd in (".ayuda", ".help"):
            self.say(AYUDA)
        elif cmd == ".tablas":
            if not self.db.tables:
                self.say("(no hay tablas)")
            for t in sorted(self.db.tables.values(), key=lambda t: t.name.lower()):
                n_ix = len(t.indexes)
                self.say(f"{t.name}  ({t.rows} fila{'s' * (t.rows != 1)}, {n_ix} índice{'s' * (n_ix != 1)})")
            pg = self.db.pager
            self.say(f"Archivo: {pg.page_count} páginas de 4 KB, {pg.free_count} libre{'s' * (pg.free_count != 1)} para reutilizar")
        elif cmd == ".esquema":
            names = args or sorted(self.db.tables)
            for name in names:
                try:
                    self.say(self.schema(name))
                except SQLError as exc:
                    self.say(f"Error: {exc}")
        elif cmd == ".arbol":
            if not args:
                self.say("Uso: .arbol tabla")
            else:
                try:
                    self.tree(args[0])
                except SQLError as exc:
                    self.say(f"Error: {exc}")
        elif cmd == ".explicar":
            if args and args[0].lower() in ("on", "off"):
                self.explain = args[0].lower() == "on"
            self.say(f"Modo explicación: {'activado' if self.explain else 'desactivado'}")
        else:
            self.say(f"Comando desconocido: {cmd} (escriba .ayuda)")
        return True

    def schema(self, name: str) -> str:
        t = self.db.table(name)
        cols = []
        for i, c in enumerate(t.columns):
            extra = " PRIMARY KEY" if i == t.pk else (" NOT NULL" if c["not_null"] else "")
            if c.get("references"):
                extra += f" REFERENCES {c['references']['table']}({c['references']['column']})"
            cols.append(f"  {c['name']} {c['type']}{extra}")
        lines = [f"CREATE TABLE {t.name} (\n" + ",\n".join(cols) + "\n);"]
        for ix in t.indexes:
            cols_ix = ", ".join(t.col_name(i) for i in ix["columns"])
            lines.append(f"CREATE {'UNIQUE ' if ix['unique'] else ''}INDEX {ix['name']} ON {t.name}({cols_ix});")
        return "\n".join(lines)

    def tree(self, name: str) -> None:
        t = self.db.table(name)
        trees = [(f"tabla {t.name}", t.root)] + [(f"índice {ix['name']}", ix["root"]) for ix in t.indexes]
        for label, root in trees:
            s = BTree(self.db.pager, root).shape()
            internos = f"{s['internal']} nodo{'s' * (s['internal'] != 1)} interno{'s' * (s['internal'] != 1)}"
            ovf = f", {s['overflow']} página{'s' * (s['overflow'] != 1)} de desbordamiento" if s["overflow"] else ""
            self.say(f"{label}: altura {s['height']}, {s['leaves']} hoja{'s' * (s['leaves'] != 1)}, {internos}, "
                     f"{s['entries']} entradas, páginas llenas al {s['fill']:.0f} % en promedio{ovf}")


def repl(shell: Shell, stdin: TextIO) -> None:
    interactive = stdin.isatty()
    if interactive:
        shell.say(f"minidb {__version__} — escriba .ayuda para ver los comandos")
    buffer: list[str] = []
    while True:
        if interactive:
            print("minidb> " if not buffer else "   ...> ", end="", file=shell.out, flush=True)
        line = stdin.readline()
        if not line:
            break
        stripped = line.strip()
        if not buffer and stripped.startswith("."):
            if not shell.command(stripped):
                break
            continue
        if not stripped and not buffer:
            continue
        buffer.append(line)
        if stripped.endswith(";"):
            shell.run_sql("".join(buffer))
            buffer = []
    if buffer and "".join(buffer).strip():
        shell.run_sql("".join(buffer))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="minidb", description="Base de datos relacional desde cero que explica cada consulta.")
    p.add_argument("archivo", nargs="?", default=":memory:", help="archivo de la base (por defecto, en memoria)")
    p.add_argument("-c", "--comando", help="SQL a ejecutar; sale al terminar")
    p.add_argument("-e", "--explicar", action="store_true", help="explica cada consulta")
    p.add_argument("--version", action="version", version=f"minidb {__version__}")
    args = p.parse_args(argv)
    try:
        db = Database(args.archivo)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    shell = Shell(db, sys.stdout, args.explicar)
    if db.recovered[0]:
        shell.say(f"Recuperación: se rehicieron {db.recovered[0]} transacción(es) desde el registro WAL.")
    try:
        if args.comando is not None:
            return 0 if shell.run_sql(args.comando) else 1
        repl(shell, sys.stdin)
        return 0
    finally:
        db.close()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

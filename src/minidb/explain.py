"""Modo explicación: cuenta en español qué hizo el motor y por qué.

Toma el plan (los pasos que eligió el planificador, cada uno con su motivo) y las estadísticas medidas
durante la ejecución (nodos del árbol visitados, páginas leídas del disco o de la caché, filas examinadas)
y las convierte en una narración pensada para aprender.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .engine import Result, Step


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    return f"{n} {singular if n == 1 else (plural or singular + 's')}"


def _title(step: Step) -> str:
    t = step.table
    named = f"{t} ({step.alias})" if step.alias else t
    ix = f"«{step.index}»" if step.index else ""
    titles = {
        "pk_eq": f"Búsqueda por llave primaria en {named}",
        "pk_in": f"Varias búsquedas por llave primaria en {named}",
        "index_eq": f"Búsqueda en el índice {ix} de {named}",
        "pk_range": f"Recorrido de un rango de la llave primaria de {named}",
        "index_range": f"Recorrido de un rango del índice {ix} de {named}",
        "full_scan": f"Recorrido completo de {named}"
                     + (f" ({_plural(step.table_rows, 'fila')})" if step.table_rows is not None else ""),
        "join_index": f"JOIN con {named} usando " + (f"el índice {ix}" if step.index else "su llave primaria"),
        "join_scan": f"JOIN con {named} por bucle anidado",
        "filter": f"Filtro WHERE {step.condition}",
        "aggregate": f"Agrupación: {step.condition}",
        "having": f"Filtro HAVING {step.condition}",
        "distinct": "DISTINCT",
        "sort": f"Ordenamiento en memoria por {step.condition}",
        "sort_free": f"ORDER BY {step.condition} sin ordenar",
        "limit": f"LIMIT {step.condition}",
        "insert": f"Inserción en {named}",
        "update": f"Actualización de {named}",
        "delete": f"Borrado en {named}",
        "no_table": "Cálculo sin leer tablas",
        "subquery": f"Subconsulta ({step.condition})",
        "fk_check": f"Verificación de claves foráneas de {named}",
    }
    return titles.get(step.kind, step.kind)


ACCESS = {"pk_eq", "pk_in", "index_eq", "pk_range", "index_range", "full_scan"}


def narrate(result: Result) -> str:
    if not result.plan:
        return result.message
    lines = ["Plan elegido:"]
    suggestions = []
    for i, step in enumerate(result.plan, start=1):
        pad = "     " * step.level
        lines.append(f"  {pad}{i}. {_title(step)}")
        if step.reason and step.kind not in ("filter",):
            lines.append(f"     {pad}Por qué: {step.reason}.")
        if step.estimate is not None:
            lines.append(f"     {pad}Estimación: ~{_plural(step.estimate, 'fila')} y ~{_plural(step.cost or 0, 'página')}.")
        if step.suggestion:
            suggestions.append(step)

    if result.executed:
        s = result.stats
        lines.append("")
        lines.append("Lo que pasó al ejecutarla:")
        if s.nodes_visited:
            lines.append(f"  • Se visitaron {_plural(s.nodes_visited, 'nodo')} de árboles B+ "
                         "(cada nodo es una página de 4 KB).")
        reads = s.disk_reads + s.cache_hits
        if reads:
            pct = round(100 * s.cache_hits / reads)
            leidas = "se leyó" if s.disk_reads == 1 else "se leyeron"
            estaban = "ya estaba" if s.cache_hits == 1 else "ya estaban"
            lines.append(f"  • {_plural(s.disk_reads, 'página')} {leidas} del disco y {s.cache_hits} {estaban} "
                         f"en la caché ({pct} % de aciertos).")
        if s.disk_writes:
            lines.append(f"  • Al confirmar se escribieron {_plural(s.disk_writes, 'página')} "
                         "(primero en el registro WAL y luego en el archivo).")
        total = sum(st.table_rows or 0 for st in result.plan if st.kind in ACCESS or st.kind.startswith("join"))
        if any(st.kind in ACCESS for st in result.plan):
            de = f" de las {total} que hay" if total else ""
            dml = next((st.kind for st in reversed(result.plan) if st.kind in ("insert", "update", "delete")), None)
            if dml:
                hecho = f"y se modificaron {result.rowcount}" if dml != "delete" else \
                    f"y se borraron {result.rowcount}"
            else:
                hecho = f"y se devolvieron {result.rowcount}"
            verbo = "Se examinó" if result.rows_examined == 1 else "Se examinaron"
            lines.append(f"  • {verbo} {_plural(result.rows_examined, 'fila')}{de} {hecho}.")
            estimated = [st for st in result.plan if st.kind in ACCESS and st.estimate is not None and not st.level]
            if estimated and len([st for st in result.plan if st.kind in ACCESS]) == 1:
                est = estimated[0].estimate
                lines.append(f"  • Estimado frente a real: el planificador esperaba ~{_plural(est, 'fila')} y se "
                             f"examinaron {result.rows_examined}.")
            returned = result.rowcount
            filtered = any(st.kind in ("filter", "join_scan") for st in result.plan)
            if filtered and result.rows_examined >= 100 and result.rows_examined > 10 * max(returned, 1):
                scans = [st for st in result.plan if st.kind == "full_scan"]
                if scans and all(st.reason.startswith("según ANALYZE") for st in scans):
                    pass  # el planificador eligió leer la tabla a propósito: ya explicó por qué
                elif scans:
                    lines.append(f"  • Ojo: se leyeron {result.rows_examined} filas para quedarse con {returned}. "
                                 "Es la señal típica de que falta un índice.")
                else:
                    lines.append(f"  • Ojo: el índice devolvió {result.rows_examined} filas y solo {returned} pasaron el "
                                 "filtro: es poco selectivo. Un índice compuesto con las otras columnas del WHERE "
                                 "filtraría antes de leer la tabla.")
                    if not any(st.estimate is not None for st in result.plan):
                        lines.append("  • Ejecute ANALYZE para que el planificador compare el costo del índice con el de "
                                     "leer toda la tabla.")
        lines.append(f"  • Tiempo: {result.elapsed_ms:.2f} ms.")
    else:
        lines.append("")
        lines.append("(EXPLAIN sin ANALYZE: la consulta no se ejecutó. Use EXPLAIN ANALYZE para medirla.)")

    for step in suggestions:
        lines.append("")
        rows = step.table_rows or 0
        niveles = max(1, math.ceil(math.log(max(rows, 2), 100)))
        lines.append(f"Sugerencia: {step.suggestion}")
        lines.append(f"  Con ese índice el motor bajaría {_plural(niveles, 'nivel', 'niveles')} del árbol en lugar de leer "
                     f"las {rows} filas de {step.table}.")
    return "\n".join(lines)

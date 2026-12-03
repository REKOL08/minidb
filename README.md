# minidb

[![CI](https://github.com/REKOL08/minidb/actions/workflows/ci.yml/badge.svg)](https://github.com/REKOL08/minidb/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%E2%80%933.13-blue)
![Dependencias](https://img.shields.io/badge/dependencias-0-brightgreen)
[![Licencia: MIT](https://img.shields.io/badge/licencia-MIT-green)](LICENSE)

**Un motor de base de datos relacional escrito desde cero en Python, que explica en español qué hizo
para responder cada consulta.**

minidb implementa las piezas que hay dentro de SQLite o PostgreSQL —páginas de disco, caché, árbol B+,
registro de escritura anticipada (WAL), parser de SQL, planificador de consultas— en unas 2 800 líneas
legibles y sin dependencias. Su rasgo distintivo es el **modo explicación**: además del resultado, cuenta
qué camino de acceso eligió y *por qué*, cuántos nodos del árbol visitó, cuántas páginas leyó del disco o
de la caché, cuántas filas examinó para devolver cuántas, y si falta un índice, cuál crear.

Sirve para aprender (y enseñar) cómo funciona una base de datos por dentro, viéndola trabajar.

## Ejemplo: el efecto de un índice, contado por el motor

Una tabla de 10 000 personas y una búsqueda por ciudad y edad:

```text
minidb> EXPLAIN ANALYZE SELECT nombre FROM personas WHERE ciudad = 'Tunja' AND edad = 21;

Plan elegido:
  1. Recorrido completo de personas (10000 filas)
     Por qué: ninguna condición del WHERE puede usar la llave primaria ni un índice.
  2. Filtro WHERE ciudad = 'Tunja' AND edad = 21

Lo que pasó al ejecutarla:
  • Se visitaron 264 nodos de árboles B+ (cada nodo es una página de 4 KB).
  • 264 páginas se leyeron del disco y 0 ya estaban en la caché (0 % de aciertos).
  • Se examinaron 10000 filas de las 10000 que hay y se devolvieron 167.
  • Ojo: se leyeron 10000 filas para quedarse con 167. Es la señal típica de que falta un índice.

Sugerencia: CREATE INDEX idx_personas_ciudad ON personas(ciudad);
  Con ese índice el motor bajaría unos 2 nivel(es) del árbol en lugar de leer las 10000 filas de personas.
```

Con el índice sugerido mejora, pero el motor advierte que todavía no basta:

```text
  1. Búsqueda en el índice «idx_ciudad» de personas
     Por qué: el índice «idx_ciudad» empieza por «ciudad», que el WHERE compara con igualdad en «ciudad = 'Tunja'».
  • Se examinaron 2000 filas de las 10000 que hay y se devolvieron 167.
  • Ojo: el índice devolvió 2000 filas y solo 167 pasaron el filtro: es poco selectivo. Un índice
    compuesto con las otras columnas del WHERE filtraría antes de leer la tabla.
```

Y con `CREATE INDEX idx_ciudad_edad ON personas(ciudad, edad)` examina exactamente las 167 filas que
devuelve. En el equipo de desarrollo el tiempo bajó de unos 90 ms a unos 20 ms (varía según la máquina).

## Instalación y uso

Requiere Python 3.10 o superior. No tiene dependencias.

```bash
pip install git+https://github.com/REKOL08/minidb
minidb tienda.db                 # consola interactiva (el archivo se crea si no existe)
minidb tienda.db -e              # explica cada consulta después del resultado
minidb tienda.db -c "SELECT COUNT(*) FROM productos"
minidb                           # base temporal en memoria
```

Comandos de la consola:

| Comando | Qué hace |
|---|---|
| `.tablas` | lista las tablas con su cantidad de filas e índices |
| `.esquema [tabla]` | muestra el `CREATE TABLE` y los índices |
| `.arbol tabla` | forma del árbol B+ de la tabla y de cada índice: altura, hojas, nodos internos, llenado de las páginas |
| `.explicar on\|off` | activa o desactiva el modo explicación |
| `.ayuda` / `.salir` | ayuda y salida |

Desde Python:

```python
import minidb

db = minidb.connect("tienda.db")           # o minidb.connect() para trabajar en memoria
db.execute("CREATE TABLE productos (id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, precio REAL)")
db.execute("INSERT INTO productos (nombre, precio) VALUES (?, ?)", ("café", 18500))
r = db.execute("SELECT nombre, precio FROM productos WHERE precio > ?", (10000,))
print(r.columns, r.rows)                   # ['nombre', 'precio'] [('café', 18500.0)]
print(r.explain())                         # la narración del plan y lo que costó
db.close()
```

## SQL soportado

- `CREATE TABLE` con tipos `INTEGER`, `REAL`, `TEXT` (y sinónimos como `INT`, `VARCHAR(n)`, `FLOAT`),
  `PRIMARY KEY`, `NOT NULL`, `UNIQUE` (crea un índice único automático), `IF NOT EXISTS`.
  Un `INTEGER PRIMARY KEY` en `NULL` se numera solo.
- `CREATE [UNIQUE] INDEX` de una o varias columnas, `DROP TABLE [IF EXISTS]`.
- `INSERT` de varias filas, `UPDATE` (incluso `SET id = id + 1`), `DELETE`; con parámetros `?`.
- `SELECT` con `WHERE`, `JOIN` / `LEFT JOIN` / tablas separadas por comas, `GROUP BY`, `HAVING`,
  `COUNT`/`SUM`/`AVG`/`MIN`/`MAX` (también con `DISTINCT`), `DISTINCT`, `ORDER BY` (por expresión, alias o
  posición), `LIMIT` / `OFFSET`.
- Expresiones: aritmética, `||`, comparaciones, `AND`/`OR`/`NOT` con lógica de tres valores (`NULL`),
  `IS [NOT] NULL`, `[NOT] BETWEEN`, `[NOT] IN (...)`, `[NOT] LIKE` y las funciones `LOWER`, `UPPER`,
  `LENGTH`, `ABS`, `ROUND`, `SUBSTR`, `COALESCE`, `IFNULL`.
- `BEGIN`, `COMMIT`, `ROLLBACK`, `EXPLAIN` (plan sin ejecutar) y `EXPLAIN ANALYZE` (ejecuta y mide).

Los errores dicen qué pasó y dónde, en español:

```text
Error: Se esperaba una expresión cerca de 'FROM' (posición 16)
  SELECT nombre, FROM personas
                 ^
```

## Cómo está construido

```text
          SQL ──► sql.py ──────────► engine.py ─────────────────► explain.py
                  tokenizador        catálogo · planificador       narración del plan
                  parser (AST)       ejecutor · índices            y de las estadísticas
                                          │
                                          ▼
                                     btree.py  árbol B+ (tablas, índices y catálogo)
                                          │
                                          ▼
                                     pager.py  páginas de 4 KB · caché LRU · estadísticas
                                      │     │
                            archivo.db       archivo.db-wal   ◄── wal.py  registro y recuperación
```

| Módulo | Qué resuelve |
|---|---|
| [`codec.py`](src/minidb/codec.py) | Codifica tuplas en bytes (`NULL`, entero de 64 bits, real, texto UTF-8) y define el orden total, con `NULL` primero. |
| [`pager.py`](src/minidb/pager.py) | El archivo es una secuencia de páginas de 4 KB; la página 0 guarda el número mágico, la cantidad de páginas y la raíz del catálogo. Caché LRU con política *no-steal*: las páginas modificadas no salen de memoria hasta el `COMMIT`, así el `ROLLBACK` solo las descarta. Cuenta lecturas de disco y aciertos de caché. |
| [`btree.py`](src/minidb/btree.py) | Árbol B+ con hojas enlazadas. Los nodos se dividen por tamaño en bytes, no por cantidad de llaves; la página raíz nunca cambia (al dividirse, su contenido baja a páginas nuevas), así el catálogo solo guarda un número por árbol. Recorridos por rango y por prefijo. |
| [`sql.py`](src/minidb/sql.py) | Tokenizador con expresiones regulares y parser de descenso recursivo con la precedencia de operadores de SQL. |
| [`engine.py`](src/minidb/engine.py) | Catálogo (otro árbol B+: nombre de tabla → esquema JSON), planificador, ejecutor, validación de tipos y restricciones, mantenimiento de índices y transacciones. |
| [`wal.py`](src/minidb/wal.py) | Registro de escritura anticipada y recuperación ante caídas. |
| [`explain.py`](src/minidb/explain.py) | Convierte plan y estadísticas en la narración. |
| [`cli.py`](src/minidb/cli.py) | Consola interactiva. |

### Tablas e índices

- Cada **tabla** es un árbol B+ cuya llave es la llave primaria (o un `rowid` oculto si no hay) y cuyo
  valor es la fila codificada.
- Cada **índice** es otro árbol B+ con llaves `(columnas indexadas..., llave primaria)` y valor vacío.
  Buscar `ciudad = 'Cali'` es recorrer el prefijo `('Cali',)` y, por cada entrada, ir a la tabla con la
  llave primaria que trae.

### El planificador

Para cada tabla examina las condiciones del `WHERE` (separadas por `AND`) y elige, en este orden:

| Camino | Cuándo |
|---|---|
| Búsqueda por llave primaria | `id = 5` |
| Índice único | igualdad sobre todas las columnas de un índice `UNIQUE` |
| Varias búsquedas por llave | `id IN (1, 7, 9)` |
| Búsqueda en índice | igualdad sobre las primeras columnas de un índice (usa el prefijo más largo) |
| Rango de la llave primaria | `id > 100`, `id BETWEEN 10 AND 20` |
| Rango de un índice | rango sobre la primera columna de un índice |
| Recorrido completo | si nada de lo anterior aplica; propone el índice que lo evitaría |

En un `JOIN` usa **bucle anidado por índice** cuando la condición iguala una columna indexada (o la llave
primaria) de la tabla de la derecha; si no, lee esa tabla una vez y la compara con cada fila. Además,
`ORDER BY` sobre la llave primaria no ordena nada (el árbol ya entrega las filas en orden) y `LIMIT`
deja de leer en cuanto junta las filas pedidas.

### Durabilidad: el WAL

Un `COMMIT` sigue tres pasos:

1. Agrega a `archivo.db-wal` la imagen completa de cada página modificada, con su CRC32, y un registro
   `CMIT` al final. `fsync`.
2. Escribe esas páginas en `archivo.db`. `fsync`.
3. Vacía el registro.

Si el proceso muere durante el paso 2, al abrir la base se **rehacen** las transacciones que tienen su
`CMIT` en el registro. Si muere en el paso 1, el registro termina en un marco incompleto, con un CRC que no
coincide o sin `CMIT`: esa transacción nunca se confirmó y se descarta. Las pruebas simulan esas caídas
([`tests/test_wal.py`](tests/test_wal.py)).

## Limitaciones (a propósito)

minidb prioriza que el código se pueda leer y entender sobre la velocidad o la completitud:

- Un solo proceso a la vez; no hay control de concurrencia ni bloqueos.
- Una transacción mantiene en memoria todas las páginas que modifica (política *no-steal*).
- Borrar no reequilibra el árbol, y las páginas de una tabla eliminada no se reutilizan.
- Una fila (o una entrada de índice) ocupa como máximo 1 KB; las llaves primarias son de una columna.
- Sin subconsultas, vistas, `ALTER TABLE`, claves foráneas ni estadísticas de distribución para el
  planificador (elige por reglas, no por costo estimado).
- Un error dentro de una transacción explícita la revierte completa.

## Desarrollo

```bash
python -m venv .venv && . .venv/bin/activate     # en Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest --cov=minidb
ruff check .
```

La integración continua corre las pruebas en Python 3.10 a 3.13 y prueba la CLI ya instalada.

---

## English summary

**minidb** is a relational database engine written from scratch in pure Python (no dependencies) to
show how databases work inside: 4 KB pages with an LRU buffer pool, a B+ tree for tables and secondary
indexes, a write-ahead log with crash recovery, a recursive-descent SQL parser, and a rule-based query
planner (primary-key lookups, index lookups on the longest prefix, range scans, index nested-loop joins).
Its distinctive feature is an **explanation mode** that narrates, in Spanish, which access path was chosen
and why, how many B+ tree nodes were visited, how many pages came from disk versus cache, how many rows
were examined versus returned, and which `CREATE INDEX` would avoid a full scan. Run `minidb file.db` for
the interactive shell or use `minidb.connect()` from Python. MIT licensed.

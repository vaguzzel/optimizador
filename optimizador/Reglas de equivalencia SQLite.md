# Reglas de equivalencia SQLite

Trampas que cambian el resultado al reescribir una query en SQLite. Cada cambio en el texto SQL debe citar la regla que revisó.

## R1. NOT IN y NOT EXISTS
`x NOT IN (subquery)` devuelve 0 filas si el subquery trae un NULL. Solo equivale a `NOT EXISTS` si ambas columnas son NOT NULL o se filtran los NULL.

## R2. UNION y UNION ALL
Pasar de UNION a UNION ALL solo si se demuestra que no hay duplicados.

## R3. DISTINCT y GROUP BY
Quitar DISTINCT o GROUP BY solo si una PK o UNIQUE sobre columnas NOT NULL garantiza la unicidad (en SQLite una PK que no es `INTEGER PRIMARY KEY` puede aceptar NULL si la tabla no es `STRICT`/`WITHOUT ROWID`). Las columnas "desnudas" de un GROUP BY (no agregadas) toman el valor de una fila cualquiera (o de la fila del MIN/MAX): cualquier reescritura puede cambiarlo.

## R4. IN / EXISTS convertido a JOIN
Un JOIN puede duplicar filas. Usa EXISTS o asegura unicidad.

## R5. Subquery escalar
En SQLite una subquery escalar que devuelve varias filas NO da error: toma la primera. Convertirla a JOIN puede duplicar filas; mantener la subquery puede ocultar datos duplicados. Avísalo.

## R6. Outer join
Mover un filtro entre ON y WHERE cambia el resultado. `RIGHT` y `FULL JOIN` existen solo desde 3.39.

## R7. Fechas
SQLite no tiene tipo fecha: se guardan como texto ISO, número juliano o epoch. `date(col) = :d` y `col >= :d AND col < date(:d, '+1 day')` son equivalentes solo si todos los valores tienen el mismo formato de texto ISO. Comparar texto con número nunca es igual.

## R8. Afinidad de tipos
Las columnas tienen "afinidad", no tipo estricto: una columna `INTEGER` puede guardar `'12'` como texto si no se pudo convertir. `col = 12` y `col = '12'` pueden dar resultados distintos según la afinidad de la columna y del literal. No cambies literales de tipo.

## R9. NULL
`''` no es NULL. `COUNT(col)` no es `COUNT(*)`. `SUM` vacío es NULL (`TOTAL` devuelve 0.0). `IS` y `IS NOT` comparan con NULL de forma segura; `=` no.

## R10. Mayúsculas y collation
Por defecto la comparación es `BINARY` (distingue mayúsculas); `LIKE` no distingue mayúsculas en ASCII. Cambiar `=` por `LIKE`, agregar `COLLATE NOCASE` o usar `lower()` cambia filas.

## R11. LIMIT y empates
`LIMIT` sin un ORDER BY total es no determinista. Avisa, no lo "arregles".

## R12. Funciones de ventana (3.25+)
No cambies PARTITION BY, ORDER BY ni el marco (por defecto `RANGE`).

## R13. Prohibido
Cambiar redondeos o la división (`5/2 = 2` entre enteros), depender de `PRAGMA` de la sesión, cambiar el orden de `group_concat`, usar `random()` en otro lugar.

## R14. Consistencia de lectura
Varias sentencias leen la misma foto solo dentro de una misma transacción.

## R15. Índices y estadísticas
No cambian las filas, pero sin ORDER BY el orden de salida puede variar.

## Cómo leer el plan que entrega la herramienta
- SQLite solo informa el plan elegido (`EXPLAIN QUERY PLAN`), sin filas ni tiempos reales.
- `SCAN tabla` = recorre la tabla completa; `SEARCH tabla USING INDEX` = usa un índice; `USE TEMP B-TREE FOR ORDER BY / GROUP BY / DISTINCT` = ordena aparte; `AUTOMATIC INDEX` = SQLite crea un índice temporal en cada ejecución (señal de que falta uno permanente).
- La métrica de la herramienta es "pasos de la máquina virtual": cuánto trabajo hizo SQLite. Sirve para comparar la original con la optimizada.
- Si no hay `sqlite_stat1`, el planificador no conoce el tamaño de las tablas: `ANALYZE` suele cambiar el plan.

## Alternativas típicas
- A: índices (compuestos, parciales, de expresión, cubrientes), `ANALYZE`, `PRAGMA optimize`.
- C: tablas intermedias, `WITHOUT ROWID` para tablas con PK compuesta, desnormalizar en una tabla de reporte.

## Validación en la misma foto
```sql
BEGIN;
-- (a) conteos; (b) diferencias con duplicados: agrupar todas las columnas con COUNT(*) y usar EXCEPT en ambos sentidos
COMMIT;
```
`EXCEPT` elimina duplicados: agrega `COUNT(*)` por grupo antes de comparar.

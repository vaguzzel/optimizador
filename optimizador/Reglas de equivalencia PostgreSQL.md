# Reglas de equivalencia PostgreSQL

Trampas que cambian el resultado al reescribir una query en PostgreSQL. Cada cambio en el texto SQL debe citar la regla que revisó.

## R1. NOT IN y NOT EXISTS
`x NOT IN (subquery)` devuelve 0 filas si el subquery trae un solo NULL. Solo es equivalente a `NOT EXISTS` si ambas columnas son NOT NULL o se filtran los NULL en los dos lados.

## R2. UNION y UNION ALL
Pasar de UNION a UNION ALL solo si se demuestra que no hay duplicados dentro de cada rama ni entre ramas.

## R3. DISTINCT, GROUP BY y DISTINCT ON
Quitar DISTINCT o GROUP BY solo si una PK o UNIQUE sobre columnas NOT NULL garantiza la unicidad después de todos los joins. `DISTINCT ON (...)` sin un ORDER BY que desempate es no determinista: no lo "arregles" en silencio, avísalo.

## R4. IN / EXISTS convertido a JOIN
Un JOIN puede duplicar filas cuando la tabla del subquery tiene varias filas por clave. Usa semijoin (EXISTS) o asegura unicidad.

## R5. Subquery escalar convertido a JOIN
Solo si la clave es única, con LEFT JOIN. Si no, duplica filas u oculta el error "more than one row returned by a subquery".

## R6. Outer join
Mover un filtro entre ON y WHERE cambia el resultado. Un filtro sobre la tabla opcional en el WHERE convierte el LEFT JOIN en INNER.

## R7. Fechas y zonas horarias
`date_trunc('day', col) = :d` equivale a `col >= :d AND col < :d + interval '1 day'` solo si `col` es `timestamp` sin zona. Con `timestamptz`, el día depende de `TimeZone` de la sesión: no cambies la forma de calcular el día sin considerar la zona. `col::date` también depende de la zona en `timestamptz`.

## R8. Conversiones
`col_texto = 123` falla en PostgreSQL (no hay conversión implícita texto→número); `col_texto = '123'` compara texto (`'0123'` ≠ `'123'`). No cambies `col::int = 5` por `col = '5'`. `numeric` y `float8` no son intercambiables: cambiar el tipo altera decimales y redondeos.

## R9. NULL y valores vacíos
En PostgreSQL `''` NO es NULL (distinto de Oracle). `COUNT(col)` no es `COUNT(*)`. `SUM` de un conjunto vacío es NULL. `COALESCE` y `CASE` evalúan perezosamente; `NULLIF(x, '')` cambia el resultado si había textos vacíos. `IS DISTINCT FROM` no es lo mismo que `<>` con NULLs.

## R10. Texto, collation y mayúsculas
La comparación y el ORDER BY de textos dependen de la collation (`lc_collate` / `COLLATE`). Cambiar la collation, usar `ILIKE` en vez de `lower() LIKE`, o `varchar` vs `char(n)` (relleno de blancos) puede cambiar filas y orden.

## R11. LIMIT, FETCH y empates
`LIMIT` / `FETCH FIRST` sin un ORDER BY total es no determinista. `ROW_NUMBER()` con empates también. Avisa, no lo "arregles" en silencio.

## R12. Funciones de ventana
No cambies PARTITION BY, ORDER BY ni el marco. El marco por defecto con ORDER BY es `RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW` (incluye a los empatados), no `ROWS`.

## R13. Prohibido
`TABLESAMPLE`, aproximaciones, cambiar redondeos o tipos (`numeric` a `float`), depender de la configuración de la sesión, cambiar el orden de `string_agg` / `array_agg` (sin ORDER BY dentro del agregado el orden no está garantizado: no lo cambies), funciones `VOLATILE` movidas de lugar (`random()`, `now()` vs `clock_timestamp()`).

## R14. Consistencia de lectura
Una sola sentencia lee una foto consistente. Dividir en pasos (tablas temporales, CTAS) pierde esa consistencia salvo que todo corra en una transacción `REPEATABLE READ` o la fuente esté congelada.

## R15. CTE
Desde PostgreSQL 12 los CTE sin efectos secundarios y referenciados una vez se integran a la query; `MATERIALIZED` / `NOT MATERIALIZED` cambian el plan, no el resultado (salvo funciones volátiles). En versiones anteriores a 12 todo CTE se materializa (barrera de optimización).

## R16. Paralelismo, índices y estadísticas
No cambian las filas, pero sin ORDER BY el orden de salida puede variar.

## Cómo leer el plan que entrega la herramienta
- Se mide con `EXPLAIN (ANALYZE, BUFFERS, VERBOSE)` en una segunda ejecución: la duración del paquete es la de la primera (la que generó el CSV).
- Compara "filas estimadas" con "reales ×loops": una diferencia grande indica estadísticas desactualizadas o columnas correlacionadas (solución A: `ANALYZE`, `ALTER TABLE ... ALTER COLUMN ... SET STATISTICS`, `CREATE STATISTICS` extendidas).
- "buffers hit" = bloques en memoria; "read" = leídos de disco. "Rows Removed by Filter" alto = falta un índice o el filtro no es indexable.
- `Sort Method: external merge` o bloques `temp` = falta `work_mem` para ese paso.

## Alternativas típicas
- A: índices (incluye índices parciales, de expresión y `INCLUDE`), `ANALYZE`, estadísticas extendidas, `SET LOCAL work_mem` en la sesión del proceso, `enable_*` solo para diagnosticar (no como solución). PostgreSQL no tiene hints sin la extensión `pg_hint_plan`.
- C: tablas `UNLOGGED` para staging, particionamiento declarativo, vistas materializadas, ejecución por rangos.

## Validación en la misma foto
```sql
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
-- (a) conteos, (b) diferencias en ambos sentidos con duplicados:
SELECT * FROM (SELECT ... original ...) o EXCEPT ALL SELECT * FROM (SELECT ... optimizada ...) p;
SELECT * FROM (SELECT ... optimizada ...) p EXCEPT ALL SELECT * FROM (SELECT ... original ...) o;
COMMIT;
```
`EXCEPT ALL` sí cuenta duplicados en PostgreSQL.

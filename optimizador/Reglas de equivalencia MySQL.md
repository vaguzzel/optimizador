# Reglas de equivalencia MySQL / MariaDB

Trampas que cambian el resultado al reescribir una query en MySQL o MariaDB. Cada cambio en el texto SQL debe citar la regla que revisó.

## R1. NOT IN y NOT EXISTS
`x NOT IN (subquery)` devuelve 0 filas si el subquery trae un NULL. Solo equivale a `NOT EXISTS` si ambas columnas son NOT NULL o se filtran los NULL.

## R2. UNION y UNION ALL
Pasar de UNION a UNION ALL solo si se demuestra que no hay duplicados dentro de cada rama ni entre ramas.

## R3. DISTINCT y GROUP BY
Quitar DISTINCT o GROUP BY solo si una PK o UNIQUE sobre columnas NOT NULL garantiza unicidad después de los joins. Con `ONLY_FULL_GROUP_BY` desactivado, las columnas no agregadas que no están en el GROUP BY toman un valor indeterminado: cualquier reescritura puede cambiar ese valor. Avísalo.

## R4. IN / EXISTS convertido a JOIN
Un JOIN puede duplicar filas. Usa semijoin (EXISTS / IN) o asegura unicidad.

## R5. Subquery escalar convertido a JOIN
Solo si la clave es única, con LEFT JOIN. Si no, duplica filas u oculta el error "Subquery returns more than 1 row".

## R6. Outer join
Mover un filtro entre ON y WHERE cambia el resultado.

## R7. Fechas
`DATE(col) = :d` equivale a `col >= :d AND col < :d + INTERVAL 1 DAY` solo si `col` es DATETIME/TIMESTAMP y `:d` no tiene hora. `TIMESTAMP` se convierte según `time_zone` de la sesión; `DATETIME` no.

## R8. Conversión implícita
`col_varchar = 123` convierte la columna a número: `'0123'`, `'123abc'` y `' 123'` coinciden con 123. Cambiarlo a `col = '123'` altera el resultado (y habilita el índice). Prefiere no cambiarlo o pide confirmación.

## R9. NULL
`''` no es NULL. `COUNT(col)` no es `COUNT(*)`. `SUM` vacío es NULL. `<=>` (igualdad segura con NULL) no es `=`. `IFNULL` y `COALESCE` pueden devolver tipos distintos.

## R10. Collation y mayúsculas
La comparación de textos depende de la collation: con las `_ci` (lo habitual) `'a' = 'A'` es verdadero y los espacios finales se ignoran en las collations `PAD SPACE`. Cambiar la collation, usar `BINARY`, `LIKE` vs `=`, o comparar columnas con collations distintas puede cambiar filas.

## R11. LIMIT y empates
`LIMIT` sin un ORDER BY total es no determinista. `ROW_NUMBER()` con empates también. Avisa, no lo "arregles".

## R12. Funciones de ventana (MySQL 8 / MariaDB 10.2+)
No cambies PARTITION BY, ORDER BY ni el marco (por defecto `RANGE`, no `ROWS`).

## R13. Prohibido
Cambiar redondeos o tipos (`DECIMAL` a `DOUBLE`), depender de `sql_mode` o de variables de sesión, cambiar el orden de `GROUP_CONCAT` (y ojo: `group_concat_max_len` trunca), usar `RAND()` o `NOW()` en otro lugar.

## R14. Consistencia de lectura
Dividir en pasos (tablas temporales, CREATE TABLE ... SELECT) pierde la consistencia de una sola sentencia salvo transacción `REPEATABLE READ` con `START TRANSACTION WITH CONSISTENT SNAPSHOT` (InnoDB) o fuente congelada. `CREATE TABLE ... SELECT` hace commit implícito.

## R15. Índices, hints y estadísticas
No cambian las filas, pero sin ORDER BY el orden puede variar (un índice distinto devuelve otro orden).

## Cómo leer el plan que entrega la herramienta
- MySQL 8.0.18+: `EXPLAIN ANALYZE` en formato árbol, medido en una segunda ejecución. "rows" estimadas vs "actual ... rows" × "loops".
- MariaDB: `ANALYZE FORMAT=JSON` (los campos `r_*` son reales: `r_rows`, `r_total_time_ms`, `r_filtered`).
- "Table scan" o `type: ALL` sobre tablas grandes, "Using temporary", "Using filesort" y "Nested loop" con muchos loops son las señales habituales.
- Las métricas de la herramienta son contadores de la sesión: "filas leídas por el motor" (suma de `Handler_read_*`) y tablas temporales en disco (`Created_tmp_disk_tables`).

## Alternativas típicas
- A: índices (compuestos, de prefijo, funcionales en MySQL 8.0.13+), `ANALYZE TABLE`, histogramas (`ANALYZE TABLE ... UPDATE HISTOGRAM`), hints de optimizador (`/*+ JOIN_ORDER(...) */`, `INDEX(...)`, `BKA`, `SET_VAR(...)`), `FORCE INDEX` solo como último recurso.
- C: tablas de staging, particionamiento, carga por lotes por rango de PK.

## Validación en la misma foto
```sql
SET TRANSACTION ISOLATION LEVEL REPEATABLE READ;
START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY;
-- (a) conteos; (b) diferencias con duplicados (MySQL 8.0.31+ tiene EXCEPT ALL; antes, agrupar con COUNT(*) y comparar con NOT EXISTS usando <=>)
COMMIT;
```

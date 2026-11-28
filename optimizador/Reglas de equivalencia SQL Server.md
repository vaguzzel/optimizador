# Reglas de equivalencia SQL Server

Trampas que cambian el resultado al reescribir una query en SQL Server. Cada cambio en el texto SQL debe citar la regla que revisó.

## R1. NOT IN y NOT EXISTS
`x NOT IN (subquery)` devuelve 0 filas si el subquery trae un NULL (con `ANSI_NULLS ON`, lo normal). Solo equivale a `NOT EXISTS` si ambas columnas son NOT NULL o se filtran los NULL.

## R2. UNION y UNION ALL
Pasar de UNION a UNION ALL solo si se demuestra que no hay duplicados.

## R3. DISTINCT y GROUP BY
Quitar DISTINCT o GROUP BY solo si una PK o UNIQUE sobre columnas NOT NULL garantiza unicidad después de los joins (un índice UNIQUE permite un solo NULL, no lo trates como PK).

## R4. IN / EXISTS convertido a JOIN
Un JOIN puede duplicar filas. Usa semijoin (EXISTS) o asegura unicidad.

## R5. Subquery escalar convertido a JOIN / APPLY
Solo si la clave es única, con LEFT JOIN u OUTER APPLY. Si no, duplica filas u oculta el error 512 ("Subquery returned more than 1 value").

## R6. Outer join
Mover un filtro entre ON y WHERE cambia el resultado. `CROSS APPLY` no es `OUTER APPLY`.

## R7. Fechas
`CAST(col AS date) = @d` equivale a `col >= @d AND col < DATEADD(day, 1, @d)` solo si `col` no tiene zona (`datetime`, `datetime2`). `datetime` redondea a 1/300 s: `col <= '2026-01-31 23:59:59.999'` incluye el día siguiente. `datetimeoffset` depende del desplazamiento.

## R8. Conversión implícita y precedencia de tipos
`col_varchar = 123` convierte la columna a número (y falla con textos no numéricos); `col_varchar = N'abc'` convierte la columna a `nvarchar` (sin índice). Cambiar el tipo del literal altera filas, errores y plan. División entera: `5/2 = 2`; cambiar a `5/2.0` cambia el resultado.

## R9. NULL
`''` no es NULL. `COUNT(col)` no es `COUNT(*)`. `SUM` vacío es NULL. `ISNULL` toma el tipo del primer argumento (puede truncar); `COALESCE` el de mayor precedencia: no son intercambiables.

## R10. Collation y espacios finales
La comparación depende de la collation (casi siempre `_CI_`: no distingue mayúsculas). Los espacios finales se ignoran en `=` (`'a' = 'a '` es verdadero) pero no en `LIKE` ni en `LEN` vs `DATALENGTH`. Cambiar la collation o comparar columnas con collations distintas cambia filas o falla.

## R11. TOP, OFFSET y empates
`TOP` / `OFFSET FETCH` sin un ORDER BY total es no determinista; `TOP ... WITH TIES` incluye empatados. `ROW_NUMBER()` con empates también. Avisa, no lo "arregles".

## R12. Funciones de ventana
No cambies PARTITION BY, ORDER BY ni el marco (por defecto `RANGE UNBOUNDED PRECEDING`, no `ROWS`; además `RANGE` es más lento: proponer `ROWS` solo si no hay empates en el ORDER BY, y decirlo).

## R13. Prohibido
`NOLOCK` / `READ UNCOMMITTED` (lee datos sin confirmar, filas duplicadas o faltantes), `TABLESAMPLE`, cambiar redondeos o tipos (`decimal` a `float`), depender de `SET` de la sesión (`DATEFORMAT`, `LANGUAGE`, `ARITHABORT`), cambiar el orden de `STRING_AGG` (sin `WITHIN GROUP` no está garantizado).

## R14. Consistencia de lectura
Dividir en pasos (tablas `#temporales`, `SELECT INTO`) pierde la consistencia de una sola sentencia salvo transacción `SNAPSHOT` o fuente congelada.

## R15. Índices, hints y estadísticas
No cambian las filas, pero sin ORDER BY el orden puede variar.

## Cómo leer el plan que entrega la herramienta
- Es el plan real de la misma ejecución que generó el CSV (`SET STATISTICS XML ON`): por operador, filas estimadas vs reales, ejecuciones y lecturas lógicas/físicas.
- "Índice sugerido por SQL Server" son las Missing Index del plan: útiles como pista para la alternativa A, no como verdad (no consideran el costo de mantenerlos).
- "Advertencias del plan" (`PlanAffectingConvert`, `SpillToTempDb`, `NoJoinPredicate`) suelen ser la causa principal.
- Las métricas de la herramienta vienen de `sys.dm_exec_sessions`: lecturas lógicas, lecturas físicas y CPU de la sesión durante la sentencia.

## Alternativas típicas
- A: índices (con `INCLUDE`, filtrados, columnstore para agregaciones grandes), `UPDATE STATISTICS ... WITH FULLSCAN`, hints de query (`OPTION (RECOMPILE)`, `OPTION (HASH JOIN)`, `MAXDOP`), Query Store para forzar un plan.
- C: tablas de staging, `SELECT INTO` con logging mínimo, particionamiento, vistas indexadas, carga por lotes.

## Validación en la misma foto
```sql
SET TRANSACTION ISOLATION LEVEL SNAPSHOT;   -- requiere ALLOW_SNAPSHOT_ISOLATION ON
BEGIN TRAN;
-- (a) conteos; (b) diferencias con duplicados: agrupar todas las columnas con COUNT(*) y usar EXCEPT en ambos sentidos
COMMIT;
```
`EXCEPT` en SQL Server elimina duplicados: agrega `COUNT(*)` por grupo antes de comparar.

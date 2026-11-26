# Reglas de equivalencia Oracle para optimizar queries sin cambiar el resultado

Documento de conocimiento del agente optimizador.
Propósito: decidir si una reescritura SQL es **semánticamente equivalente**, es decir, si devuelve el mismo multiconjunto de filas con cualquier dato posible, y cómo comprobarlo.

Principio general: una reescritura es válida solo si es equivalente **para todo contenido posible de las tablas**, no solo para los datos actuales. Que hoy no existan NULLs o duplicados no basta. Hace falta que una constraint (NOT NULL, PK, UNIQUE o FK validada) lo garantice. En una migración, los datos de cutover pueden traer casos que no aparecieron en los mocks.

---

## 1. Jerarquía de cambios por riesgo funcional

| Nivel | Tipo de cambio | ¿Puede cambiar filas? | Comentario |
|---|---|---|---|
| A | Estadísticas, histogramas, índices, hints, paralelismo, SQL Plan Baseline, SQL Profile | **No** cambia las filas. Puede cambiar el **orden** si no hay ORDER BY | Primera opción siempre |
| B | Reescritura del texto SQL | **Sí**, si no se demuestra la equivalencia | Requiere prueba formal y script de validación |
| C | Dividir en pasos (staging, GTT, CTAS), particionamiento, ejecución por rangos | **Sí**, por consistencia de lectura, por rangos mal cortados (huecos o solapes) o por la lógica de cada paso | Requiere fuente congelada o un SCN común |

---

## 2. Reglas detalladas

### R1. NOT IN y NOT EXISTS
- `x NOT IN (SELECT y ...)`: si **cualquier** `y` es NULL, la condición nunca es verdadera y la query devuelve **0 filas**. Si `x` es NULL, esa fila tampoco se devuelve.
- `NOT EXISTS (SELECT 1 ... WHERE y = x)` sí devuelve esas filas.
- **Equivalentes solo si** `x` e `y` son NOT NULL por constraint, o si se agrega `AND x IS NOT NULL` afuera y `WHERE y IS NOT NULL` adentro y se demuestra que reproduce el comportamiento original.
- Caso más seguro: si el subquery puede tener NULL, la original devolvía 0 filas en ese escenario. Reescribir a NOT EXISTS **cambia el resultado**. No hacerlo sin confirmación.
- Desde 11g, el optimizador puede ejecutar NOT IN como *null-aware anti join* (`HASH JOIN ANTI NA`). Muchas veces basta con dejar NOT IN y corregir estadísticas o índices (nivel A).
- Fuente: SQL Language Reference, *IN Condition* y *Nulls*.

### R2. UNION y UNION ALL
- `UNION` elimina duplicados **dentro de cada rama y entre ramas**. `UNION ALL` no elimina ninguno.
- **Equivalentes solo si** (a) cada rama no tiene duplicados (por una PK o UNIQUE NOT NULL en la proyección) **y** (b) las ramas son disjuntas por predicados mutuamente excluyentes y sin NULL (por ejemplo `tipo = 'A'` y `tipo = 'B'` con `tipo` NOT NULL).
- Ojo: `UNION` además unifica tipos y puede cambiar la longitud o el tipo de una columna resultante.

### R3. Eliminar DISTINCT o GROUP BY
- Solo si la proyección incluye una clave única (PK o UNIQUE con todas sus columnas NOT NULL) de la tabla "raíz" **y** ningún join puede multiplicar filas (joins a tablas por su PK, es decir, relaciones N:1).
- Un join 1:N (por ejemplo cuenta contrato con documentos) multiplica filas. Sacar el DISTINCT cambia el resultado.

### R4. IN o EXISTS convertido a JOIN
- `WHERE a.id IN (SELECT b.id FROM b)` es un **semijoin**: cada fila de `a` aparece como máximo una vez.
- `JOIN b ON b.id = a.id` repite la fila de `a` por cada coincidencia en `b`.
- Equivalentes solo si `b.id` es único. Si no, conservar IN o EXISTS: Oracle ya lo ejecuta como `HASH JOIN SEMI` o `NESTED LOOPS SEMI`.
- `IN` y `EXISTS` (positivos) son equivalentes entre sí sin problemas de NULL.

### R5. Subquery escalar en el SELECT convertido a JOIN
- La original devuelve NULL si no hay fila y lanza **ORA-01427** si hay más de una.
- La reescritura correcta es un `LEFT JOIN` (nunca `INNER`) por una **clave única**. Si la clave no es única, el join duplica filas y oculta el error.
- Si el subquery tiene agregado (`SELECT MAX(...)`), la reescritura es un `LEFT JOIN (SELECT k, MAX(...) FROM ... GROUP BY k)`. Ojo con `COUNT`: el escalar devuelve 0 sin filas y el LEFT JOIN devuelve NULL, así que hay que usar `NVL(cnt, 0)`.
- Alternativa nivel A: Oracle cachea los subqueries escalares (*scalar subquery caching*). Con pocos valores distintos de la clave, el escalar puede ser más rápido que el join.

### R6. Outer joins
- En `LEFT JOIN b ON (a.k = b.k AND b.estado = 'X')`, el filtro restringe qué filas de `b` se unen; todas las filas de `a` se mantienen.
- En `LEFT JOIN b ON a.k = b.k WHERE b.estado = 'X'`, el filtro elimina las filas de `a` sin `b` (se convierte en inner join).
- Mover predicados entre ON y WHERE **cambia el resultado**.
- Convertir `(+)` a ANSI: cada predicado con `(+)` sobre la tabla opcional va al `ON`, y los que no lo tienen van al `WHERE`. Un predicado sobre la tabla opcional **sin** `(+)` convierte el outer join en inner. Hay que mantener ese efecto.
- Si un `WHERE` ya anula el outer join, cambiarlo a `INNER JOIN` es equivalente y le da más opciones al optimizador.

### R7. Fechas
- `TRUNC(f) = :d` equivale a `f >= :d AND f < :d + 1` **solo si** `f` es `DATE` y `:d` no tiene hora (`:d = TRUNC(:d)`). Si `:d` puede traer hora, usar `TRUNC(:d)` en ambos límites.
- Si `f` es `TIMESTAMP`, usar `f >= CAST(:d AS TIMESTAMP) AND f < CAST(:d AS TIMESTAMP) + INTERVAL '1' DAY`. Con `TIMESTAMP WITH TIME ZONE`, revisar la zona.
- `TO_CHAR(f,'YYYYMM') = '202401'` equivale a `f >= DATE '2024-01-01' AND f < DATE '2024-02-01'` (si `f` es DATE).
- `BETWEEN :a AND :b` sobre DATE incluye `:b` a las 00:00:00 pero no el resto de ese día. No "corregirlo".
- No depender de `NLS_DATE_FORMAT`: usar literales `DATE 'YYYY-MM-DD'` o `TO_DATE` con máscara. Si la original depende del NLS, mantener exactamente el mismo comportamiento y advertirlo.

### R8. Conversiones implícitas
- Al comparar una columna VARCHAR2 con un número, Oracle convierte el **carácter a número**: `col_v = 123` se evalúa como `TO_NUMBER(col_v) = 123`. Esto anula el índice sobre `col_v` y puede lanzar ORA-01722 si hay valores no numéricos.
- Reescribirlo como `col_v = '123'` **cambia el resultado** ('0123', '123 ', '1.23E2' coinciden numéricamente pero no como texto) y elimina el error.
- Alternativas seguras: (a) índice basado en función `TO_NUMBER(col_v)`, que debe crearse sin errores, es decir, todos los valores deben ser numéricos; (b) reescribir solo si una CHECK constraint garantiza un formato canónico.
- Columna NUMBER comparada con una bind VARCHAR2: la conversión es sobre la bind y el índice se usa. No requiere cambio.
- Revisar en *Predicate Information* del plan la aparición de `INTERNAL_FUNCTION`, `TO_NUMBER` o `SYS_OP_C2C` sobre columnas indexadas.
- Fuente: SQL Language Reference, *Data Type Comparison Rules* (implicit conversion).

### R9. Comportamiento de NULL
- `DECODE(x, NULL, 'a', 'b')` devuelve 'a' si x es NULL, porque DECODE considera dos NULL equivalentes. `CASE x WHEN NULL THEN 'a' ELSE 'b' END` devuelve 'b'. Para convertir DECODE a CASE hay que usar `CASE WHEN x IS NULL ...` o `CASE WHEN x = y OR (x IS NULL AND y IS NULL)`.
- En Oracle, la cadena vacía `''` **es NULL**: `col = ''` nunca es verdadero.
- `COUNT(*)` cuenta filas y `COUNT(col)` cuenta los no nulos.
- `SUM`, `MAX`, `AVG`, etc. sobre un conjunto vacío o todo NULL devuelven NULL. `COUNT` devuelve 0.
- `NVL(a, b)` convierte `b` al tipo de `a` y evalúa siempre ambos argumentos. `COALESCE` exige tipos compatibles (puede dar ORA-00932) y evalúa en cortocircuito. Cambiar uno por otro puede cambiar el tipo o el formato, o producir errores.
- `a || NULL` devuelve `a` (Oracle trata NULL como cadena vacía en la concatenación).
- `GROUP BY`, `DISTINCT`, `UNION` y `MINUS` tratan los NULL como iguales entre sí. `=`, `IN` y los joins no.
- Fuente: SQL Language Reference, *Nulls* y *DECODE*.

### R10. CHAR y VARCHAR2
- Entre dos CHAR (o CHAR contra literal) Oracle usa *blank-padded comparison*: `'A ' = 'A'` es verdadero. Con VARCHAR2 se usa *non-padded*: es falso.
- No cambiar `TRIM`, `RPAD` ni `CAST` sobre columnas CHAR sin analizar este efecto.

### R11. ROWNUM, FETCH FIRST, Top-N y no determinismo
- `WHERE ROWNUM <= n ORDER BY x` toma n filas **cualesquiera** y luego las ordena. No es un Top-N. Reescribirlo como Top-N real cambia el resultado. Avisarlo como posible error de lógica y no corregirlo.
- `ROW_NUMBER() OVER (PARTITION BY k ORDER BY f)` con empates en `f` elige una fila arbitraria, que puede variar entre ejecuciones o planes. Lo mismo ocurre con `KEEP (DENSE_RANK FIRST ...)`, con `FETCH FIRST` y con `MIN`/`MAX` combinados con otras columnas no agregadas mediante un self-join.
- Si la original no es determinista, la validación puede mostrar diferencias aunque la reescritura sea correcta. Detectarlo, explicarlo y proponer agregar un desempate (por ejemplo un ID) **solo como cambio funcional que el usuario debe aprobar**.

### R12. Funciones analíticas
- Con `ORDER BY` en `OVER` y sin ventana explícita, la ventana por defecto es `RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW`: los empates se suman juntos. Cambiarla a `ROWS` cambia los valores.
- No cambiar `PARTITION BY`, `ORDER BY` ni la ventana. No reemplazar una analítica por un agregado más un join sin probar la equivalencia con R3, R4 y R9.

### R13. Prohibiciones absolutas
- Funciones aproximadas: `APPROX_COUNT_DISTINCT`, `APPROX_PERCENTILE`, `APPROX_MEDIAN` y el parámetro `approx_for_*`.
- Muestreo: cláusula `SAMPLE`.
- Cambiar redondeos (`ROUND`/`TRUNC`), escalas o tipos (por ejemplo NUMBER a BINARY_DOUBLE, que es aritmética binaria inexacta).
- Cambiar el orden de concatenación de `LISTAGG` o su `WITHIN GROUP`.
- Agregar filtros "obvios" (por ejemplo excluir registros anulados) aunque parezcan correctos.
- Cambiar alias, nombres o el orden de columnas: el archivo de carga depende de ellos.

### R14. Consistencia de lectura al dividir en pasos
- Oracle garantiza **consistencia de lectura a nivel de sentencia**: una sola query ve todos los datos confirmados en un mismo instante (SCN).
- Si la query se divide en varios pasos (CTAS a staging, GTT, materialización intermedia), cada paso ve un SCN distinto. Si la fuente cambia entre pasos, el resultado final puede no coincidir con el de la query única.
- Soluciones: (a) fuente congelada, lo típico en cutover, que debe confirmarse; (b) `AS OF SCN :scn` común en todas las lecturas (Flashback Query, que requiere undo suficiente); (c) ejecutar todo en una transacción `SET TRANSACTION READ ONLY`, con consistencia a nivel de transacción. Las consultas largas pueden fallar con ORA-01555 si no hay undo suficiente.
- GTT: `ON COMMIT DELETE ROWS` vacía la tabla en cada commit. Para procesos multipaso usar `ON COMMIT PRESERVE ROWS`. Los datos son visibles solo para la sesión que los insertó, así que no sirve para procesos en paralelo entre sesiones.
- Ejecución por rangos (`DBMS_PARALLEL_EXECUTE` o por partición): los rangos deben cubrir el universo completo **sin huecos ni solapes**, incluidas las claves NULL. Validar con conteos.
- Fuente: Database Concepts, *Data Concurrency and Consistency*.

### R15. Orden de filas
- Sin `ORDER BY`, Oracle no garantiza ningún orden. Un cambio de plan, el paralelismo o un índice nuevo pueden cambiarlo aunque las filas sean las mismas.
- Si el consumidor (archivo o proceso) depende del orden, la original debió tener ORDER BY. Advertirlo, pero no agregar ni quitar ORDER BY sin confirmación.
- Si la original tiene ORDER BY, se mantiene idéntico. Se puede acelerar con un índice que entregue el orden, pero no eliminarlo.

---

## 3. Técnicas de nivel A (no cambian las filas)

| Técnica | Cuándo | Precaución |
|---|---|---|
| `DBMS_STATS.GATHER_TABLE_STATS` (con `METHOD_OPT` para histogramas) | E-Rows muy distinto de A-Rows | En el legado productivo puede cambiar otros planes. Usar `PUBLISH => FALSE` (estadísticas pendientes) y probar con `OPTIMIZER_USE_PENDING_STATISTICS = TRUE` en la sesión |
| Estadísticas extendidas (grupos de columnas, `DBMS_STATS.CREATE_EXTENDED_STATS`) | Columnas correlacionadas | Igual que la anterior |
| Índice nuevo | Acceso selectivo | Crearlo `INVISIBLE` y probarlo con `ALTER SESSION SET OPTIMIZER_USE_INVISIBLE_INDEXES = TRUE`. Impacta DML y espacio |
| Hints (`LEADING`, `USE_HASH`, `FULL`, `INDEX`, `PARALLEL`, `NO_MERGE`, `UNNEST`) | Plan subóptimo comprobado | Fijan el plan aunque cambien los datos. Preferir SQL Plan Baseline para no tocar el código |
| Paralelismo (`PARALLEL(n)`) | Full scans grandes y hash joins masivos | Consumo de CPU y sesiones. El orden de salida cambia si no hay ORDER BY |
| `/*+ MATERIALIZE */` en un CTE reutilizado | Un CTE que se lee varias veces | No cambia el resultado (misma sentencia, mismo SCN) |
| SQL Plan Baseline / SQL Profile | Fijar un buen plan sin modificar la aplicación | Revisar después de cada ciclo |

---

## 4. Script estándar de validación de equivalencia

Se ejecuta en un entorno no productivo o en una copia, con la misma foto de datos para ambas queries.

```sql
-- 0) Misma foto de datos para ambas queries
COMMIT;
SET TRANSACTION READ ONLY;

-- 1) Conteos
SELECT 'ORIGINAL'   AS q, COUNT(*) AS filas FROM ( /* query original, sin ORDER BY */ )
UNION ALL
SELECT 'OPTIMIZADA' AS q, COUNT(*) AS filas FROM ( /* query optimizada, sin ORDER BY */ );

-- 2) Diferencia como multiconjunto, en ambos sentidos.
--    Se agrupa por TODAS las columnas con COUNT(*) porque MINUS elimina duplicados.
--    GROUP BY y MINUS tratan los NULL como iguales, así que la comparación es exacta.
WITH orig AS ( /* query original, sin ORDER BY */ ),
     opt  AS ( /* query optimizada, sin ORDER BY */ ),
     o AS (SELECT c1, c2, c3, COUNT(*) AS n_rep FROM orig GROUP BY c1, c2, c3),
     p AS (SELECT c1, c2, c3, COUNT(*) AS n_rep FROM opt  GROUP BY c1, c2, c3)
SELECT 'SOLO_EN_ORIGINAL' AS origen, x.* FROM (SELECT * FROM o MINUS SELECT * FROM p) x
UNION ALL
SELECT 'SOLO_EN_OPTIMIZADA', y.* FROM (SELECT * FROM p MINUS SELECT * FROM o) y;
-- Resultado esperado: 0 filas.

-- 3) Sumas de control (importes y claves de negocio)
SELECT 'ORIGINAL' q, COUNT(DISTINCT cuenta) ctas, SUM(importe) total, MIN(fecha) f_min, MAX(fecha) f_max FROM ( /* original */ )
UNION ALL
SELECT 'OPTIMIZADA', COUNT(DISTINCT cuenta), SUM(importe), MIN(fecha), MAX(fecha) FROM ( /* optimizada */ );

COMMIT;  -- cierra la transacción READ ONLY

-- 4) Metadatos de columnas (nombres, orden, tipos y largos), en un esquema staging
CREATE TABLE val_orig AS SELECT * FROM ( /* original */ ) WHERE 1 = 0;
CREATE TABLE val_opt  AS SELECT * FROM ( /* optimizada */ ) WHERE 1 = 0;
SELECT column_id, column_name, data_type, data_length, data_precision, data_scale FROM user_tab_columns WHERE table_name = 'VAL_ORIG'
MINUS
SELECT column_id, column_name, data_type, data_length, data_precision, data_scale FROM user_tab_columns WHERE table_name = 'VAL_OPT';
-- Repetir en el sentido inverso. Resultado esperado: 0 filas en ambos.
```

Notas:
- **CLOB/BLOB** no se pueden usar en GROUP BY ni MINUS. Compararlos con `DBMS_CRYPTO.HASH(col, DBMS_CRYPTO.HASH_SH256)` (requiere permiso EXECUTE) o con `DBMS_LOB.COMPARE`.
- **Volúmenes enormes**: validar primero un subconjunto aplicando el **mismo filtro por fuera** de ambas queries (`SELECT * FROM (query) WHERE comuna = 'X'`), nunca dentro de una sola. Después validar el universo completo al menos una vez por ciclo.
- **Prefiltro rápido** (no reemplaza el paso 2): `SELECT COUNT(*), SUM(ORA_HASH(c1 || '|' || c2 || '|' || c3)) FROM (...)`. Puede tener colisiones, y NULL se concatena como vacío.
- **Datos de borde**: si es posible, probar también con un dataset sintético que incluya NULL en las columnas de join y filtro, duplicados, claves sin correspondencia y fechas con hora.
- **Orden**: si la original tiene ORDER BY y el orden es determinista, comparar además `ROW_NUMBER() OVER (ORDER BY <mismo orden>)` junto a cada fila.

---

## 5. Diagnóstico con el plan real

```sql
-- Ejecutar la query con el hint de estadísticas de ejecución
SELECT /*+ GATHER_PLAN_STATISTICS */ ... ;
-- En la misma sesión:
SELECT * FROM TABLE(DBMS_XPLAN.DISPLAY_CURSOR(NULL, NULL, 'ALLSTATS LAST +PEEKED_BINDS +PREDICATE'));
-- Query larga o en paralelo: SQL Monitor
SELECT DBMS_SQLTUNE.REPORT_SQL_MONITOR(sql_id => '&sql_id', type => 'TEXT') FROM dual;
```

Qué revisar en el plan:
- **E-Rows y A-Rows** (multiplicado por Starts): una diferencia de 10 veces o más indica estadísticas o cardinalidad incorrectas.
- **Buffers, Reads y A-Time**: la operación más costosa.
- **Used-Tmp, OMem y 1Mem**: sorts o hash joins que se van a TEMP.
- **Predicate Information**: funciones o conversiones sobre columnas (R8), y filtros aplicados tarde.
- **Starts muy altos en NESTED LOOPS**: candidato a HASH JOIN.
- La misma tabla leída varias veces: candidato a CTE con MATERIALIZE, a analíticas, o a una sola pasada con CASE (respetando R3, R9 y R12).
- `MERGE JOIN CARTESIAN` no siempre es un error (el optimizador lo usa con cardinalidad 1), pero si A-Rows es grande, falta un predicado de join o las estadísticas están mal.

> SQL Monitor y DBMS_SQLTUNE requieren la licencia Oracle Tuning Pack (y AWR/ASH, Diagnostics Pack). Confirmar el licenciamiento con el cliente antes de usarlos.

---

## 6. Fuentes oficiales (Oracle Database 19c)

- SQL Language Reference, *Nulls*: https://docs.oracle.com/en/database/oracle/oracle-database/19/sqlrf/Nulls.html
- SQL Language Reference, *DECODE*: https://docs.oracle.com/en/database/oracle/oracle-database/19/sqlrf/DECODE.html
- SQL Language Reference, *IN Condition* (comportamiento de NOT IN con NULL): https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/IN-Condition.html
- SQL Language Reference, *Data Type Comparison Rules* (conversión implícita, blank-padded): https://docs.oracle.com/en/database/oracle/oracle-database/19/sqlrf/Data-Type-Comparison-Rules.html
- SQL Language Reference, *NVL*: https://docs.oracle.com/en/database/oracle/oracle-database/19/sqlrf/NVL.html
- SQL Language Reference, *Scalar Subquery Expressions*: https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/Scalar-Subquery-Expressions.html
- SQL Tuning Guide, *Query Transformations*: https://docs.oracle.com/en/database/oracle/oracle-database/19/tgsql/query-transformations.html
- SQL Tuning Guide, *Joins*: https://docs.oracle.com/en/database/oracle/oracle-database/19/tgsql/joins.html
- SQL Tuning Guide, *Influencing the Optimizer* (hints): https://docs.oracle.com/en/database/oracle/oracle-database/19/tgsql/influencing-the-optimizer.html
- SQL Tuning Guide completo (PDF): https://docs.oracle.com/en/database/oracle/oracle-database/19/tgsql/sql-tuning-guide.pdf
- Database Concepts, *Data Concurrency and Consistency* (consistencia de lectura): https://docs.oracle.com/en/database/oracle/oracle-database/19/cncpt/data-concurrency-and-consistency.html
- SQL Language Reference, *SET TRANSACTION*: https://docs.oracle.com/en/database/oracle/oracle-database/19/sqlrf/SET-TRANSACTION.html

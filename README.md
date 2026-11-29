# Optimizador ✧ ejecutar · guardar · optimizar

App de escritorio para **ejecutar, medir y optimizar consultas SQL sin cambiar su resultado**, en
**Oracle, PostgreSQL, MySQL / MariaDB, SQL Server o SQLite** (se elige el motor en ajustes, como en un cliente SQL).
Ejecuta queries y scripts completos, guarda la evidencia de cada ejecución (plan real, métricas, huella del
resultado), le pide a **Claude Code** una versión más rápida y **comprueba automáticamente** que la versión
optimizada devuelva exactamente las mismas filas antes de proponerla. La evidencia se puede subir a GitHub
**sin que los datos salgan del PC**.

![Pantalla principal](docs/ejecutar.png)

> Proyecto personal de [Valentina Guzmán Elgueta](https://github.com/vaguzzel). Nació para apoyar la
> optimización de queries de una migración de datos con tablas de cientos de millones de filas; esta es una
> versión genérica, sin datos ni configuración de ninguna empresa.

## Instalar (Windows)

Abre **PowerShell** (no hace falta como administrador) y pega:

```powershell
irm https://raw.githubusercontent.com/vaguzzel/optimizador/main/instalar.ps1 | iex
```

- Descarga la última versión desde [Releases](https://github.com/vaguzzel/optimizador/releases/latest), verifica
  su SHA-256 y la deja en `%LOCALAPPDATA%\Programs\Optimizador`, con accesos «Optimizador» en el menú Inicio y el
  escritorio.
- No necesitas instalar Python: trae su propio Python oficial (firmado, así Windows no lo bloquea). Tampoco pide
  administrador.
- **Actualizar:** cierra la app y vuelve a pegar el mismo comando. Se reemplaza solo el programa: tus consultas,
  salidas y ajustes se mantienen. La app avisa cuando hay una versión nueva.
- **Desinstalar** (la carpeta va a la Papelera de reciclaje):
  ```powershell
  & ([scriptblock]::Create((irm https://raw.githubusercontent.com/vaguzzel/optimizador/main/instalar.ps1))) -Desinstalar
  ```
- **Sin PowerShell:** baja `Optimizador.zip` desde [Releases](https://github.com/vaguzzel/optimizador/releases/latest),
  descomprímelo donde quieras y abre `Abrir Optimizador.bat`.

Opcionales: [Claude Code](https://claude.com/claude-code) para optimizar, [GitHub CLI](https://cli.github.com) para
subir la evidencia a GitHub y el «ODBC Driver 18 for SQL Server» de Microsoft si vas a usar SQL Server.

## Qué hace

- **Ejecuta** consultas `.sql` o scripts completos (DDL, DML y bloques separados en sentencias, entendiendo la
  sintaxis de cada motor: `/` de SQL*Plus, `$$` de PostgreSQL, `DELIMITER` de MySQL, `GO` de SQL Server, triggers de SQLite).
  Exporta el resultado a CSV en lotes, sin cargarlo entero en memoria.
- **Mide** cada ejecución: duración, filas, métricas de la sesión, plan de ejecución (real cuando el motor lo
  permite), entorno (versión y configuración) y la estructura de las tablas usadas (columnas, PK/UNIQUE/FK,
  índices, estadísticas). Ver [Motores](#motores).
- **Huella del resultado**: un hash de las filas que no depende de su orden, más un hash por columna y el
  conteo de nulos. Con ella se sabe si dos ejecuciones devolvieron exactamente lo mismo **sin compartir los
  datos**, y se genera un informe que dice cuántas filas y qué columnas cambiaron.
- **Optimiza con Claude Code** en modo no interactivo. Le entrega un paquete con todo lo medido y unas reglas de
  equivalencia escritas para cada motor (NULLs, duplicados, `DISTINCT`, joins 1:N, fechas, collation, empates en
  `LIMIT`/`TOP`, consistencia de lectura…). Luego **ejecuta la propuesta y la valida**:
  - si la query solo lee, compara las salidas en la misma foto de los datos (transacción de solo lectura);
  - si el script modifica datos, compara los CSV como multiconjuntos, fila por fila;
  - y muestra antes → después (duración y lecturas). Si no es equivalente, se puede pedir otra vuelta, y el
    agente aprende de lo medido en las vueltas anteriores.
  - si el script crea tablas (o índices, secuencias, vistas, `SELECT ... INTO`), renombra las de la ejecución original a `_ANT` para que la optimizada pueda
    crearlas con el mismo nombre, compara tabla por tabla y después deja elegir: **usar la optimizada** (solo
    si dio el mismo resultado; se borran las `_ANT`) o **dejar la original** (todo vuelve como estaba).
- **Sube a GitHub** con la cuenta de cada persona (GitHub CLI):
  - **evidencia** (informes, planes, métricas, optimizaciones) a un repositorio propio, con un `.gitignore`
    que bloquea los datos;
  - **queries** a un repositorio del equipo, respetando sus reglas: archivo byte a byte (misma codificación y
    fin de línea), `manifest` con SHA-256, entrada en `CHANGELOG.md` y Pull Request en la rama principal.
  - Antes de publicar muestra una **vista previa del cambio** y se detiene si algo se ve raro (por ejemplo,
    si cambia casi todo el archivo) o si se fuera a colar un archivo que no corresponde.
- **Ordena el trabajo**: historial de ejecuciones, archivar consultas que no se van a volver a usar, revisar la
  evidencia pendiente de subir y limpiar ejecuciones viejas (a la Papelera, con vista previa).

## Cómo funciona

```
 interfaz (HTML/CSS/JS)  ⇄  servidor HTTP local (Python)  ⇄  motores.py  ⇄  Oracle · PostgreSQL · MySQL/MariaDB
                                                                            · SQL Server · SQLite
        pywebview                    │
                                     ├─ Claude Code (claude -p, sin herramientas) → propuesta optimizada
                                     └─ git + GitHub CLI → evidencia / queries
```

- La interfaz es una página propia servida por un `ThreadingHTTPServer` local y mostrada en una ventana de
  pywebview. El servidor solo acepta su propio host y los trabajos largos corren en hilos.
- Las credenciales **no se guardan**: cada persona las escribe al entrar y se olvidan al cerrar (SQLite y SQL Server
  con autenticación de Windows no las piden).
- Los datos (CSV y archivos con filas) nunca se suben si no se pide, y solo a un repositorio **privado** cuyo
  `.gitignore` lo permita. Hay un control final que aborta el commit si se preparó un archivo con datos.
- Para instalarla en Windows hay una **versión portátil**: copia el Python oficial (firmado, así Smart App
  Control no la bloquea), las librerías y la app en una carpeta con un `.bat` y un acceso directo. `instalar.ps1`
  la descarga del último Release, verifica su SHA-256 y la instala o actualiza sin pedir administrador.

## Motores

Cada motor tiene su adaptador en `motores.py`. Todos validan igual: las dos queries en la misma foto de los datos y
comparación fila a fila como multiconjunto (contando duplicados), en ambos sentidos.

| Motor | Driver | Plan | Métricas de la sesión | Misma foto para validar |
|---|---|---|---|---|
| Oracle | `oracledb` (modo thin) | real con `DBMS_XPLAN` (`ALLSTATS LAST`) | `V$MYSTAT`: lecturas lógicas y físicas, CPU | `SET TRANSACTION READ ONLY` |
| PostgreSQL | `psycopg` 3 | real con `EXPLAIN (ANALYZE, BUFFERS)` en una 2ª ejecución | bloques leídos (memoria / disco) | `REPEATABLE READ READ ONLY` |
| MySQL / MariaDB | `PyMySQL` | real con `EXPLAIN ANALYZE` (MySQL 8.0.18+) o `ANALYZE FORMAT=JSON` (MariaDB) | `SHOW SESSION STATUS`: filas leídas, tablas temporales en disco | `CONSISTENT SNAPSHOT, READ ONLY` |
| SQL Server | `pyodbc` + ODBC Driver 17/18 | real con `SET STATISTICS XML` en la misma ejecución, con índices sugeridos | `sys.dm_exec_sessions`: lecturas lógicas y físicas, CPU | `SNAPSHOT` (si la base lo permite; si no, lo avisa) |
| SQLite | `sqlite3` (incluido en Python) | `EXPLAIN QUERY PLAN` | pasos de la máquina virtual | transacción de lectura |

- **Renombrar a `_ANT`** usa lo propio de cada motor: `ALTER ... RENAME` (Oracle, PostgreSQL —con sufijo `_ant` para
  no necesitar comillas—, SQLite), `RENAME TABLE` (MySQL), `sp_rename` (SQL Server). Lo que el motor no deja renombrar
  y chocaría con la optimizada (FK y CHECK en MySQL, índices y triggers en SQLite) se quita de la copia `_ANT`
  guardando su definición, y se vuelve a crear si se restaura la original. Solo Oracle tiene papelera: en los demás
  motores, confirmar borra la `_ANT` definitivamente (la herramienta lo dice antes de hacerlo).
- Los drivers se importan solo al conectarse: si falta uno, el error dice cómo instalarlo.

## Tecnologías

Python 3.14 · python-oracledb · psycopg 3 · PyMySQL · pyodbc · sqlite3 · pywebview · HTML/CSS/JavaScript sin
frameworks · SQL de Oracle, PostgreSQL, MySQL/MariaDB, SQL Server y SQLite · Claude Code (modo headless) · Git y
GitHub CLI · Pillow

## Usarla desde el código

Para desarrollar o probar cambios (para usarla basta con [Instalar](#instalar-windows)).

**Requisitos:** Windows 10 u 11, Python 3.14, acceso a una base Oracle, PostgreSQL, MySQL/MariaDB o SQL Server
(o un archivo SQLite). Para SQL Server, el «ODBC Driver 18 for SQL Server» de Microsoft. Opcionales: [Claude Code](https://claude.com/claude-code)
para optimizar y [GitHub CLI](https://cli.github.com) para subir a GitHub.

```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py
```

1. En **ajustes**, elige el motor y escribe los datos del servidor (host, puerto y base; en Oracle, el *service
   name* o SID; en SQLite, la ruta del archivo). Se guardan en `config.ini`, una sección por motor; el usuario y la
   contraseña no.
2. Pon tus `.sql` en la carpeta `consultas` (o arrástralos a la ventana), elige y presiona **ejecutar**.
   Los resultados quedan en `salidas/<consulta>/<fecha_hora>/`.
3. Si Claude Code está instalado, aparece **optimizar** en cada resultado.
4. En la pestaña **github**, inicia sesión y conecta un repositorio de evidencia (y, si quieres, el de
   queries de tu equipo).

**Publicar una versión:** `.venv\Scripts\python build\armar_portable.py --version vX.Y.Z` deja
`dist\Optimizador.zip` y `dist\Optimizador.zip.sha256`. Esos dos archivos se suben a un Release con ese tag y desde ahí
los toma `instalar.ps1`:

```
gh release create vX.Y.Z dist\Optimizador.zip dist\Optimizador.zip.sha256 --title "Optimizador vX.Y.Z" --notes "..."
```

## Estructura

```
app.py              servidor local, ventana y API para la interfaz
ejecutar_query.py   ejecución de queries y scripts, CSV, huella e informes (común a todos los motores)
motores.py          un adaptador por motor: conexión, sintaxis, plan, métricas, estructura, validación y _ANT
optimizador.py      paquete para Claude Code, propuesta, ejecución y validación de equivalencia
repositorio.py      GitHub: evidencia, publicar queries (byte a byte, manifest, changelog, PR) y protección de datos
limpieza.py         limpiar ejecuciones viejas (a la Papelera)
respaldo.py         scripts que crean tablas: renombrar a _ANT, comparar, confirmar o restaurar
optimizador/        instrucciones del agente y reglas de equivalencia de cada motor
ui/                 interfaz (index.html) y su letra
build/              versión portátil e ícono
instalar.ps1        instalar, actualizar o desinstalar en Windows desde los Releases
```

## Créditos

- Letra del título: [Chewy](https://fonts.google.com/specimen/Chewy), de Sideshow (licencia Apache 2.0).
- Hecha por [Valentina Guzmán Elgueta](https://github.com/vaguzzel), con la ayuda de Claude Code.

## Licencia

[MIT](LICENSE): puedes usarla, modificarla y compartirla libremente, manteniendo el aviso de autoría.

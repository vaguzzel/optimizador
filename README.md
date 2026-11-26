# Optimizador ✧ ejecutar · guardar · optimizar

App de escritorio para **ejecutar, medir y optimizar consultas SQL de Oracle sin cambiar su resultado**.
Ejecuta queries y scripts completos, guarda la evidencia de cada ejecución (plan real, métricas, huella del
resultado), le pide a **Claude Code** una versión más rápida y **comprueba automáticamente** que la versión
optimizada devuelva exactamente las mismas filas antes de proponerla. La evidencia se puede subir a GitHub
**sin que los datos salgan del PC**.

![Pantalla principal](docs/ejecutar.png)

> Proyecto personal de [Valentina Guzmán Elgueta](https://github.com/vaguzzel). Nació para apoyar la
> optimización de queries de una migración de datos con tablas de cientos de millones de filas; esta es una
> versión genérica, sin datos ni configuración de ninguna empresa.

## Qué hace

- **Ejecuta** consultas `.sql` o scripts completos (DDL, DML y PL/SQL separados en sentencias) en Oracle.
  Exporta el resultado a CSV en lotes, sin cargarlo entero en memoria.
- **Mide** cada ejecución: duración, lecturas lógicas y físicas, filas, plan de ejecución real
  (`DBMS_XPLAN`), entorno (versión, NLS) y la estructura de las tablas usadas (columnas, PK/UNIQUE/FK, índices,
  estadísticas).
- **Huella del resultado**: un hash de las filas que no depende de su orden, más un hash por columna y el
  conteo de nulos. Con ella se sabe si dos ejecuciones devolvieron exactamente lo mismo **sin compartir los
  datos**, y se genera un informe que dice cuántas filas y qué columnas cambiaron.
- **Optimiza con Claude Code** en modo no interactivo. Le entrega un paquete con todo lo medido y unas reglas de
  equivalencia escritas para Oracle (NULLs, duplicados, `DISTINCT`, joins 1:N, `ROWNUM`, consistencia de
  lectura…). Luego **ejecuta la propuesta y la valida**:
  - si la query solo lee, compara las salidas dentro de una transacción `READ ONLY` (misma foto de los datos);
  - si el script modifica datos, compara los CSV como multiconjuntos, fila por fila;
  - y muestra antes → después (duración y lecturas). Si no es equivalente, se puede pedir otra vuelta, y el
    agente aprende de lo medido en las vueltas anteriores.
  - si el script crea tablas, renombra las de la ejecución original a `_ANT` para que la optimizada pueda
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
 interfaz (HTML/CSS/JS)  ⇄  servidor HTTP local (Python)  ⇄  Oracle (python-oracledb, modo thin)
        pywebview                    │
                                     ├─ Claude Code (claude -p, sin herramientas) → propuesta optimizada
                                     └─ git + GitHub CLI → evidencia / queries
```

- La interfaz es una página propia servida por un `ThreadingHTTPServer` local y mostrada en una ventana de
  pywebview. El servidor solo acepta su propio host y los trabajos largos corren en hilos.
- Las credenciales de Oracle **no se guardan**: cada persona las escribe al entrar y se olvidan al cerrar.
- Los datos (CSV y archivos con filas) nunca se suben si no se pide, y solo a un repositorio **privado** cuyo
  `.gitignore` lo permita. Hay un control final que aborta el commit si se preparó un archivo con datos.
- Para compartirla en Windows hay una **versión portátil**: copia el Python oficial (firmado, así Smart App
  Control no la bloquea), las librerías y la app en una carpeta con un `.bat` y un acceso directo.

## Tecnologías

Python 3.14 · python-oracledb · pywebview · HTML/CSS/JavaScript sin frameworks · Oracle SQL y PL/SQL
(`DBMS_XPLAN`, `V$SESSTAT`, `DBMS_OUTPUT`) · Claude Code (modo headless) · Git y GitHub CLI · Pillow

## Usarla

**Requisitos:** Windows 10 u 11, Python 3.14, acceso a una base Oracle. Opcionales: [Claude Code](https://claude.com/claude-code)
para optimizar y [GitHub CLI](https://cli.github.com) para subir a GitHub.

```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py
```

1. En **ajustes**, escribe el host, el puerto y el *service name* (o SID) de tu base. Se guardan en
   `config.ini`; el usuario y la contraseña no.
2. Pon tus `.sql` en la carpeta `consultas` (o arrástralos a la ventana), elige y presiona **ejecutar**.
   Los resultados quedan en `salidas/<consulta>/<fecha_hora>/`.
3. Si Claude Code está instalado, aparece **optimizar** en cada resultado.
4. En la pestaña **github**, inicia sesión y conecta un repositorio de evidencia (y, si quieres, el de
   queries de tu equipo).

**Versión portátil para compartir:** `.venv\Scripts\python build\armar_portable.py` deja
`dist\ConsultasOracle.zip`, lista para descomprimir y usar en otro PC sin instalar nada.

## Estructura

```
app.py              servidor local, ventana y API para la interfaz
ejecutar_query.py   conexión, ejecución de queries y scripts, métricas, plan, huella e informes
optimizador.py      paquete para Claude Code, propuesta, ejecución y validación de equivalencia
repositorio.py      GitHub: evidencia, publicar queries (byte a byte, manifest, changelog, PR) y protección de datos
limpieza.py         limpiar ejecuciones viejas (a la Papelera)
respaldo.py         scripts que crean tablas: renombrar a _ANT, comparar, confirmar o restaurar
optimizador/        instrucciones del agente y reglas de equivalencia de Oracle
ui/                 interfaz (index.html) y su letra
build/              versión portátil e ícono
```

## Créditos

- Letra del título: [Chewy](https://fonts.google.com/specimen/Chewy), de Sideshow (licencia Apache 2.0).
- Hecha por [Valentina Guzmán Elgueta](https://github.com/vaguzzel), con la ayuda de Claude Code.

## Licencia

[MIT](LICENSE): puedes usarla, modificarla y compartirla libremente, manteniendo el aviso de autoría.

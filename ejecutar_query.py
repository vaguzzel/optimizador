"""
Núcleo: ejecuta consultas (Oracle, PostgreSQL, MySQL/MariaDB, SQL Server o SQLite: ver motores.py) y deja,
por cada ejecución, una carpeta con:

    query.sql            la consulta tal como se ejecutó
    resultado.csv        los datos
    plan_ejecucion.txt   plan de ejecución (real con estadísticas si hay permisos; si no, estimado)
    estadisticas.json    todas las métricas en formato máquina (para comparar ejecuciones)
    resumen.txt          resumen legible de la ejecución
    ejecucion.log        log paso a paso (con el error completo si algo falla)

Además agrega una fila a salidas/historial_ejecuciones.csv y, si está configurado,
sube la carpeta a GitHub (sin los CSV: tienen datos de personas). Ver repositorio.py.

Ejecuta SELECT (con csv, plan y estadísticas) y también DELETE/TRUNCATE/UPDATE/INSERT/DDL/PL-SQL
(con commit al terminar bien cada sentencia).

Interfaz gráfica: acceso directo "Consultas Oracle" (app.py). Usuario y contraseña se piden al entrar y no se guardan.
Línea de comandos:
    python ejecutar_query.py consultas\\mi_query.sql [otra.sql ...]
    python ejecutar_query.py --probar-conexion
"""
from __future__ import annotations

import argparse
import configparser
import csv
import datetime as dt
import decimal
import getpass
import hashlib
import json
import logging
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import motores as mt

if getattr(sys, "frozen", False):          # ejecutándose como .exe (PyInstaller)
    BASE = Path(sys.executable).resolve().parent
    RECURSOS = Path(getattr(sys, "_MEIPASS", BASE))
else:
    BASE = Path(__file__).resolve().parent
    RECURSOS = BASE
# Versión portátil: el código vive en <carpeta>\_app y lo del usuario (config.ini, consultas, salidas)
# queda a la vista en <carpeta>. En la versión normal todo está en la misma carpeta.
PORTATIL = BASE.name.lower() == "_app"
DATOS = BASE.parent if PORTATIL else BASE
CONFIG = DATOS / "config.ini"
SEP_HISTORIAL = ";"   # fijo, para que el historial no se rompa si cambias el separador del CSV

# Estadísticas de sesión (v$mystat) que se miden antes/después de la consulta.
STATS_SESION = [
    "session logical reads",
    "consistent gets",
    "db block gets",
    "physical reads",
    "physical read bytes",
    "CPU used by this session",
    "DB time",
    "parse count (hard)",
    "sorts (memory)",
    "sorts (disk)",
    "table scan rows gotten",
    "table scans (long tables)",
    "SQL*Net roundtrips to/from client",
    "bytes sent via SQL*Net to client",
    "redo size",
]

log = logging.getLogger("oracle")
CANCELAR = threading.Event()   # la interfaz lo activa para detener la ejecución en curso


class ErrorConfig(Exception):
    pass


class ErrorConexion(Exception):
    pass


class NecesitaClave(Exception):
    pass


# --------------------------------------------------------------------------- config

def leer_config() -> configparser.ConfigParser:
    if not CONFIG.exists():
        raise ErrorConfig(f"No encuentro {CONFIG}.")
    cp = configparser.ConfigParser(interpolation=None)
    # acepta si/sí/no además de yes/no/true/false (configparser solo trae los en inglés)
    cp.BOOLEAN_STATES = {**configparser.ConfigParser.BOOLEAN_STATES, "si": True, "sí": True, "s": True, "n": False}
    cp.read(CONFIG, encoding="utf-8")
    for s in ("conexion", "oracle", "postgresql", "mysql", "sqlserver", "sqlite", "salida", "estadisticas", "github",
              "optimizador"):
        if not cp.has_section(s):
            cp.add_section(s)
    return cp


def faltantes_oracle(o) -> list[str]:
    faltan = []
    if not o.get("dsn", "").strip():
        faltan += [k for k in ("host",) if not o.get(k, "").strip()]
        if not (o.get("service_name", "").strip() or o.get("sid", "").strip()):
            faltan.append("service_name o sid")
    return faltan


def faltantes_config(cp) -> list[str]:
    m = mt.de_config(cp)
    return m.faltantes(cp[m.clave])


def motor_de(con) -> "mt.Motor":
    """Motor de una conexión (las conexiones de prueba sin motor se tratan como Oracle)."""
    return getattr(con, "motor", None) or mt.ORACLE


def cargar_config() -> configparser.ConfigParser:
    cp = leer_config()
    faltan = faltantes_config(cp)
    if faltan:
        raise ErrorConfig(f"Falta completar la configuración: {', '.join(faltan)}")
    return cp


def actualizar_config(cambios: dict[str, dict[str, str]]):
    """Cambia valores en config.ini conservando los comentarios."""
    lineas = CONFIG.read_text(encoding="utf-8").splitlines()
    pendientes = {s: dict(v) for s, v in cambios.items()}
    seccion, cabeceras = None, {}
    for i, ln in enumerate(lineas):
        m = re.match(r"^\s*\[(.+?)\]\s*$", ln)
        if m:
            seccion = m.group(1)
            cabeceras[seccion] = i
            continue
        m = re.match(r"^\s*([A-Za-z_]+)\s*=", ln)
        if m and seccion in pendientes and m.group(1) in pendientes[seccion]:
            valor = str(pendientes[seccion].pop(m.group(1))).replace("\n", " ").strip()
            lineas[i] = f"{m.group(1)} = {valor}".rstrip()
    for s, resto in pendientes.items():
        if not resto:
            continue
        nuevas = [f"{k} = {str(v).replace(chr(10), ' ').strip()}".rstrip() for k, v in resto.items()]
        if s in cabeceras:
            pos = cabeceras[s] + 1
            lineas[pos:pos] = nuevas
            cabeceras = {k: (p + len(nuevas) if p >= pos else p) for k, p in cabeceras.items()}
        else:
            lineas += ["", f"[{s}]"] + nuevas
    CONFIG.write_text("\n".join(lineas) + "\n", encoding="utf-8", newline="\n")


def carpeta_salidas(cfg) -> Path:
    return DATOS / cfg.get("salida", "carpeta", fallback="salidas").strip()


# --------------------------------------------------------------------------- conexión

def armar_dsn(o) -> str:
    import oracledb
    if o.get("dsn", "").strip():
        return o.get("dsn").strip()
    host, puerto = o.get("host").strip(), int(o.get("puerto", "1521").strip() or 1521)
    if o.get("service_name", "").strip():
        return oracledb.makedsn(host, puerto, service_name=o.get("service_name").strip())
    return oracledb.makedsn(host, puerto, sid=o.get("sid").strip())


# Usuario y contraseña de quien está usando la herramienta: SOLO en memoria mientras está abierta.
# Nunca se escriben en archivos ni en el Administrador de credenciales; al cerrar se pierden.
SESION = {"usuario": None, "clave": None, "motor": None}


def cerrar_sesion():
    SESION["usuario"] = SESION["clave"] = SESION["motor"] = None


def sesion_activa(cfg) -> bool:
    """¿Se puede conectar sin pedir nada? (ya ingresó con este motor, o el motor no usa contraseña)."""
    m = mt.de_config(cfg)
    if not m.necesita_clave(cfg[m.clave]):
        return True
    return bool(SESION["usuario"] and SESION["clave"] and SESION["motor"] == m.clave)


def conectar(cfg, usuario: str | None = None, clave: str | None = None):
    """Conecta al motor elegido en ajustes con el usuario/clave entregados o, si no, con los de la sesión actual
    (en memoria). Si se entregan y la conexión funciona, quedan como sesión actual hasta cerrar la herramienta.
    SQLite y SQL Server con autenticación de Windows no piden usuario ni contraseña."""
    m = mt.de_config(cfg)
    o = cfg[m.clave]
    pide = m.necesita_clave(o)
    nueva = bool(usuario and clave)
    if not nueva:
        if pide:
            if SESION["motor"] != m.clave or not (SESION["usuario"] and SESION["clave"]):
                raise NecesitaClave()
            usuario, clave = SESION["usuario"], SESION["clave"]
        else:
            clave = None
    usuario = (usuario or "").strip()
    con = m.conectar(o, usuario, clave)
    if nueva and pide:
        SESION.update(usuario=usuario, clave=clave, motor=m.clave)
    return con


def probar(con) -> dict:
    m = motor_de(con)
    r = m.probar(con)
    r["motor"] = m.nombre
    return r


def probar_conexion(con) -> dict:
    cur = con.cursor()
    cur.execute("select sys_context('USERENV','DB_NAME'), sys_context('USERENV','SESSION_USER'), "
                "sys_context('USERENV','SERVER_HOST') from dual")
    bd, usr, host = cur.fetchone()
    pruebas = {
        "v$mystat (estadísticas de sesión)": "select count(*) from v$mystat where rownum = 1",
        "v$session (identificar la consulta)": "select count(*) from v$session where rownum = 1",
        "v$sql (métricas de la consulta)": "select count(*) from v$sql where rownum = 1",
        "v$sql_plan_statistics_all (plan real)": "select count(*) from v$sql_plan_statistics_all where rownum = 1",
        "plan_table (plan estimado)": "select count(*) from plan_table where rownum = 1",
    }
    permisos = []
    for nombre, q in pruebas.items():
        try:
            cur.execute(q)
            cur.fetchall()
            permisos.append({"nombre": nombre, "ok": True, "detalle": ""})
        except Exception as e:
            permisos.append({"nombre": nombre, "ok": False, "detalle": str(e).splitlines()[0]})
    return {"bd": bd, "usuario": usr, "servidor": host, "version": con.version, "permisos": permisos}


# --------------------------------------------------------------------------- SQL

def carpeta_nueva(c: Path) -> Path:
    """La carpeta de una ejecución nunca pisa otra (dos ejecuciones en el mismo segundo): agrega _2, _3..."""
    k, d = 2, c
    while d.exists():
        d, k = c.with_name(f"{c.name}_{k}"), k + 1
    return d


def leer_sql(ruta: Path) -> str:
    """Lee un .sql en UTF-8 (con o sin BOM) o, si no lo es, en la codificación de Windows (cp1252)."""
    b = Path(ruta).read_bytes()
    try:
        t = b.decode("utf-8-sig")
    except UnicodeDecodeError:
        t = b.decode("cp1252", errors="replace")
    # fin de línea de Windows o de Linux: se ejecuta igual. "\r\r\n" (archivo guardado dos veces en modo texto) es UN salto.
    return t.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")


def _sin_literales_ni_comentarios(sql: str) -> str:
    return re.sub(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S)


def preparar_sql(texto: str) -> str:
    sql = texto.strip()
    sql = re.sub(r"\n\s*/\s*$", "", sql).strip()   # "/" final estilo SQL*Plus
    sql = re.sub(r";\s*$", "", sql).strip()        # ";" final
    limpio = _sin_literales_ni_comentarios(sql).strip()
    if not limpio:
        raise ValueError("No hay ninguna sentencia para ejecutar (el archivo está vacío o solo tiene comentarios).")
    if ";" in limpio:
        raise ValueError("Hay más de una sentencia en esta consulta (un ';' en medio).")
    if not re.match(r"(?is)^\s*(select|with)\b", limpio):
        raise ValueError("Se esperaba una consulta SELECT / WITH.")
    return sql


_ESPACIOS = re.compile(r"\s*")
_BARRA = re.compile(r"^[ \t]*/[ \t]*$", re.M)
_BARRA_AQUI = re.compile(r"/[ \t]*(\r?\n|$)")
_PLSQL = re.compile(r"(?is)(begin|declare)\b|create\s+(or\s+replace\s+)?((no)?editionable\s+)?"
                    r"(procedure|function|package|trigger|type|library)\b")
_EXEC = re.compile(r"(?i)exec(ute)?\s+")
# comandos de SQL*Plus y similares que no son SQL: se omiten (van hasta el fin de la línea)
_SQLPLUS = re.compile(r"(?i)(set(?!\s+(transaction|role|constraints?)\b)|prompt|spool|whenever|define|undefine|"
                      r"col|column|ttitle|btitle|break|clear|show|rem|remark|pause|accept|timing|host|exit|quit|"
                      r"conn|connect|disconnect|desc|describe|var|variable|print)\b|@")
DML = {"INSERT", "UPDATE", "DELETE", "MERGE"}


def _fin_sentencia(texto: str, i: int) -> tuple[int, int]:
    """Desde `i`, busca dónde termina una sentencia SQL: ';' o una línea con solo '/' (fuera de textos
    y comentarios). Devuelve (fin, donde_sigue)."""
    n = len(texto)
    inicio_linea = False
    while i < n:
        c = texto[i]
        if c == "-" and texto.startswith("--", i):
            j = texto.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and texto.startswith("/*", i):
            j = texto.find("*/", i + 2)
            i = n if j < 0 else j + 2
            inicio_linea = False
            continue
        if (c in "qQnN" and re.match(r"(?i)n?q'", texto[i:i + 3])
                and (i == 0 or not (texto[i - 1].isalnum() or texto[i - 1] in "_$#"))):
            k = texto.index("'", i) + 1
            if k < n:
                cierre = {"[": "]", "(": ")", "{": "}", "<": ">"}.get(texto[k], texto[k])
                j = texto.find(cierre + "'", k + 1)
                i = n if j < 0 else j + 2
                inicio_linea = False
                continue
        if c == "'":
            j = i + 1
            while j < n:
                if texto[j] == "'":
                    if j + 1 < n and texto[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            i, inicio_linea = j + 1, False
            continue
        if c == '"':
            j = texto.find('"', i + 1)
            i, inicio_linea = (n if j < 0 else j + 1), False
            continue
        if c == ";":
            return i, i + 1
        if c == "/" and inicio_linea:
            m = _BARRA_AQUI.match(texto, i)
            if m:
                return i, m.end()
        if c == "\n":
            inicio_linea = True
        elif not c.isspace():
            inicio_linea = False
        i += 1
    return n, n


def dividir_sentencias(texto: str, omitidas: list | None = None) -> list[tuple[str, str]]:
    """Separa un archivo en sentencias, como un cliente SQL:
    - SQL normal termina en ';' o en una línea con solo '/'.
    - Bloques BEGIN/DECLARE y CREATE PROCEDURE/FUNCTION/PACKAGE/TRIGGER terminan en una línea con '/'.
    - EXEC proc(...) se convierte en BEGIN proc(...); END;
    - Comandos de SQL*Plus (SET, PROMPT, SPOOL...) se omiten y se anotan en `omitidas`.
    Devuelve [(etiqueta, sql)]: la etiqueta sale de un comentario tipo "-- Q1 -----" justo antes
    de la sentencia (si no hay: parte_1, parte_2...)."""
    n, pos = len(texto), 0
    partes, usadas, comentarios = [], set(), []
    while pos < n:
        pos = _ESPACIOS.match(texto, pos).end()
        if pos >= n:
            break
        if texto.startswith("--", pos):
            j = texto.find("\n", pos)
            j = n if j < 0 else j
            comentarios.append(texto[pos:j])
            pos = j
            continue
        if texto.startswith("/*", pos):
            j = texto.find("*/", pos + 2)
            j = n if j < 0 else j + 2
            comentarios.append(texto[pos:j])
            pos = j
            continue
        fin_linea = texto.find("\n", pos)
        fin_linea = n if fin_linea < 0 else fin_linea
        linea = texto[pos:fin_linea].strip()
        if linea == "/":
            pos = fin_linea
            continue
        if _SQLPLUS.match(texto, pos):
            if omitidas is not None:
                omitidas.append(linea)
            pos = fin_linea
            continue
        m = _EXEC.match(texto, pos)
        if m:
            cuerpo = texto[m.end():fin_linea].strip().rstrip(";").strip()
            sql, pos = f"BEGIN {cuerpo}; END;", fin_linea
        elif _PLSQL.match(texto, pos):
            b = _BARRA.search(texto, pos)
            sql, pos = (texto[pos:b.start()].strip(), b.end()) if b else (texto[pos:].strip(), n)
        else:
            fin, sigue = _fin_sentencia(texto, pos)
            sql, pos = texto[pos:fin].strip(), sigue
        if not sql:
            continue
        etiqueta = None
        for com in comentarios:
            mm = re.match(r"^--\s*([A-Za-z0-9][\w.\-]{0,30}?)\s*[-=_]{3,}\s*$", com.strip())
            if mm:
                etiqueta = mm.group(1)
        comentarios = []
        etiqueta = re.sub(r"[^\w.\-]", "_", etiqueta or f"parte_{len(partes) + 1}")
        base, k = etiqueta, 2
        while etiqueta.lower() in usadas:
            etiqueta, k = f"{base}_{k}", k + 1
        usadas.add(etiqueta.lower())
        partes.append((etiqueta, sql))
    return partes


def tipo_sentencia(sql: str) -> str:
    """SELECT, INSERT, UPDATE, DELETE, MERGE, TRUNCATE, CREATE, PL/SQL..."""
    m = re.match(r"\s*([A-Za-z]+)", _sin_literales_ni_comentarios(sql))
    p = m.group(1).upper() if m else ""
    if p in ("SELECT", "WITH"):
        return "SELECT"
    if p in ("BEGIN", "DECLARE"):
        return "PL/SQL"
    return p or "?"


def es_consulta(sql: str) -> bool:
    return tipo_sentencia(sql) == "SELECT"


def calcular_sql_id(sql: str) -> str:
    """sql_id tal como lo calcula Oracle (MD5 del texto + NUL), útil para buscar la consulta en v$sql / AWR."""
    h = hashlib.md5(sql.encode("utf-8") + b"\x00").digest()
    msb, lsb = struct.unpack("<II", h[8:16])
    n = (msb << 32) | lsb
    alfabeto = "0123456789abcdfghjkmnpqrstuvwxyz"
    return "".join(alfabeto[(n >> (5 * i)) & 31] for i in reversed(range(13)))


# --------------------------------------------------------------------------- métricas

def snapshot_sesion(cur) -> dict | None:
    try:
        binds = ",".join(f":{i + 1}" for i in range(len(STATS_SESION)))
        cur.execute(
            f"select n.name, m.value from v$mystat m join v$statname n on n.statistic# = m.statistic# "
            f"where n.name in ({binds})", STATS_SESION)
        return {nombre: int(valor) for nombre, valor in cur.fetchall()}
    except Exception as e:  # sin permisos sobre v$mystat
        log.warning("No se pudieron leer estadísticas de sesión (v$mystat): %s", str(e).splitlines()[0])
        return None


def obtener_cursor_ejecutado(cur, sql_id_calc: str) -> tuple[str, int | None]:
    try:
        cur.execute("select prev_sql_id, prev_child_number from v$session "
                    "where sid = sys_context('USERENV','SID')")
        sid, child = cur.fetchone()
        if sid:
            return sid, child
    except Exception as e:
        log.warning("Sin acceso a v$session (%s); uso sql_id calculado.", str(e).splitlines()[0])
    return sql_id_calc, None


def stats_v_sql(cur, sql_id: str, child: int | None) -> dict | None:
    try:
        cur.execute(
            "select child_number, plan_hash_value, executions, elapsed_time, cpu_time, buffer_gets, "
            "disk_reads, rows_processed, fetches, optimizer_cost, optimizer_mode, "
            "to_char(last_active_time,'YYYY-MM-DD HH24:MI:SS') from ("
            "  select * from v$sql where sql_id = :sid and (:child is null or child_number = :child) "
            "  order by last_active_time desc) where rownum = 1", {"sid": sql_id, "child": child})
        fila = cur.fetchone()
        if not fila:
            return None
        cols = ["child_number", "plan_hash_value", "executions", "elapsed_time_us", "cpu_time_us",
                "buffer_gets", "disk_reads", "rows_processed", "fetches", "optimizer_cost",
                "optimizer_mode", "last_active_time"]
        d = dict(zip(cols, fila))
        return {k: (int(v) if isinstance(v, decimal.Decimal) else v) for k, v in d.items()}
    except Exception as e:
        log.warning("Sin acceso a v$sql: %s", str(e).splitlines()[0])
        return None


def plan_ejecucion(cur, con, sql: str, sql_id: str, child: int | None, detallado: bool) -> tuple[str, str]:
    """Devuelve (tipo, texto). tipo = 'real', 'estimado' o 'no disponible'."""
    fmt = "ALLSTATS LAST +PEEKED_BINDS +COST +BYTES" if detallado else "TYPICAL"
    try:
        cur.execute("select plan_table_output from table(dbms_xplan.display_cursor(:1, :2, :3))",
                    [sql_id, child, fmt])
        texto = "\n".join(r[0] or "" for r in cur.fetchall())
        if texto.strip() and "no SELECT privilege" not in texto and "cannot be found" not in texto \
                and "could not be found" not in texto:
            return "real", texto
        log.warning("display_cursor no devolvió el plan real (permisos). Uso EXPLAIN PLAN (estimado).")
    except Exception as e:
        log.warning("display_cursor falló (%s). Uso EXPLAIN PLAN (estimado).", str(e).splitlines()[0])
    stmt_id = "AUTO_" + dt.datetime.now().strftime("%Y%m%d%H%M%S")
    try:
        cur.execute(f"explain plan set statement_id = '{stmt_id}' for {sql}")
        cur.execute("select plan_table_output from table(dbms_xplan.display('PLAN_TABLE', :1, 'TYPICAL'))",
                    [stmt_id])
        texto = "\n".join(r[0] or "" for r in cur.fetchall())
        cur.execute("delete from plan_table where statement_id = :1", [stmt_id])
        con.commit()
        return "estimado", texto
    except Exception as e:
        log.warning("Tampoco se pudo obtener EXPLAIN PLAN: %s", str(e).splitlines()[0])
        return "no disponible", f"No se pudo obtener el plan de ejecución: {e}"


# --------------------------------------------------------------------------- CSV

def crear_formateador(cfg):
    s = cfg["salida"]
    fmt_fecha = s.get("formato_fecha", "%Y-%m-%d %H:%M:%S")
    coma = s.getboolean("decimal_coma", fallback=False)

    def f(v):
        if v is None:
            return ""
        if isinstance(v, dt.datetime):
            return v.strftime(fmt_fecha)
        if isinstance(v, dt.date):
            return v.strftime(fmt_fecha.split(" ")[0])
        if isinstance(v, (decimal.Decimal, float)):
            t = format(v, "f") if isinstance(v, decimal.Decimal) else repr(v)
            if "." in t:
                t = t.rstrip("0").rstrip(".")
            return t.replace(".", ",") if coma else t
        if isinstance(v, (bytes, bytearray)):
            return v.hex()
        if isinstance(v, dt.timedelta):
            return str(v)
        return v
    return f


def separador(cfg) -> str:
    sep = cfg.get("salida", "separador", fallback=",").strip()
    return "\t" if sep.lower() in ("tab", "\\t") else (sep or ",")


# --------------------------------------------------------------------------- ejecución

def configurar_log_archivo(ruta: Path) -> logging.Handler:
    h = logging.FileHandler(ruta, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(h)
    return h


def tam_legible(n: int) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


def miles(n) -> str:
    return f"{n:,}".replace(",", ".")


class Cancelada(Exception):
    pass


def ejecutar_una(con, cfg, archivo: Path, detallado: bool, carpeta: Path | None = None,
                 historial: bool = True, contexto: bool = True,
                 sql_texto: str | None = None, nombre: str | None = None) -> dict:
    """Ejecuta UNA consulta. Normalmente la lee de `archivo`; si viene `sql_texto` (una de varias
    consultas del mismo archivo) usa ese texto y `nombre` como nombre de la consulta."""
    m = motor_de(con)
    inicio = dt.datetime.now()
    carpeta = carpeta or carpeta_nueva(carpeta_salidas(cfg) / archivo.stem / inicio.strftime("%Y-%m-%d_%H%M%S"))
    carpeta.mkdir(parents=True, exist_ok=True)
    handler = configurar_log_archivo(carpeta / "ejecucion.log")
    nombre = nombre or archivo.name
    res = {"consulta": nombre, "archivo_origen": str(archivo), "inicio": inicio.isoformat(timespec="seconds"),
           "estado": "ERROR", "carpeta": str(carpeta), "usuario": con.username, "motor": m.clave,
           "version_motor": con.version, "estadisticas_detalladas": detallado, "advertencias": []}
    if m.clave == "oracle":
        res["version_oracle"] = con.version
    ruta_csv = carpeta / "resultado.csv"
    cur, ctx = None, {}
    try:
        log.info("=== %s ===", nombre)
        texto = sql_texto if sql_texto is not None else leer_sql(archivo)
        (carpeta / "query.sql").write_text(texto, encoding="utf-8")
        sql = m.preparar(texto)

        ctx = m.antes_consulta(con, detallado)
        try:
            lote = int(str(cfg.get("salida", "filas_por_lote", fallback="5000")).strip() or 5000)
        except ValueError:
            lote = 5000
        lote = max(100, min(lote, 50000))
        cur = m.cursor_consulta(con, lote)
        fmt = crear_formateador(cfg)
        t0 = time.perf_counter()
        log.info("Ejecutando consulta...")
        m.ejecutar_consulta(cur, sql, ctx)
        t_exec = time.perf_counter()
        columnas = [getattr(d, "name", None) or d[0] for d in cur.description]
        res["columnas_tipo"] = [m.describir_columna(d, cur) for d in cur.description]
        log.info("Consulta abierta en %.2f s. %d columnas. Descargando filas...", t_exec - t0, len(columnas))

        filas, t_primera, prox_aviso = 0, None, 100_000
        with open(ruta_csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=separador(cfg), quoting=csv.QUOTE_MINIMAL)
            if cfg.getboolean("salida", "encabezado", fallback=True):
                w.writerow(columnas)
            while True:
                if CANCELAR.is_set():
                    raise Cancelada("Cancelada por el usuario")
                lote_filas = cur.fetchmany(lote)
                if not lote_filas:
                    break
                if t_primera is None:
                    t_primera = time.perf_counter()
                w.writerows([fmt(v) for v in fila] for fila in lote_filas)
                filas += len(lote_filas)
                if filas >= prox_aviso:
                    log.info("  %s filas descargadas (%.0f s)", miles(filas), time.perf_counter() - t0)
                    prox_aviso += 100_000
        m.tras_filas(cur, ctx)
        t_fin = time.perf_counter()
        log.info("Listo: %s filas en %.2f s", miles(filas), t_fin - t0)

        m.despues_consulta(con, cur, ctx, sql, res, detallado)
        res.update({
            "estado": "OK",
            "filas": filas,
            "columnas": columnas,
            "duracion_total_s": round(t_fin - t0, 3),
            "tiempo_hasta_primera_fila_s": round((t_primera or t_fin) - t0, 3),
            "tiempo_descarga_s": round(t_fin - (t_primera or t_fin), 3),
            "csv_bytes": ruta_csv.stat().st_size,
        })
        res.setdefault("sql_id", hashlib.md5(re.sub(r"\s+", " ", sql).strip().encode("utf-8")).hexdigest()[:13])

        if historial:
            try:
                res["comparacion_anterior"] = informe_resultado(cfg, carpeta, res)
            except Exception as e:
                log.warning("No se pudo armar el informe del resultado: %s", str(e).splitlines()[0])
        tipo_plan, plan, notas = m.plan(con, ctx, res)
        res["tipo_plan"] = tipo_plan
        if "_tablas_plan" in res:
            res["tablas_plan"] = res.pop("_tablas_plan")
        encabezado = (f"Plan de ejecución ({tipo_plan.upper()})\nConsulta: {archivo.name}\n"
                      f"Fecha: {inicio:%Y-%m-%d %H:%M:%S}\n" + (notas or "") + "=" * 100 + "\n")
        (carpeta / "plan_ejecucion.txt").write_text(encabezado + plan, encoding="utf-8")
        if contexto:
            try:
                log.info("Recolectando contexto para el optimizador (estructura de tablas, índices, configuración)...")
                escribir_paquete_optimizador(con, carpeta, sql, res, tipo_plan, encabezado + plan, cur)
            except Exception as e:
                log.warning("No se pudo armar el paquete para el optimizador: %s", str(e).splitlines()[0])
    except KeyboardInterrupt:
        res["estado"] = "CANCELADA"
        res["error"] = "Cancelada por el usuario (Ctrl+C)"
        log.error("Cancelada por el usuario.")
        m.cancelar(con)
        raise
    except Exception as e:
        if CANCELAR.is_set():
            res["estado"], res["error"] = "CANCELADA", "Cancelada por el usuario"
            log.error("Cancelada por el usuario.")
        else:
            res["error"] = str(e)
            log.error("ERROR: %s", e)
            handler.stream.write(traceback.format_exc())
        try:
            con.rollback()
        except Exception:
            pass
    finally:
        if cur is not None or ctx:
            m.cerrar_consulta(con, cur, ctx)
        res.pop("_plan_args", None)
        res["fin"] = dt.datetime.now().isoformat(timespec="seconds")
        if res["estado"] != "OK" and ruta_csv.exists():
            ruta_csv.rename(carpeta / "resultado_INCOMPLETO.csv")
        (carpeta / "estadisticas.json").write_text(json.dumps(res, indent=2, ensure_ascii=False, default=str),
                                                   encoding="utf-8")
        (carpeta / "resumen.txt").write_text(armar_resumen(res), encoding="utf-8")
        log.removeHandler(handler)
        handler.close()
        if res["estado"] != "OK":
            nueva = carpeta.with_name(carpeta.name + "_" + res["estado"])
            carpeta.rename(nueva)
            res["carpeta"] = str(nueva)
        if historial:
            agregar_historial(cfg, res)
    return res


# --------------------------------------------------------------------------- contexto para el optimizador

TIPOS_LOB = {"DB_TYPE_CLOB", "DB_TYPE_NCLOB", "DB_TYPE_BLOB", "DB_TYPE_BFILE", "DB_TYPE_LONG", "DB_TYPE_LONG_RAW",
             "DB_TYPE_JSON", "DB_TYPE_XMLTYPE", "DB_TYPE_OBJECT", "DB_TYPE_LONG_NVARCHAR"}


def describir_columna(d) -> dict:
    return {"nombre": d.name, "tipo": getattr(d.type_code, "name", str(d.type_code)), "largo": d.internal_size,
            "precision": d.precision, "escala": d.scale, "nulos": d.null_ok}


def _consulta_segura(cur, sql, binds=None) -> list:
    try:
        cur.execute(sql, binds or {})
        return cur.fetchall()
    except Exception as e:
        log.warning("  (sin acceso: %s)", str(e).splitlines()[0])
        return []


def objetos_de_la_query(cur, con, sql: str, sql_id: str, child) -> list[tuple[str, str]]:
    """Tablas (owner, nombre) que usa la query, sacadas del plan."""
    filas = _consulta_segura(
        cur, "select distinct object_owner, object_name, object_type from v$sql_plan "
             "where sql_id = :s and (:c is null or child_number = :c) and object_name is not null "
             "and object_owner is not null", {"s": sql_id, "c": child})
    if not filas:
        stmt_id = "CTX_" + dt.datetime.now().strftime("%H%M%S%f")[:20]
        try:
            cur.execute(f"explain plan set statement_id = '{stmt_id}' for {sql}")
            filas = _consulta_segura(cur, "select distinct object_owner, object_name, object_type from plan_table "
                                          "where statement_id = :s and object_name is not null", {"s": stmt_id})
            cur.execute("delete from plan_table where statement_id = :s", {"s": stmt_id})
            con.commit()
        except Exception as e:
            log.warning("  (no se pudo leer el plan para identificar tablas: %s)", str(e).splitlines()[0])
    return _resolver_objetos(cur, filas)[:20]


def _resolver_objetos(cur, filas) -> list[tuple[str, str]]:
    """(owner, objeto, tipo) del plan -> tablas (owner, tabla); los índices se traducen a su tabla."""
    tablas: list[tuple[str, str]] = []
    for owner, nombre, tipo in filas:
        tipo = (tipo or "").upper()
        if "INDEX" in tipo:
            r = _consulta_segura(cur, "select table_owner, table_name from all_indexes where owner = :o and index_name = :n",
                                 {"o": owner, "n": nombre})
            par = r[0] if r else None
        elif tipo.startswith("TABLE") or "MAT" in tipo or tipo == "":
            par = (owner, nombre)
        else:
            par = None
        if par and par not in tablas:
            tablas.append(par)
    return tablas


_NOMBRE_OBJ = re.compile(r'(?i)\b(?:from|join|into|update|table|using)\s+("?[\w$#]+"?(?:\s*\.\s*"?[\w$#]+"?)?)')


def tablas_de_sentencia(cur, con, sql: str) -> list[tuple[str, str]]:
    """Tablas que toca una sentencia que no es SELECT (DML con EXPLAIN PLAN, el resto por nombre)."""
    tablas: list[tuple[str, str]] = []
    if tipo_sentencia(sql) in DML:
        stmt_id = "CTX_" + dt.datetime.now().strftime("%H%M%S%f")[:20]
        try:
            cur.execute(f"explain plan set statement_id = '{stmt_id}' for {sql}")
            filas = _consulta_segura(cur, "select distinct object_owner, object_name, object_type from plan_table "
                                          "where statement_id = :s and object_name is not null", {"s": stmt_id})
            cur.execute("delete from plan_table where statement_id = :s", {"s": stmt_id})
            con.commit()
            tablas = _resolver_objetos(cur, filas)
        except Exception:
            pass
    for m in _NOMBRE_OBJ.finditer(_sin_literales_ni_comentarios(sql)):
        trozos = [t.strip() for t in m.group(1).split(".")]
        trozos = [t.strip('"') if t.startswith('"') else t.upper() for t in trozos]
        owner, nombre = trozos if len(trozos) == 2 else (None, trozos[0])
        if nombre in ("DUAL", "TABLE", "SELECT"):
            continue
        r = _consulta_segura(cur, "select owner, table_name from all_tables where table_name = :n "
                                  "and owner = nvl(:o, sys_context('USERENV','CURRENT_SCHEMA'))", {"n": nombre, "o": owner})
        if not r and owner is None:
            r = _consulta_segura(cur, "select table_owner, table_name from all_synonyms where synonym_name = :n "
                                      "and owner in (sys_context('USERENV','CURRENT_SCHEMA'), 'PUBLIC') "
                                      "order by decode(owner, 'PUBLIC', 2, 1)", {"n": nombre})
        if r and tuple(r[0]) not in tablas:
            tablas.append(tuple(r[0]))
    return tablas


def escribir_paquete_optimizador(con, carpeta: Path, sql: str, res: dict, tipo_plan: str, plan: str, cur_query=None):
    """Arma para_optimizar.md: todo lo que el optimizador necesita, listo para Claude o para pegar en Copilot."""
    m = motor_de(con)
    propio = not (m.clave == "oracle" and cur_query is not None)
    cur = con.cursor() if propio else cur_query
    try:
        tablas = m.tablas_consulta(con, cur, sql, res)
        L = ["# Solicitud de optimización", "",
             f"Optimiza esta consulta {m.nombre} **sin cambiar el resultado**. Todo lo que sigue fue medido o leído "
             "automáticamente de la base de datos durante una ejecución real.", "",
             "## 1. Query original", "", "```sql", sql, "```", "",
             "## 2. Entorno", ""] + m.lineas_entorno(con, cur) + ["",
             "## 3. Métricas medidas en esta ejecución", ""]
        es = res.get("estadisticas_sesion") or {}
        L += [f"- Fecha: {res.get('inicio')}",
              f"- Duración total: {res.get('duracion_total_s')} s (hasta la 1ª fila: {res.get('tiempo_hasta_primera_fila_s')} s)",
              f"- Filas devueltas: {res.get('filas')}",
              f"- sql_id: {res.get('sql_id')} · plan_hash_value: {res.get('plan_hash_value', '-')}"]
        L += [f"- {k}: {v}" for k, v in es.items()]
        if not es:
            L.append("- Estadísticas de sesión: sin permisos sobre v$mystat" if m.clave == "oracle"
                     else "- Estadísticas de sesión: no disponibles")
        L += ["", "Columnas del resultado (nombre, tipo, largo, precisión, escala):", ""]
        L += [f"- {c['nombre']}: {c['tipo'].replace('DB_TYPE_', '')}({c['largo']}, {c['precision']}, {c['escala']})"
              for c in res.get("columnas_tipo", [])]
        L += ["", f"## 4. Plan de ejecución ({tipo_plan})", "", "```", plan.strip(), "```", "",
              "## 5. Estructura de las tablas usadas", ""]
        L += m.lineas_tablas(cur, tablas, sql)
        L += ["## 6. Datos que no se pudieron obtener automáticamente", "",
              "- Propósito funcional de la query (reporte / archivo de carga / cuadratura) y si importa el orden de filas.",
              "- Si la fuente está congelada o recibe transacciones durante la extracción.", ""]
        (carpeta / "para_optimizar.md").write_text("\n".join(L), encoding="utf-8")
        log.info("Paquete para el optimizador listo: para_optimizar.md (%d tablas)", len(tablas))
    finally:
        if propio:
            try:
                cur.close()
            except Exception:
                pass
            try:
                con.rollback()
            except Exception:
                pass


def _lineas_entorno(cur, version) -> list[str]:
    nls = _consulta_segura(cur, "select parameter, value from nls_session_parameters order by parameter")
    ofe = _consulta_segura(cur, "select value from v$parameter where name = 'optimizer_features_enable'")
    return [f"- Versión de Oracle: {version}",
            f"- optimizer_features_enable: {ofe[0][0] if ofe else 'sin acceso a v$parameter'}",
            "- NLS de la sesión: " + (", ".join(f"{p}={v}" for p, v in nls) if nls else "sin acceso")]


def _lineas_tablas(cur, tablas: list[tuple[str, str]], sql: str) -> list[str]:
    """Estructura de las tablas: estadísticas, columnas usadas en `sql`, constraints e índices."""
    palabras = set(re.findall(r"[A-Za-z_][A-Za-z0-9_$#]*", _sin_literales_ni_comentarios(sql).upper()))
    todas = bool(re.search(r"(^|[\s,(.])\*", _sin_literales_ni_comentarios(sql)))
    L = []
    if not tablas:
        L.append("No se pudieron identificar las tablas desde el plan.")
    for owner, tabla in tablas:
        L += [f"### {owner}.{tabla}", ""]
        t = _consulta_segura(cur, "select num_rows, blocks, to_char(last_analyzed,'YYYY-MM-DD HH24:MI'), partitioned, temporary "
                                  "from all_tables where owner = :o and table_name = :t", {"o": owner, "t": tabla})
        if t:
            nr, bl, la, pa, tmp = t[0]
            L.append(f"- Filas (estadísticas): {nr} · bloques: {bl} · estadísticas del: {la or 'nunca'} · "
                     f"particionada: {pa} · temporal: {tmp}")
        cols = _consulta_segura(cur, "select column_name, data_type, data_length, data_precision, data_scale, nullable, "
                                     "num_distinct, num_nulls from all_tab_columns where owner = :o and table_name = :t "
                                     "order by column_id", {"o": owner, "t": tabla})
        usadas = [c for c in cols if todas or c[0] in palabras]
        if usadas:
            L.append("- Columnas" + ("" if todas else " usadas en la query") +
                     " (tipo, NULL permitido, valores distintos, nulos):")
            for c in usadas:
                tipo = c[1] + (f"({c[3]},{c[4]})" if c[3] is not None else f"({c[2]})" if "CHAR" in c[1] else "")
                L.append(f"  - {c[0]} {tipo} {'NULL' if c[5] == 'Y' else 'NOT NULL'} · distintos={c[6]} · nulos={c[7]}")
        cons = _consulta_segura(
            cur, "select c.constraint_name, c.constraint_type, c.status, c.validated, c.r_owner, c.r_constraint_name, "
                 "listagg(cc.column_name, ', ') within group (order by cc.position) "
                 "from all_constraints c join all_cons_columns cc on cc.owner = c.owner and cc.constraint_name = c.constraint_name "
                 "where c.owner = :o and c.table_name = :t and c.constraint_type in ('P','U','R') "
                 "group by c.constraint_name, c.constraint_type, c.status, c.validated, c.r_owner, c.r_constraint_name",
            {"o": owner, "t": tabla})
        if cons:
            nombres = {"P": "PK", "U": "UNIQUE", "R": "FK"}
            L.append("- Constraints:")
            for n, tp, st, va, ro, rc, colz in cons:
                ref = f" → {ro}.{rc}" if tp == "R" else ""
                L.append(f"  - {nombres[tp]} {n} ({colz}){ref} · {st} · {va}")
        else:
            L.append("- Constraints PK/UNIQUE/FK: ninguna visible")
        idx = _consulta_segura(
            cur, "select i.index_name, i.uniqueness, i.index_type, i.status, i.visibility, "
                 "listagg(ic.column_name, ', ') within group (order by ic.column_position) "
                 "from all_indexes i join all_ind_columns ic on ic.index_owner = i.owner and ic.index_name = i.index_name "
                 "where i.table_owner = :o and i.table_name = :t "
                 "group by i.index_name, i.uniqueness, i.index_type, i.status, i.visibility", {"o": owner, "t": tabla})
        if idx:
            L.append("- Índices:")
            L += [f"  - {n} ({colz}) · {u} · {it} · {st} · {vi}" for n, u, it, st, vi, colz in idx]
        else:
            L.append("- Índices: ninguno visible")
        L.append("")
    return L


# --------------------------------------------------------------------------- validación de equivalencia

def _orden_final(sql: str) -> str | None:
    m = re.search(r"order\s+by\s+([^()]*?)\s*$", _sin_literales_ni_comentarios(sql), flags=re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip().lower() if m else None


def validar_equivalencia(con, sql_orig: str, sql_opt: str) -> dict:
    """Compara original y optimizada en la misma foto de datos (READ ONLY):
    columnas, conteos y diferencia como multiconjunto en ambos sentidos (contando duplicados)."""
    cur = con.cursor()
    t0 = time.perf_counter()
    r = {"advertencias": [], "muestra": []}

    def describir(q):
        cur.execute(f"select * from (\n{q}\n) where 1 = 0")
        return [describir_columna(d) for d in cur.description]

    log.info("Validación 1/3: comparando columnas (nombres, orden, tipos)...")
    c1, c2 = describir(sql_orig), describir(sql_opt)
    dif_cols = []
    if len(c1) != len(c2):
        dif_cols.append(f"cantidad de columnas distinta: original {len(c1)}, optimizada {len(c2)}")
    for i, (a, b) in enumerate(zip(c1, c2), start=1):
        for k in ("nombre", "tipo", "largo", "precision", "escala"):
            if a[k] != b[k]:
                dif_cols.append(f"columna {i} ({a['nombre']}): {k} {a[k]} ≠ {b[k]}")
    r["columnas"] = [c["nombre"] for c in c1]
    r["diferencias_columnas"] = dif_cols
    if len(c1) != len(c2):
        r.update(equivalente=False, motivo="Las queries no devuelven la misma cantidad de columnas.",
                 duracion_s=round(time.perf_counter() - t0, 1))
        return r

    alias = [f"c{i}" for i in range(1, len(c1) + 1)]
    comparables = [a for a, c in zip(alias, c1) if c["tipo"] not in TIPOS_LOB]
    excluidas = [c["nombre"] for c in c1 if c["tipo"] in TIPOS_LOB]
    if excluidas:
        r["advertencias"].append("Columnas LOB/LONG no comparables fila a fila (solo se cuentan): " + ", ".join(excluidas))
    cols = ", ".join(comparables) or "1"
    base = (f"with orig ({', '.join(alias)}) as (select * from (\n{sql_orig}\n)),\n"
            f"opt ({', '.join(alias)}) as (select * from (\n{sql_opt}\n)),\n"
            f"o as (select {cols}, count(*) n_rep from orig group by {cols}),\n"
            f"p as (select {cols}, count(*) n_rep from opt group by {cols}),\n"
            f"d1 as (select * from o minus select * from p),\n"
            f"d2 as (select * from p minus select * from o)\n")
    con.commit()
    cur.execute("set transaction read only")
    try:
        log.info("Validación 2/3: ejecutando ambas queries y comparando fila a fila (puede tardar)...")
        cur.execute(base + "select (select nvl(sum(n_rep),0) from o), (select nvl(sum(n_rep),0) from p), "
                           "(select nvl(sum(n_rep),0) from d1), (select nvl(sum(n_rep),0) from d2) from dual")
        f_o, f_p, s_o, s_p = (int(x) for x in cur.fetchone())
        r.update(filas_original=f_o, filas_optimizada=f_p, solo_en_original=s_o, solo_en_optimizada=s_p)
        if s_o or s_p:
            log.info("Validación 3/3: hay diferencias; guardando una muestra...")
            cur.execute(base + "select 'SOLO_EN_ORIGINAL' origen, d1.* from d1 where rownum <= 15 "
                               "union all select 'SOLO_EN_OPTIMIZADA', d2.* from d2 where rownum <= 15")
            nombres = ["origen"] + [c["nombre"] for a, c in zip(alias, c1) if a in comparables] + ["repeticiones"]
            r["muestra"] = [dict(zip(nombres, [str(v) if v is not None else "NULL" for v in fila])) for fila in cur.fetchall()]
    finally:
        con.commit()
    o1, o2 = _orden_final(sql_orig), _orden_final(sql_opt)
    if o1 and o1 != o2:
        r["advertencias"].append("La original termina con ORDER BY y la optimizada no lo conserva igual: "
                                 "el orden de filas podría cambiar.")
    r["equivalente"] = (not dif_cols and r["filas_original"] == r["filas_optimizada"]
                        and r["solo_en_original"] == 0 and r["solo_en_optimizada"] == 0)
    r["motivo"] = ("Mismas columnas, misma cantidad de filas y 0 diferencias en ambos sentidos." if r["equivalente"]
                   else "Hay diferencias: NO usar la versión optimizada.")
    r["duracion_s"] = round(time.perf_counter() - t0, 1)
    log.info("Validación terminada: %s", "EQUIVALENTES" if r["equivalente"] else "NO EQUIVALENTES")
    return r


def validar(con, sql_orig: str, sql_opt: str) -> dict:
    """Valida que dos consultas devuelvan exactamente lo mismo, con el método de cada motor."""
    return motor_de(con).validar(con, sql_orig, sql_opt)


def comparar_csv(est_o: dict, est_p: dict, csv_o: Path, csv_p: Path, encabezado: bool) -> dict:
    """Compara dos salidas ya generadas: columnas y filas como multiconjunto (contando duplicados)."""
    from collections import Counter
    r = {"advertencias": [], "metodo": "csv"}
    c1, c2 = est_o.get("columnas_tipo") or [], est_p.get("columnas_tipo") or []
    claves = mt.motor(est_o.get("motor")).claves_columna
    dif = []
    if len(c1) != len(c2):
        dif.append(f"cantidad de columnas distinta: original {len(c1)}, optimizada {len(c2)}")
    for i, (a, b) in enumerate(zip(c1, c2), start=1):
        for k in claves:
            if a.get(k) != b.get(k):
                dif.append(f"columna {i} ({a.get('nombre')}): {k} {a.get(k)} ≠ {b.get(k)}")
    r["diferencias_columnas"] = dif

    def contar(ruta):
        n, cont = 0, Counter()
        with open(ruta, "rb") as f:
            if encabezado:
                f.readline()
            for linea in f:
                cont[hashlib.blake2b(linea.rstrip(b"\r\n"), digest_size=10).digest()] += 1
                n += 1
        return n, cont

    n1, k1 = contar(csv_o)
    n2, k2 = contar(csv_p)
    r.update(filas_original=n1, filas_optimizada=n2,
             solo_en_original=sum((k1 - k2).values()), solo_en_optimizada=sum((k2 - k1).values()))
    r["equivalente"] = not dif and n1 == n2 and r["solo_en_original"] == 0 and r["solo_en_optimizada"] == 0
    r["motivo"] = ("Mismas columnas y mismas filas (comparando las dos salidas generadas)." if r["equivalente"]
                   else "Las salidas no son iguales.")
    return r


def guardar_muestra(carpeta: Path, muestras: dict[str, list]) -> bool:
    """Escribe diferencias_muestra.txt (filas reales: nunca se sube a GitHub). Devuelve True si había algo."""
    L = []
    for etiqueta, filas in muestras.items():
        if filas:
            L += [f"--- {etiqueta}" if etiqueta else "--- muestra"] + [" | ".join(f"{k}={v}" for k, v in f.items()) for f in filas] + [""]
    if L:
        (Path(carpeta) / "diferencias_muestra.txt").write_text(
            "MUESTRA DE FILAS DISTINTAS (hasta 15 por lado). Tiene datos: no compartir.\n\n" + "\n".join(L), encoding="utf-8")
    return bool(L)


# --------------------------------------------------------------------------- informe del resultado (sin datos)

def huella_csv(ruta: Path, sep: str, encabezado: bool) -> dict:
    """Huellas (hashes) del resultado: permiten saber si dos resultados son idénticos y qué columnas cambiaron,
    sin guardar ningún valor. Las huellas no dependen del orden de las filas (salvo `huella_orden`)."""
    filas, total, orden, cols = 0, 0, hashlib.blake2b(digest_size=16), []
    cab = None
    with open(ruta, newline="", encoding="utf-8-sig") as f:
        lector = csv.reader(f, delimiter=sep)
        if encabezado:
            cab = next(lector, None)
        for fila in lector:
            h = hashlib.blake2b("\x1f".join(fila).encode("utf-8"), digest_size=16).digest()
            total = (total + int.from_bytes(h, "big")) % (1 << 128)
            orden.update(h)
            while len(cols) < len(fila):
                cols.append([0, 0])
            for i, v in enumerate(fila):
                c = cols[i]
                c[0] = (c[0] + int.from_bytes(hashlib.blake2b(v.encode("utf-8"), digest_size=8).digest(), "big")) % (1 << 64)
                if v == "":
                    c[1] += 1
            filas += 1
    return {"version": 1, "filas": filas, "huella": f"{total:032x}", "huella_orden": orden.hexdigest(),
            "encabezado": cab, "columnas": [{"huella": f"{h:016x}", "nulos": n} for h, n in cols]}


def _ejecucion_anterior(cfg, consulta: str, carpeta_actual: Path) -> Path | None:
    for f in reversed(leer_historial(cfg)):
        c = Path(f.get("carpeta") or "")
        if f.get("consulta") == consulta and f.get("estado") == "OK" and c.exists() and c.resolve() != carpeta_actual.resolve() \
                and (c / "resultado.csv").exists():
            return c
    return None


def informe_resultado(cfg, carpeta: Path, res: dict) -> dict:
    """Escribe huella_resultado.json e informe_resultado.md (sin datos) y compara con la ejecución anterior."""
    sep, enc = separador(cfg), cfg.getboolean("salida", "encabezado", fallback=True)
    nombres = [c["nombre"] for c in res.get("columnas_tipo", [])]
    tipos = {c["nombre"]: c["tipo"].replace("DB_TYPE_", "") for c in res.get("columnas_tipo", [])}
    h = huella_csv(carpeta / "resultado.csv", sep, enc)
    for i, c in enumerate(h["columnas"]):
        c["nombre"] = nombres[i] if i < len(nombres) else f"col{i + 1}"
    h["columnas_tipo"] = res.get("columnas_tipo", [])
    (carpeta / "huella_resultado.json").write_text(json.dumps(h, indent=2, ensure_ascii=False), encoding="utf-8")

    comp = {"hay_anterior": False, "hay_diferencias": None}
    previa = _ejecucion_anterior(cfg, res["consulta"], carpeta)
    if previa:
        try:
            ha = json.loads((previa / "huella_resultado.json").read_text(encoding="utf-8"))
        except Exception:
            ha = huella_csv(previa / "resultado.csv", sep, enc)
            for i, c in enumerate(ha["columnas"]):
                c["nombre"] = (ha.get("encabezado") or [])[i] if i < len(ha.get("encabezado") or []) else f"col{i + 1}"
        ca = {c["nombre"]: c for c in ha["columnas"]}
        cb = {c["nombre"]: c for c in h["columnas"]}
        comp.update(hay_anterior=True, carpeta_anterior=str(previa), fecha_anterior=previa.name,
                    filas_antes=ha["filas"], filas_ahora=h["filas"],
                    columnas_agregadas=[n for n in cb if n not in ca], columnas_quitadas=[n for n in ca if n not in cb],
                    columnas_cambiadas=[n for n in cb if n in ca and cb[n]["huella"] != ca[n]["huella"]],
                    mismo_orden=ha.get("huella_orden") == h["huella_orden"])
        iguales = ha["huella"] == h["huella"] and list(ca) == list(cb)
        comp["hay_diferencias"] = not iguales
        if iguales:
            comp.update(solo_antes=0, solo_ahora=0)
        else:
            d = comparar_csv({"columnas_tipo": []}, {"columnas_tipo": []}, previa / "resultado.csv",
                             carpeta / "resultado.csv", enc)
            comp.update(solo_antes=d["solo_en_original"], solo_ahora=d["solo_en_optimizada"])

    L = [f"# Informe del resultado · {res['consulta']}", "",
         f"Ejecución del {res.get('inicio', '')}. **No contiene datos**: solo conteos y huellas (hashes), "
         "así que se puede compartir y subir a GitHub.", "", "## Resultado", "",
         f"- Filas: **{h['filas']:,}**".replace(",", "."), f"- Columnas: **{len(h['columnas'])}**",
         f"- Huella del resultado (no depende del orden de las filas): `{h['huella']}`",
         f"- Huella con el orden de las filas: `{h['huella_orden']}`", "",
         "Dos ejecuciones con la misma huella del resultado devolvieron exactamente las mismas filas "
         "(mismos valores y la misma cantidad de repeticiones), aunque se hayan ejecutado en PCs distintos.", "",
         "| # | Columna | Tipo | Vacíos (NULL) | Huella de la columna |", "|---|---|---|---|---|"]
    L += [f"| {i} | {c['nombre']} | {tipos.get(c['nombre'], '')} | {c['nulos']:,} | `{c['huella']}` |".replace(",", ".")
          for i, c in enumerate(h["columnas"], start=1)]
    L += ["", "## Comparación con la ejecución anterior de la misma consulta", ""]
    if not comp["hay_anterior"]:
        L.append("Es la primera ejecución de esta consulta en este PC (o la anterior ya no está): no hay con qué comparar.")
    else:
        L.append(f"Ejecución anterior: `{comp['fecha_anterior']}`.")
        L.append("")
        if not comp["hay_diferencias"]:
            L += ["**RESULTADO: SIN DIFERENCIAS ✓**: mismas columnas y exactamente las mismas filas que la ejecución anterior.",
                  "" if comp["mismo_orden"] else "", "" if comp["mismo_orden"] else
                  "(Las filas vinieron en otro orden: la consulta no tiene un ORDER BY que lo fije.)"]
        else:
            L += ["**RESULTADO: HAY DIFERENCIAS ✕**", "",
                  f"- Filas: antes {comp['filas_antes']:,}, ahora {comp['filas_ahora']:,}".replace(",", "."),
                  f"- Filas que estaban antes y ya no están: **{comp['solo_antes']:,}**".replace(",", "."),
                  f"- Filas nuevas (no estaban antes): **{comp['solo_ahora']:,}**".replace(",", ".")]
            if comp["columnas_cambiadas"]:
                L.append("- Columnas cuyo contenido cambió: " + ", ".join(comp["columnas_cambiadas"]))
            if comp["columnas_agregadas"]:
                L.append("- Columnas nuevas: " + ", ".join(comp["columnas_agregadas"]))
            if comp["columnas_quitadas"]:
                L.append("- Columnas que ya no están: " + ", ".join(comp["columnas_quitadas"]))
            L += ["", "Para ver qué filas cambiaron, compara los dos `resultado.csv` en este PC (no se suben porque tienen datos)."]
    (carpeta / "informe_resultado.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    if comp["hay_anterior"]:
        log.info("Comparado con la ejecución anterior: %s", "sin diferencias" if not comp["hay_diferencias"] else
                 f"HAY DIFERENCIAS ({comp['solo_antes']} filas ya no están, {comp['solo_ahora']} nuevas)")
    return comp


def informe_script(base: Path, nombre: str, partes, resultados, no_ejecutadas, motor=None):
    tipo_sentencia = (motor or mt.ORACLE).tipo
    por = {r.get("etiqueta"): r for r in resultados}
    L = [f"# Informe del resultado · {nombre} (script completo)", "",
         "**No contiene datos**: solo conteos y comparaciones. El detalle de cada salida está en `<etiqueta>/informe_resultado.md`.", "",
         "| Sentencia | Tipo | Estado | Filas / afectadas | Comparado con la ejecución anterior |", "|---|---|---|---|---|"]
    for e, q in partes:
        r = por.get(e)
        if not r:
            L.append(f"| {e} | {tipo_sentencia(q)} | no se ejecutó | – | – |")
            continue
        c = r.get("comparacion_anterior") or {}
        if r.get("tipo") == "modificacion":
            comp = "–"
            filas = r.get("filas_afectadas", "–")
        else:
            filas = r.get("filas", "–")
            comp = ("primera ejecución" if not c.get("hay_anterior") else "sin diferencias ✓" if not c.get("hay_diferencias")
                    else f"HAY DIFERENCIAS ✕ ({c.get('solo_antes')} ya no están, {c.get('solo_ahora')} nuevas)")
        L.append(f"| {e} | {tipo_sentencia(q)} | {r['estado']} | {filas} | {comp} |")
    if no_ejecutadas:
        L += ["", "No se ejecutaron (se detuvo el script): " + ", ".join(no_ejecutadas)]
    (base / "informe_resultado.md").write_text("\n".join(L) + "\n", encoding="utf-8")


def texto_validacion(r: dict) -> str:
    L = ["VALIDACIÓN DE EQUIVALENCIA", "=" * 60, "",
         ("RESULTADO: EQUIVALENTES ✓" if r.get("equivalente") else "RESULTADO: NO EQUIVALENTES ✕"),
         r.get("motivo", ""), ""]
    if "filas_original" in r:
        L += [f"Filas original:            {miles(r['filas_original'])}",
              f"Filas optimizada:          {miles(r['filas_optimizada'])}",
              f"Filas solo en original:    {miles(r['solo_en_original'])}",
              f"Filas solo en optimizada:  {miles(r['solo_en_optimizada'])}", ""]
    L.append("Columnas: " + ("iguales (nombre, orden, tipo, largo, precisión y escala)" if not r.get("diferencias_columnas")
                             else "DISTINTAS"))
    L += [f"  - {d}" for d in r.get("diferencias_columnas", [])]
    if r.get("advertencias"):
        L += ["", "Advertencias:"] + [f"  - {a}" for a in r["advertencias"]]
    if r.get("muestra") or r.get("hay_muestra"):
        L += ["", "Hay una muestra de las filas distintas en diferencias_muestra.txt (queda solo en este PC: tiene datos)."]
    L += ["", "Método: " + (r.get("metodo_texto") or mt.ORACLE.texto_metodo),
          f"Duración de la validación: {r.get('duracion_s')} s"]
    return "\n".join(L) + "\n"


def metricas_de(r: dict) -> dict:
    """Lecturas lógicas, físicas y CPU de una ejecución, en el formato común a todos los motores."""
    if r.get("metricas"):
        return r["metricas"]
    es = r.get("estadisticas_sesion") or {}
    return {"lecturas_logicas": es.get("session logical reads"), "lecturas_fisicas": es.get("physical reads"),
            "cpu_s": es["CPU used by this session"] / 100 if "CPU used by this session" in es else None}


def armar_resumen(r: dict) -> str:
    m = mt.motor(r.get("motor"))
    L = [f"Consulta:   {r['consulta']}", f"Estado:     {r['estado']}", f"Inicio:     {r['inicio']}",
         f"Fin:        {r.get('fin', '')}",
         f"Usuario:    {r['usuario']}   ({m.nombre} {r.get('version_motor') or r.get('version_oracle', '')})"]
    if r.get("error"):
        L += ["", f"ERROR: {r['error']}"]
    if r.get("tipo") == "modificacion":
        L += ["", f"Sentencia:       {r.get('sentencia')}"]
        if r["estado"] == "OK":
            L.append(f"Duración:        {r.get('duracion_total_s')} s")
            if r.get("filas_afectadas") is not None:
                L.append(f"Filas afectadas: {miles(r['filas_afectadas'])}")
            L.append("Cambios confirmados (commit).")
        else:
            L.append(m.nota_rollback())
        if r.get("dbms_output_lineas"):
            que = "DBMS_OUTPUT" if m.clave == "oracle" else "Mensajes del servidor"
            L += ["", f"{que}: {r['dbms_output_lineas']} líneas en {m.archivo_mensajes} (queda solo en este PC: puede tener datos)."]
        return "\n".join(L) + "\n"
    if r["estado"] == "OK":
        L += ["", "--- Tiempos ---",
              f"Duración total:            {r['duracion_total_s']} s",
              f"Hasta la primera fila:     {r['tiempo_hasta_primera_fila_s']} s",
              f"Descarga de filas:         {r['tiempo_descarga_s']} s",
              "", "--- Resultado ---",
              f"Filas:    {miles(r['filas'])}",
              f"Columnas: {len(r['columnas'])}",
              f"CSV:      {tam_legible(r['csv_bytes'])}",
              "", "--- Identificación (para el DBA / próximas optimizaciones) ---",
              f"sql_id:          {r.get('sql_id')}",
              f"plan_hash_value: {r.get('plan_hash_value', '-')}",
              f"Plan:            {r.get('tipo_plan', '-')} (ver plan_ejecucion.txt)"]
        es = r.get("estadisticas_sesion")
        if es:
            L += ["", "--- Estadísticas de la sesión durante la consulta ---"]
            for k, v in es.items():
                extra = f"   (= {v / 100:.2f} s)" if k in ("CPU used by this session", "DB time") and m.clave == "oracle" else ""
                L.append(f"{k:<36} {miles(v) if isinstance(v, int) else v:>16}{extra}")
            ll = metricas_de(r).get("lecturas_logicas")
            if ll and r["filas"]:
                L.append(f"\n{m.ETIQUETAS['lecturas_logicas'].capitalize()} por fila devuelta: {ll / r['filas']:.1f}")
    if r.get("advertencias"):
        L += ["", "--- Advertencias ---"] + [f"- {a}" for a in r["advertencias"]]
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- historial

CAMPOS_HISTORIAL = ["inicio", "consulta", "estado", "duracion_s", "filas", "sql_id", "plan_hash_value",
                    "lecturas_logicas", "lecturas_fisicas", "cpu_s", "carpeta", "error"]


def ruta_historial(cfg) -> Path:
    return carpeta_salidas(cfg) / "historial_ejecuciones.csv"


def agregar_historial(cfg, r: dict):
    ruta = ruta_historial(cfg)
    mm = metricas_de(r)
    vacio = lambda v: "" if v is None else v
    fila = {
        "inicio": r["inicio"], "consulta": r["consulta"], "estado": r["estado"],
        "duracion_s": r.get("duracion_total_s", ""), "filas": r.get("filas", ""),
        "sql_id": r.get("sql_id", ""), "plan_hash_value": r.get("plan_hash_value", ""),
        "lecturas_logicas": vacio(mm.get("lecturas_logicas")), "lecturas_fisicas": vacio(mm.get("lecturas_fisicas")),
        "cpu_s": vacio(mm.get("cpu_s")),
        "carpeta": r["carpeta"], "error": (r.get("error") or "").replace("\n", " ")[:300],
    }
    nuevo = not ruta.exists()
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with open(ruta, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_HISTORIAL, delimiter=SEP_HISTORIAL)
        if nuevo:
            w.writeheader()
        w.writerow(fila)


def leer_historial(cfg) -> list[dict]:
    ruta = ruta_historial(cfg)
    if not ruta.exists():
        return []
    with open(ruta, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f, delimiter=SEP_HISTORIAL))


# --------------------------------------------------------------------------- utilidades

def notificar(titulo: str, mensaje: str):
    titulo, mensaje = titulo.replace("'", "''"), mensaje.replace("'", "''")
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$x = $t.GetElementsByTagName('text');"
        f"$x.Item(0).AppendChild($t.CreateTextNode('{titulo}')) | Out-Null;"
        f"$x.Item(1).AppendChild($t.CreateTextNode('{mensaje}')) | Out-Null;"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
        ".Show([Windows.UI.Notifications.ToastNotification]::new($t))"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=20, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass
    try:
        import winsound
        winsound.MessageBeep()
    except Exception:
        pass


SEP_PARTE = " · "   # "archivo.sql · Q1" = consulta Q1 dentro de un archivo que trae varias


def nombre_base(consulta: str) -> str:
    """Nombre del archivo .sql al que pertenece una consulta (quita el " · Q1" si lo tiene)."""
    return consulta.split(SEP_PARTE)[0]


def leer_dbms_output(cur) -> list[str]:
    lineas, linea, estado = [], cur.var(str), cur.var(int)
    while len(lineas) < 100000:
        cur.callproc("dbms_output.get_line", (linea, estado))
        if estado.getvalue() != 0:
            break
        lineas.append(linea.getvalue() or "")
    return lineas


def ejecutar_modificacion(con, cfg, archivo: Path, sql: str, carpeta: Path, nombre: str,
                          historial: bool = True, ya_no_existe: str | None = None) -> dict:
    """Ejecuta una sentencia que no es SELECT (DELETE, TRUNCATE, UPDATE, INSERT, DDL, BEGIN...END).
    Si funciona hace commit; si falla hace rollback. Deja query.sql, log, resumen y estadísticas.
    ya_no_existe: texto del aviso si es un DROP de algo que se renombró a propósito (su "no existe" no es error)."""
    m = motor_de(con)
    inicio = dt.datetime.now()
    carpeta.mkdir(parents=True, exist_ok=True)
    handler = configurar_log_archivo(carpeta / "ejecucion.log")
    tipo = m.tipo(sql)
    res = {"consulta": nombre, "archivo_origen": str(archivo), "inicio": inicio.isoformat(timespec="seconds"),
           "estado": "ERROR", "carpeta": str(carpeta), "usuario": con.username, "motor": m.clave,
           "version_motor": con.version, "tipo": "modificacion", "sentencia": tipo, "advertencias": []}
    if m.clave == "oracle":
        res["version_oracle"] = con.version
    cur = None
    try:
        log.info("=== %s (%s) ===", nombre, tipo)
        (carpeta / "query.sql").write_text(m.con_cierre(sql), encoding="utf-8")
        cur = con.cursor()
        ctx = m.antes_modificacion(con, cur, tipo)
        t0 = time.perf_counter()
        afectadas = m.ejecutar_modificacion(cur, sql)
        res["duracion_total_s"] = round(time.perf_counter() - t0, 3)
        if tipo in DML and afectadas is not None:
            res["filas"] = res["filas_afectadas"] = afectadas
        m.despues_modificacion(con, cur, ctx, res)
        con.commit()
        try:
            salida = m.mensajes(con, cur, ctx)
            if salida:
                res["dbms_output_lineas"] = len(salida)
                (carpeta / m.archivo_mensajes).write_text("\n".join(salida) + "\n", encoding="utf-8")
                log.info("  %s: %d líneas en %s", "DBMS_OUTPUT" if m.clave == "oracle" else "Mensajes del servidor",
                         len(salida), m.archivo_mensajes)
        except Exception:
            pass
        res["estado"] = "OK"
        log.info("OK en %s s%s · cambios confirmados (commit)", res["duracion_total_s"],
                 f" · {miles(res['filas_afectadas'])} filas afectadas" if "filas_afectadas" in res else "")
    except Exception as e:
        try:
            con.rollback()
        except Exception:
            pass
        if CANCELAR.is_set():
            res["estado"], res["error"] = "CANCELADA", "Cancelada por el usuario"
            log.error("Cancelada por el usuario (rollback).")
        elif ya_no_existe and m.es_no_existe(e):
            res["estado"], res["duracion_total_s"] = "OK", 0
            res["advertencias"].append(ya_no_existe)
            log.info("No había nada que borrar: %s", ya_no_existe)
        else:
            res["error"] = str(e)
            log.error("ERROR: %s", e)
            log.error("No se aplicó (rollback).")
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        res["fin"] = dt.datetime.now().isoformat(timespec="seconds")
        (carpeta / "estadisticas.json").write_text(json.dumps(res, indent=2, ensure_ascii=False, default=str),
                                                   encoding="utf-8")
        (carpeta / "resumen.txt").write_text(armar_resumen(res), encoding="utf-8")
        log.removeHandler(handler)
        handler.close()
        if res["estado"] != "OK":
            nueva = carpeta.with_name(carpeta.name + "_" + res["estado"])
            carpeta.rename(nueva)
            res["carpeta"] = str(nueva)
        if historial:
            agregar_historial(cfg, res)
    return res


def metricas_parte(r: dict) -> dict:
    mm = metricas_de(r)
    return {"etiqueta": r.get("etiqueta"), "estado": r["estado"], "carpeta": r["carpeta"],
            "tipo": r.get("sentencia") if r.get("tipo") == "modificacion" else "SELECT",
            "duracion_s": r.get("duracion_total_s"), "filas": r.get("filas"), "filas_afectadas": r.get("filas_afectadas"),
            "lecturas_logicas": mm.get("lecturas_logicas"), "lecturas_fisicas": mm.get("lecturas_fisicas"),
            "cpu_s": mm.get("cpu_s"), "plan_hash_value": r.get("plan_hash_value"), "error": r.get("error")}


def _suma(valores):
    v = [x for x in valores if x is not None]
    return round(sum(v), 3) if v and len(v) == len(valores) else None


def _objetivo_drop(sql: str, motor=None) -> tuple[str | None, str] | None:
    motor = motor or mt.ORACLE
    ident = r'"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$#@]*'
    m = re.match(rf'(?is)\s*drop\s+(?:table|index|sequence|view)\s+(?:if\s+exists\s+)?({ident})(?:\s*\.\s*({ident}))?',
                 _sin_literales_ni_comentarios(sql))
    if not m:
        return None
    limpio = motor.normalizar_id
    return (limpio(m.group(1)), limpio(m.group(2))) if m.group(2) else (None, limpio(m.group(1)))


def ejecutar_script(con, cfg, archivo: Path, texto: str, base: Path, detallado: bool, historial: bool = True,
                    paquete: bool = True, avisar=None, partes=None, omitidas=None,
                    renombrados: set | None = None) -> list[dict]:
    """Ejecuta un script (varias sentencias) en orden. Cada sentencia queda en base/<etiqueta>/.
    Deja base/script.json (resumen por sentencia) y, si todo salió bien, base/para_optimizar.md
    con el script COMPLETO para el optimizador.
    renombrados: {(owner, nombre)} que se renombraron a _ANT antes de ejecutar; un DROP sobre ellos que diga
    "no existe" no detiene el script."""
    m = motor_de(con)
    if partes is None:
        omitidas = []
        partes = m.dividir(texto, omitidas)
    omitidas = omitidas or []
    inicio = dt.datetime.now()
    base.mkdir(parents=True, exist_ok=True)
    (base / "archivo_original.sql").write_text(texto, encoding="utf-8")
    log.info("%s trae %d sentencias: %s", archivo.name, len(partes),
             ", ".join(f"{e} ({m.tipo(q)})" for e, q in partes))
    resultados, no_ejecutadas = [], []
    for i, (etiqueta, sql) in enumerate(partes):
        if CANCELAR.is_set():
            no_ejecutadas = [e for e, _ in partes[i:]]
            break
        nombre = f"{archivo.name}{SEP_PARTE}{etiqueta}"
        if avisar:
            avisar(nombre)
        if m.es_consulta(sql):
            r = ejecutar_una(con, cfg, archivo, detallado, carpeta=base / etiqueta, historial=historial,
                             contexto=False, sql_texto=sql, nombre=nombre)
        else:
            aviso_drop = None
            obj = _objetivo_drop(sql, m) if renombrados else None
            if obj and any(n == obj[1] and (obj[0] is None or o == obj[0]) for o, n in renombrados):
                aviso_drop = (f"{obj[1]} ya no existía con ese nombre: la de la ejecución original se renombró "
                              f"a {obj[1]}_ANT para comparar.")
            r = ejecutar_modificacion(con, cfg, archivo, sql, base / etiqueta, nombre, historial=historial,
                                      ya_no_existe=aviso_drop)
        r["etiqueta"], r["script"] = etiqueta, str(base)
        resultados.append(r)
        if r["estado"] != "OK" and r.get("tipo") == "modificacion" and i + 1 < len(partes):
            no_ejecutadas = [e for e, _ in partes[i + 1:]]
            log.error("Se detuvo %s porque falló %s (modifica datos). No se ejecutaron: %s",
                      archivo.name, etiqueta, ", ".join(no_ejecutadas))
            break
    mp = [metricas_parte(r) for r in resultados]
    resumen = {"tipo": "script", "archivo": archivo.name, "inicio": inicio.isoformat(timespec="seconds"),
               "motor": m.clave, "carpeta": str(base), "partes": mp, "no_ejecutadas": no_ejecutadas, "omitidas": omitidas,
               "salidas": [e for e, q in partes if m.es_consulta(q)],
               "modifica": sorted({m.tipo(q) for _, q in partes if not m.es_consulta(q)}),
               "estado": "OK" if resultados and all(x["estado"] == "OK" for x in mp) and not no_ejecutadas else "ERROR",
               "duracion_s": _suma([x["duracion_s"] for x in mp]),
               "lecturas_logicas": _suma([x["lecturas_logicas"] for x in mp]),
               "cpu_s": _suma([x["cpu_s"] for x in mp])}
    (base / "script.json").write_text(json.dumps(resumen, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    if historial:
        try:
            informe_script(base, archivo.name, partes, resultados, no_ejecutadas, m)
        except Exception as e:
            log.warning("No se pudo armar el informe del script: %s", str(e).splitlines()[0])
    if paquete and resumen["estado"] == "OK":
        try:
            log.info("Armando el paquete del script completo para el optimizador...")
            escribir_paquete_script(con, base, archivo.name, texto, partes, resultados, omitidas, resumen)
        except Exception as e:
            log.warning("No se pudo armar el paquete para el optimizador: %s", str(e).splitlines()[0])
    return resultados


def escribir_paquete_script(con, base: Path, nombre: str, texto: str, partes, resultados, omitidas, resumen):
    """para_optimizar.md de un script completo: todas las sentencias, sus métricas, planes y tablas."""
    m = motor_de(con)
    cur = con.cursor()
    try:
        por_etiqueta = {r["etiqueta"]: r for r in resultados}
        tablas: list[tuple[str, str]] = []
        for etiqueta, sql in partes:
            r = por_etiqueta.get(etiqueta) or {}
            try:
                if m.es_consulta(sql) and r.get("sql_id"):
                    t = m.tablas_consulta(con, cur, m.preparar(sql), r)
                else:
                    t = m.tablas_sentencia(con, cur, sql)
            except Exception as e:
                log.warning("  (no se pudieron identificar las tablas de %s: %s)", etiqueta, str(e).splitlines()[0])
                try:
                    con.rollback()
                except Exception:
                    pass
                t = []
            tablas += [tuple(x) for x in t if tuple(x) not in tablas]
        tablas = tablas[:30]
        salidas = resumen["salidas"]
        L = ["# Solicitud de optimización: SCRIPT COMPLETO", "",
             f"Optimiza este script {m.nombre} completo (**{nombre}**, {len(partes)} sentencias que se ejecutan en orden en "
             "una misma sesión) **sin cambiar lo que produce**. Todo lo que sigue fue medido o leído automáticamente "
             "de la base de datos durante una ejecución real.", "",
             "## 1. Script original", "", "```sql", texto.strip(), "```", ""]
        if omitidas:
            L += [("Líneas de SQL*Plus" if m.clave == "oracle" else "Líneas de comandos del cliente de consola")
                  + " que la herramienta omite al ejecutar (no son SQL): " + " | ".join(f"`{x}`" for x in omitidas[:15]), ""]
        if any(e.startswith("parte_") for e, _ in partes):
            L += ["Algunas sentencias no traían etiqueta y la herramienta les asignó una. Este es el mismo script con "
                  "todas las etiquetas explícitas (úsalas en tu versión):", "", "```sql"]
            L += [f"-- {e} ----------\n{m.con_cierre(q)}" for e, q in partes]
            L += ["```", ""]
        L += ["Sentencias, tal como la herramienta las separa (la etiqueta sale del comentario que va antes de cada una):", ""]
        L += [f"- **{e}**: {m.tipo(q)}" + (" → genera una salida (CSV)" if m.es_consulta(q) else " → modifica datos")
              for e, q in partes]
        L += ["", "Salidas que el script optimizado debe seguir entregando, con la misma etiqueta y exactamente el mismo "
              "resultado: " + (", ".join(salidas) if salidas else "ninguna (el script solo modifica datos)"), "",
              "## 2. Entorno", ""] + m.lineas_entorno(con, cur) + ["",
              "## 3. Métricas medidas en esta ejecución (por sentencia, en orden)", "",
              f"- Fecha: {resumen['inicio']}",
              f"- Duración total del script: {resumen['duracion_s']} s · lecturas lógicas totales: "
              f"{resumen['lecturas_logicas']} · CPU total: {resumen['cpu_s']} s", "",
              "| Etiqueta | Tipo | Duración (s) | Filas / afectadas | Lecturas lógicas | Lecturas físicas | CPU (s) | plan_hash_value |",
              "|---|---|---|---|---|---|---|---|"]
        for x in resumen["partes"]:
            filas = x["filas_afectadas"] if x["tipo"] != "SELECT" else x["filas"]
            L.append(f"| {x['etiqueta']} | {x['tipo']} | {x['duracion_s']} | {filas if filas is not None else '-'} | "
                     f"{x['lecturas_logicas'] if x['lecturas_logicas'] is not None else '-'} | "
                     f"{x['lecturas_fisicas'] if x['lecturas_fisicas'] is not None else '-'} | "
                     f"{x['cpu_s'] if x['cpu_s'] is not None else '-'} | {x['plan_hash_value'] or '-'} |")
        L += ["", "## 4. Detalle por sentencia", ""]
        for etiqueta, sql in partes:
            r = por_etiqueta.get(etiqueta) or {}
            L += [f"### {etiqueta} ({m.tipo(sql)})", ""]
            if m.es_consulta(sql):
                L += ["Columnas del resultado (nombre, tipo, largo, precisión, escala): "
                      + ", ".join(f"{c['nombre']} {c['tipo'].replace('DB_TYPE_', '')}({c['largo']}, {c['precision']}, {c['escala']})"
                                  for c in r.get("columnas_tipo", [])), ""]
                plan = Path(r.get("carpeta", "")) / "plan_ejecucion.txt"
                if plan.exists():
                    txt = plan.read_text(encoding="utf-8").strip()
                    L += [f"Plan de ejecución ({r.get('tipo_plan')}):", "", "```",
                          txt[:12000] + ("\n... (plan recortado)" if len(txt) > 12000 else ""), "```", ""]
            else:
                if r.get("filas_afectadas") is not None:
                    L.append(f"- Filas afectadas: {r['filas_afectadas']}")
                L.append("- Se confirmó con commit al terminar (la herramienta hace commit después de cada sentencia que modifica).")
                if r.get("dbms_output_lineas"):
                    L.append(f"- Imprimió {r['dbms_output_lineas']} líneas de mensajes (no se incluyen: pueden tener datos).")
                L.append("")
        L += ["## 5. Estructura de las tablas usadas (todas las sentencias, sin repetir)", ""]
        L += m.lineas_tablas(cur, tablas, texto)
        L += ["## 6. Datos que no se pudieron obtener automáticamente", "",
              "- Propósito funcional del script (reporte / archivo de carga / cuadratura / limpieza) y si importa el orden de filas.",
              "- Si la fuente está congelada o recibe transacciones mientras corre.", ""]
        (base / "para_optimizar.md").write_text("\n".join(L), encoding="utf-8")
        log.info("Paquete del script completo listo: para_optimizar.md (%d sentencias, %d tablas)", len(partes), len(tablas))
    finally:
        cur.close()
        if m.clave != "oracle":
            try:
                con.rollback()
            except Exception:
                pass


def es_bloque_plsql(sql: str) -> bool:
    """¿Es un bloque que en un script se cierra con una línea "/"? (BEGIN/DECLARE/CREATE PROCEDURE...)"""
    return bool(_PLSQL.match(sql.lstrip()))


def ejecutar_archivo(con, cfg, archivo: Path, detallado: bool, avisar=None) -> list[dict]:
    """Ejecuta un archivo .sql completo, sentencia por sentencia.
    - SELECT: csv + plan + estadísticas.
    - DELETE/TRUNCATE/UPDATE/INSERT/DDL/PL-SQL: se ejecuta y se hace commit si funciona.
      Si una de estas falla, se detiene el resto del archivo (para no dejar un script a medias).
    Con varias sentencias, cada una queda en salidas/<archivo>/<fecha>/<Q1, Q2...>/ y el paquete para
    el optimizador es del script completo (salidas/<archivo>/<fecha>/para_optimizar.md)."""
    m = motor_de(con)
    omitidas: list[str] = []
    texto = leer_sql(archivo)
    try:
        partes = m.dividir(texto, omitidas)
    except Exception:
        partes = []
    if omitidas:
        log.warning("Se omitieron %d líneas que no son SQL (comandos del cliente de consola): %s", len(omitidas),
                    " | ".join(omitidas[:5]) + (" ..." if len(omitidas) > 5 else ""))
    fecha = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    if len(partes) <= 1:
        if avisar:
            avisar(archivo.name)
        if partes and not m.es_consulta(partes[0][1]):
            return [ejecutar_modificacion(con, cfg, archivo, partes[0][1],
                                          carpeta_nueva(carpeta_salidas(cfg) / archivo.stem / fecha), archivo.name)]
        return [ejecutar_una(con, cfg, archivo, detallado, sql_texto=partes[0][1] if partes and omitidas else None)]
    return ejecutar_script(con, cfg, archivo, texto, carpeta_nueva(carpeta_salidas(cfg) / archivo.stem / fecha), detallado,
                           avisar=avisar, partes=partes, omitidas=omitidas)


def ejecutar_lote(con, cfg, archivos: list[Path], detallado: bool) -> list[dict]:
    """Ejecuta varias consultas y publica las exitosas si está activado."""
    import repositorio
    auto = cfg.getboolean("github", "automatico", fallback=False) and repositorio.conectado(cfg)
    resultados = []
    for a in archivos:
        if CANCELAR.is_set():
            break
        rs = ejecutar_archivo(con, cfg, a, detallado)
        resultados += rs
        if auto and rs and all(r["estado"] == "OK" for r in rs):
            try:
                repositorio.subir(cfg, Path(rs[0]["carpeta"]))
            except Exception as e:
                log.warning("No se pudo subir a GitHub: %s", e)
    return resultados


# --------------------------------------------------------------------------- línea de comandos

def main():
    ap = argparse.ArgumentParser(description="Ejecuta consultas (Oracle, PostgreSQL, MySQL/MariaDB, SQL Server o SQLite) "
                                             "y guarda CSV + plan + estadísticas + log.")
    ap.add_argument("archivos", nargs="*", type=Path, help="archivos .sql a ejecutar")
    ap.add_argument("--probar-conexion", action="store_true", help="solo prueba la conexión y los permisos")
    ap.add_argument("--sin-detalle", action="store_true",
                    help="no activa statistics_level=ALL (más rápido, pero el plan no trae filas/tiempos reales)")
    args = ap.parse_args()
    if not args.archivos and not args.probar_conexion:
        ap.print_help()
        return 1

    consola = logging.StreamHandler(sys.stdout)
    consola.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
    log.addHandler(consola)
    log.setLevel(logging.INFO)

    try:
        cfg = cargar_config()
        for a in args.archivos:
            if not a.exists():
                raise ErrorConfig(f"No existe el archivo: {a}")
        m = mt.de_config(cfg)
        if m.necesita_clave(cfg[m.clave]):
            usuario = input(f"Usuario de {m.nombre}: ").strip()
            con = conectar(cfg, usuario, getpass.getpass(f"Contraseña de {usuario} (no se mostrará al escribir): "))
        else:
            con = conectar(cfg)
    except (ErrorConfig, ErrorConexion) as e:
        print(f"\n{e}\n")
        return 1

    if args.probar_conexion:
        p = probar(con)
        print(f"\nConexión OK  ->  BD: {p['bd']}   usuario: {p['usuario']}   servidor: {p['servidor']}   {p['motor']} {p['version']}\n")
        print("Permisos para estadísticas de optimización:")
        for x in p["permisos"]:
            print(f"  [{'OK' if x['ok'] else '--'}]  {x['nombre']}" + (f": {x['detalle']}" if x["detalle"] else ""))
        print()
        if not args.archivos:
            con.close()
            return 0

    detallado = cfg.getboolean("estadisticas", "detalladas", fallback=True) and not args.sin_detalle
    resultados = []
    try:
        resultados = ejecutar_lote(con, cfg, [a.resolve() for a in args.archivos], detallado)
    except KeyboardInterrupt:
        print("\nCancelado.")
    finally:
        try:
            con.close()
        except Exception:
            pass

    ok = [r for r in resultados if r["estado"] == "OK"]
    print("\n" + "=" * 70)
    for r in resultados:
        detalle = (f"{miles(r['filas'])} filas en {r['duracion_total_s']} s"
                   if r["estado"] == "OK" else r.get("error", "")[:120])
        print(f"[{r['estado']}] {r['consulta']}: {detalle}\n        -> {r['carpeta']}")
    print("=" * 70)
    if cfg.getboolean("estadisticas", "notificar", fallback=True) and resultados:
        notificar("Consultas terminadas",
                  f"{len(ok)} de {len(resultados)} OK" + ("" if len(ok) == len(resultados) else " — revisa los errores"))
    return 0 if len(ok) == len(resultados) else 2


if __name__ == "__main__":
    sys.exit(main())

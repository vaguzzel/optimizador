"""
Motores de base de datos: Oracle, PostgreSQL, MySQL/MariaDB, SQL Server y SQLite.

Cada motor sabe:
  - conectarse (usuario y contraseña solo en memoria; SQLite y la autenticación de Windows no los piden);
  - separar un script en sentencias según su sintaxis (';' y '/', $$...$$, DELIMITER, GO, triggers...);
  - medir una consulta (métricas de la sesión) y obtener su plan de ejecución (real cuando se puede);
  - leer la estructura de las tablas para el optimizador;
  - validar que dos consultas devuelvan exactamente lo mismo, en la misma foto de los datos;
  - renombrar a _ANT y volver atrás lo que crea un script (ver respaldo.py).

Oracle usa las mismas funciones de siempre (están en ejecutar_query.py); los demás motores tienen las suyas aquí.
Los drivers se importan solo al conectarse: si falta uno, el error dice cómo instalarlo.
"""
from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import json
import re
import time
import uuid
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import ejecutar_query as eq    # import circular: solo se usa dentro de funciones

_thick_iniciado = False


class Conexion:
    """La conexión del driver, más lo que la herramienta necesita saber: motor, versión, usuario y base.
    Todo lo demás (cursor, commit, rollback...) pasa directo al driver."""

    def __init__(self, cruda, motor: "Motor", version: str, usuario: str, base: str = ""):
        self._cruda, self.motor, self.version, self.username, self.base = cruda, motor, version, usuario, base
        self.avisos: list[str] = []          # mensajes del servidor (RAISE NOTICE, PRINT...)

    def __getattr__(self, nombre):
        return getattr(self._cruda, nombre)

    def cursor(self, *a, **k):
        return self._cruda.cursor(*a, **k)

    def commit(self):
        self._cruda.commit()

    def rollback(self):
        self._cruda.rollback()

    def close(self):
        try:
            self._cruda.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _falta_driver(paquete: str, motor: str):
    raise eq.ErrorConexion(f"Falta el driver de {motor}. Instálalo con:\n  .venv\\Scripts\\pip install {paquete}")


# =========================================================================== texto SQL (común)

def _id_char(c: str) -> bool:
    return c.isalnum() or c in "_$#@"


def fin_sentencia(texto: str, i: int, delim: str = ";", backslash: bool = False, dolar: bool = False,
                  corchetes: bool = False, backticks: bool = False, numeral: bool = False, go: bool = False,
                  comillas_dobles_texto: bool = False) -> tuple[int, int]:
    """Desde `i`, dónde termina una sentencia (fuera de textos, identificadores entre comillas y comentarios).
    Devuelve (fin, donde_sigue)."""
    n = len(texto)
    inicio_linea = i == 0 or texto[i - 1] == "\n"
    while i < n:
        c = texto[i]
        if go and inicio_linea:
            m = _GO.match(texto, i)
            if m:
                return i, m.end()
        if c == "-" and texto.startswith("--", i) or (numeral and c == "#"):
            j = texto.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and texto.startswith("/*", i):
            j = texto.find("*/", i + 2)
            i, inicio_linea = (n if j < 0 else j + 2), False
            continue
        if c == "'" or (c == '"' and comillas_dobles_texto):
            esc = backslash or (c == "'" and i > 0 and texto[i - 1] in "eE" and (i < 2 or not _id_char(texto[i - 2])))
            j = i + 1
            while j < n:
                if esc and texto[j] == "\\":
                    j += 2
                    continue
                if texto[j] == c:
                    if j + 1 < n and texto[j + 1] == c:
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
        if backticks and c == "`":
            j = texto.find("`", i + 1)
            i, inicio_linea = (n if j < 0 else j + 1), False
            continue
        if corchetes and c == "[":
            j = texto.find("]", i + 1)
            i, inicio_linea = (n if j < 0 else j + 1), False
            continue
        if dolar and c == "$" and (i == 0 or not _id_char(texto[i - 1])):
            m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", texto[i:i + 70])
            if m:
                tag = m.group(0)
                j = texto.find(tag, i + len(tag))
                i, inicio_linea = (n if j < 0 else j + len(tag)), False
                continue
        if texto.startswith(delim, i):
            return i, i + len(delim)
        if c == "\n":
            inicio_linea = True
        elif not c.isspace():
            inicio_linea = False
        i += 1
    return n, n


_GO = re.compile(r"(?im)[ \t]*GO(?:[ \t]+\d+)?[ \t]*(?:--[^\n]*)?(?:\r?\n|$)")


def quitar_literales(sql: str, backslash: bool = False, dolar: bool = False, numeral: bool = False) -> str:
    """El SQL sin textos ni comentarios (para buscar palabras clave sin falsos positivos)."""
    patrones = [r"--[^\n]*", r"/\*.*?\*/"]
    patrones.append(r"'(?:\\.|[^'\\])*'" if backslash else r"[eE]'(?:\\.|[^'\\])*'|'(?:[^']|'')*'")
    if dolar:
        patrones.insert(0, r"\$([A-Za-z_][A-Za-z0-9_]*)?\$.*?\$\1\$")
    if numeral:
        patrones.append(r"#[^\n]*")
    return re.sub("|".join(patrones), " ", sql, flags=re.S)


def _tras_with(t: str) -> str:
    """Palabra clave principal de una sentencia que empieza con WITH (SELECT, INSERT, UPDATE, DELETE...)."""
    i = re.match(r"(?is)\s*with\s+(recursive\s+)?", t).end()
    n = len(t)
    while i < n:
        p = t.find("(", i)
        if p < 0:
            break
        m = re.match(r"(?is)[^()]*?\bas\s*(not\s+)?(materialized\s*)?\(", t[i:])
        if not m:
            break
        k, prof = i + m.end(), 1
        while k < n and prof:
            prof += {"(": 1, ")": -1}.get(t[k], 0)
            k += 1
        resto = t[k:].lstrip()
        if resto.startswith(","):
            i = n - len(resto) + 1
            continue
        mm = re.match(r"([A-Za-z]+)", resto)
        return mm.group(1).upper() if mm else "SELECT"
    return "SELECT"


def _into_superior(t: str) -> bool:
    """¿Es un SELECT ... INTO (crea una tabla o asigna variables) con el INTO fuera de paréntesis?"""
    prof = 0
    for m in re.finditer(r"[()]|\binto\b|\bunion\b", t, flags=re.I):
        x = m.group(0).lower()
        if x == "(":
            prof += 1
        elif x == ")":
            prof -= 1
        elif x == "into" and prof == 0:
            return True
        elif x == "union" and prof == 0:
            return False
    return False


def etiqueta_de(comentarios: list[str]) -> str | None:
    et = None
    for com in comentarios:
        mm = re.match(r"^(?:--|#)\s*([A-Za-z0-9][\w.\-]{0,30}?)\s*[-=_]{3,}\s*$", com.strip())
        if mm:
            et = mm.group(1)
    return et


def agregar_parte(partes: list, usadas: set, comentarios: list, sql: str):
    etiqueta = re.sub(r"[^\w.\-]", "_", etiqueta_de(comentarios) or f"parte_{len(partes) + 1}")
    base, k = etiqueta, 2
    while etiqueta.lower() in usadas:
        etiqueta, k = f"{base}_{k}", k + 1
    usadas.add(etiqueta.lower())
    partes.append((etiqueta, sql))


# =========================================================================== valores y validación (común)

def canonico(v) -> str:
    """Representación de un valor para comparar resultados: 1 = 1.0 = 1.00 (mismo número), fechas en ISO."""
    if v is None:
        return "\x00"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, decimal.Decimal):
        if not v.is_finite():
            return str(v)
        return str(int(v)) if v == v.to_integral_value() else format(v.normalize(), "f")
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() and abs(v) < 1e18 else repr(v)
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "x" + bytes(v).hex()
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)
    return str(v)


def _huella_fila(fila) -> bytes:
    return hashlib.blake2b("\x1f".join(canonico(v) for v in fila).encode("utf-8"), digest_size=12).digest()


def formatear_valor(v):
    """Lo que el CSV no sabe escribir solo (el resto lo resuelve crear_formateador)."""
    if isinstance(v, memoryview):
        return bytes(v).hex()
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dt.time):
        return v.isoformat()
    return v


# =========================================================================== base

class Motor:
    clave = ""
    nombre = ""
    puerto: int | None = None
    max_id = 128
    papelera = False                  # DROP TABLE deja la tabla recuperable (solo Oracle)
    ddl_transaccional = False         # el DDL se puede deshacer con rollback
    mayusculas = None                 # cómo guarda los nombres sin comillas: "upper", "lower" o None (tal cual)
    claves_columna = ("nombre", "tipo", "precision", "escala")
    archivo_mensajes = "mensajes_servidor.txt"
    ETIQUETAS = {"lecturas_logicas": "lecturas lógicas", "lecturas_fisicas": "lecturas físicas", "cpu_s": "cpu en el servidor"}
    texto_metodo = ("ambas queries se leyeron en la misma foto de los datos y se compararon fila a fila como "
                    "multiconjunto (contando duplicados), en ambos sentidos.")

    # ------------------------------------------------------------------ conexión
    def seccion(self, cfg):
        return cfg[self.clave]

    def necesita_clave(self, o) -> bool:
        return True

    def faltantes(self, o) -> list[str]:
        faltan = [] if o.get("host", "").strip() else ["host"]
        if not o.get("base", "").strip():
            faltan.append("base de datos")
        return faltan

    def destino(self, o) -> str:
        return f"{o.get('host', '').strip()}:{o.get('puerto', '').strip() or self.puerto}/{o.get('base', '').strip()}"

    def puerto_de(self, o) -> int:
        try:
            return int(str(o.get("puerto", "")).strip() or self.puerto)
        except ValueError:
            raise eq.ErrorConfig(f"El puerto de {self.nombre} no es un número.") from None

    def timeout_s(self, o) -> float:
        try:
            return float(o.get("timeout_minutos", "0") or 0) * 60
        except ValueError:
            return 0

    def conectar(self, o, usuario: str | None, clave: str | None) -> Conexion:
        raise NotImplementedError

    def probar(self, con) -> dict:
        raise NotImplementedError

    def cancelar(self, con):
        try:
            con.cancel()
        except Exception:
            pass

    # ------------------------------------------------------------------ texto SQL
    def limpiar(self, sql: str) -> str:
        return quitar_literales(sql)

    def normalizar_id(self, nombre: str) -> str:
        if nombre[:1] in '"`[':
            return nombre[1:-1]
        return nombre.upper() if self.mayusculas == "upper" else nombre.lower() if self.mayusculas == "lower" else nombre

    def citar(self, *partes: str) -> str:
        return ".".join('"' + p.replace('"', '""') + '"' for p in partes)

    def omitir(self, linea: str) -> bool:
        """Líneas que no son SQL (comandos del cliente de consola): se saltan y se anotan."""
        return False

    def fin(self, texto: str, i: int) -> tuple[int, int]:
        return fin_sentencia(texto, i)

    def dividir(self, texto: str, omitidas: list | None = None) -> list[tuple[str, str]]:
        n, pos = len(texto), 0
        partes, usadas, comentarios = [], set(), []
        numeral = self.clave == "mysql"
        while pos < n:
            pos = re.compile(r"\s*").match(texto, pos).end()
            if pos >= n:
                break
            if texto.startswith("--", pos) or (numeral and texto.startswith("#", pos)):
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
            r = self._linea_especial(linea)
            if r == "saltar":
                pos = fin_linea
                continue
            if r == "omitir":
                if omitidas is not None:
                    omitidas.append(linea)
                pos = fin_linea
                continue
            fin, sigue = self.fin(texto, pos)
            sql = texto[pos:fin].strip()
            pos = sigue
            if sql:
                agregar_parte(partes, usadas, comentarios, sql)
            comentarios = []
        return partes

    def _linea_especial(self, linea: str) -> str | None:
        if linea in (";", "/"):
            return "saltar"
        return "omitir" if self.omitir(linea) else None

    def tipo(self, sql: str) -> str:
        t = self.limpiar(sql).strip()
        m = re.match(r"([A-Za-z]+)", t)
        p = m.group(1).upper() if m else ""
        if p == "WITH":
            p = _tras_with(t)
        if p in ("SELECT", "VALUES", "TABLE"):
            return "SELECT INTO" if p == "SELECT" and _into_superior(t) else "SELECT"
        if p in ("BEGIN", "DECLARE", "DO") and self.es_bloque(sql):
            return "BLOQUE"
        return p or "?"

    def es_consulta(self, sql: str) -> bool:
        return self.tipo(sql) == "SELECT"

    def es_bloque(self, sql: str) -> bool:
        return False

    def con_cierre(self, sql: str) -> str:
        return sql.rstrip().rstrip(";") + ";\n"

    def preparar(self, texto: str) -> str:
        sql = texto.strip()
        sql = re.sub(r";\s*$", "", sql).strip()
        limpio = self.limpiar(sql).strip()
        if not limpio:
            raise ValueError("No hay ninguna sentencia para ejecutar (el archivo está vacío o solo tiene comentarios).")
        if ";" in limpio:
            raise ValueError("Hay más de una sentencia en esta consulta (un ';' en medio).")
        if self.tipo(sql) != "SELECT":
            raise ValueError("Se esperaba una consulta SELECT / WITH.")
        return sql

    # ------------------------------------------------------------------ ejecutar una consulta
    def antes_consulta(self, con, detallado: bool) -> dict:
        return {}

    def cursor_consulta(self, con, lote: int):
        cur = con.cursor()
        try:
            cur.arraysize = lote
        except Exception:
            pass
        return cur

    def ejecutar_consulta(self, cur, sql: str, ctx: dict):
        cur.execute(sql)

    def tras_filas(self, cur, ctx: dict):
        pass

    def describir_columna(self, d, cur=None) -> dict:
        return {"nombre": getattr(d, "name", None) or d[0], "tipo": self.nombre_tipo(d[1], cur, d), "largo": d[3], "precision": d[4],
                "escala": d[5], "nulos": d[6]}

    def nombre_tipo(self, codigo, cur, d) -> str:
        return "" if codigo is None else str(getattr(codigo, "__name__", codigo))

    def despues_consulta(self, con, cur, ctx: dict, sql: str, res: dict, detallado: bool):
        """Justo después de leer las filas: completa res con las métricas de la sesión."""

    def plan(self, con, ctx: dict, res: dict) -> tuple[str, str, str]:
        """Plan de ejecución: (tipo 'real' | 'estimado' | 'no disponible', texto, notas para el encabezado)."""
        return "no disponible", "", ""

    def cerrar_consulta(self, con, cur, ctx: dict):
        try:
            cur.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ ejecutar una sentencia que modifica
    def antes_modificacion(self, con, cur, tipo: str) -> dict:
        return {}

    def ejecutar_modificacion(self, cur, sql: str) -> int | None:
        cur.execute(sql)
        return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else None

    def despues_modificacion(self, con, cur, ctx: dict, res: dict):
        pass

    def mensajes(self, con, cur, ctx: dict) -> list[str]:
        r, con.avisos = list(con.avisos), []
        return r

    def nota_rollback(self) -> str:
        return ("No se aplicó (rollback)." + (" En este motor el DDL también se deshace." if self.ddl_transaccional
                                               else " Ojo: el DDL (CREATE, DROP, TRUNCATE...) no se puede deshacer."))

    def es_no_existe(self, e: Exception) -> bool:
        return False

    # ------------------------------------------------------------------ contexto para el optimizador
    def tablas_consulta(self, con, cur, sql: str, res: dict) -> list[tuple[str, str]]:
        return self.tablas_por_nombre(cur, sql, res.get("_tablas_plan"))

    def tablas_sentencia(self, con, cur, sql: str) -> list[tuple[str, str]]:
        return self.tablas_por_nombre(cur, sql)

    def tablas_por_nombre(self, cur, sql: str, extra=None) -> list[tuple[str, str]]:
        """Tablas que nombra el SQL (FROM, JOIN, UPDATE, INTO...) y que existen en la base."""
        tablas: list[tuple[str, str]] = []
        for owner, nombre in (extra or []):
            if (owner, nombre) not in tablas:
                tablas.append((owner, nombre))
        limpio = self.limpiar(sql)
        ident = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$#@]*)'
        ref = rf"{ident}(?:\s*\.\s*{ident}){{0,2}}"
        for m in re.finditer(rf"(?i)\b(?:from|join|update|into|table|using)\s+((?:{ref})(?:\s+(?:as\s+)?{ident})?"
                             rf"(?:\s*,\s*{ref}(?:\s+(?:as\s+)?{ident})?)*)", limpio):
            for item in m.group(1).split(","):
                r = re.match(rf"\s*({ref})", item)
                if not r:
                    continue
                trozos = re.findall(ident, r.group(1))
                trozos = [self.normalizar_id(t) for t in trozos][-2:]
                owner, nombre = (trozos[0], trozos[1]) if len(trozos) == 2 else (None, trozos[0])
                if nombre.upper() in ("SELECT", "LATERAL", "ONLY", "TABLE", "UNNEST", "DUAL", "VALUES"):
                    continue
                try:
                    t = self.resolver_tabla(cur, owner, nombre)
                except Exception:
                    t = None
                if t and t not in tablas:
                    tablas.append(t)
        return tablas[:30]

    def resolver_tabla(self, cur, owner: str | None, nombre: str) -> tuple[str, str] | None:
        return None

    def lineas_entorno(self, con, cur) -> list[str]:
        return [f"- Motor: {self.nombre} {con.version}"]

    def lineas_tablas(self, cur, tablas, sql: str) -> list[str]:
        return ["No se pudieron identificar las tablas."] if not tablas else []

    def _usadas(self, sql: str) -> tuple[set[str], bool]:
        limpio = self.limpiar(sql)
        palabras = {p.upper() for p in re.findall(r"[A-Za-z_][A-Za-z0-9_$#]*", limpio)}
        return palabras, bool(re.search(r"(^|[\s,(.])\*", limpio))

    # ------------------------------------------------------------------ validación
    def iniciar_foto(self, con) -> str | None:
        """Abre una transacción de solo lectura con una foto fija de los datos. Devuelve un aviso si no se pudo."""
        con.commit()
        return None

    def terminar_foto(self, con):
        try:
            con.rollback()
        except Exception:
            pass

    def validar(self, con, sql_orig: str, sql_opt: str) -> dict:
        return validar_en_cliente(con, sql_orig, sql_opt)

    # ------------------------------------------------------------------ respaldo (_ANT): ver respaldo.py
    def esquema(self, cur) -> str:
        raise NotImplementedError

    def patrones_creacion(self):
        ident = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$#@]*)'
        nom = rf"({ident})(?:\s*\.\s*({ident}))?(?:\s*\.\s*({ident}))?"
        return [
            ("TABLE", re.compile(rf"(?i)\bcreate\s+(?:or\s+replace\s+)?(?:(temp|temporary|unlogged|global\s+temporary)\s+)?"
                                 rf"table\s+(?:if\s+not\s+exists\s+)?{nom}")),
            ("INDEX", re.compile(rf"(?i)\bcreate\s+(?:unique\s+)?(?:(?:clustered|nonclustered|fulltext|spatial)\s+)?index\s+"
                                 rf"(?:concurrently\s+)?(?:if\s+not\s+exists\s+)?{nom}\s+on\s+(?:only\s+)?{nom}")),
            ("SEQUENCE", re.compile(rf"(?i)\bcreate\s+(?:(?:temp|temporary)\s+)?sequence\s+(?:if\s+not\s+exists\s+)?{nom}")),
            ("VIEW", re.compile(rf"(?i)\bcreate\s+(?:(?:temp|temporary)\s+)?view\s+(?:if\s+not\s+exists\s+)?{nom}")),
        ]

    def es_temporal(self, nombre: str, modificador: str | None) -> bool:
        return bool(modificador and modificador.lower().startswith("temp"))

    def largo_max(self, cur) -> int:
        return self.max_id

    def existe(self, cur, tipo: str, owner: str, nombre: str, tabla: str | None = None) -> bool:
        raise NotImplementedError

    def nombre_ocupado(self, cur, owner: str, nombre: str, tipo: str = "TABLE", tabla: str | None = None) -> bool:
        return self.existe(cur, tipo, owner, nombre, tabla)

    def tabla_de_indice(self, cur, owner: str, nombre: str, tabla: str | None = None) -> tuple[str, str] | None:
        return (owner, tabla) if tabla else None

    def dependientes(self, cur, owner: str, tabla: str, largo: int) -> list[dict]:
        return []

    def tamano(self, cur, esquema: str, owner: str, tabla: str) -> tuple[int | None, float | None]:
        return None, None

    def permisos(self, cur, owner: str, tabla: str) -> set:
        return set()

    def sql_renombrar(self, cur, o: dict, desde: str, hacia: str) -> list[str]:
        raise NotImplementedError

    def sql_drop(self, o: dict, nombre: str) -> str:
        return f"drop {o['tipo'].lower()} {self.citar(o['owner'], nombre)}"

    def es_error_dependencia(self, e: Exception) -> bool:
        return False

    def texto_borrado(self) -> str:
        return "queda en la papelera de Oracle" if self.papelera else "se borra"


# =========================================================================== validación en el cliente (todos menos Oracle)

def _leer_resultado(con, sql: str, quiero: set | None = None, limite: int = 15):
    """Lee una consulta completa: (columnas, filas, conteo de huellas) o, con `quiero`, una muestra de esas filas."""
    M = con.motor
    cur = M.cursor_consulta(con, 5000)
    try:
        cur.execute(sql)
        desc = [M.describir_columna(d, cur) for d in cur.description]
        cont, n, muestra = Counter(), 0, []
        while True:
            if eq.CANCELAR.is_set():
                raise eq.Cancelada("Cancelada por el usuario")
            lote = cur.fetchmany(5000)
            if not lote:
                break
            for fila in lote:
                h = _huella_fila(fila)
                if quiero is None:
                    cont[h] += 1
                elif h in quiero and len(muestra) < limite:
                    muestra.append(fila)
            n += len(lote)
        M.tras_filas(cur, {})
        return desc, n, cont, muestra
    finally:
        M.cerrar_consulta(con, cur, {})


def validar_en_cliente(con, sql_orig: str, sql_opt: str) -> dict:
    """Ejecuta ambas queries en la misma foto de datos y compara sus filas como multiconjunto (contando duplicados)."""
    M = con.motor
    t0 = time.perf_counter()
    r = {"advertencias": [], "muestra": [], "metodo_texto": M.texto_metodo}
    aviso = M.iniciar_foto(con)
    if aviso:
        r["advertencias"].append(aviso)
    try:
        eq.log.info("Validación 1/2: ejecutando la original y la optimizada en la misma foto de los datos...")
        c1, n1, k1, _ = _leer_resultado(con, sql_orig)
        c2, n2, k2, _ = _leer_resultado(con, sql_opt)
        dif_cols = []
        if len(c1) != len(c2):
            dif_cols.append(f"cantidad de columnas distinta: original {len(c1)}, optimizada {len(c2)}")
        for i, (a, b) in enumerate(zip(c1, c2), start=1):
            for k in M.claves_columna:
                if a.get(k) != b.get(k):
                    dif_cols.append(f"columna {i} ({a['nombre']}): {k} {a.get(k)} ≠ {b.get(k)}")
            if "largo" not in M.claves_columna and a.get("largo") != b.get("largo") and a.get("largo") and b.get("largo"):
                r["advertencias"].append(f"columna {i} ({a['nombre']}): el largo informado cambió ({a['largo']} → {b['largo']}).")
        r["columnas"] = [c["nombre"] for c in c1]
        r["diferencias_columnas"] = dif_cols
        solo_o, solo_p = k1 - k2, k2 - k1
        r.update(filas_original=n1, filas_optimizada=n2, solo_en_original=sum(solo_o.values()),
                 solo_en_optimizada=sum(solo_p.values()))
        if (solo_o or solo_p) and len(c1) == len(c2):
            eq.log.info("Validación 2/2: hay diferencias; guardando una muestra...")
            nombres = [c["nombre"] for c in c1]
            for etiqueta, q, quiero in (("SOLO_EN_ORIGINAL", sql_orig, set(solo_o)), ("SOLO_EN_OPTIMIZADA", sql_opt, set(solo_p))):
                if quiero:
                    for fila in _leer_resultado(con, q, quiero)[3]:
                        r["muestra"].append({"origen": etiqueta, **{c: ("NULL" if v is None else str(v)) for c, v in zip(nombres, fila)}})
    finally:
        M.terminar_foto(con)
    o1, o2 = eq._orden_final(sql_orig), eq._orden_final(sql_opt)
    if o1 and o1 != o2:
        r["advertencias"].append("La original termina con ORDER BY y la optimizada no lo conserva igual: "
                                 "el orden de filas podría cambiar.")
    r["equivalente"] = (not r["diferencias_columnas"] and r["filas_original"] == r["filas_optimizada"]
                        and r["solo_en_original"] == 0 and r["solo_en_optimizada"] == 0)
    r["motivo"] = ("Mismas columnas, misma cantidad de filas y 0 diferencias en ambos sentidos." if r["equivalente"]
                   else "Las queries no devuelven la misma cantidad de columnas." if len(c1) != len(c2)
                   else "Hay diferencias: NO usar la versión optimizada.")
    r["duracion_s"] = round(time.perf_counter() - t0, 1)
    eq.log.info("Validación terminada: %s", "EQUIVALENTES" if r["equivalente"] else "NO EQUIVALENTES")
    return r


def _hash_corto(texto: str) -> str:
    return str(int(hashlib.md5(texto.encode("utf-8")).hexdigest()[:8], 16))


def _num(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


# =========================================================================== Oracle (el código de siempre)

class Oracle(Motor):
    clave, nombre, puerto, max_id = "oracle", "Oracle", 1521, 30
    papelera, mayusculas = True, "upper"
    claves_columna = ("nombre", "tipo", "largo", "precision", "escala")
    archivo_mensajes = "dbms_output.txt"
    texto_metodo = ("ambas queries en la misma transacción READ ONLY; comparación como multiconjunto "
                    "(agrupando todas las columnas con COUNT(*), en ambos sentidos), según el manual de equivalencias.")

    def faltantes(self, o):
        return eq.faltantes_oracle(o)

    def destino(self, o):
        return o.get("dsn", "").strip() or (f"{o.get('host', '').strip()}:{o.get('puerto', '1521').strip()}/"
                                            f"{o.get('service_name', '').strip() or o.get('sid', '').strip()}")

    def conectar(self, o, usuario, clave):
        global _thick_iniciado
        try:
            import oracledb
        except ImportError:
            _falta_driver("oracledb", "Oracle")
        oracledb.defaults.fetch_lobs = False      # CLOB/BLOB llegan como texto/bytes
        oracledb.defaults.fetch_decimals = True   # NUMBER sin pérdida de precisión
        thick = o.getboolean("modo_thick", fallback=False)
        if thick and not _thick_iniciado:
            oracledb.init_oracle_client(lib_dir=o.get("instant_client_dir", "").strip() or None)
            _thick_iniciado = True
        dsn = eq.armar_dsn(o)
        eq.log.info("Conectando a %s como %s (modo %s)...", dsn, usuario, "thick" if thick else "thin")
        try:
            cruda = oracledb.connect(user=usuario, password=clave, dsn=dsn, tcp_connect_timeout=15)
        except oracledb.DatabaseError as e:
            msg = str(e)
            if "ORA-01017" in msg:
                raise eq.ErrorConexion("Usuario o contraseña inválidos.") from None
            if "ORA-28001" in msg:
                raise eq.ErrorConexion("La contraseña expiró: cámbiala y vuelve a ingresar.") from None
            if any(c in msg for c in ("DPY-6005", "DPY-4011", "timed out", "10060", "getaddrinfo", "DPY-6000")):
                raise eq.ErrorConexion(f"No se pudo llegar al servidor. ¿Está la VPN activa?\n{msg}") from None
            if "DPY-3010" in msg or "DPY-3001" in msg:
                raise eq.ErrorConexion(f"Esta BD requiere modo thick (Oracle Instant Client).\n{msg}") from None
            raise eq.ErrorConexion(msg) from None
        t = self.timeout_s(o)
        if t > 0:
            cruda.call_timeout = int(t * 1000)
        eq.log.info("Conectado. Versión de Oracle: %s", cruda.version)
        return Conexion(cruda, self, cruda.version, cruda.username)

    def probar(self, con):
        r = eq.probar_conexion(con)
        r["ayuda"] = ("Funciona igual. Para ver el plan real, pide al DBA permiso SELECT sobre las vistas marcadas "
                      "(o el rol SELECT_CATALOG_ROLE).")
        return r

    # texto
    def limpiar(self, sql):
        return eq._sin_literales_ni_comentarios(sql)

    def dividir(self, texto, omitidas=None):
        return eq.dividir_sentencias(texto, omitidas)

    def tipo(self, sql):
        return eq.tipo_sentencia(sql)

    def es_bloque(self, sql):
        return eq.es_bloque_plsql(sql)

    def con_cierre(self, sql):
        return sql + ("\n/\n" if self.es_bloque(sql) or self.tipo(sql) == "PL/SQL" else ";\n")

    def preparar(self, texto):
        return eq.preparar_sql(texto)

    # consulta
    def antes_consulta(self, con, detallado):
        cur = con.cursor()
        if detallado:
            cur.execute("alter session set statistics_level = ALL")
        return {"cur": cur, "antes": eq.snapshot_sesion(cur)}

    def cursor_consulta(self, con, lote):
        cur = con.cursor()
        cur.arraysize = max(100, min(lote, 50000))  # fuera de este rango Oracle falla o no gana nada
        cur.prefetchrows = cur.arraysize
        return cur

    def ejecutar_consulta(self, cur, sql, ctx):
        ctx["sql_id_calc"] = eq.calcular_sql_id(sql)
        cur.execute(sql)

    def describir_columna(self, d, cur=None):
        return eq.describir_columna(d)

    def despues_consulta(self, con, cur, ctx, sql, res, detallado):
        c2 = ctx["cur"]
        sql_id, child = eq.obtener_cursor_ejecutado(c2, ctx["sql_id_calc"])
        despues = eq.snapshot_sesion(c2)
        res.update(sql_id_calculado=ctx["sql_id_calc"], sql_id=sql_id, child_number=child)
        antes = ctx["antes"]
        if antes and despues:
            res["estadisticas_sesion"] = {k: despues.get(k, 0) - antes.get(k, 0) for k in eq.STATS_SESION if k in despues}
        else:
            res["advertencias"].append("Sin permisos sobre v$mystat: no hay estadísticas de sesión.")
        vs = eq.stats_v_sql(c2, sql_id, child)
        if vs:
            res["v_sql"] = vs
            res["plan_hash_value"] = vs.get("plan_hash_value")
        else:
            res["advertencias"].append("Sin datos de v$sql (permisos o cursor ya no está en memoria).")
        res["_plan_args"] = (sql, sql_id, child, detallado)
        return None

    def plan(self, con, ctx, res):
        sql, sql_id, child, detallado = res.pop("_plan_args")
        tipo, plan = eq.plan_ejecucion(ctx["cur"], con, sql, sql_id, child, detallado)
        if tipo != "real":
            res["advertencias"].append(f"Plan de ejecución {tipo}: pide al DBA permiso SELECT sobre "
                                       "v$session, v$sql, v$sql_plan y v$sql_plan_statistics_all para ver el plan real.")
        notas = (f"sql_id: {sql_id}   plan_hash_value: {res.get('plan_hash_value', '-')}\n"
                 + ("Columnas clave: Starts, E-Rows (estimadas) vs A-Rows (reales), A-Time, Buffers, Reads.\n"
                    "Una gran diferencia entre E-Rows y A-Rows suele indicar estadísticas desactualizadas.\n"
                    if tipo == "real" and detallado else ""))
        if detallado:
            ctx["cur"].execute("alter session set statistics_level = TYPICAL")
        return tipo, plan, notas

    def cerrar_consulta(self, con, cur, ctx):
        for c in (cur, ctx.get("cur")):
            try:
                c and c.close()
            except Exception:
                pass

    # modificación
    def antes_modificacion(self, con, cur, tipo):
        if tipo == "PL/SQL":
            try:
                cur.callproc("dbms_output.enable", [None])
            except Exception:
                pass
        return {"antes": eq.snapshot_sesion(cur), "tipo": tipo}

    def despues_modificacion(self, con, cur, ctx, res):
        antes = ctx["antes"]
        despues = eq.snapshot_sesion(cur) if antes else None
        if antes and despues:
            res["estadisticas_sesion"] = {k: despues.get(k, 0) - antes.get(k, 0) for k in eq.STATS_SESION if k in despues}

    def mensajes(self, con, cur, ctx):
        if ctx.get("tipo") != "PL/SQL":
            return []
        try:
            return eq.leer_dbms_output(cur)
        except Exception:
            return []

    def nota_rollback(self):
        return "No se aplicó (rollback). Ojo: en Oracle las sentencias DDL (TRUNCATE, CREATE, DROP...) no se pueden deshacer."

    def es_no_existe(self, e):
        return bool(re.search(r"ORA-(00942|01418|02289|04043)", str(e)))

    # contexto
    def tablas_consulta(self, con, cur, sql, res):
        return eq.objetos_de_la_query(cur, con, sql, res.get("sql_id"), res.get("child_number"))

    def tablas_sentencia(self, con, cur, sql):
        return eq.tablas_de_sentencia(cur, con, sql)

    def lineas_entorno(self, con, cur):
        return eq._lineas_entorno(cur, con.version)

    def lineas_tablas(self, cur, tablas, sql):
        return eq._lineas_tablas(cur, tablas, sql)

    def validar(self, con, sql_orig, sql_opt):
        r = eq.validar_equivalencia(con, sql_orig, sql_opt)
        r["metodo_texto"] = self.texto_metodo
        return r

    # respaldo: lo implementa respaldo.py con el diccionario de Oracle (ver respaldo._Oracle)


# =========================================================================== PostgreSQL

class PostgreSQL(Motor):
    clave, nombre, puerto, max_id = "postgresql", "PostgreSQL", 5432, 63
    ddl_transaccional, mayusculas = True, "lower"
    ETIQUETAS = {"lecturas_logicas": "bloques leídos (buffers)", "lecturas_fisicas": "bloques leídos de disco",
                 "cpu_s": "cpu en el servidor"}
    texto_metodo = ("ambas queries en una misma transacción REPEATABLE READ READ ONLY (misma foto de los datos); "
                    "comparación fila a fila como multiconjunto (contando duplicados), en ambos sentidos.")

    def conectar(self, o, usuario, clave):
        try:
            import psycopg
        except ImportError:
            _falta_driver("\"psycopg[binary]\"", "PostgreSQL")
        params = dict(host=o.get("host", "").strip(), port=self.puerto_de(o), dbname=o.get("base", "").strip(),
                      user=usuario, password=clave, connect_timeout=15, application_name="Optimizador")
        if o.get("sslmode", "").strip():
            params["sslmode"] = o.get("sslmode").strip()
        eq.log.info("Conectando a PostgreSQL %s como %s...", self.destino(o), usuario)
        try:
            cruda = psycopg.connect(**params)
        except psycopg.OperationalError as e:
            msg = str(e)
            if "password authentication failed" in msg or "autentificación password falló" in msg:
                raise eq.ErrorConexion("Usuario o contraseña inválidos.") from None
            if any(x in msg for x in ("timeout", "Connection refused", "could not translate", "No route", "10061", "10060")):
                raise eq.ErrorConexion(f"No se pudo llegar al servidor. ¿Está la VPN activa o el puerto abierto?\n{msg}") from None
            raise eq.ErrorConexion(msg) from None
        con = Conexion(cruda, self, cruda.info.parameter_status("server_version") or str(cruda.info.server_version),
                       usuario, o.get("base", "").strip())
        cruda.add_notice_handler(lambda d: con.avisos.append(d.message_primary or ""))
        with cruda.cursor() as cur:
            if o.get("esquema", "").strip():
                cur.execute("select set_config('search_path', %s, false)", (o.get("esquema").strip(),))
            t = self.timeout_s(o)
            if t > 0:
                cur.execute("select set_config('statement_timeout', %s, false)", (str(int(t * 1000)),))
        cruda.commit()
        eq.log.info("Conectado. Versión de PostgreSQL: %s", con.version)
        return con

    def probar(self, con):
        cur = con.cursor()
        cur.execute("select current_database(), current_user, coalesce(inet_server_addr()::text, 'local')")
        bd, usr, host = cur.fetchone()
        con.commit()
        pruebas = {"plan real (EXPLAIN ANALYZE, BUFFERS)": "explain (analyze, buffers, format json) select 1",
                   "estadísticas de las tablas (pg_stat_user_tables)": "select count(*) from pg_stat_user_tables",
                   "estadísticas de columnas (pg_stats)": "select count(*) from pg_stats"}
        return {"bd": bd, "usuario": usr, "servidor": host, "version": con.version, "permisos": _probar_permisos(con, pruebas),
                "ayuda": "Funciona igual; lo marcado solo deja el informe para el optimizador con menos detalle."}

    def cancelar(self, con):
        try:
            con._cruda.cancel_safe()
        except Exception:
            try:
                con._cruda.cancel()
            except Exception:
                pass

    def limpiar(self, sql):
        return quitar_literales(sql, dolar=True)

    def omitir(self, linea):
        return linea.startswith("\\")

    def fin(self, texto, i):
        return fin_sentencia(texto, i, dolar=True)

    def es_bloque(self, sql):
        return bool(re.match(r"(?is)\s*do\b", self.limpiar(sql)))

    def cursor_consulta(self, con, lote):
        cur = con._cruda.cursor(name=f"opt_{uuid.uuid4().hex[:10]}")
        cur.itersize = lote
        return cur

    def nombre_tipo(self, codigo, cur, d):
        disp = getattr(d, "type_display", None)
        if disp:
            return disp
        try:
            return cur.adapters.types.get(codigo).name
        except Exception:
            return str(codigo)

    def describir_columna(self, d, cur=None):
        return {"nombre": d.name, "tipo": self.nombre_tipo(d.type_code, cur, d), "largo": d.display_size,
                "precision": d.precision, "escala": d.scale, "nulos": None}

    def cerrar_consulta(self, con, cur, ctx):
        try:
            cur.close()
        except Exception:
            pass

    def despues_consulta(self, con, cur, ctx, sql, res, detallado):
        con.commit()                       # termina la transacción del cursor (ya se leyó todo)
        res["_plan_args"] = (sql, detallado)
        return None

    def plan(self, con, ctx, res):
        sql, detallado = res.pop("_plan_args")
        c = con.cursor()
        try:
            opciones = "analyze, buffers, verbose, format json" if detallado else "verbose, format json"
            try:
                c.execute(f"explain ({opciones}) {sql}")
                datos = c.fetchone()[0]
            except Exception as e:
                con.rollback()
                if not detallado:
                    raise
                eq.log.warning("EXPLAIN ANALYZE falló (%s); uso el plan estimado.", str(e).splitlines()[0])
                detallado = False
                c.execute(f"explain (verbose, format json) {sql}")
                datos = c.fetchone()[0]
            con.rollback()                 # EXPLAIN ANALYZE ejecuta la consulta: no debe dejar nada
        finally:
            c.close()
        if isinstance(datos, str):
            datos = json.loads(datos)
        raiz = datos[0]
        tablas: list[tuple[str, str]] = []
        lineas, forma = [], []
        _pg_render(raiz["Plan"], 0, lineas, forma, tablas)
        res["_tablas_plan"] = tablas
        res["plan_hash_value"] = _hash_corto("|".join(forma))
        p = raiz["Plan"]
        if detallado:
            hit, read = p.get("Shared Hit Blocks"), p.get("Shared Read Blocks")
            res["estadisticas_sesion"] = {k: v for k, v in {
                "shared hit blocks": hit, "shared read blocks": read, "temp read blocks": p.get("Temp Read Blocks"),
                "temp written blocks": p.get("Temp Written Blocks"), "execution time ms": raiz.get("Execution Time"),
                "planning time ms": raiz.get("Planning Time")}.items() if v is not None}
            res["metricas"] = {"lecturas_logicas": (hit or 0) + (read or 0) if hit is not None else None,
                               "lecturas_fisicas": read, "cpu_s": None}
            res["advertencias"].append("El plan real y los bloques leídos se midieron en una segunda ejecución "
                                       "(EXPLAIN ANALYZE); la duración es la de la ejecución que generó el CSV.")
            notas = ("Plan medido con EXPLAIN (ANALYZE, BUFFERS) en una segunda ejecución.\n"
                     "Columnas clave: filas estimadas vs reales (×loops), tiempo real y buffers (hit = memoria, read = disco).\n")
            tipo = "real"
        else:
            res["metricas"] = {"lecturas_logicas": None, "lecturas_fisicas": None, "cpu_s": None}
            notas, tipo = "Plan estimado (EXPLAIN sin ANALYZE).\n", "estimado"
        texto = "\n".join(lineas)
        if raiz.get("Planning Time") is not None:
            texto += f"\n\nPlanning Time: {raiz['Planning Time']:.3f} ms"
        if raiz.get("Execution Time") is not None:
            texto += f"\nExecution Time: {raiz['Execution Time']:.3f} ms"
        return tipo, texto, notas

    def es_no_existe(self, e):
        return getattr(e, "sqlstate", None) in ("42P01", "42704")

    def es_error_dependencia(self, e):
        return getattr(e, "sqlstate", None) == "2BP01"

    def antes_modificacion(self, con, cur, tipo):
        con.avisos.clear()
        return {}

    def resolver_tabla(self, cur, owner, nombre):
        cur.execute("select n.nspname, c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                    "where c.relname = %s and c.relkind in ('r','p','m','v','f') and "
                    "(%s::text is null and n.nspname = any(current_schemas(false)) or n.nspname = %s) "
                    "order by array_position(current_schemas(false), n.nspname) nulls last limit 1",
                    (nombre, owner, owner))
        f = cur.fetchone()
        return (f[0], f[1]) if f else None

    def tablas_por_nombre(self, cur, sql, extra=None):
        try:
            return super().tablas_por_nombre(cur, sql, extra)
        finally:
            try:
                cur.connection.rollback()
            except Exception:
                pass

    def lineas_entorno(self, con, cur):
        cur.execute("select name, setting, coalesce(unit, '') from pg_settings where name in ('work_mem', 'shared_buffers', "
                    "'effective_cache_size', 'random_page_cost', 'seq_page_cost', 'default_statistics_target', 'jit', "
                    "'max_parallel_workers_per_gather', 'enable_hashjoin', 'enable_mergejoin', 'enable_nestloop', "
                    "'enable_seqscan', 'plan_cache_mode', 'DateStyle', 'TimeZone', 'server_encoding', 'lc_collate', "
                    "'search_path') order by name")
        conf = ", ".join(f"{n}={s}{u}" for n, s, u in cur.fetchall())
        cur.execute("select datcollate from pg_database where datname = current_database()")
        col = cur.fetchone()
        con.commit()
        return [f"- Versión de PostgreSQL: {con.version}", f"- Collation de la base: {col[0] if col else '-'}",
                f"- Configuración relevante: {conf}"]

    def lineas_tablas(self, cur, tablas, sql):
        palabras, todas = self._usadas(sql)
        L = [] if tablas else ["No se pudieron identificar las tablas."]
        for owner, tabla in tablas:
            L += [f"### {owner}.{tabla}", ""]
            cur.execute("select c.oid, c.reltuples::bigint, c.relpages, pg_total_relation_size(c.oid), "
                        "greatest(s.last_analyze, s.last_autoanalyze), c.relkind, c.relpersistence "
                        "from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                        "left join pg_stat_all_tables s on s.relid = c.oid where n.nspname = %s and c.relname = %s", (owner, tabla))
            t = cur.fetchone()
            if not t:
                L += ["- No visible.", ""]
                continue
            oid, filas, pags, bytes_, analizado, kind, pers = t
            L.append(f"- Filas (estadísticas): {filas if filas is not None and filas >= 0 else 'sin analizar'} · páginas: {pags} · "
                     f"tamaño total: {eq.tam_legible(bytes_ or 0)} · estadísticas del: {analizado or 'nunca'} · "
                     f"particionada: {'sí' if kind == 'p' else 'no'} · {'unlogged' if pers == 'u' else 'temporal' if pers == 't' else 'normal'}"
                     + (" · es una vista" if kind == "v" else " · vista materializada" if kind == "m" else ""))
            cur.execute("select a.attname, format_type(a.atttypid, a.atttypmod), not a.attnotnull, st.n_distinct, st.null_frac "
                        "from pg_attribute a left join pg_stats st on st.schemaname = %s and st.tablename = %s and st.attname = a.attname "
                        "where a.attrelid = %s and a.attnum > 0 and not a.attisdropped order by a.attnum", (owner, tabla, oid))
            cols = [c for c in cur.fetchall() if todas or c[0].upper() in palabras]
            if cols:
                L.append("- Columnas" + ("" if todas else " usadas en la query") + " (tipo, NULL permitido, valores distintos, fracción de nulos):")
                for n, tp, nul, nd, nf in cols:
                    dist = "-" if nd is None else (f"{nd:.0f}" if nd >= 0 else f"{-nd:.0%} de las filas")
                    L.append(f"  - {n} {tp} {'NULL' if nul else 'NOT NULL'} · distintos={dist} · nulos={'-' if nf is None else f'{nf:.1%}'}")
            cur.execute("select conname, contype, pg_get_constraintdef(oid), convalidated from pg_constraint "
                        "where conrelid = %s and contype in ('p','u','f','x') order by contype, conname", (oid,))
            cons = cur.fetchall()
            nombres = {"p": "PK", "u": "UNIQUE", "f": "FK", "x": "EXCLUDE"}
            L += ["- Constraints:"] + [f"  - {nombres[tp]} {n}: {d}{'' if v else ' (NOT VALID)'}" for n, tp, d, v in cons] if cons \
                else ["- Constraints PK/UNIQUE/FK: ninguna visible"]
            cur.execute("select indexrelid::regclass::text, pg_get_indexdef(indexrelid), indisvalid from pg_index "
                        "where indrelid = %s order by 1", (oid,))
            idx = cur.fetchall()
            L += ["- Índices:"] + [f"  - {d}{'' if v else ' (INVÁLIDO)'}" for _, d, v in idx] if idx else ["- Índices: ninguno visible"]
            L.append("")
        cur.connection.rollback()
        return L

    def iniciar_foto(self, con):
        import psycopg
        con.commit()
        con._cruda.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        con._cruda.read_only = True
        return None

    def terminar_foto(self, con):
        try:
            con._cruda.rollback()
        finally:
            con._cruda.isolation_level = None
            con._cruda.read_only = None

    # respaldo
    def esquema(self, cur):
        cur.execute("select current_schema()")
        return cur.fetchone()[0]

    _KIND = {"TABLE": ("r", "p"), "INDEX": ("i", "I"), "SEQUENCE": ("S",), "VIEW": ("v",)}

    def existe(self, cur, tipo, owner, nombre, tabla=None):
        cur.execute("select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = %s and c.relname = %s and c.relkind = any(%s)", (owner, nombre, list(self._KIND[tipo])))
        return cur.fetchone()[0] > 0

    def nombre_ocupado(self, cur, owner, nombre, tipo="TABLE", tabla=None):
        cur.execute("select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = %s and c.relname = %s", (owner, nombre))
        return cur.fetchone()[0] > 0

    def tabla_de_indice(self, cur, owner, nombre, tabla=None):
        cur.execute("select tn.nspname, t.relname from pg_index i join pg_class ci on ci.oid = i.indexrelid "
                    "join pg_namespace n on n.oid = ci.relnamespace join pg_class t on t.oid = i.indrelid "
                    "join pg_namespace tn on tn.oid = t.relnamespace where n.nspname = %s and ci.relname = %s", (owner, nombre))
        f = cur.fetchone()
        return (f[0], f[1]) if f else None

    def dependientes(self, cur, owner, tabla, largo):
        """Restricciones PK/UNIQUE/EXCLUDE (su índice tiene el mismo nombre) e índices propios: sus nombres son
        únicos en el esquema y chocarían al crear la tabla otra vez. Las FK y CHECK son por tabla: no chocan."""
        oid = f"{self.citar(owner, tabla)}"
        cur.execute("select conname from pg_constraint where conrelid = %s::regclass and contype in ('p','u','x') order by 1", (oid,))
        r = [{"tipo": "CONSTRAINT", "owner": owner, "nombre": c, "respaldo": _respaldo(c, largo, "_ant")} for (c,) in cur.fetchall()]
        cur.execute("select ci.relname from pg_index i join pg_class ci on ci.oid = i.indexrelid where i.indrelid = %s::regclass "
                    "and not exists (select 1 from pg_constraint k where k.conindid = i.indexrelid and k.conrelid = i.indrelid "
                    "and k.contype in ('p','u','x')) order by 1", (oid,))
        r += [{"tipo": "INDEX", "owner": owner, "nombre": i, "respaldo": _respaldo(i, largo, "_ant")} for (i,) in cur.fetchall()]
        return r

    def tamano(self, cur, esquema, owner, tabla):
        cur.execute("select c.reltuples::bigint, pg_total_relation_size(c.oid) from pg_class c join pg_namespace n "
                    "on n.oid = c.relnamespace where n.nspname = %s and c.relname = %s", (owner, tabla))
        f = cur.fetchone()
        if not f:
            return None, None
        return (f[0] if f[0] is not None and f[0] >= 0 else None), round((f[1] or 0) / 1048576, 1)

    def permisos(self, cur, owner, tabla):
        cur.execute("select grantee, privilege_type from information_schema.role_table_grants where table_schema = %s "
                    "and table_name = %s and grantee <> (select pg_get_userbyid(c.relowner) from pg_class c join pg_namespace n "
                    "on n.oid = c.relnamespace where n.nspname = %s and c.relname = %s)", (owner, tabla, owner, tabla))
        return set(cur.fetchall())

    def sql_renombrar(self, cur, o, desde, hacia):
        tipo, owner = o["tipo"], o["owner"]
        if tipo == "TABLE":
            L = [f"alter table {self.citar(owner, o[desde])} rename to {self.citar(o[hacia])}"]
            L += [f"alter table {self.citar(owner, o[hacia])} rename constraint {self.citar(x[desde])} to {self.citar(x[hacia])}"
                  for x in o.get("dependientes", []) if x["tipo"] == "CONSTRAINT"]
            L += [f"alter index {self.citar(owner, x[desde])} rename to {self.citar(x[hacia])}"
                  for x in o.get("dependientes", []) if x["tipo"] == "INDEX"]
            return L
        palabra = {"INDEX": "index", "SEQUENCE": "sequence", "VIEW": "view"}[tipo]
        return [f"alter {palabra} {self.citar(owner, o[desde])} rename to {self.citar(o[hacia])}"]


def _pg_render(nodo, nivel, L, forma, tablas):
    tipo = nodo.get("Node Type", "?")
    partes = [tipo]
    if nodo.get("Join Type") and "Join" in tipo or tipo == "Nested Loop" and nodo.get("Join Type"):
        partes[0] = f"{tipo} ({nodo['Join Type']})"
    if nodo.get("Relation Name"):
        rel = f"{nodo.get('Schema', '')}.{nodo['Relation Name']}".lstrip(".")
        partes.append(f"on {rel}" + (f" {nodo['Alias']}" if nodo.get("Alias") and nodo["Alias"] != nodo["Relation Name"] else ""))
        if nodo.get("Schema") and (nodo["Schema"], nodo["Relation Name"]) not in tablas:
            tablas.append((nodo["Schema"], nodo["Relation Name"]))
    if nodo.get("Index Name"):
        partes.append(f"using {nodo['Index Name']}")
    if nodo.get("CTE Name"):
        partes.append(f"CTE {nodo['CTE Name']}")
    forma.append(f"{nivel}:{partes[0]}:{nodo.get('Relation Name', '')}:{nodo.get('Index Name', '')}")
    est = f"filas estimadas={nodo.get('Plan Rows')}"
    if nodo.get("Actual Rows") is not None:
        loops = nodo.get("Actual Loops", 1)
        est += f" · reales={nodo['Actual Rows']}" + (f" ×{loops} loops" if loops != 1 else "")
        if nodo.get("Actual Total Time") is not None:
            est += f" · tiempo={nodo['Actual Total Time']:.3f} ms"
    if nodo.get("Shared Hit Blocks") is not None:
        est += f" · buffers hit={nodo.get('Shared Hit Blocks')} read={nodo.get('Shared Read Blocks')}"
        if nodo.get("Temp Read Blocks") or nodo.get("Temp Written Blocks"):
            est += f" temp={nodo.get('Temp Read Blocks', 0)}/{nodo.get('Temp Written Blocks', 0)}"
    est += f" · costo={nodo.get('Total Cost')}"
    sangria = "  " * nivel + ("-> " if nivel else "")
    L.append(f"{sangria}{' '.join(partes)}  ({est})")
    for k in ("Index Cond", "Recheck Cond", "Hash Cond", "Merge Cond", "Join Filter", "Filter", "Sort Key", "Group Key"):
        if nodo.get(k):
            v = nodo[k] if isinstance(nodo[k], str) else ", ".join(map(str, nodo[k]))
            L.append(f"{'  ' * (nivel + 1)}   {k}: {v}")
    for k in ("Rows Removed by Filter", "Rows Removed by Join Filter", "Rows Removed by Index Recheck"):
        if nodo.get(k):
            L.append(f"{'  ' * (nivel + 1)}   {k}: {nodo[k]}")
    if nodo.get("Sort Method"):
        L.append(f"{'  ' * (nivel + 1)}   Sort Method: {nodo['Sort Method']} {nodo.get('Sort Space Used', '')} kB "
                 f"({nodo.get('Sort Space Type', '')})")
    if nodo.get("Workers Launched") is not None:
        L.append(f"{'  ' * (nivel + 1)}   Workers: {nodo.get('Workers Launched')} de {nodo.get('Workers Planned')}")
    for h in nodo.get("Plans", []):
        _pg_render(h, nivel + 1, L, forma, tablas)


def _respaldo(nombre: str, largo: int, sufijo: str = "_ANT") -> str:
    return nombre[:largo - len(sufijo)] + sufijo


def _probar_permisos(con, pruebas: dict) -> list[dict]:
    r = []
    for nombre, q in pruebas.items():
        cur = con.cursor()
        try:
            cur.execute(q)
            try:
                cur.fetchall()
            except Exception:
                pass
            r.append({"nombre": nombre, "ok": True, "detalle": ""})
        except Exception as e:
            r.append({"nombre": nombre, "ok": False, "detalle": str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__})
        finally:
            try:
                cur.close()
            except Exception:
                pass
            try:
                con.rollback()
            except Exception:
                pass
    return r


# =========================================================================== MySQL / MariaDB

class MySQL(Motor):
    clave, nombre, puerto, max_id = "mysql", "MySQL / MariaDB", 3306, 64
    claves_columna = ("nombre", "tipo", "escala")
    ETIQUETAS = {"lecturas_logicas": "filas leídas por el motor", "lecturas_fisicas": "tablas temporales en disco",
                 "cpu_s": "cpu en el servidor"}
    texto_metodo = ("ambas queries en una misma transacción READ ONLY con CONSISTENT SNAPSHOT (misma foto de los datos "
                    "en InnoDB); comparación fila a fila como multiconjunto (contando duplicados), en ambos sentidos.")
    _STATUS = ("Handler_read_first", "Handler_read_key", "Handler_read_last", "Handler_read_next", "Handler_read_prev",
               "Handler_read_rnd", "Handler_read_rnd_next", "Created_tmp_tables", "Created_tmp_disk_tables",
               "Sort_merge_passes", "Sort_rows", "Sort_scan", "Select_full_join", "Select_scan", "Select_range")

    def conectar(self, o, usuario, clave):
        try:
            import pymysql
        except ImportError:
            _falta_driver("PyMySQL", "MySQL")
        eq.log.info("Conectando a MySQL %s como %s...", self.destino(o), usuario)
        params = dict(host=o.get("host", "").strip(), port=self.puerto_de(o), user=usuario, password=clave,
                      database=o.get("base", "").strip() or None, connect_timeout=15, charset="utf8mb4", autocommit=False)
        if str(o.get("ssl", "")).strip().lower() in ("si", "sí", "yes", "true", "1"):
            params["ssl"] = {"ssl": {}}
        try:
            cruda = pymysql.connect(**params)
        except pymysql.err.OperationalError as e:
            cod = e.args[0] if e.args else 0
            if cod == 1045:
                raise eq.ErrorConexion("Usuario o contraseña inválidos.") from None
            if cod in (2003, 2005, 2013):
                raise eq.ErrorConexion(f"No se pudo llegar al servidor. ¿Está la VPN activa o el puerto abierto?\n{e}") from None
            raise eq.ErrorConexion(str(e)) from None
        version = cruda.get_server_info()
        con = Conexion(cruda, self, version, usuario, o.get("base", "").strip())
        con.mariadb = "mariadb" in version.lower()
        t = self.timeout_s(o)
        with cruda.cursor() as cur:
            if t > 0:
                cur.execute(f"set session {'max_statement_time' if con.mariadb else 'max_execution_time'} = %s",
                            (t if con.mariadb else int(t * 1000),))
            con.calibracion = {}
            a = self._status(cur)
            b = self._status(cur)
            con.calibracion = {k: b.get(k, 0) - a.get(k, 0) for k in b}
        eq.log.info("Conectado. Versión: %s", version)
        return con

    def _version(self, con) -> tuple[int, ...]:
        return tuple(int(x) for x in re.findall(r"\d+", con.version)[:3])

    def probar(self, con):
        cur = con.cursor()
        cur.execute("select database(), current_user(), @@hostname")
        bd, usr, host = cur.fetchone()
        pruebas = {"estado de la sesión (SHOW SESSION STATUS)": "show session status like 'Handler_read%'",
                   "information_schema (estructura de las tablas)": "select count(*) from information_schema.tables"}
        if con.mariadb:
            pruebas["plan real (ANALYZE FORMAT=JSON)"] = "analyze format=json select 1"
        else:
            pruebas["plan real (EXPLAIN ANALYZE, MySQL 8.0.18+)"] = "explain analyze select 1"
        return {"bd": bd or "(sin base elegida)", "usuario": usr, "servidor": host, "version": con.version,
                "permisos": _probar_permisos(con, pruebas),
                "ayuda": "Funciona igual; sin EXPLAIN ANALYZE el plan queda estimado."}

    def cancelar(self, con):
        try:
            hilo = con._cruda.thread_id()
            import pymysql
            otra = pymysql.connect(host=con._cruda.host, port=con._cruda.port, user=con._cruda.user,
                                   password=con._cruda.password, connect_timeout=5)
            with otra.cursor() as c:
                c.execute(f"kill query {int(hilo)}")
            otra.close()
        except Exception:
            pass

    def limpiar(self, sql):
        return quitar_literales(re.sub(r'"(?:\\.|[^"\\])*"', "' '", sql), backslash=True, numeral=True)

    def normalizar_id(self, nombre):
        return nombre[1:-1] if nombre[:1] in '`"' else nombre

    def citar(self, *partes):
        return ".".join("`" + p.replace("`", "``") + "`" for p in partes)

    def omitir(self, linea):
        return bool(re.match(r"(?i)(source|\\\.|\\[a-z])\b", linea))

    def dividir(self, texto, omitidas=None):
        """Como la base, pero entiende DELIMITER (procedimientos con ';' adentro)."""
        self._delim = ";"
        return super().dividir(texto, omitidas)

    def _linea_especial(self, linea):
        m = re.match(r"(?i)delimiter\s+(\S+)\s*$", linea)
        if m:
            self._delim = m.group(1)
            return "saltar"
        if linea in (";", getattr(self, "_delim", ";")):
            return "saltar"
        return super()._linea_especial(linea)

    def fin(self, texto, i):
        return fin_sentencia(texto, i, delim=getattr(self, "_delim", ";"), backslash=True, backticks=True, numeral=True,
                             comillas_dobles_texto=True)

    def es_bloque(self, sql):
        return ";" in self.limpiar(sql)

    def con_cierre(self, sql):
        return f"DELIMITER $$\n{sql}\n$$\nDELIMITER ;\n" if self.es_bloque(sql) else super().con_cierre(sql)

    def nombre_tipo(self, codigo, cur, d):
        try:
            from pymysql.constants import FIELD_TYPE
            return next(k for k, v in vars(FIELD_TYPE).items() if v == codigo and k.isupper())
        except Exception:
            return str(codigo)

    def cursor_consulta(self, con, lote):
        import pymysql
        return con._cruda.cursor(pymysql.cursors.SSCursor)

    def _status(self, cur) -> dict:
        cur.execute("show session status where variable_name in (" + ",".join(["%s"] * len(self._STATUS)) + ")", self._STATUS)
        return {k: int(v) for k, v in cur.fetchall() if str(v).lstrip("-").isdigit()}

    def _metricas(self, con, antes, despues) -> tuple[dict, dict]:
        cal = getattr(con, "calibracion", {})
        es = {k: max(0, despues.get(k, 0) - antes.get(k, 0) - cal.get(k, 0)) for k in despues}
        leidas = sum(v for k, v in es.items() if k.startswith("Handler_read"))
        return es, {"lecturas_logicas": leidas, "lecturas_fisicas": es.get("Created_tmp_disk_tables"), "cpu_s": None}

    def antes_consulta(self, con, detallado):
        cur = con.cursor()
        return {"cur": cur, "antes": self._status(cur)}

    def despues_consulta(self, con, cur, ctx, sql, res, detallado):
        try:
            cur.close()                       # el cursor sin buffer debe cerrarse antes de usar la conexión
        except Exception:
            pass
        es, m = self._metricas(con, ctx["antes"], self._status(ctx["cur"]))
        res["estadisticas_sesion"], res["metricas"] = es, m
        res["_plan_args"] = (sql, detallado)
        con.commit()
        return None

    def plan(self, con, ctx, res):
        sql, detallado = res.pop("_plan_args")
        c = ctx["cur"]
        v = self._version(con)
        intentos = []
        if con.mariadb:
            if detallado:
                intentos.append(("real", f"analyze format=json {sql}"))
            intentos.append(("estimado", f"explain format=json {sql}"))
        else:
            if detallado and v >= (8, 0, 18):
                intentos.append(("real", f"explain analyze {sql}"))
            if v >= (8, 0, 16):
                intentos.append(("estimado", f"explain format=tree {sql}"))
            intentos.append(("estimado", f"explain format=json {sql}"))
        ultimo = None
        for tipo, q in intentos:
            try:
                c.execute(q)
                filas = c.fetchall()
                texto = "\n".join(str(f[0]) for f in filas)
                if q.startswith(("explain format=json", "analyze format=json")):
                    try:
                        texto = json.dumps(json.loads(texto), indent=2, ensure_ascii=False)
                    except ValueError:
                        pass
                con.rollback()
                forma = re.sub(r"(?i)(cost|rows|actual time|loops|r_\w+|filtered|time)\W*[=:]\s*[\d.e+\-]+(\.\.[\d.e+\-]+)?", "", texto)
                res["plan_hash_value"] = _hash_corto(re.sub(r"\s+", " ", forma))
                notas = ("Plan medido con EXPLAIN ANALYZE en una segunda ejecución.\n" if tipo == "real" and not con.mariadb else
                         "Plan medido con ANALYZE FORMAT=JSON en una segunda ejecución (r_* = valores reales).\n" if tipo == "real" else
                         "Plan estimado (EXPLAIN).\n")
                if tipo == "real":
                    res["advertencias"].append("El plan real se midió en una segunda ejecución; la duración es la de la "
                                               "ejecución que generó el CSV.")
                return tipo, texto, notas
            except Exception as e:
                ultimo = e
                try:
                    con.rollback()
                except Exception:
                    pass
        return "no disponible", f"No se pudo obtener el plan de ejecución: {ultimo}", ""

    def antes_modificacion(self, con, cur, tipo):
        return {"antes": self._status(cur)}

    def despues_modificacion(self, con, cur, ctx, res):
        res["estadisticas_sesion"], res["metricas"] = self._metricas(con, ctx["antes"], self._status(cur))

    def mensajes(self, con, cur, ctx):
        try:
            cur.execute("show warnings")
            return [f"{n} {c}: {m}" for n, c, m in cur.fetchall()]
        except Exception:
            return []

    def es_no_existe(self, e):
        return bool(e.args) and e.args[0] in (1051, 1091, 1146, 4091, 1305)

    def es_error_dependencia(self, e):
        return bool(e.args) and e.args[0] in (3730, 1217, 1451)

    def nota_rollback(self):
        return "No se aplicó (rollback). Ojo: en MySQL el DDL (CREATE, DROP, TRUNCATE...) hace commit solo y no se puede deshacer."

    def resolver_tabla(self, cur, owner, nombre):
        cur.execute("select table_schema, table_name from information_schema.tables where lower(table_name) = lower(%s) "
                    "and table_schema = coalesce(%s, database())", (nombre, owner))
        f = cur.fetchone()
        return (f[0], f[1]) if f else None

    def lineas_entorno(self, con, cur):
        cur.execute("select @@version_comment, @@sql_mode, @@optimizer_switch, @@innodb_buffer_pool_size, @@join_buffer_size, "
                    "@@sort_buffer_size, @@tmp_table_size, @@collation_connection, @@time_zone, @@lower_case_table_names, "
                    "@@transaction_isolation" if not con.mariadb else
                    "select @@version_comment, @@sql_mode, @@optimizer_switch, @@innodb_buffer_pool_size, @@join_buffer_size, "
                    "@@sort_buffer_size, @@tmp_table_size, @@collation_connection, @@time_zone, @@lower_case_table_names, "
                    "@@tx_isolation")
        f = cur.fetchone()
        nombres = ["edición", "sql_mode", "optimizer_switch", "innodb_buffer_pool_size", "join_buffer_size", "sort_buffer_size",
                   "tmp_table_size", "collation_connection", "time_zone", "lower_case_table_names", "aislamiento"]
        return [f"- Versión: {con.version}"] + [f"- {n}: {v}" for n, v in zip(nombres, f)]

    def lineas_tablas(self, cur, tablas, sql):
        palabras, todas = self._usadas(sql)
        L = [] if tablas else ["No se pudieron identificar las tablas."]
        for owner, tabla in tablas:
            L += [f"### {owner}.{tabla}", ""]
            cur.execute("select table_type, engine, table_rows, data_length + index_length, update_time, create_options "
                        "from information_schema.tables where table_schema = %s and table_name = %s", (owner, tabla))
            t = cur.fetchone()
            if t:
                L.append(f"- Tipo: {t[0]} · motor de almacenamiento: {t[1]} · filas (estimadas): {t[2]} · tamaño: "
                         f"{eq.tam_legible(int(t[3] or 0))} · última modificación: {t[4] or '-'} · opciones: {t[5] or '-'}")
            cur.execute("select column_name, column_type, is_nullable, column_key from information_schema.columns "
                        "where table_schema = %s and table_name = %s order by ordinal_position", (owner, tabla))
            cols = [c for c in cur.fetchall() if todas or c[0].upper() in palabras]
            if cols:
                L.append("- Columnas" + ("" if todas else " usadas en la query") + " (tipo, NULL permitido):")
                L += [f"  - {n} {tp} {'NULL' if nul == 'YES' else 'NOT NULL'}" for n, tp, nul, _ in cols]
            cur.execute("select tc.constraint_name, tc.constraint_type, group_concat(k.column_name order by k.ordinal_position), "
                        "max(k.referenced_table_name), group_concat(k.referenced_column_name order by k.ordinal_position) "
                        "from information_schema.table_constraints tc left join information_schema.key_column_usage k "
                        "on k.constraint_schema = tc.constraint_schema and k.constraint_name = tc.constraint_name and k.table_name = tc.table_name "
                        "where tc.table_schema = %s and tc.table_name = %s and tc.constraint_type in ('PRIMARY KEY','UNIQUE','FOREIGN KEY') "
                        "group by tc.constraint_name, tc.constraint_type", (owner, tabla))
            cons = cur.fetchall()
            L += ["- Constraints:"] + [f"  - {tp} {n} ({cols_})" + (f" → {rt}({rc})" if rt else "") for n, tp, cols_, rt, rc in cons] \
                if cons else ["- Constraints PK/UNIQUE/FK: ninguna visible"]
            cur.execute("select index_name, max(non_unique), max(index_type), group_concat(column_name order by seq_in_index), "
                        "max(cardinality) from information_schema.statistics where table_schema = %s and table_name = %s "
                        "group by index_name", (owner, tabla))
            idx = cur.fetchall()
            L += ["- Índices:"] + [f"  - {n} ({c}) · {'UNIQUE' if not nu else 'NONUNIQUE'} · {it} · cardinalidad≈{ca}"
                                   for n, nu, it, c, ca in idx] if idx else ["- Índices: ninguno visible"]
            L.append("")
        return L

    def iniciar_foto(self, con):
        con.commit()
        cur = con.cursor()
        cur.execute("set transaction isolation level repeatable read")
        cur.execute("start transaction with consistent snapshot, read only")
        cur.close()
        return None

    # respaldo
    def esquema(self, cur):
        cur.execute("select database()")
        e = cur.fetchone()[0]
        if not e:
            raise eq.ErrorConfig("Elige una base de datos en ajustes (MySQL necesita una base por defecto).")
        return e

    def patrones_creacion(self):
        return [p for p in super().patrones_creacion()]

    def existe(self, cur, tipo, owner, nombre, tabla=None):
        if tipo == "INDEX":
            cur.execute("select count(*) from information_schema.statistics where table_schema = %s and lower(table_name) = lower(%s) "
                        "and lower(index_name) = lower(%s)", (owner, tabla, nombre))
        else:
            tt = {"TABLE": "BASE TABLE", "VIEW": "VIEW", "SEQUENCE": "SEQUENCE"}[tipo]
            cur.execute("select count(*) from information_schema.tables where table_schema = %s and lower(table_name) = lower(%s) "
                        "and table_type = %s", (owner, nombre, tt))
        return cur.fetchone()[0] > 0

    def nombre_ocupado(self, cur, owner, nombre, tipo="TABLE", tabla=None):
        if tipo == "INDEX":
            return self.existe(cur, "INDEX", owner, nombre, tabla)
        if tipo == "CONSTRAINT":
            cur.execute("select count(*) from information_schema.table_constraints where constraint_schema = %s "
                        "and lower(constraint_name) = lower(%s) and constraint_type in ('FOREIGN KEY', 'CHECK')", (owner, nombre))
            return cur.fetchone()[0] > 0
        cur.execute("select count(*) from information_schema.tables where table_schema = %s and lower(table_name) = lower(%s)",
                    (owner, nombre))
        return cur.fetchone()[0] > 0

    def dependientes(self, cur, owner, tabla, largo):
        """Las FK y CHECK tienen nombres únicos en toda la base y MySQL no deja renombrarlas: se quitan de la copia _ANT
        (guardando su definición) y se vuelven a crear si se restaura la original. Los índices son de cada tabla: no chocan."""
        r = []
        cur.execute("select rc.constraint_name, group_concat(k.column_name order by k.ordinal_position), rc.unique_constraint_schema, "
                    "rc.referenced_table_name, group_concat(k.referenced_column_name order by k.ordinal_position), "
                    "rc.update_rule, rc.delete_rule from information_schema.referential_constraints rc "
                    "join information_schema.key_column_usage k on k.constraint_schema = rc.constraint_schema "
                    "and k.constraint_name = rc.constraint_name and k.table_name = rc.table_name "
                    "where rc.constraint_schema = %s and rc.table_name = %s group by rc.constraint_name, rc.unique_constraint_schema, "
                    "rc.referenced_table_name, rc.update_rule, rc.delete_rule", (owner, tabla))
        for n, cols, rs, rt, rcols, upd, dele in cur.fetchall():
            c = lambda lista: ", ".join(self.citar(x) for x in lista.split(","))
            r.append({"tipo": "GUARDADO", "subtipo": "FOREIGN KEY", "owner": owner, "nombre": n, "respaldo": n,
                      "quitar": "alter table {tabla} drop foreign key " + self.citar(n),
                      "restaurar": f"alter table {{tabla}} add constraint {self.citar(n)} foreign key ({c(cols)}) references "
                                   f"{self.citar(rs, rt)} ({c(rcols)}) on update {upd} on delete {dele}"})
        try:
            cur.execute("select cc.constraint_name, cc.check_clause from information_schema.check_constraints cc "
                        "join information_schema.table_constraints tc on tc.constraint_schema = cc.constraint_schema "
                        "and tc.constraint_name = cc.constraint_name where tc.table_schema = %s and tc.table_name = %s "
                        "and tc.constraint_type = 'CHECK'", (owner, tabla))
            for n, clausula in cur.fetchall():
                r.append({"tipo": "GUARDADO", "subtipo": "CHECK", "owner": owner, "nombre": n, "respaldo": n,
                          "quitar": "alter table {tabla} drop " + ("constraint " if self._es_maria(cur) else "check ") + self.citar(n),
                          "restaurar": f"alter table {{tabla}} add constraint {self.citar(n)} check ({clausula})"})
        except Exception:
            pass                                   # MySQL < 8.0.16: no hay CHECK
        return r

    def _es_maria(self, cur) -> bool:
        cur.execute("select version()")
        return "mariadb" in cur.fetchone()[0].lower()

    def tamano(self, cur, esquema, owner, tabla):
        cur.execute("select table_rows, data_length + index_length from information_schema.tables where table_schema = %s "
                    "and table_name = %s", (owner, tabla))
        f = cur.fetchone()
        return (f[0], round(int(f[1] or 0) / 1048576, 1)) if f else (None, None)

    def permisos(self, cur, owner, tabla):
        cur.execute("select grantee, privilege_type from information_schema.table_privileges where table_schema = %s "
                    "and table_name = %s", (owner, tabla))
        return set(cur.fetchall())

    def sql_renombrar(self, cur, o, desde, hacia):
        tipo, owner = o["tipo"], o["owner"]
        if tipo == "INDEX":
            return [f"alter table {self.citar(owner, o['tabla'])} rename index {self.citar(o[desde])} to {self.citar(o[hacia])}"]
        L = [f"rename table {self.citar(owner, o[desde])} to {self.citar(owner, o[hacia])}"]
        if tipo == "TABLE":
            guardados = [x for x in o.get("dependientes", []) if x["tipo"] == "GUARDADO"]
            t = self.citar(owner, o[hacia])
            if hacia == "respaldo":
                L += [x["quitar"].format(tabla=t) for x in guardados]
            else:
                L += [x["restaurar"].format(tabla=t) for x in guardados]
        return L

    def sql_drop(self, o, nombre):
        if o["tipo"] == "INDEX":
            return f"drop index {self.citar(nombre)} on {self.citar(o['owner'], o['tabla'])}"
        return f"drop {o['tipo'].lower()} {self.citar(o['owner'], nombre)}"


# =========================================================================== SQL Server

class SQLServer(Motor):
    clave, nombre, puerto, max_id = "sqlserver", "SQL Server", 1433, 128
    ddl_transaccional = True
    ETIQUETAS = {"lecturas_logicas": "lecturas lógicas", "lecturas_fisicas": "lecturas físicas", "cpu_s": "cpu en el servidor"}
    texto_metodo = ("ambas queries en una misma transacción SNAPSHOT (misma foto de los datos); comparación fila a fila "
                    "como multiconjunto (contando duplicados), en ambos sentidos.")
    NS = "{http://schemas.microsoft.com/sqlserver/2004/07/showplan}"

    def necesita_clave(self, o):
        return not self._windows(o)

    def _windows(self, o) -> bool:
        return str(o.get("autenticacion_windows", "")).strip().lower() in ("si", "sí", "yes", "true", "1")

    def faltantes(self, o):
        return [] if o.get("host", "").strip() else ["host"]

    def destino(self, o):
        h = o.get("host", "").strip() + (f"\\{o.get('instancia', '').strip()}" if o.get("instancia", "").strip() else "")
        return f"{h}/{o.get('base', '').strip() or '(base por defecto)'}"

    def driver(self, o) -> str:
        if o.get("driver", "").strip():
            return o.get("driver").strip()
        try:
            import pyodbc
        except ImportError:
            _falta_driver("pyodbc", "SQL Server")
        disponibles = pyodbc.drivers()
        for d in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server", "ODBC Driver 13 for SQL Server",
                  "SQL Server Native Client 11.0", "SQL Server"):
            if d in disponibles:
                return d
        raise eq.ErrorConexion("No hay un driver ODBC para SQL Server en este PC. Instala «ODBC Driver 18 for SQL Server» "
                               "de Microsoft.")

    def conectar(self, o, usuario, clave):
        try:
            import pyodbc
        except ImportError:
            _falta_driver("pyodbc", "SQL Server")
        drv = self.driver(o)
        host = o.get("host", "").strip()
        servidor = host + (f"\\{o.get('instancia').strip()}" if o.get("instancia", "").strip() else
                           f",{self.puerto_de(o)}" if o.get("puerto", "").strip() and host not in (".", "(local)") else "")
        partes = [f"DRIVER={{{drv}}}", f"SERVER={servidor}", "APP=Optimizador"]
        if o.get("base", "").strip():
            partes.append(f"DATABASE={o.get('base').strip()}")
        if self._windows(o):
            partes.append("Trusted_Connection=yes")
        else:
            partes += [f"UID={usuario}", "PWD={" + (clave or "").replace("}", "}}") + "}"]
        if drv.startswith("ODBC Driver"):
            cifrar = str(o.get("cifrar", "si")).strip().lower() not in ("no", "false", "0")
            confiar = str(o.get("confiar_certificado", "si")).strip().lower() not in ("no", "false", "0")
            partes += [f"Encrypt={'yes' if cifrar else 'no'}", f"TrustServerCertificate={'yes' if confiar else 'no'}"]
        eq.log.info("Conectando a SQL Server %s (%s)...", self.destino(o), drv)
        try:
            cruda = pyodbc.connect(";".join(partes), timeout=15, autocommit=False)
        except pyodbc.Error as e:
            msg = str(e)
            if "18456" in msg:
                raise eq.ErrorConexion("Usuario o contraseña inválidos.") from None
            if any(x in msg for x in ("08001", "HYT00", "53", "10060", "10061")):
                raise eq.ErrorConexion(f"No se pudo llegar al servidor. ¿Está la VPN activa, el servidor encendido y TCP habilitado?\n{msg}") from None
            raise eq.ErrorConexion(msg) from None
        t = self.timeout_s(o)
        if t > 0:
            cruda.timeout = int(t)
        cur = cruda.cursor()
        cur.execute("select cast(serverproperty('ProductVersion') as nvarchar(50)), suser_sname(), db_name()")
        version, quien, base = cur.fetchone()
        cur.execute("set nocount on")
        cur.close()
        cruda.commit()
        eq.log.info("Conectado. Versión de SQL Server: %s", version)
        return Conexion(cruda, self, version, quien, base)

    def probar(self, con):
        cur = con.cursor()
        cur.execute("select db_name(), suser_sname(), @@servername")
        bd, usr, host = cur.fetchone()
        cur.close()
        pruebas = {"métricas de la sesión (sys.dm_exec_sessions)": "select logical_reads from sys.dm_exec_sessions where session_id = @@spid",
                   "plan real (permiso SHOWPLAN)": "if has_perms_by_name(db_name(), 'DATABASE', 'SHOWPLAN') = 0 raiserror('falta el permiso SHOWPLAN', 16, 1)",
                   "foto de datos para validar (SNAPSHOT)": "if (select snapshot_isolation_state from sys.databases where name = db_name()) <> 1 "
                                                            "raiserror('la base no tiene ALLOW_SNAPSHOT_ISOLATION', 16, 1)"}
        return {"bd": bd, "usuario": usr, "servidor": host, "version": con.version, "permisos": _probar_permisos(con, pruebas),
                "ayuda": "Funciona igual. Para el plan real pide el permiso SHOWPLAN. Sin SNAPSHOT, la validación lee las dos "
                         "consultas en momentos distintos (lo avisa)."}

    def cancelar(self, con):
        pass                                 # pyodbc: se cancela con el cursor (cerrar la conexión la corta)

    def limpiar(self, sql):
        return quitar_literales(re.sub(r"\[[^\]]*\]", "[x]", sql))

    def normalizar_id(self, nombre):
        return nombre[1:-1] if nombre[:1] in '["' else nombre

    def citar(self, *partes):
        return ".".join("[" + p.replace("]", "]]") + "]" for p in partes)

    def omitir(self, linea):
        return linea.startswith(":")

    def _linea_especial(self, linea):
        if re.fullmatch(r"(?i)GO(\s+\d+)?\s*(--.*)?", linea):
            return "saltar"
        return super()._linea_especial(linea)

    _BLOQUE = re.compile(r"(?is)\s*(begin\b|if\b|while\b|declare\b|create\s+(or\s+alter\s+)?(proc|procedure|function|trigger|view)\b|"
                         r"alter\s+(proc|procedure|function|trigger|view)\b)")

    def fin(self, texto, i):
        fin_lote, sigue_lote = fin_sentencia(texto, i, delim="\x00", corchetes=True, go=True)
        lote = texto[i:fin_lote]
        if self._BLOQUE.match(lote) or re.search(r"(?i)\bdeclare\s+@", self.limpiar(lote)):
            return fin_lote, sigue_lote      # el lote completo va junto (variables, IF/WHILE, procedimientos)
        f, s = fin_sentencia(texto, i, corchetes=True, go=True)
        return (f, s) if f <= fin_lote else (fin_lote, sigue_lote)

    def es_bloque(self, sql):
        return bool(self._BLOQUE.match(sql) or re.search(r"(?i)\bdeclare\s+@", self.limpiar(sql)))

    def tipo(self, sql):
        if self.es_bloque(sql):
            return "T-SQL"
        return super().tipo(sql)

    def con_cierre(self, sql):
        return sql.rstrip() + "\nGO\n" if self.es_bloque(sql) else super().con_cierre(sql)

    def preparar(self, texto):
        sql = re.sub(r"(?im)^\s*GO\s*$", "", texto)
        return super().preparar(sql)

    def nombre_tipo(self, codigo, cur, d):
        return getattr(codigo, "__name__", str(codigo))

    def _sesion(self, cur) -> dict | None:
        try:
            cur.execute("select cpu_time, logical_reads, reads, writes from sys.dm_exec_sessions where session_id = @@spid")
            f = cur.fetchone()
            return {"cpu_time_ms": f[0], "logical_reads": f[1], "reads": f[2], "writes": f[3]} if f else None
        except Exception as e:
            eq.log.warning("Sin acceso a sys.dm_exec_sessions: %s", str(e).splitlines()[0])
            return None

    def _metricas(self, antes, despues):
        if not (antes and despues):
            return None, None
        es = {k: despues[k] - antes[k] for k in despues}
        return es, {"lecturas_logicas": es["logical_reads"], "lecturas_fisicas": es["reads"],
                    "cpu_s": round(es["cpu_time_ms"] / 1000, 3)}

    def antes_consulta(self, con, detallado):
        cur = con.cursor()
        ctx = {"cur": cur, "antes": self._sesion(cur), "xml": None, "detallado": detallado}
        if detallado:
            try:
                cur.execute("set statistics xml on")
                ctx["xml_on"] = True
            except Exception as e:
                eq.log.warning("No se pudo activar STATISTICS XML (%s): el plan quedará estimado.", str(e).splitlines()[0])
        return ctx

    def cursor_consulta(self, con, lote):
        cur = con.cursor()
        cur.arraysize = lote
        return cur

    def tras_filas(self, cur, ctx):
        """Con STATISTICS XML, después de las filas viene otro resultado con el plan real."""
        try:
            while cur.nextset():
                if cur.description and "showplan" in str(cur.description[0][0]).lower():
                    f = cur.fetchone()
                    if f:
                        ctx["xml"] = f[0]
                else:
                    try:
                        cur.fetchall()
                    except Exception:
                        pass
        except Exception:
            pass

    def despues_consulta(self, con, cur, ctx, sql, res, detallado):
        c2 = ctx["cur"]
        if ctx.get("xml_on"):
            c2.execute("set statistics xml off")
        es, m = self._metricas(ctx["antes"], self._sesion(c2))
        if es:
            res["estadisticas_sesion"], res["metricas"] = es, m
        else:
            res["advertencias"].append("Sin acceso a sys.dm_exec_sessions: no hay métricas de la sesión.")
        res["_plan_args"] = (sql, detallado)
        con.commit()
        return None

    def plan(self, con, ctx, res):
        sql, detallado = res.pop("_plan_args")
        xml, tipo = ctx.get("xml"), "real"
        if not xml:
            tipo = "estimado"
            c = con.cursor()
            try:
                c.execute("set showplan_xml on")
                try:
                    c.execute(sql)
                    xml = c.fetchone()[0]
                finally:
                    c.execute("set showplan_xml off")
            except Exception as e:
                con.rollback()
                return "no disponible", f"No se pudo obtener el plan de ejecución (falta el permiso SHOWPLAN?): {e}", ""
            finally:
                c.close()
            con.rollback()
            if detallado:
                res["advertencias"].append("No se pudo obtener el plan real (STATISTICS XML): pide el permiso SHOWPLAN.")
        texto, h, tablas = render_showplan(xml)
        res["plan_hash_value"] = h
        res["_tablas_plan"] = tablas
        notas = ("Plan real (SET STATISTICS XML) de la misma ejecución que generó el CSV.\n"
                 "Columnas clave: filas estimadas vs reales, ejecuciones, lecturas lógicas y físicas por operador.\n"
                 if tipo == "real" else "Plan estimado (SHOWPLAN_XML).\n")
        return tipo, texto, notas

    def cerrar_consulta(self, con, cur, ctx):
        for c in (cur, ctx.get("cur")):
            try:
                c and c.close()
            except Exception:
                pass

    def antes_modificacion(self, con, cur, tipo):
        return {"antes": self._sesion(cur)}

    def ejecutar_modificacion(self, cur, sql):
        cur.execute(sql)
        total, msgs = None, list(getattr(cur, "messages", []) or [])
        while True:
            if cur.rowcount is not None and cur.rowcount >= 0:
                total = (total or 0) + cur.rowcount
            try:
                if not cur.nextset():
                    break
            except Exception:
                break
            msgs += list(getattr(cur, "messages", []) or [])
        cur._msgs_optimizador = msgs
        return total

    def despues_modificacion(self, con, cur, ctx, res):
        es, m = self._metricas(ctx["antes"], self._sesion(cur))
        if es:
            res["estadisticas_sesion"], res["metricas"] = es, m

    def mensajes(self, con, cur, ctx):
        r = []
        for x in getattr(cur, "_msgs_optimizador", []) or []:
            t = x[1] if isinstance(x, (tuple, list)) and len(x) > 1 else str(x)
            r.append(re.sub(r"^\[[^\]]*\]\[[^\]]*\]\[[^\]]*\]", "", str(t)).strip())
        return r

    def es_no_existe(self, e):
        return bool(re.search(r"\((3701|208|15248|15225)\)", str(e)))

    def es_error_dependencia(self, e):
        return "(3726)" in str(e)

    def resolver_tabla(self, cur, owner, nombre):
        cur.execute("select schema_name(schema_id), name from sys.objects where name = ? and type in ('U','V') and "
                    "schema_id = schema_id(coalesce(?, schema_name()))", (nombre, owner))
        f = cur.fetchone()
        return (f[0], f[1]) if f else None

    def tablas_por_nombre(self, cur, sql, extra=None):
        return super().tablas_por_nombre(cur, sql, extra)

    def lineas_entorno(self, con, cur):
        cur.execute("select @@version")
        ver = cur.fetchone()[0].splitlines()[0]
        cur.execute("select compatibility_level, collation_name, is_read_committed_snapshot_on, snapshot_isolation_state_desc "
                    "from sys.databases where name = db_name()")
        cl, col, rcsi, snap = cur.fetchone()
        L = [f"- Versión: {ver}", f"- Nivel de compatibilidad: {cl} · collation: {col} · READ_COMMITTED_SNAPSHOT: "
             f"{'ON' if rcsi else 'OFF'} · SNAPSHOT: {snap}"]
        try:
            cur.execute("select name, cast(value as nvarchar(50)) from sys.database_scoped_configurations where name in "
                        "('MAXDOP', 'LEGACY_CARDINALITY_ESTIMATION', 'PARAMETER_SNIFFING', 'QUERY_OPTIMIZER_HOTFIXES')")
            L.append("- Configuración de la base: " + ", ".join(f"{n}={v}" for n, v in cur.fetchall()))
        except Exception:
            pass
        try:
            cur.execute("select ansi_nulls, quoted_identifier, arithabort, date_format, language from sys.dm_exec_sessions "
                        "where session_id = @@spid")
            f = cur.fetchone()
            L.append(f"- Sesión: ANSI_NULLS={f[0]} QUOTED_IDENTIFIER={f[1]} ARITHABORT={f[2]} DATEFORMAT={f[3]} idioma={f[4]}")
        except Exception:
            pass
        con.commit()
        return L

    def lineas_tablas(self, cur, tablas, sql):
        palabras, todas = self._usadas(sql)
        L = [] if tablas else ["No se pudieron identificar las tablas."]
        for owner, tabla in tablas:
            obj = self.citar(owner, tabla)
            L += [f"### {owner}.{tabla}", ""]
            try:
                cur.execute("select sum(case when p.index_id in (0,1) then p.rows end), sum(a.total_pages) * 8 / 1024.0, "
                            "count(distinct p.partition_number) from sys.partitions p join sys.allocation_units a "
                            "on a.container_id = p.partition_id where p.object_id = object_id(?)", (obj,))
                filas, mb, parts = cur.fetchone()
                cur.execute("select max(stats_date(object_id, stats_id)) from sys.stats where object_id = object_id(?)", (obj,))
                fecha = cur.fetchone()[0]
                L.append(f"- Filas: {filas} · tamaño: {mb or 0:.1f} MB · particiones: {parts} · estadísticas del: {fecha or 'nunca'}")
            except Exception:
                pass
            cur.execute("select c.name, t.name, c.max_length, c.precision, c.scale, c.is_nullable from sys.columns c "
                        "join sys.types t on t.user_type_id = c.user_type_id where c.object_id = object_id(?) order by c.column_id", (obj,))
            cols = [c for c in cur.fetchall() if todas or c[0].upper() in palabras]
            if cols:
                L.append("- Columnas" + ("" if todas else " usadas en la query") + " (tipo, NULL permitido):")
                for n, tp, ml, pr, es, nul in cols:
                    det = f"({pr},{es})" if tp in ("decimal", "numeric") else f"({'max' if ml == -1 else ml // 2 if tp.startswith('n') else ml})" \
                        if "char" in tp or "binary" in tp else ""
                    L.append(f"  - {n} {tp}{det} {'NULL' if nul else 'NOT NULL'}")
            cur.execute("select i.name, i.type_desc, i.is_unique, i.is_primary_key, i.is_unique_constraint, i.is_disabled, i.has_filter, "
                        "ic.is_included_column, c.name from sys.indexes i join sys.index_columns ic on ic.object_id = i.object_id "
                        "and ic.index_id = i.index_id join sys.columns c on c.object_id = ic.object_id and c.column_id = ic.column_id "
                        "where i.object_id = object_id(?) and i.type > 0 order by i.index_id, ic.is_included_column, ic.key_ordinal", (obj,))
            idx: dict = {}
            for n, td, u, pk, uc, dis, filt, inc, col in cur.fetchall():
                d = idx.setdefault(n, {"td": td, "u": u, "pk": pk, "uc": uc, "dis": dis, "f": filt, "k": [], "i": []})
                d["i" if inc else "k"].append(col)
            L += ["- Índices:"] + [f"  - {n} ({', '.join(d['k'])})" + (f" INCLUDE ({', '.join(d['i'])})" if d["i"] else "")
                                   + f" · {d['td']}" + (" · PK" if d["pk"] else " · UNIQUE" if d["u"] else "")
                                   + (" · deshabilitado" if d["dis"] else "") + (" · filtrado" if d["f"] else "")
                                   for n, d in idx.items()] if idx else ["- Índices: ninguno visible (heap)"]
            cur.execute("select fk.name, object_schema_name(fk.referenced_object_id), object_name(fk.referenced_object_id), "
                        "fk.is_disabled, fk.is_not_trusted from sys.foreign_keys fk where fk.parent_object_id = object_id(?)", (obj,))
            fks = cur.fetchall()
            if fks:
                L.append("- FK:")
                L += [f"  - {n} → {s}.{t}" + (" · deshabilitada" if dis else "") + (" · no confiable (NOCHECK)" if nt else "")
                      for n, s, t, dis, nt in fks]
            L.append("")
        cur.connection.commit()
        return L

    def iniciar_foto(self, con):
        con.commit()
        cur = con.cursor()
        try:
            cur.execute("select snapshot_isolation_state from sys.databases where name = db_name()")
            ok = cur.fetchone()[0] == 1
            con.commit()
            if ok:
                cur.execute("set transaction isolation level snapshot")
                return None
            return ("La base no tiene habilitado ALLOW_SNAPSHOT_ISOLATION: las dos consultas se leyeron en momentos "
                    "distintos. Si los datos cambiaron entre una y otra, puede haber diferencias que no son de la optimización.")
        finally:
            cur.close()

    def terminar_foto(self, con):
        try:
            con.rollback()
            cur = con.cursor()
            cur.execute("set transaction isolation level read committed")
            cur.close()
            con.commit()
        except Exception:
            pass

    # respaldo
    def esquema(self, cur):
        cur.execute("select schema_name()")
        return cur.fetchone()[0]

    def es_temporal(self, nombre, modificador):
        return nombre.startswith("#")

    def existe(self, cur, tipo, owner, nombre, tabla=None):
        if tipo == "INDEX":
            cur.execute("select count(*) from sys.indexes i join sys.objects o on o.object_id = i.object_id "
                        "where o.schema_id = schema_id(?) and o.name = ? and i.name = ?", (owner, tabla, nombre))
        else:
            cur.execute("select count(*) from sys.objects where schema_id = schema_id(?) and name = ? and type = ?",
                        (owner, nombre, {"TABLE": "U", "VIEW": "V", "SEQUENCE": "SO"}[tipo]))
        return cur.fetchone()[0] > 0

    def nombre_ocupado(self, cur, owner, nombre, tipo="TABLE", tabla=None):
        if tipo == "INDEX":
            return self.existe(cur, "INDEX", owner, nombre, tabla)
        cur.execute("select count(*) from sys.objects where schema_id = schema_id(?) and name = ?", (owner, nombre))
        return cur.fetchone()[0] > 0

    def dependientes(self, cur, owner, tabla, largo):
        """PK, UNIQUE, FK, CHECK y DEFAULT con nombre puesto por el usuario: son objetos del esquema y chocarían.
        Los índices son de cada tabla: no chocan."""
        cur.execute("select name from (select name, parent_object_id, is_system_named from sys.key_constraints union all "
                    "select name, parent_object_id, is_system_named from sys.foreign_keys union all "
                    "select name, parent_object_id, is_system_named from sys.check_constraints union all "
                    "select name, parent_object_id, is_system_named from sys.default_constraints) x "
                    "where parent_object_id = object_id(?) and is_system_named = 0 order by name", (self.citar(owner, tabla),))
        return [{"tipo": "CONSTRAINT", "owner": owner, "nombre": c, "respaldo": _respaldo(c, largo)} for (c,) in cur.fetchall()]

    def tamano(self, cur, esquema, owner, tabla):
        cur.execute("select sum(case when p.index_id in (0,1) then p.rows end), sum(a.total_pages) * 8 / 1024.0 from sys.partitions p "
                    "join sys.allocation_units a on a.container_id = p.partition_id where p.object_id = object_id(?)",
                    (self.citar(owner, tabla),))
        f = cur.fetchone()
        return (int(f[0]) if f and f[0] is not None else None), (round(float(f[1]), 1) if f and f[1] is not None else None)

    def permisos(self, cur, owner, tabla):
        cur.execute("select user_name(grantee_principal_id), permission_name from sys.database_permissions "
                    "where major_id = object_id(?) and state in ('G', 'W')", (self.citar(owner, tabla),))
        return {tuple(f) for f in cur.fetchall()}

    def sql_renombrar(self, cur, o, desde, hacia):
        tipo, owner = o["tipo"], o["owner"]
        lit = lambda s: "N'" + s.replace("'", "''") + "'"
        if tipo == "INDEX":
            return [f"exec sp_rename {lit(self.citar(owner, o['tabla'], o[desde]))}, {lit(o[hacia])}, N'INDEX'"]
        L = [f"exec sp_rename {lit(self.citar(owner, o[desde]))}, {lit(o[hacia])}"]
        for x in o.get("dependientes", []):
            if x["tipo"] == "CONSTRAINT":
                L.append(f"exec sp_rename {lit(self.citar(owner, x[desde]))}, {lit(x[hacia])}, N'OBJECT'")
        return L

    def sql_drop(self, o, nombre):
        if o["tipo"] == "INDEX":
            return f"drop index {self.citar(nombre)} on {self.citar(o['owner'], o['tabla'])}"
        return f"drop {o['tipo'].lower()} {self.citar(o['owner'], nombre)}"


def render_showplan(xml_texto: str) -> tuple[str, str, list]:
    """Plan de SQL Server (XML) a texto legible: operadores en árbol con filas estimadas/reales y lecturas."""
    NS = SQLServer.NS
    try:
        raiz = ET.fromstring(xml_texto)
    except ET.ParseError:
        return xml_texto, _hash_corto(xml_texto), []
    L, hashes, tablas = [], [], []

    def objetos(el):
        for ob in el.iter(NS + "Object"):
            s, t = (ob.get("Schema") or "").strip("[]"), (ob.get("Table") or "").strip("[]")
            if s and t and not t.startswith("#") and (s, t) not in tablas:
                tablas.append((s, t))

    def hijos(el):
        for c in el:
            if c.tag == NS + "RelOp":
                yield c
            else:
                yield from hijos(c)

    def propios(el, tag):
        """Elementos `tag` de este operador (sin entrar a los operadores hijos)."""
        for c in el:
            if c.tag == NS + "RelOp":
                continue
            if c.tag == tag:
                yield c
            yield from propios(c, tag)

    def relop(op, nivel):
        partes = [op.get("PhysicalOp", "?")]
        if op.get("LogicalOp") and op.get("LogicalOp") != op.get("PhysicalOp"):
            partes[0] += f" ({op.get('LogicalOp')})"
        ob = None
        for c in op:
            if c.tag != NS + "RunTimeInformation":
                ob = c.find(NS + "Object")
                if ob is not None:
                    break
        if ob is not None:
            nombre = ".".join(x.strip("[]") for x in (ob.get("Schema"), ob.get("Table")) if x)
            partes.append(f"on {nombre}" + (f" using {ob.get('Index').strip('[]')}" if ob.get("Index") else ""))
        det = f"filas estimadas={float(op.get('EstimateRows', 0)):.0f}"
        rt = op.find(NS + "RunTimeInformation")
        if rt is not None:
            hilos = rt.findall(NS + "RunTimeCountersPerThread")
            suma = lambda a: sum(int(float(h.get(a, 0) or 0)) for h in hilos)
            det += f" · reales={suma('ActualRows')} · ejecuciones={suma('ActualExecutions')}"
            if any(h.get("ActualLogicalReads") is not None for h in hilos):
                det += f" · lecturas lógicas={suma('ActualLogicalReads')} físicas={suma('ActualPhysicalReads')}"
            if any(h.get("ActualElapsedms") is not None for h in hilos):
                det += f" · tiempo={max(int(h.get('ActualElapsedms', 0) or 0) for h in hilos)} ms"
        det += f" · costo={float(op.get('EstimatedTotalSubtreeCost', 0)):.4f}"
        L.append("  " * nivel + ("-> " if nivel else "") + " ".join(partes) + f"  ({det})")
        for pr in propios(op, NS + "Predicate"):
            so = pr.find(NS + "ScalarOperator")
            if so is not None and so.get("ScalarString"):
                L.append("  " * (nivel + 1) + "   Predicado: " + so.get("ScalarString")[:500])
            break
        for sp in propios(op, NS + "SeekPredicateNew"):
            L.append("  " * (nivel + 1) + "   Búsqueda: " + " ".join(
                (s.get("ScalarString") or "") for s in sp.iter(NS + "ScalarOperator") if s.get("ScalarString"))[:500])
            break
        for h in hijos(op):
            relop(h, nivel + 1)

    for st in raiz.iter(NS + "StmtSimple"):
        if st.get("QueryPlanHash"):
            hashes.append(st.get("QueryPlanHash"))
        L.append(f"Sentencia (costo estimado {float(st.get('StatementSubTreeCost', 0) or 0):.4f})")
        qp = st.find(NS + "QueryPlan")
        if qp is None:
            continue
        objetos(qp)
        for w in qp.iter(NS + "Warnings"):
            avisos = [c.tag.replace(NS, "") + " " + " ".join(f"{k}={v}" for k, v in c.attrib.items()) for c in w]
            if avisos:
                L.append("Advertencias del plan: " + " | ".join(a[:300] for a in avisos))
            break
        for mi in qp.iter(NS + "MissingIndexGroup"):
            for idx in mi.iter(NS + "MissingIndex"):
                grupos = {g.get("Usage"): [c.get("Name") for c in g.iter(NS + "Column")] for g in idx.iter(NS + "ColumnGroup")}
                L.append(f"Índice sugerido por SQL Server (impacto {mi.get('Impact')}%): {idx.get('Schema')}.{idx.get('Table')} "
                         + " ".join(f"{k}=({', '.join(v)})" for k, v in grupos.items()))
        for op in qp.findall(NS + "RelOp"):
            relop(op, 0)
        L.append("")
    return "\n".join(L).strip(), ("-".join(hashes) or _hash_corto(xml_texto)), tablas


# =========================================================================== SQLite

class SQLite(Motor):
    clave, nombre, puerto, max_id = "sqlite", "SQLite", None, 128
    ddl_transaccional = True
    claves_columna = ("nombre",)
    ETIQUETAS = {"lecturas_logicas": "pasos de la máquina virtual", "lecturas_fisicas": "lecturas físicas", "cpu_s": "cpu"}
    texto_metodo = ("ambas queries en una misma transacción de lectura (misma foto de los datos); comparación fila a fila "
                    "como multiconjunto (contando duplicados), en ambos sentidos.")
    PASO = 100

    def necesita_clave(self, o):
        return False

    def faltantes(self, o):
        return [] if o.get("archivo", "").strip() else ["archivo de la base"]

    def ruta(self, o) -> Path:
        p = Path(o.get("archivo", "").strip().strip('"'))
        return p if p.is_absolute() else eq.DATOS / p

    def destino(self, o):
        return self.ruta(o).name if o.get("archivo", "").strip() else ""

    def conectar(self, o, usuario, clave):
        import sqlite3
        p = self.ruta(o)
        if not p.exists():
            raise eq.ErrorConexion(f"No existe el archivo de la base: {p}")
        cruda = sqlite3.connect(str(p), autocommit=True, check_same_thread=False, timeout=30)
        if str(o.get("foreign_keys", "no")).strip().lower() in ("si", "sí", "yes", "1", "true"):
            cruda.execute("pragma foreign_keys = on")     # fuera de una transacción (dentro no tiene efecto)
        cruda.autocommit = False
        con = Conexion(cruda, self, sqlite3.sqlite_version, "-", p.name)
        con.pasos = 0
        eq.log.info("Abierta la base SQLite %s (versión %s)", p, sqlite3.sqlite_version)
        return con

    def probar(self, con):
        return {"bd": con.base, "usuario": "-", "servidor": "este PC", "version": con.version,
                "permisos": _probar_permisos(con, {"plan (EXPLAIN QUERY PLAN)": "explain query plan select 1"}),
                "ayuda": ""}

    def cancelar(self, con):
        try:
            con._cruda.interrupt()
        except Exception:
            pass

    def limpiar(self, sql):
        return quitar_literales(re.sub(r"\[[^\]]*\]|`[^`]*`", " x ", sql))

    def normalizar_id(self, nombre):
        return nombre[1:-1] if nombre[:1] in '"`[' else nombre

    def omitir(self, linea):
        return linea.startswith(".")

    def fin(self, texto, i):
        import sqlite3
        j = i
        while True:
            f, s = fin_sentencia(texto, j, corchetes=True, backticks=True)
            if f >= len(texto) or sqlite3.complete_statement(texto[i:s]):
                return f, s
            j = s                                # un trigger: el ';' de adentro no termina la sentencia

    def es_bloque(self, sql):
        return bool(re.match(r"(?is)\s*create\s+(temp\w*\s+)?trigger\b", sql))

    def _contar(self, con):
        con.pasos = 0

        def cb():
            con.pasos += 1
            return 1 if eq.CANCELAR.is_set() else 0
        con._cruda.set_progress_handler(cb, self.PASO)

    def _metricas(self, con) -> tuple[dict, dict]:
        con._cruda.set_progress_handler(None, 0)
        pasos = con.pasos * self.PASO
        return {"pasos de la máquina virtual (aprox.)": pasos}, {"lecturas_logicas": pasos, "lecturas_fisicas": None, "cpu_s": None}

    def antes_consulta(self, con, detallado):
        self._contar(con)
        return {}

    def nombre_tipo(self, codigo, cur, d):
        return ""

    def despues_consulta(self, con, cur, ctx, sql, res, detallado):
        res["estadisticas_sesion"], res["metricas"] = self._metricas(con)
        res["_plan_args"] = sql
        con.commit()
        return None

    def plan(self, con, ctx, res):
        sql = res.pop("_plan_args")
        c = con.cursor()
        try:
            c.execute(f"explain query plan {sql}")
            filas = c.fetchall()
        except Exception as e:
            return "no disponible", f"No se pudo obtener el plan: {e}", ""
        finally:
            c.close()
        nivel, L = {0: -1}, []
        for id_, padre, _, detalle in filas:
            nivel[id_] = nivel.get(padre, -1) + 1
            L.append("  " * nivel[id_] + ("-> " if nivel[id_] else "") + detalle)
        res["plan_hash_value"] = _hash_corto("|".join(re.sub(r"\d+", "", x) for x in L))
        return ("estimado", "\n".join(L),
                "SQLite solo entrega el plan elegido (EXPLAIN QUERY PLAN), sin filas ni tiempos reales por paso.\n"
                "SCAN = recorre la tabla completa; SEARCH ... USING INDEX = usa un índice; USE TEMP B-TREE = ordena o agrupa aparte.\n")

    def antes_modificacion(self, con, cur, tipo):
        self._contar(con)
        return {}

    def despues_modificacion(self, con, cur, ctx, res):
        res["estadisticas_sesion"], res["metricas"] = self._metricas(con)

    def es_no_existe(self, e):
        return bool(re.search(r"no such (table|index|view|trigger)", str(e), re.I))

    def es_error_dependencia(self, e):
        return "FOREIGN KEY constraint failed" in str(e)

    def resolver_tabla(self, cur, owner, nombre):
        esquema = owner or "main"
        cur.execute(f"select name from {self.citar(esquema)}.sqlite_master where type in ('table','view') and lower(name) = lower(?)",
                    (nombre,))
        f = cur.fetchone()
        return (esquema, f[0]) if f else None

    def lineas_entorno(self, con, cur):
        L = [f"- Versión de SQLite: {con.version}"]
        for p in ("journal_mode", "page_size", "cache_size", "foreign_keys", "automatic_index"):
            try:
                cur.execute(f"pragma {p}")
                L.append(f"- {p}: {cur.fetchone()[0]}")
            except Exception:
                pass
        try:
            cur.execute("select count(*) from sqlite_master where name = 'sqlite_stat1'")
            L.append("- Estadísticas (ANALYZE / sqlite_stat1): " + ("sí" if cur.fetchone()[0] else "no hay: el planificador no conoce los tamaños"))
        except Exception:
            pass
        return L

    def lineas_tablas(self, cur, tablas, sql):
        palabras, todas = self._usadas(sql)
        L = [] if tablas else ["No se pudieron identificar las tablas."]
        for owner, tabla in tablas:
            L += [f"### {tabla}", ""]
            q = self.citar(tabla)
            try:
                cur.execute(f"select count(*) from {self.citar(owner, tabla)}")
                L.append(f"- Filas: {cur.fetchone()[0]}")
            except Exception:
                pass
            try:
                cur.execute("select stat from sqlite_stat1 where tbl = ? and idx is null", (tabla,))
                f = cur.fetchone()
                if f:
                    L.append(f"- sqlite_stat1: {f[0]}")
            except Exception:
                pass
            cur.execute(f"pragma table_info({q})")
            cols = [c for c in cur.fetchall() if todas or c[1].upper() in palabras]
            if cols:
                L.append("- Columnas" + ("" if todas else " usadas en la query") + " (tipo declarado, NULL permitido, parte de la PK):")
                L += [f"  - {c[1]} {c[2] or '(sin tipo)'} {'NOT NULL' if c[3] else 'NULL'}" + (" · PK" if c[5] else "") for c in cols]
            cur.execute(f"pragma index_list({q})")
            idx = cur.fetchall()
            if idx:
                L.append("- Índices:")
                for _, n, u, origen, parcial in idx:
                    cur.execute(f"pragma index_info({self.citar(n)})")
                    L.append(f"  - {n} ({', '.join(str(c[2]) for c in cur.fetchall())})" + (" · UNIQUE" if u else "")
                             + {"pk": " · de la PK", "u": " · de un UNIQUE"}.get(origen, "") + (" · parcial" if parcial else ""))
            else:
                L.append("- Índices: ninguno")
            cur.execute(f"pragma foreign_key_list({q})")
            fks = cur.fetchall()
            if fks:
                L.append("- FK: " + ", ".join(f"{f[3]} → {f[2]}({f[4]})" for f in fks))
            L.append("")
        return L

    def iniciar_foto(self, con):
        con.commit()                          # en modo autocommit=False queda abierta una transacción nueva
        return None

    # respaldo
    def esquema(self, cur):
        return "main"

    def patrones_creacion(self):
        return [p for p in super().patrones_creacion() if p[0] != "SEQUENCE"]

    def existe(self, cur, tipo, owner, nombre, tabla=None):
        cur.execute(f"select count(*) from {self.citar(owner)}.sqlite_master where type = ? and lower(name) = lower(?)",
                    (tipo.lower(), nombre))
        return cur.fetchone()[0] > 0

    def nombre_ocupado(self, cur, owner, nombre, tipo="TABLE", tabla=None):
        cur.execute(f"select count(*) from {self.citar(owner)}.sqlite_master where lower(name) = lower(?)", (nombre,))
        return cur.fetchone()[0] > 0

    def tabla_de_indice(self, cur, owner, nombre, tabla=None):
        cur.execute(f"select tbl_name from {self.citar(owner)}.sqlite_master where type = 'index' and lower(name) = lower(?)", (nombre,))
        f = cur.fetchone()
        return (owner, f[0]) if f else ((owner, tabla) if tabla else None)

    def dependientes(self, cur, owner, tabla, largo):
        """Índices y triggers: sus nombres son únicos en toda la base y SQLite no deja renombrarlos. Se quitan de la
        copia _ANT (guardando su definición) y se vuelven a crear si se restaura la original."""
        cur.execute(f"select type, name, sql from {self.citar(owner)}.sqlite_master where type in ('index', 'trigger') "
                    "and lower(tbl_name) = lower(?) and sql is not null order by type, name", (tabla,))
        return [{"tipo": "GUARDADO", "subtipo": t.upper(), "owner": owner, "nombre": n, "respaldo": n,
                 "quitar": f"drop {t} {self.citar(owner, n)}", "restaurar": s} for t, n, s in cur.fetchall()]

    def tamano(self, cur, esquema, owner, tabla):
        filas = mb = None
        try:
            cur.execute(f"select count(*) from {self.citar(owner, tabla)}")
            filas = cur.fetchone()[0]
            cur.execute("select sum(pgsize) from dbstat where name = ?", (tabla,))
            b = cur.fetchone()[0]
            mb = round((b or 0) / 1048576, 1)
        except Exception:
            pass
        return filas, mb

    def _sql_de(self, cur, owner, tipo, nombre) -> str:
        cur.execute(f"select sql from {self.citar(owner)}.sqlite_master where type = ? and lower(name) = lower(?)",
                    (tipo.lower(), nombre))
        f = cur.fetchone()
        if not f or not f[0]:
            raise ValueError(f"No encuentro la definición de {nombre}.")
        return f[0]

    def sql_renombrar(self, cur, o, desde, hacia):
        tipo, owner = o["tipo"], o["owner"]
        if tipo == "TABLE":
            L = [f"alter table {self.citar(owner, o[desde])} rename to {self.citar(o[hacia])}"]
            guardados = [x for x in o.get("dependientes", []) if x["tipo"] == "GUARDADO"]
            L += [x["quitar"] for x in guardados] if hacia == "respaldo" else [x["restaurar"] for x in guardados]
            return L
        # índices y vistas no se pueden renombrar: se crean con el nombre nuevo desde su definición y se borra el anterior
        sql = self._sql_de(cur, owner, tipo, o[desde])
        nuevo = re.sub(rf"(?is)^(\s*create\s+(?:unique\s+)?(?:temp\w*\s+)?{tipo.lower()}\s+(?:if\s+not\s+exists\s+)?)"
                       r"(\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[\w$]+)(\s*\.\s*(\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|[\w$]+))?",
                       lambda m: m.group(1) + self.citar(o[hacia]), sql, count=1)
        return [nuevo, f"drop {tipo.lower()} {self.citar(owner, o[desde])}"]


# =========================================================================== registro

MOTORES: dict[str, Motor] = {m.clave: m for m in (Oracle(), PostgreSQL(), MySQL(), SQLServer(), SQLite())}
ORACLE = MOTORES["oracle"]


def motor(clave: str | None) -> Motor:
    return MOTORES.get((clave or "oracle").strip().lower(), ORACLE)


def de_config(cfg) -> Motor:
    return motor(cfg.get("conexion", "motor", fallback="oracle"))


def de_ejecucion(carpeta: Path) -> Motor:
    """Motor con que se hizo una ejecución (las anteriores a que existiera la opción son de Oracle)."""
    for n in ("script.json", "estadisticas.json"):
        p = Path(carpeta) / n
        if p.exists():
            try:
                return motor(json.loads(p.read_text(encoding="utf-8")).get("motor"))
            except Exception:
                pass
    return ORACLE


def lista() -> list[dict]:
    return [{"clave": m.clave, "nombre": m.nombre, "puerto": m.puerto, "etiquetas": m.ETIQUETAS} for m in MOTORES.values()]

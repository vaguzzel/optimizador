"""
Tablas de la ejecución anterior al validar un script optimizado.

Si el script crea tablas (CREATE TABLE / INDEX / SEQUENCE / VIEW, o SELECT ... INTO), la ejecución original ya las
dejó en la base y la optimizada fallaría ("ya existe"). Antes de correr la optimizada:
  - lo que creó la original se RENOMBRA a <nombre>_ANT (con sus índices y restricciones con nombre);
  - la optimizada crea todo con los nombres originales;
  - se compara cada tabla nueva con su _ANT (columnas, filas y diferencias en ambos sentidos).
Después se decide:
  - confirmar: se borran las _ANT (en Oracle con DROP sin PURGE: quedan en la papelera) y quedan las de la
    optimizada con el nombre original;
  - restaurar: se borra lo que creó la optimizada y las _ANT vuelven a su nombre.
El estado queda en <ejecución>/optimizacion/respaldo.json para que no se pierda si se cierra la herramienta.

Funciona igual en todos los motores: lo propio de cada uno (diccionario, cómo se renombra, qué nombres chocan) está
en motores.py; el de Oracle está aquí abajo (_OracleR), con las consultas de siempre.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import ejecutar_query as eq
import motores as mt

SUFIJO = "_ANT"
ARCHIVO = "respaldo.json"

_ID = r'(?:"[^"]+"|[A-Za-z][\w$#]*)'
_NOMBRE = rf"({_ID})(?:\s*\.\s*({_ID}))?"
_PATRONES = [
    ("TABLE", re.compile(r"(?i)\bcreate\s+(?:(?:global\s+temporary|sharded|duplicated|immutable|blockchain)\s+)*"
                         rf"table\s+(?:if\s+not\s+exists\s+)?{_NOMBRE}")),
    ("INDEX", re.compile(rf"(?i)\bcreate\s+(?:(?:unique|bitmap|multivalue)\s+)?index\s+(?:if\s+not\s+exists\s+)?{_NOMBRE}")),
    ("SEQUENCE", re.compile(rf"(?i)\bcreate\s+sequence\s+(?:if\s+not\s+exists\s+)?{_NOMBRE}")),
    # CREATE OR REPLACE VIEW no choca con nada: solo las vistas creadas sin OR REPLACE
    ("VIEW", re.compile(r"(?i)\bcreate\s+(?:(?:no\s*)?force\s+)?(?:(?:editioning|editionable|noneditionable)\s+)*"
                        rf"view\s+{_NOMBRE}")),
]
# error "no existe" de un DROP en Oracle: si el objeto se renombró a _ANT, el DROP del script ya cumplió su objetivo
NO_EXISTE = ("ORA-00942", "ORA-01418", "ORA-02289", "ORA-04043")
_IDENT = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_#][\w$#@]*)'


class ErrorRespaldo(Exception):
    pass


# --------------------------------------------------------------------------- estado en disco

def ruta(unidad: Path) -> Path:
    return Path(unidad) / "optimizacion" / ARCHIVO


def leer(unidad: Path) -> dict:
    try:
        return json.loads(ruta(unidad).read_text(encoding="utf-8"))
    except Exception:
        return {}


def guardar(unidad: Path, d: dict):
    p = ruta(unidad)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, indent=2, ensure_ascii=False, default=str), encoding="utf-8")


def pendiente(unidad: Path) -> dict | None:
    d = leer(unidad)
    return d if d.get("estado") == "pendiente" else None


def pendientes(salidas: Path) -> list[dict]:
    """Comparaciones sin decidir en todas las ejecuciones (para el aviso general)."""
    r = []
    for p in Path(salidas).glob(f"*/*/optimizacion/{ARCHIVO}"):
        u = p.parent.parent
        d = pendiente(u)
        if d:
            r.append({"carpeta": str(u), "consulta": d.get("consulta") or u.parent.name,
                      "objetos": [o["respaldo"] for o in d.get("objetos", [])],
                      "mb": round(sum(o.get("mb") or 0 for o in d.get("objetos", [])), 1), "desde": d.get("inicio")})
    return r


# --------------------------------------------------------------------------- qué crea el script

def _limpio(nombre: str) -> str:
    return nombre[1:-1] if nombre.startswith('"') else nombre.upper()


def _sin_comentarios(sql: str) -> str:
    """Quita comentarios pero deja los textos ('...'): un EXECUTE IMMEDIATE 'CREATE TABLE ...' también cuenta."""
    return re.sub(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", lambda m: m.group(0) if m.group(0).startswith("'") else " ",
                  sql, flags=re.S)


def objetos_creados(texto: str, motor=None) -> list[dict]:
    """[{tipo, owner (None = esquema actual), nombre, tabla (índices, fuera de Oracle)}] en el orden en que aparecen,
    sin repetir."""
    motor = motor or mt.ORACLE
    t = _sin_comentarios(texto)
    hallados = []
    if motor.clave == "oracle":
        for tipo, pat in _PATRONES:
            for m in pat.finditer(t):
                a, b = m.group(1), m.group(2)
                owner, nombre = (_limpio(a), _limpio(b)) if b else (None, _limpio(a))
                hallados.append((m.start(), tipo, owner, nombre, None))
    else:
        def ids(grupos):
            return [motor.normalizar_id(g) for g in grupos if g]
        for tipo, pat in motor.patrones_creacion():
            for m in pat.finditer(t):
                g = m.groups()
                mod, tab = None, []
                if tipo == "TABLE":
                    mod, partes = g[0], ids(g[1:4])
                elif tipo == "INDEX":
                    partes, tab = ids(g[0:3]), ids(g[3:6])
                else:
                    partes = ids(g[0:3])
                nombre, owner = partes[-1], (partes[-2] if len(partes) > 1 else None)
                if motor.es_temporal(nombre, mod):
                    continue
                tabla = None
                if tipo == "INDEX":
                    tabla = tab[-1]
                    owner = owner or (tab[-2] if len(tab) > 1 else None)
                    if motor.es_temporal(tabla, None):
                        continue
                hallados.append((m.start(), tipo, owner, nombre, tabla))
        if motor.clave in ("postgresql", "sqlserver"):            # SELECT ... INTO tabla también la crea
            for k, (_, q) in enumerate(motor.dividir(texto)):
                if motor.tipo(q) == "SELECT INTO":
                    obj = _destino_into(motor, q)
                    if obj:
                        hallados.append((t.find(q[:40]) if q[:40] in t else k, "TABLE", obj[0], obj[1], None))
    vistos, r = set(), []
    for _, tipo, owner, nombre, tabla in sorted(hallados, key=lambda x: x[0]):
        if (tipo, owner, nombre) not in vistos:
            vistos.add((tipo, owner, nombre))
            o = {"tipo": tipo, "owner": owner, "nombre": nombre}
            if tabla:
                o["tabla"] = tabla
            r.append(o)
    return r


def _destino_into(motor, sql: str) -> tuple[str | None, str] | None:
    """Tabla que crea un SELECT ... INTO (None si es temporal o asigna variables)."""
    limpio = motor.limpiar(sql)
    prof = 0
    for m in re.finditer(r"[()]|\binto\b", limpio, flags=re.I):
        if m.group(0) == "(":
            prof += 1
        elif m.group(0) == ")":
            prof -= 1
        elif prof == 0:
            mm = re.match(rf"(?i)\s*(temp\w*\s+|unlogged\s+)?(?:table\s+)?({_IDENT})(?:\s*\.\s*({_IDENT}))?(?:\s*\.\s*({_IDENT}))?",
                          limpio[m.end():])
            if not mm or (mm.group(1) and mm.group(1).strip().lower().startswith("temp")):
                return None
            partes = [motor.normalizar_id(x) for x in mm.groups()[1:] if x]
            if motor.es_temporal(partes[-1], None) or partes[-1].startswith("@"):
                return None
            return (partes[-2] if len(partes) > 1 else None), partes[-1]
    return None


def drops_del_script(texto: str, motor=None) -> set[tuple[str | None, str]]:
    """(owner, nombre) de los DROP TABLE/INDEX/SEQUENCE/VIEW del script."""
    motor = motor or mt.ORACLE
    t = _sin_comentarios(texto)
    r = set()
    if motor.clave == "oracle":
        for m in re.finditer(rf"(?i)\bdrop\s+(?:table|index|sequence|view)\s+{_NOMBRE}", t):
            a, b = m.group(1), m.group(2)
            r.add((_limpio(a), _limpio(b)) if b else (None, _limpio(a)))
        return r
    n = motor.normalizar_id
    for m in re.finditer(rf"(?i)\bdrop\s+(?:table|index|sequence|view)\s+(?:if\s+exists\s+)?({_IDENT})(?:\s*\.\s*({_IDENT}))?", t):
        a, b = m.group(1), m.group(2)
        r.add((n(a), n(b)) if b else (None, n(a)))
    return r


# --------------------------------------------------------------------------- diccionario de datos de Oracle

def _q(*partes: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in partes)


def _esquema(cur) -> str:
    cur.execute("select sys_context('USERENV', 'CURRENT_SCHEMA') from dual")
    return cur.fetchone()[0]


def _largo_max(cur) -> int:
    try:
        cur.execute("select data_length from all_tab_columns where owner = 'SYS' and table_name = 'ALL_OBJECTS' "
                    "and column_name = 'OBJECT_NAME'")
        f = cur.fetchone()
        return 128 if f and f[0] >= 128 else 30
    except Exception:
        return 30


def nombre_respaldo(nombre: str, largo: int, motor=None) -> str:
    """nombre_ANT (en PostgreSQL, nombre_ant: así se puede escribir sin comillas)."""
    suf = SUFIJO.lower() if getattr(motor, "mayusculas", None) == "lower" else SUFIJO
    return nombre[:largo - len(suf)] + suf


def _existe(cur, tipo: str, owner: str, nombre: str) -> bool:
    cur.execute("select count(*) from all_objects where owner = :o and object_name = :n and object_type = :t",
                o=owner, n=nombre, t=tipo)
    return cur.fetchone()[0] > 0


def _nombre_ocupado(cur, owner: str, nombre: str) -> bool:
    """¿Hay cualquier objeto con ese nombre en el esquema? (tablas, vistas y secuencias comparten nombres)."""
    cur.execute("select count(*) from all_objects where owner = :o and object_name = :n", o=owner, n=nombre)
    return cur.fetchone()[0] > 0


def _tabla_de_indice(cur, owner: str, nombre: str) -> tuple[str, str] | None:
    cur.execute("select table_owner, table_name from all_indexes where owner = :o and index_name = :n", o=owner, n=nombre)
    f = cur.fetchone()
    return (f[0], f[1]) if f else None


def _dependientes(cur, owner: str, tabla: str, largo: int) -> list[dict]:
    """Índices y restricciones con nombre puesto por el usuario: se renombran junto con la tabla."""
    r = []
    cur.execute("select constraint_name from all_constraints where owner = :o and table_name = :t "
                "and generated = 'USER NAME' and constraint_type in ('P', 'U', 'R', 'C') order by constraint_name",
                o=owner, t=tabla)
    r += [{"tipo": "CONSTRAINT", "owner": owner, "nombre": c, "respaldo": nombre_respaldo(c, largo)} for (c,) in cur.fetchall()]
    cur.execute("select owner, index_name from all_indexes where table_owner = :o and table_name = :t "
                "and generated = 'N' and index_type <> 'LOB' order by index_name", o=owner, t=tabla)
    r += [{"tipo": "INDEX", "owner": o, "nombre": i, "respaldo": nombre_respaldo(i, largo)} for o, i in cur.fetchall()]
    return r


def _tamano(cur, esquema: str, owner: str, tabla: str) -> tuple[int | None, float | None]:
    filas = mb = None
    try:
        cur.execute("select num_rows from all_tables where owner = :o and table_name = :t", o=owner, t=tabla)
        f = cur.fetchone()
        filas = f[0] if f else None
    except Exception:
        pass
    if owner == esquema:
        try:
            cur.execute("select sum(bytes) from user_segments where segment_name = :t", t=tabla)
            b = cur.fetchone()[0]
            mb = round(b / 1048576, 1) if b else 0.0
        except Exception:
            pass
    return filas, mb


def _permisos(cur, owner: str, tabla: str) -> set[tuple[str, str]]:
    try:
        cur.execute("select grantee, privilege from all_tab_privs where table_schema = :o and table_name = :t",
                    o=owner, t=tabla)
        return {(g, p) for g, p in cur.fetchall()}
    except Exception:
        return set()


class _OracleR:
    """Lo mismo que piden los motores de motores.py, con el diccionario de Oracle."""
    clave, papelera, ddl_transaccional = "oracle", True, False

    esquema = staticmethod(_esquema)
    largo_max = staticmethod(_largo_max)
    dependientes = staticmethod(_dependientes)
    tamano = staticmethod(_tamano)
    permisos = staticmethod(_permisos)
    citar = staticmethod(_q)

    def existe(self, cur, tipo, owner, nombre, tabla=None):
        return _existe(cur, tipo, owner, nombre)

    def nombre_ocupado(self, cur, owner, nombre, tipo="TABLE", tabla=None):
        if tipo == "CONSTRAINT":
            cur.execute("select count(*) from all_constraints where owner = :o and constraint_name = :n", o=owner, n=nombre)
            return cur.fetchone()[0] > 0
        return _nombre_ocupado(cur, owner, nombre)

    def tabla_de_indice(self, cur, owner, nombre, tabla=None):
        return _tabla_de_indice(cur, owner, nombre)

    def sql_renombrar(self, cur, o, desde, hacia):
        tipo, owner = o["tipo"], o["owner"]
        if tipo == "TABLE":
            L = [f"alter table {_q(owner, o[desde])} rename to {_q(o[hacia])}"]
            L += [f"alter table {_q(owner, o[hacia])} rename constraint {_q(x[desde])} to {_q(x[hacia])}"
                  for x in o.get("dependientes", []) if x["tipo"] == "CONSTRAINT"]
            L += [f"alter index {_q(x['owner'], x[desde])} rename to {_q(x[hacia])}"
                  for x in o.get("dependientes", []) if x["tipo"] == "INDEX"]
            return L
        if tipo == "INDEX":
            return [f"alter index {_q(owner, o[desde])} rename to {_q(o[hacia])}"]
        return [f"rename {_q(o[desde])} to {_q(o[hacia])}"]       # SEQUENCE, VIEW (del propio esquema)

    def sql_drop(self, o, nombre):
        return f"drop {o['tipo'].lower()} {_q(o['owner'], nombre)}"   # tablas sin PURGE: quedan en la papelera

    def es_error_dependencia(self, e):
        return "ORA-02449" in str(e)

    def texto_borrado(self):
        return "queda en la papelera de Oracle"


_ORACLE_R = _OracleR()


def _r(con):
    """Quien sabe hacer las cosas en la base de esta conexión (Oracle o el motor de motores.py)."""
    m = eq.motor_de(con)
    return _ORACLE_R if m.clave == "oracle" else m


# --------------------------------------------------------------------------- antes de ejecutar la optimizada

def _clave(o: dict) -> tuple[str, str, str]:
    return o["tipo"], o["owner"], o["nombre"]


def plan_validar(con, unidad: Path, texto_opt: str) -> dict:
    """Qué hay que hacer antes de ejecutar la optimizada:
    renombrar: objetos de la ejecución original que la optimizada volvería a crear (pasan a _ANT);
    borrar: lo que dejó una vuelta optimizada anterior (la referencia sigue siendo la original, en _ANT);
    conflictos: cosas que impiden seguir (p. ej. ya existe un _ANT que no es de esta comparación)."""
    R = _r(con)
    cur = con.cursor()
    try:
        esquema, largo = R.esquema(cur), R.largo_max(cur)
        d = pendiente(unidad) or {}
        guardados = {_clave(o) for o in d.get("objetos", [])}
        renombrar, borrar, conflictos = [], [], []
        # 1) lo de una vuelta anterior: todo lo que quedó con nombre original (o creado de nuevo) se borra
        for o in d.get("objetos", []):
            if not R.existe(cur, o["tipo"], o["owner"], o["respaldo"], o.get("tabla")):
                conflictos.append(f"{o['owner']}.{o['respaldo']} (la copia de la original) ya no está en la base. "
                                  "Revisa qué pasó antes de seguir.")
            if R.existe(cur, o["tipo"], o["owner"], o["nombre"], o.get("tabla")):
                borrar.append({**o, "motivo": "de una vuelta anterior"})
        for o in d.get("creados_optimizada", []):
            if _clave(o) not in guardados and R.existe(cur, o["tipo"], o["owner"], o["nombre"], o.get("tabla")):
                borrar.append({**o, "motivo": "de una vuelta anterior"})
        tablas_borrar = {(o["owner"], o["nombre"]) for o in borrar if o["tipo"] == "TABLE"}
        borrar = [o for o in borrar if not (o["tipo"] == "INDEX" and
                                           R.tabla_de_indice(cur, o["owner"], o["nombre"], o.get("tabla")) in tablas_borrar)]

        # 2) lo que creó la original y la optimizada volverá a crear: se renombra a _ANT
        creados = objetos_creados(texto_opt, eq.motor_de(con))
        for o in creados:
            o["owner"] = o["owner"] or esquema
        tablas_ren = set()
        se_borran = {_clave(o) for o in borrar}
        for o in sorted(creados, key=lambda x: x["tipo"] != "TABLE"):     # primero las tablas
            if _clave(o) in guardados | se_borran or not R.existe(cur, o["tipo"], o["owner"], o["nombre"], o.get("tabla")):
                continue
            if o["tipo"] == "INDEX":
                t = R.tabla_de_indice(cur, o["owner"], o["nombre"], o.get("tabla"))
                if t in tablas_ren or t in tablas_borrar:
                    continue                                 # se renombra (o se borra) junto con su tabla
            if R.clave == "oracle" and o["tipo"] in ("SEQUENCE", "VIEW") and o["owner"] != esquema:
                conflictos.append(f"{o['owner']}.{o['nombre']} ya existe y es de otro esquema: no puedo renombrarla.")
                continue
            item = {**o, "respaldo": nombre_respaldo(o["nombre"], largo, R), "dependientes": []}
            if o["tipo"] == "TABLE":
                item["dependientes"] = R.dependientes(cur, o["owner"], o["nombre"], largo)
                item["filas"], item["mb"] = R.tamano(cur, esquema, o["owner"], o["nombre"])
                tablas_ren.add((o["owner"], o["nombre"]))
            for x in [item] + item["dependientes"]:
                if x["tipo"] == "GUARDADO":
                    continue                                 # se quita de la copia y se recrea al restaurar
                ocupado = R.nombre_ocupado(cur, x["owner"], x["respaldo"], x["tipo"], x.get("tabla"))
                if ocupado:
                    conflictos.append(f"{x['owner']}.{x['respaldo']} ya existe y no es de esta comparación: no la piso. "
                                      "Bórrala o cámbiale el nombre, y vuelve a intentarlo.")
            renombrar.append(item)
        return {"renombrar": renombrar, "borrar": borrar, "conflictos": conflictos, "esquema": esquema,
                "pendiente": bool(d), "papelera": R.papelera, "texto_borrado": R.texto_borrado()}
    finally:
        cur.close()
        _terminar(con, R)


def _terminar(con, R):
    """En los motores con DDL transaccional, las lecturas del diccionario dejan una transacción abierta."""
    if R.clave != "oracle":
        try:
            con.commit()
        except Exception:
            pass


def _ejecutar(con, cur, sql: str, R=None):
    eq.log.info("  %s", sql)
    try:
        cur.execute(sql)
        if R is not None and R.clave != "oracle":
            con.commit()
    except Exception:
        if R is not None and R.clave != "oracle":
            try:
                con.rollback()
            except Exception:
                pass
        raise


def _drop(con, cur, o: dict, R):
    nombre = o.get("respaldo_a_borrar") or o["nombre"]
    _ejecutar(con, cur, R.sql_drop(o, nombre), R)


def _borrar_varios(con, cur, objetos: list[dict], R):
    """Borra en un orden que respete las FK entre ellas (primero las tablas hijas)."""
    faltan = list(objetos)
    for _ in range(len(faltan) + 1):
        if not faltan:
            return
        siguen, ultimo = [], None
        for o in faltan:
            try:
                _drop(con, cur, o, R)
            except Exception as e:
                if not R.es_error_dependencia(e):
                    raise
                siguen.append(o)
                ultimo = e
        if len(siguen) == len(faltan):
            raise ultimo
        faltan = siguen


def _renombrar(con, cur, o: dict, desde: str, hacia: str, R):
    """Renombra un objeto y sus dependientes. desde/hacia: 'nombre' o 'respaldo'."""
    for sql in R.sql_renombrar(cur, o, desde, hacia):
        _ejecutar(con, cur, sql, R)


def preparar(con, unidad: Path, texto_opt: str, n: int, aceptados: list[str] | None,
             consulta: str = "") -> set[tuple[str, str]]:
    """Aplica plan_validar (borra lo de vueltas anteriores y renombra a _ANT). Devuelve (owner, nombre) de lo que
    ya no existe con su nombre original, para que un DROP del script sobre eso no detenga la ejecución."""
    R = _r(con)
    p = plan_validar(con, unidad, texto_opt)
    if p["conflictos"]:
        raise ErrorRespaldo("No puedo preparar la comparación:\n- " + "\n- ".join(p["conflictos"]))
    nombres = [f"{o['owner']}.{o['nombre']}" for o in p["renombrar"] + p["borrar"]]
    if nombres and set(nombres) - set(aceptados or []):
        raise ErrorRespaldo("Lo que hay en la base cambió desde que lo confirmaste. Vuelve a presionar «ejecutar y validar».")
    d = pendiente(unidad) or {"estado": "pendiente", "inicio": dt.datetime.now().isoformat(timespec="seconds"),
                               "consulta": consulta, "motor": R.clave, "objetos": [], "creados_optimizada": [], "vueltas": []}
    cur = con.cursor()
    try:
        if p["borrar"]:
            eq.log.info("Borrando lo que dejó la vuelta anterior (las copias _ANT de la original se mantienen)...")
            _borrar_varios(con, cur, p["borrar"], R)
        d["creados_optimizada"] = []
        if p["renombrar"]:
            eq.log.info("Renombrando lo que creó la ejecución original, para compararlo después:")
        for o in p["renombrar"]:
            d["estado"] = "pendiente"
            _renombrar(con, cur, o, "nombre", "respaldo", R)
            d["objetos"].append(o)
            guardar(unidad, d)                               # después de cada uno: si algo falla, queda registrado
        if d["objetos"]:
            d["vueltas"] = sorted(set(d.get("vueltas", [])) | {n})
            d["ultima_vuelta"] = n
            guardar(unidad, d)
    finally:
        cur.close()
    return {(o["owner"], o["nombre"]) for o in d["objetos"]} | {(o["owner"], o["nombre"]) for o in p["borrar"]}


def registrar_creados(con, unidad: Path, texto_opt: str):
    """Después de ejecutar la optimizada: anota lo que creó que no estaba en la original (al restaurar se borra)."""
    d = pendiente(unidad)
    if not d:
        return
    R = _r(con)
    cur = con.cursor()
    try:
        esquema = R.esquema(cur)
        guardados = {_clave(o) for o in d["objetos"]}
        nuevos = []
        for o in sorted(objetos_creados(texto_opt, eq.motor_de(con)), key=lambda x: x["tipo"] != "TABLE"):
            o["owner"] = o["owner"] or esquema
            if _clave(o) in guardados or not R.existe(cur, o["tipo"], o["owner"], o["nombre"], o.get("tabla")):
                continue
            if o["tipo"] == "INDEX":
                t = R.tabla_de_indice(cur, o["owner"], o["nombre"], o.get("tabla"))
                if t and ("TABLE", *t) in guardados | {_clave(x) for x in nuevos}:
                    continue                                 # se va junto con su tabla
            nuevos.append(o)
        d["creados_optimizada"] = nuevos
        guardar(unidad, d)
    finally:
        cur.close()
        _terminar(con, R)


# --------------------------------------------------------------------------- comparar

def comparar_tablas(con, unidad: Path) -> list[dict]:
    """Cada tabla de la optimizada contra su _ANT, en la misma foto (columnas, filas, diferencias en ambos sentidos)."""
    d = pendiente(unidad)
    if not d:
        return []
    R = _r(con)
    cur = con.cursor()
    r = []
    try:
        for o in d["objetos"]:
            if o["tipo"] != "TABLE":
                continue
            item = {"tabla": o["nombre"], "respaldo": o["respaldo"], "owner": o["owner"]}
            existe = R.existe(cur, "TABLE", o["owner"], o["nombre"])
            _terminar(con, R)
            if not existe:
                item.update(equivalente=None, motivo=f"La optimizada ya no crea esta tabla (la de la original sigue como {o['respaldo']}).")
            else:
                eq.log.info("Comparando la tabla %s con %s (la de la original)...", o["nombre"], o["respaldo"])
                v = eq.validar(con, f"select * from {R.citar(o['owner'], o['respaldo'])}",
                               f"select * from {R.citar(o['owner'], o['nombre'])}")
                item.update({k: v.get(k) for k in ("equivalente", "motivo", "filas_original", "filas_optimizada",
                                                   "solo_en_original", "solo_en_optimizada", "diferencias_columnas",
                                                   "advertencias", "muestra")})
                if v.get("equivalente"):
                    item["motivo"] = "Mismas columnas y mismas filas que la tabla de la original."
                elif v.get("diferencias_columnas"):
                    item["motivo"] = "Las columnas no son iguales a las de la tabla de la original."
                else:
                    item["motivo"] = "Las filas no son iguales a las de la tabla de la original."
            r.append(item)
    finally:
        cur.close()
        _terminar(con, R)
    return r


# --------------------------------------------------------------------------- después: confirmar o restaurar

def plan_resolver(con, unidad: Path, accion: str) -> dict:
    """accion 'confirmar': se borran las _ANT (o vuelven a su nombre si la optimizada ya no crea ese objeto).
    accion 'restaurar': se borra lo de la optimizada y las _ANT vuelven a su nombre."""
    d = pendiente(unidad)
    if not d:
        raise ErrorRespaldo("No hay una comparación pendiente en esta ejecución.")
    R = _r(con)
    cur = con.cursor()
    try:
        borrar, renombrar, avisos = [], [], []
        for o in d["objetos"]:
            nuevo = R.existe(cur, o["tipo"], o["owner"], o["nombre"], o.get("tabla"))
            if not R.existe(cur, o["tipo"], o["owner"], o["respaldo"], o.get("tabla")):
                avisos.append(f"{o['owner']}.{o['respaldo']} ya no está en la base: no se puede {'borrar' if accion == 'confirmar' else 'devolver'}.")
                continue
            if accion == "confirmar":
                if nuevo:
                    borrar.append({**o, "respaldo_a_borrar": o["respaldo"], "mostrar": o["respaldo"]})
                    if o["tipo"] == "TABLE":
                        faltan = R.permisos(cur, o["owner"], o["respaldo"]) - R.permisos(cur, o["owner"], o["nombre"])
                        if faltan:
                            avisos.append(f"{o['nombre']} no tiene permisos que sí tenía la original: "
                                          + ", ".join(f"{p} a {g}" for g, p in sorted(faltan))
                                          + ". Si se necesitan, hay que volver a darlos (GRANT).")
                else:
                    renombrar.append({**o, "motivo": "la optimizada ya no la crea: se mantiene la de la original"})
            else:
                if nuevo:
                    borrar.append({**o, "mostrar": o["nombre"], "motivo": "de la optimizada"})
                renombrar.append(o)
        if accion == "restaurar":
            for o in d.get("creados_optimizada", []):
                if R.existe(cur, o["tipo"], o["owner"], o["nombre"], o.get("tabla")):
                    borrar.append({**o, "mostrar": o["nombre"], "motivo": "solo la crea la optimizada"})
        tablas = {(o["owner"], o.get("respaldo_a_borrar") or o["nombre"]) for o in borrar if o["tipo"] == "TABLE"}
        borrar = [o for o in borrar if not (o["tipo"] == "INDEX" and
                                           R.tabla_de_indice(cur, o["owner"], o.get("respaldo_a_borrar") or o["nombre"],
                                                             o.get("tabla")) in tablas)]
        return {"accion": accion, "borrar": borrar, "renombrar": renombrar, "avisos": avisos,
                "vuelta": d.get("ultima_vuelta"), "papelera": R.papelera and any(o["tipo"] == "TABLE" for o in borrar),
                "texto_borrado": R.texto_borrado(),
                "definitivos": [o["mostrar"] for o in borrar if not (R.papelera and o["tipo"] == "TABLE")]}
    finally:
        cur.close()
        _terminar(con, R)


def resolver(con, unidad: Path, accion: str) -> dict:
    p = plan_resolver(con, unidad, accion)
    d = pendiente(unidad)
    R = _r(con)
    cur = con.cursor()
    try:
        eq.log.info("%s la comparación de tablas:", "Confirmando" if accion == "confirmar" else "Restaurando")
        _borrar_varios(con, cur, p["borrar"], R)
        for o in p["renombrar"]:
            _renombrar(con, cur, o, "respaldo", "nombre", R)
    finally:
        cur.close()
    d["estado"] = "confirmada" if accion == "confirmar" else "restaurada"
    d["fin"] = dt.datetime.now().isoformat(timespec="seconds")
    if accion == "confirmar":
        d["vuelta_confirmada"] = d.get("ultima_vuelta")
    guardar(unidad, d)
    return {"ok": True, "estado": d["estado"], "avisos": p["avisos"]}

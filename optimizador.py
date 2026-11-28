"""
Optimizador: usa las instrucciones y el manual de equivalencias del agente optimizador
(carpeta optimizador/) con Claude en modo no interactivo, sobre la carpeta de una ejecución.

Dos modos, según lo que se ejecutó:
  - una consulta:      optimiza esa query y valida que devuelva exactamente lo mismo.
  - un script (.sql con varias sentencias): optimiza el SCRIPT COMPLETO como una unidad. El script
    optimizado se ejecuta entero y se compara cada salida (Q1, Q2...) con la original, por etiqueta.

Por cada vuelta crea  <carpeta de la ejecución>/optimizacion/iteracion_N/  con:
    informe.md                          respuesta completa del optimizador (diagnóstico, alternativas A/B/C...)
    query_optimizada.sql | script_optimizado.sql   la propuesta para ejecutar (si propuso una)
    estado.json                         estado de la iteración (para la interfaz)
y, si se ejecuta y valida:
    ejecucion/              CSV, plan, estadísticas y log de la versión optimizada
    validacion.txt          resultado de la validación de equivalencia
    comparacion.json        métricas antes / después
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import ejecutar_query as eq
import motores as mt
import respaldo as rs

CARPETA_AGENTE = eq.BASE / "optimizador"
INSTRUCCIONES = CARPETA_AGENTE / "instrucciones_agente.txt"
REGLAS = CARPETA_AGENTE / "Reglas de equivalencia Oracle.md"
INSTRUCCIONES_MOTOR = CARPETA_AGENTE / "instrucciones_motor.txt"      # PostgreSQL, MySQL, SQL Server, SQLite


def reglas_de(motor) -> Path:
    return CARPETA_AGENTE / f"Reglas de equivalencia {motor.nombre.split(' /')[0]}.md"

ADENDA_COMUN = """
# MODO AUTOMÁTICO (herramienta "Optimizador")
- Recibes un paquete generado automáticamente desde una ejecución real en la base {motor} (ambiente de pruebas): el SQL, la versión y configuración del motor, el plan (real si se pudo medir), métricas medidas y la estructura de las tablas (columnas usadas, NOT NULL, PK/UNIQUE/FK, índices, estadísticas). Es evidencia: no pidas lo que ya está. Lo que falte (por ejemplo el propósito funcional), decláralo como supuesto.
- Tú no ejecutas nada. La herramienta ejecutará tu propuesta y validará la equivalencia automáticamente. Igual incluye el script de validación en tu respuesta.
- Si se incluyen iteraciones anteriores, trae sus resultados MEDIDOS: aprende de ellos. No repitas un cambio que no mejoró ni uno que no fue equivalente.
"""

ADENDA_QUERY = """
- La herramienta valida comparando columnas, conteos y la diferencia como multiconjunto en ambos sentidos, en la misma foto de los datos ({validacion}).
- La query ejecutable que propongas debe ser UNA sola sentencia SELECT o WITH, sin ";" final, ejecutable tal cual (sin DDL previo). Si tu mejor propuesta requiere DDL (índices, estadísticas), déjala en las alternativas y, como query ejecutable, entrega la mejor versión que no lo requiera (por ejemplo con hints) o ninguna.
- Al FINAL de tu respuesta agrega exactamente este bloque, que la herramienta lee:

=== PARA LA HERRAMIENTA ===
ESTADO: PROPUESTA | REQUIERE CONFIRMACIÓN | SIN CAMBIOS
RESUMEN: una sola línea, en lenguaje simple, con qué cambias y qué esperas
```sql
query optimizada completa (vacío si SIN CAMBIOS)
```
"""

ADENDA_SCRIPT = """
# MODO SCRIPT COMPLETO
- Lo que recibes es un SCRIPT ENTERO: varias sentencias que la herramienta ejecuta en orden, en una misma sesión. Cada SELECT genera su propia salida (un CSV). Cada sentencia que modifica datos (DELETE, INSERT, UPDATE, MERGE, TRUNCATE, bloques...) recibe commit apenas termina bien; si una falla, se hace rollback de esa sentencia y el resto del script no se ejecuta.
- Optimiza el script COMO UN TODO, no cada sentencia por separado: tiempo total, trabajo repetido entre sentencias (las mismas tablas grandes leídas varias veces, los mismos filtros o subconsultas repetidos), el orden de las sentencias, y la forma de limpiar o cargar ({carga}). Prioriza las sentencias que más pesan según las métricas medidas.
- Debe producir EXACTAMENTE las mismas salidas: cada SELECT original que genera salida debe seguir existiendo con la MISMA etiqueta y devolver exactamente el mismo resultado (mismas columnas, filas, duplicados y orden si tiene ORDER BY). La herramienta compara cada salida por su etiqueta. Puedes reescribir cualquier sentencia, pero no fusionar dos salidas en una ni eliminar una.
- La etiqueta es una línea de comentario justo antes de la sentencia, con este formato exacto: "-- Q1 ----------" (nombre de la etiqueta y al menos tres guiones). Conserva las etiquetas que muestra el paquete. Si agregas una sentencia nueva, dale una etiqueta nueva que no choque con las existentes.
- Las sentencias que modifican datos deben dejar la base EXACTAMENTE en el mismo estado final que el original. Cambiar DELETE por TRUNCATE no es equivalente en general ({truncate}): si lo propones, el ESTADO debe ser REQUIERE CONFIRMACIÓN y explicas la condición.
- No crees objetos permanentes nuevos (índices, tablas, vistas, GTT, estadísticas) dentro del script ejecutable: eso va en las alternativas A/C. El script ejecutable no debe necesitar DDL previo.
- Si una sentencia no se puede mejorar, déjala tal cual (idéntica). En el punto 5 del formato entrega el SCRIPT COMPLETO optimizado, sin abreviar.
- Formato del script: {formato}
- Al FINAL de tu respuesta agrega exactamente este bloque, que la herramienta lee:

=== PARA LA HERRAMIENTA ===
ESTADO: PROPUESTA | REQUIERE CONFIRMACIÓN | SIN CAMBIOS
RESUMEN: una sola línea, en lenguaje simple, con qué cambias en el script y qué esperas
```sql
script optimizado completo, con sus etiquetas (vacío si SIN CAMBIOS)
```
"""


class ErrorOptimizador(Exception):
    pass


# --------------------------------------------------------------------------- utilidades

def carpeta_opt(carpeta: Path) -> Path:
    return Path(carpeta) / "optimizacion"


def es_script(carpeta: Path) -> bool:
    return (Path(carpeta) / "script.json").exists()


def iteraciones(carpeta: Path) -> list[Path]:
    base = carpeta_opt(carpeta)
    if not base.exists():
        return []
    its = [p for p in base.iterdir() if p.is_dir() and re.fullmatch(r"iteracion_\d+", p.name)]
    return sorted(its, key=lambda p: int(p.name.split("_")[1]))


def _leer_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _escribir_json(p: Path, d: dict):
    p.write_text(json.dumps(d, indent=2, ensure_ascii=False, default=str), encoding="utf-8")


def _propuesta(it: Path) -> Path | None:
    for n in ("script_optimizado.sql", "query_optimizada.sql"):
        if (it / n).exists():
            return it / n
    return None


def ruta_claude(cfg) -> str:
    c = cfg.get("optimizador", "claude", fallback="").strip()
    if c and Path(c).exists():
        return c
    encontrado = shutil.which("claude")
    if encontrado:
        return encontrado
    for p in (Path.home() / ".local" / "bin" / "claude.exe", Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd"):
        if p.exists():
            return str(p)
    raise ErrorOptimizador("No encuentro Claude Code (claude.exe) en este PC.")


def metricas(est: dict) -> dict:
    mm = eq.metricas_de(est)
    return {
        "duracion_s": est.get("duracion_total_s"),
        "filas": est.get("filas"),
        "lecturas_logicas": mm.get("lecturas_logicas"),
        "lecturas_fisicas": mm.get("lecturas_fisicas"),
        "cpu_s": mm.get("cpu_s"),
        "plan_hash_value": est.get("plan_hash_value"),
    }


def metricas_script(sc: dict) -> dict:
    return {"duracion_s": sc.get("duracion_s"), "lecturas_logicas": sc.get("lecturas_logicas"),
            "cpu_s": sc.get("cpu_s"), "sentencias": len(sc.get("partes", [])), "salidas": len(sc.get("salidas", []))}


def _normalizar(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip().rstrip(";").strip()


# --------------------------------------------------------------------------- análisis

def _historia(carpeta: Path) -> str:
    """Resultados medidos de iteraciones anteriores, para que el optimizador aprenda de ellos."""
    L = []
    for it in iteraciones(carpeta):
        st = _leer_json(it / "estado.json")
        if not st:
            continue
        L += [f"### Iteración {st.get('n')}", f"- Estado del optimizador: {st.get('estado')}",
              f"- Resumen: {st.get('resumen')}"]
        q = _propuesta(it)
        if q:
            L += ["- Propuesta:", "```sql", q.read_text(encoding="utf-8").strip(), "```"]
        if st.get("error_query"):
            L.append(f"- No se pudo ejecutar: {st['error_query']}")
        comp = _leer_json(it / "comparacion.json")
        if comp:
            a, d = comp.get("original", {}), comp.get("optimizada", {})
            v = comp.get("validacion", {})
            if comp.get("estado_ejecucion") != "OK":
                L.append(f"- Falló al ejecutarse: {comp.get('error_ejecucion')}")
            L.append(f"- Medido: duración {a.get('duracion_s')} s → {d.get('duracion_s')} s · lecturas lógicas "
                     f"{a.get('lecturas_logicas')} → {d.get('lecturas_logicas')}"
                     + (f" · plan_hash {a.get('plan_hash_value')} → {d.get('plan_hash_value')}" if comp.get("modo") != "script" else ""))
            if v:
                L.append(f"- Validación: {'EQUIVALENTES' if v.get('equivalente') else 'NO EQUIVALENTES'} — {v.get('motivo', '')}")
            for t in v.get("tablas") or []:
                if t.get("equivalente") is not None:
                    L.append(f"  - tabla creada {t['tabla']}: "
                             + ("igual a la de la original" if t["equivalente"] else "DISTINTA a la de la original")
                             + (f" · {t.get('solo_en_original')} filas solo en original, {t.get('solo_en_optimizada')} solo en optimizada"
                                if not t["equivalente"] and t.get("filas_original") is not None else ""))
            for s in v.get("salidas", []):
                L.append(f"  - {s['etiqueta']}: {'igual' if s.get('equivalente') else 'DISTINTA'}"
                         + (" (sin cambios)" if s.get("sin_cambios") else "")
                         + (f" · {s.get('solo_en_original')} filas solo en original, {s.get('solo_en_optimizada')} solo en optimizada"
                            if not s.get("equivalente") else ""))
            if comp.get("partes"):
                L.append("- Por sentencia (duración original → optimizada, lecturas lógicas):")
                for p in comp["partes"]:
                    o, n = p.get("original") or {}, p.get("optimizada") or {}
                    L.append(f"  - {p['etiqueta']}: {o.get('duracion_s', '-')} s → {n.get('duracion_s', '-')} s · "
                             f"{o.get('lecturas_logicas', '-')} → {n.get('lecturas_logicas', '-')}")
            if comp.get("modo") != "script":
                plan = it / "ejecucion" / "plan_ejecucion.txt"
                if plan.exists():
                    L += ["- Plan real de la optimizada:", "```", plan.read_text(encoding="utf-8").strip()[:12000], "```"]
            else:
                for p in (comp.get("partes") or []):
                    plan = Path((p.get("optimizada") or {}).get("carpeta") or "") / "plan_ejecucion.txt"
                    if (p.get("optimizada") or {}).get("carpeta") and plan.exists():
                        L += [f"- Plan real de {p['etiqueta']} en la optimizada:", "```",
                              plan.read_text(encoding="utf-8").strip()[:6000], "```"]
        elif st.get("tiene_query"):
            L.append("- No se ejecutó ni validó.")
        L.append("")
    return "\n".join(L)


# Lo que cambia de un motor a otro en las instrucciones del modo automático
DETALLES = {
    "oracle": {"carga": "DELETE masivo, INSERT /*+ APPEND */, commits, etc.",
               "truncate": "TRUNCATE es DDL: hace commit implícito, no dispara triggers, no se puede deshacer, exige otros "
                           "privilegios y falla con FK habilitadas que la referencian",
               "formato": 'cada sentencia SQL termina en ";"; los bloques PL/SQL (BEGIN/DECLARE/CREATE PROCEDURE...) terminan '
                          'con una línea que tiene solo "/". Sin comandos de SQL*Plus (SET, PROMPT, SPOOL...).'},
    "postgresql": {"carga": "DELETE masivo, INSERT ... SELECT, tablas UNLOGGED para pasos intermedios, commits, etc.",
                   "truncate": "TRUNCATE no dispara triggers ON DELETE, toma un bloqueo ACCESS EXCLUSIVE, reinicia o no las "
                               "secuencias según RESTART IDENTITY y falla si otra tabla la referencia con FK (salvo CASCADE, "
                               "que borra más)",
                   "formato": 'cada sentencia termina en ";"; los bloques (DO $$ ... $$, CREATE FUNCTION ... AS $$ ... $$) usan '
                              'comillas de dólar. Sin comandos de psql (líneas que empiezan con barra invertida).'},
    "mysql": {"carga": "DELETE masivo por lotes, INSERT ... SELECT, commits, etc.",
              "truncate": "TRUNCATE es DDL: hace commit implícito, no dispara triggers, reinicia el AUTO_INCREMENT y falla si "
                          "otra tabla la referencia con FK",
              "formato": 'cada sentencia termina en ";". Si un procedimiento o trigger lleva ";" adentro, enciérralo con '
                         '"DELIMITER $$" antes y "$$" + "DELIMITER ;" después.'},
    "sqlserver": {"carga": "DELETE masivo por lotes, INSERT ... SELECT WITH (TABLOCK), SELECT ... INTO, commits, etc.",
                  "truncate": "TRUNCATE no dispara triggers, reinicia el IDENTITY, exige ALTER sobre la tabla y falla si otra "
                              "tabla la referencia con FK",
                  "formato": 'cada sentencia termina en ";". Lo que deba ir junto en un lote (DECLARE de variables, IF/WHILE, '
                             'CREATE PROCEDURE/VIEW...) termina con una línea que tiene solo "GO". Sin comandos de sqlcmd (:setvar...).'},
    "sqlite": {"carga": "DELETE masivo, INSERT ... SELECT, transacciones, etc.",
               "truncate": "SQLite no tiene TRUNCATE: DELETE sin WHERE ya es rápido",
               "formato": 'cada sentencia termina en ";" (los triggers CREATE TRIGGER ... BEGIN ... END; van completos).'},
}


def _sistema(script: bool, motor=None) -> str:
    motor = motor or mt.ORACLE
    if motor.clave == "oracle":
        if not INSTRUCCIONES.exists():
            raise ErrorOptimizador(f"Falta {INSTRUCCIONES}")
        partes = [INSTRUCCIONES.read_text(encoding="utf-8")]
        if REGLAS.exists():
            partes.append("\n\n# DOCUMENTO DE CONOCIMIENTO: Reglas de equivalencia Oracle\n\n" + REGLAS.read_text(encoding="utf-8"))
    else:
        if not INSTRUCCIONES_MOTOR.exists():
            raise ErrorOptimizador(f"Falta {INSTRUCCIONES_MOTOR}")
        partes = [INSTRUCCIONES_MOTOR.read_text(encoding="utf-8").replace("{MOTOR}", motor.nombre)]
        reglas = reglas_de(motor)
        if reglas.exists():
            partes.append(f"\n\n# DOCUMENTO DE CONOCIMIENTO: Reglas de equivalencia {motor.nombre}\n\n"
                          + reglas.read_text(encoding="utf-8"))
    d = DETALLES[motor.clave]
    adenda = ADENDA_COMUN + (ADENDA_SCRIPT if script else ADENDA_QUERY)
    adenda = (adenda.replace("{motor}", motor.nombre).replace("{validacion}", motor.texto_metodo.split(";")[0])
              .replace("{carga}", d["carga"]).replace("{truncate}", d["truncate"]).replace("{formato}", d["formato"]))
    partes.append(adenda)
    return "\n".join(partes)


def interpretar(texto: str) -> dict:
    m = re.search(r"=== *PARA LA HERRAMIENTA *===(.*)$", texto, flags=re.S)
    if not m:
        return {"estado": "SIN FORMATO", "resumen": "El optimizador respondió sin el bloque final; revisa el informe.",
                "query": ""}
    bloque = m.group(1)
    estado = re.search(r"ESTADO:\s*(.+)", bloque)
    resumen = re.search(r"RESUMEN:\s*(.+)", bloque)
    q = re.search(r"```sql\s*\n(.*?)```", bloque, flags=re.S)
    return {"estado": (estado.group(1).strip().upper() if estado else "PROPUESTA"),
            "resumen": (resumen.group(1).strip() if resumen else ""),
            "query": (q.group(1).strip() if q else "")}


def revisar_script_propuesto(texto: str, original: dict, motor=None) -> list[str]:
    """Comprueba que el script propuesto se pueda ejecutar y conserve todas las salidas.
    Devuelve los tipos de sentencias que modifican datos. Lanza ValueError si no sirve."""
    m = motor or mt.motor(original.get("motor"))
    omitidas: list[str] = []
    partes = m.dividir(texto, omitidas)
    if not partes:
        raise ValueError("no trae ninguna sentencia.")
    for e, q in partes:
        if m.es_consulta(q):
            try:
                m.preparar(q)
            except ValueError as x:
                raise ValueError(f"la sentencia {e} no es válida: {x}") from None
    salidas = [e for e, q in partes if m.es_consulta(q)]
    faltan = [e for e in original.get("salidas", []) if e not in salidas]
    if faltan:
        raise ValueError("no conserva las salidas " + ", ".join(faltan) +
                         " (cada SELECT original debe seguir con su misma etiqueta).")
    return sorted({m.tipo(q) for _, q in partes if not m.es_consulta(q)})


def analizar(carpeta: Path, cfg) -> dict:
    carpeta = Path(carpeta)
    paquete = carpeta / "para_optimizar.md"
    if not paquete.exists():
        raise ErrorOptimizador("Esta ejecución no tiene paquete para optimizar (para_optimizar.md). Vuelve a ejecutarla.")
    script = es_script(carpeta)
    motor = mt.de_ejecucion(carpeta)
    n = len(iteraciones(carpeta)) + 1
    it = carpeta_opt(carpeta) / f"iteracion_{n}"
    it.mkdir(parents=True, exist_ok=True)

    prompt = paquete.read_text(encoding="utf-8")
    historia = _historia(carpeta)
    if historia:
        prompt += "\n\n## 7. Iteraciones anteriores (resultados medidos)\n\n" + historia
        prompt += f"\nEsta es la iteración {n}: propone una mejora nueva basada en lo medido.\n"
    sistema = it / "_instrucciones_usadas.md"
    sistema.write_text(_sistema(script, motor), encoding="utf-8")

    cmd = [ruta_claude(cfg), "-p", "Optimiza según tus instrucciones el paquete que recibes por la entrada estándar.",
           "--output-format", "json", "--tools", "", "--no-session-persistence",
           "--system-prompt-file", str(sistema)]
    modelo = cfg.get("optimizador", "modelo", fallback="").strip()
    if modelo:
        cmd += ["--model", modelo]
    eq.log.info("Iteración %d: enviando el %s al optimizador (Claude). Suele tardar %s minutos...", n,
                "script completo" if script else "paquete", "2 a 8" if script else "1 a 5")
    inicio = dt.datetime.now()
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", cwd=it,
                              timeout=cfg.getint("optimizador", "timeout_minutos", fallback=20) * 60,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise ErrorOptimizador("El optimizador tardó demasiado y se detuvo.") from None
    try:
        salida = json.loads(proc.stdout)
    except ValueError:
        raise ErrorOptimizador(f"Claude no respondió correctamente.\n{(proc.stderr or proc.stdout)[:600]}") from None
    if salida.get("is_error") or salida.get("subtype") != "success":
        detalle = str(salida.get("result") or salida)[:600]
        if re.search(r"(?i)log ?in|auth|credential|api key", detalle):
            detalle += "\n\nParece que Claude Code no tiene la sesión iniciada: abre PowerShell, escribe claude e inicia sesión."
        raise ErrorOptimizador(f"Claude devolvió un error: {detalle}")
    texto = salida.get("result", "")
    (it / "informe.md").write_text(texto, encoding="utf-8")

    info = interpretar(texto)
    estado = {"n": n, "fecha": inicio.isoformat(timespec="seconds"), "estado": info["estado"],
              "resumen": info["resumen"], "tiene_query": False, "error_query": None, "validada": False,
              "modo": "script" if script else "query", "modifica": [],
              "duracion_analisis_s": round((dt.datetime.now() - inicio).total_seconds())}
    if info["query"]:
        nombre = "script_optimizado.sql" if script else "query_optimizada.sql"
        try:
            if script:
                estado["modifica"] = revisar_script_propuesto(info["query"], _leer_json(carpeta / "script.json"), motor)
            else:
                motor.preparar(info["query"])
            (it / nombre).write_text(info["query"] + "\n", encoding="utf-8")
            estado["tiene_query"] = True
            estado["archivo"] = str(it / nombre)
        except ValueError as e:
            estado["error_query"] = f"La propuesta no se puede ejecutar tal cual: {e}"
            (it / nombre.replace(".sql", "_no_ejecutable.sql")).write_text(info["query"] + "\n", encoding="utf-8")
    _escribir_json(it / "estado.json", estado)
    eq.log.info("Iteración %d lista: %s — %s", n, estado["estado"], estado["resumen"])
    return estado


# --------------------------------------------------------------------------- ejecutar y validar

def ejecutar_y_validar(con, cfg, carpeta: Path, n: int, aceptados: list[str] | None = None) -> dict:
    """aceptados: objetos que la persona aceptó renombrar/borrar antes de ejecutar (ver respaldo.plan_validar)."""
    carpeta = Path(carpeta)
    it = carpeta_opt(carpeta) / f"iteracion_{n}"
    _mismo_motor(con, carpeta)
    if es_script(carpeta):
        comp = _validar_script(con, cfg, carpeta, it, n, aceptados)
    else:
        comp = _validar_query(con, cfg, carpeta, it, n)
    _escribir_json(it / "comparacion.json", comp)
    st = _leer_json(it / "estado.json")
    st["validada"] = comp.get("estado_ejecucion") == "OK"
    _escribir_json(it / "estado.json", st)
    return comp


def _mismo_motor(con, carpeta: Path):
    hecho, ahora = mt.de_ejecucion(carpeta), eq.motor_de(con)
    if hecho.clave != ahora.clave:
        raise ErrorOptimizador(f"Esta ejecución se hizo en {hecho.nombre} y ahora estás conectada a {ahora.nombre}. "
                               f"Cambia el motor en ajustes para validarla.")


def _validar_query(con, cfg, carpeta: Path, it: Path, n: int) -> dict:
    q_opt = it / "query_optimizada.sql"
    if not q_opt.exists():
        raise ErrorOptimizador("Esta iteración no tiene una query para ejecutar.")
    detallado = cfg.getboolean("estadisticas", "detalladas", fallback=True)
    eq.log.info("Ejecutando la versión optimizada (iteración %d)...", n)
    res = eq.ejecutar_una(con, cfg, q_opt, detallado, carpeta=it / "ejecucion", historial=False, contexto=False)
    original = _leer_json(carpeta / "estadisticas.json")
    comp = {"modo": "query", "original": metricas(original), "optimizada": metricas(res),
            "estado_ejecucion": res["estado"], "error_ejecucion": res.get("error")}
    if res["estado"] == "OK":
        m = eq.motor_de(con)
        sql_orig = m.preparar((carpeta / "query.sql").read_text(encoding="utf-8-sig"))
        sql_opt = m.preparar(q_opt.read_text(encoding="utf-8"))
        val = eq.validar(con, sql_orig, sql_opt)
        val["hay_muestra"] = eq.guardar_muestra(it, {"": val.pop("muestra", [])})
        (it / "validacion.txt").write_text(eq.texto_validacion(val), encoding="utf-8")
        comp["validacion"] = val
    return comp


def plan_tablas(con, carpeta: Path, n: int) -> dict:
    """Qué se renombra (a _ANT) o se borra antes de ejecutar la vuelta n, para que no choque con lo que creó la original."""
    carpeta = Path(carpeta)
    q_opt = carpeta_opt(carpeta) / f"iteracion_{n}" / "script_optimizado.sql"
    if not es_script(carpeta) or not q_opt.exists():
        return {"renombrar": [], "borrar": [], "conflictos": []}
    _mismo_motor(con, carpeta)
    return rs.plan_validar(con, carpeta, q_opt.read_text(encoding="utf-8"))


def _validar_script(con, cfg, carpeta: Path, it: Path, n: int = 0, aceptados: list[str] | None = None) -> dict:
    q_opt = it / "script_optimizado.sql"
    if not q_opt.exists():
        raise ErrorOptimizador("Esta iteración no tiene un script para ejecutar.")
    detallado = cfg.getboolean("estadisticas", "detalladas", fallback=True)
    orig = _leer_json(carpeta / "script.json")
    texto_opt = q_opt.read_text(encoding="utf-8")
    try:
        renombrados = rs.preparar(con, carpeta, texto_opt, n, aceptados, orig.get("archivo") or carpeta.parent.name)
    except rs.ErrorRespaldo as e:
        raise ErrorOptimizador(str(e)) from None
    eq.log.info("Ejecutando el script optimizado completo (%s)...", it.name.replace("_", " "))
    eq.ejecutar_script(con, cfg, q_opt, texto_opt, it / "ejecucion", detallado,
                       historial=False, paquete=False, renombrados=renombrados)
    rs.registrar_creados(con, carpeta, texto_opt)
    opt = _leer_json(it / "ejecucion" / "script.json")
    po = {x["etiqueta"]: x for x in orig.get("partes", [])}
    pp = {x["etiqueta"]: x for x in opt.get("partes", [])}

    fallo = next((x for x in opt.get("partes", []) if x["estado"] != "OK"), None)
    comp = {"modo": "script", "original": metricas_script(orig), "optimizada": metricas_script(opt),
            "estado_ejecucion": opt.get("estado", "ERROR"),
            "error_ejecucion": (f"{fallo['etiqueta']}: {fallo.get('error')}" if fallo
                                else ("No se ejecutaron: " + ", ".join(opt["no_ejecutadas"])) if opt.get("no_ejecutadas") else None)}

    def resumen_parte(x):
        if not x:
            return None
        return {k: x.get(k) for k in ("tipo", "estado", "duracion_s", "filas", "filas_afectadas", "lecturas_logicas",
                                       "cpu_s", "plan_hash_value", "carpeta")}
    etiquetas = list(po) + [e for e in pp if e not in po]
    comp["partes"] = [{"etiqueta": e, "original": resumen_parte(po.get(e)), "optimizada": resumen_parte(pp.get(e))}
                      for e in etiquetas]
    if comp["estado_ejecucion"] != "OK":
        return comp
    tablas = rs.comparar_tablas(con, carpeta)

    # Si ni el original ni el optimizado modifican datos, cada salida se compara re-ejecutando ambas
    # queries en la misma foto de datos (READ ONLY). Si alguno modifica, se comparan las salidas generadas.
    directo = not orig.get("modifica") and not opt.get("modifica")
    encabezado = cfg.getboolean("salida", "encabezado", fallback=True)
    salidas, advertencias = [], []
    for e in orig.get("salidas", []):
        a, b = po.get(e), pp.get(e)
        item = {"etiqueta": e}
        if not a or not b:
            item.update(equivalente=False, motivo="La salida no se generó.")
            salidas.append(item)
            continue
        ca, cb = Path(a["carpeta"]), Path(b["carpeta"])
        m = eq.motor_de(con)
        sql_a = m.preparar((ca / "query.sql").read_text(encoding="utf-8-sig"))
        sql_b = m.preparar((cb / "query.sql").read_text(encoding="utf-8-sig"))
        if _normalizar(sql_a) == _normalizar(sql_b) and directo:
            item.update(equivalente=True, sin_cambios=True, motivo="Sentencia sin cambios.",
                        filas_original=a.get("filas"), filas_optimizada=b.get("filas"),
                        solo_en_original=0, solo_en_optimizada=0)
            eq.log.info("Salida %s: sin cambios en la sentencia.", e)
        else:
            v = None
            if directo:
                try:
                    eq.log.info("Validando la salida %s...", e)
                    v = eq.validar(con, sql_a, sql_b)
                    v["metodo"] = "sql"
                except Exception as x:
                    eq.log.warning("No se pudo validar %s re-ejecutando (%s); comparo las salidas generadas.",
                                   e, str(x).splitlines()[0])
            if v is None:
                eq.log.info("Comparando la salida %s con la original (CSV)...", e)
                v = eq.comparar_csv(_leer_json(ca / "estadisticas.json"), _leer_json(cb / "estadisticas.json"),
                                    ca / "resultado.csv", cb / "resultado.csv", encabezado)
            v["sin_cambios"] = _normalizar(sql_a) == _normalizar(sql_b)
            item.update(v)
        salidas.append(item)
    extra = [e for e in opt.get("salidas", []) if e not in orig.get("salidas", [])]
    if extra:
        advertencias.append("El script optimizado genera salidas nuevas que no estaban en el original: " + ", ".join(extra))
    for e in etiquetas:
        a, b = po.get(e) or {}, pp.get(e) or {}
        if "SELECT" not in (a.get("tipo"), b.get("tipo")) and a.get("filas_afectadas") != b.get("filas_afectadas"):
            advertencias.append(f"{e}: la original afectó {a.get('filas_afectadas', '-')} filas y la optimizada "
                                f"{b.get('filas_afectadas', '-')} (es normal si la original ya había borrado o cargado esos datos).")
    if not directo:
        advertencias.append("El script modifica datos: las salidas se compararon con lo que generó cada ejecución "
                            "(no en la misma foto de datos). Si los datos cambiaron entre una y otra, puede haber diferencias.")
    eq_ok = all(s.get("equivalente") for s in salidas)
    distintas = [t["tabla"] for t in tablas if t.get("equivalente") is False]
    if distintas:
        advertencias.append("Los CSV son iguales, pero estas tablas que crea el script quedaron distintas a las de la "
                            "original: " + ", ".join(distintas) + ". Revísalas antes de usar la optimizada."
                            if eq_ok else "Tablas que crea el script distintas a las de la original: " + ", ".join(distintas) + ".")
    comp["validacion"] = {
        "equivalente": eq_ok, "metodo": "sql" if directo else "csv", "salidas": salidas, "advertencias": advertencias,
        "metodo_texto": eq.motor_de(con).texto_metodo,
        "tablas": tablas,
        "tablas_iguales": (not distintas) if any(t.get("equivalente") is not None for t in tablas) else None,
        "motivo": (f"Las {len(salidas)} salidas son idénticas a las del original." if eq_ok and salidas
                   else "No había salidas que comparar." if eq_ok
                   else "Hay salidas distintas: " + ", ".join(s["etiqueta"] for s in salidas if not s.get("equivalente"))
                   + ". NO usar este script."),
    }
    muestras = {s["etiqueta"]: s.pop("muestra", []) for s in salidas}
    muestras.update({f"tabla {t['tabla']}": t.pop("muestra", None) or [] for t in tablas})
    comp["validacion"]["hay_muestra"] = eq.guardar_muestra(it, muestras)
    (it / "validacion.txt").write_text(texto_validacion_script(comp), encoding="utf-8")
    return comp


def texto_validacion_script(comp: dict) -> str:
    v = comp["validacion"]
    L = ["VALIDACIÓN DEL SCRIPT COMPLETO", "=" * 60, "",
         "RESULTADO: EQUIVALENTE ✓" if v["equivalente"] else "RESULTADO: NO EQUIVALENTE ✕", v["motivo"], "",
         "Método: " + ("cada salida se re-ejecutó (original y optimizada): " + (v.get("metodo_texto") or "en la misma "
                       "transacción READ ONLY, comparada como multiconjunto en ambos sentidos.") if v["metodo"] == "sql"
                       else "se compararon las salidas (CSV) que generó cada ejecución, como multiconjunto."), ""]
    for s in v["salidas"]:
        L.append(f"--- {s['etiqueta']}: {'IGUAL ✓' if s.get('equivalente') else 'DISTINTA ✕'}"
                 + ("  (sentencia sin cambios)" if s.get("sin_cambios") else ""))
        if "filas_original" in s:
            L.append(f"    filas original {s.get('filas_original')} · optimizada {s.get('filas_optimizada')} · "
                     f"solo en original {s.get('solo_en_original')} · solo en optimizada {s.get('solo_en_optimizada')}")
        L += [f"    columna: {d}" for d in s.get("diferencias_columnas") or []]
        L += [f"    aviso: {a}" for a in s.get("advertencias") or []]
        if not s.get("equivalente") and not s.get("filas_original") and s.get("motivo"):
            L.append(f"    {s['motivo']}")
    if v.get("tablas"):
        L += ["", "TABLAS QUE CREA EL SCRIPT (la de la optimizada contra la de la original, renombrada a _ANT):"]
        for t in v["tablas"]:
            marca = "IGUAL ✓" if t.get("equivalente") else ("–" if t.get("equivalente") is None else "DISTINTA ✕")
            L.append(f"--- {t['tabla']} vs {t['respaldo']}: {marca}  {t.get('motivo', '')}")
            if t.get("filas_original") is not None:
                L.append(f"    filas original {t.get('filas_original')} · optimizada {t.get('filas_optimizada')} · "
                         f"solo en original {t.get('solo_en_original')} · solo en optimizada {t.get('solo_en_optimizada')}")
            L += [f"    columna: {d}" for d in t.get("diferencias_columnas") or []]
            L += [f"    aviso: {a}" for a in t.get("advertencias") or []]
    if v.get("hay_muestra"):
        L += ["", "Hay una muestra de las filas distintas en diferencias_muestra.txt (queda solo en este PC: tiene datos)."]
    if v["advertencias"]:
        L += ["", "Advertencias:"] + [f"  - {a}" for a in v["advertencias"]]
    o, n = comp["original"], comp["optimizada"]
    L += ["", f"Duración total: {o.get('duracion_s')} s → {n.get('duracion_s')} s",
          f"Lecturas lógicas totales: {o.get('lecturas_logicas')} → {n.get('lecturas_logicas')}"]
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- estado para la interfaz

CAMPOS_VAL = ("equivalente", "motivo", "metodo", "filas_original", "filas_optimizada", "solo_en_original",
              "solo_en_optimizada", "advertencias", "diferencias_columnas", "sin_cambios", "etiqueta",
              "tablas", "tablas_iguales")


def estado(carpeta: Path) -> dict:
    carpeta = Path(carpeta)
    script = es_script(carpeta)
    its = []
    for it in iteraciones(carpeta):
        st = _leer_json(it / "estado.json")
        if not st:
            continue
        comp = _leer_json(it / "comparacion.json")
        if comp.get("validacion"):
            v = comp["validacion"]
            ligera = {k: v.get(k) for k in CAMPOS_VAL if k in v}
            if "salidas" in v:
                ligera["salidas"] = [{k: s.get(k) for k in CAMPOS_VAL if k in s} for s in v["salidas"]]
            comp["validacion"] = ligera
        prop = _propuesta(it)
        st.update(carpeta=str(it), informe=str(it / "informe.md"), comparacion=comp or None,
                  archivo=str(prop) if prop else None)
        its.append(st)
    motor = mt.de_ejecucion(carpeta)
    base = {"carpeta": str(carpeta), "tiene_paquete": (carpeta / "para_optimizar.md").exists(),
            "paquete": str(carpeta / "para_optimizar.md"), "iteraciones": its,
            "motor": {"clave": motor.clave, "nombre": motor.nombre, "etiquetas": motor.ETIQUETAS}}
    if script:
        sc = _leer_json(carpeta / "script.json")
        r = rs.leer(carpeta)
        if r:
            base["respaldo"] = {"estado": r.get("estado"), "ultima_vuelta": r.get("ultima_vuelta"), "papelera": motor.papelera,
                                "vuelta_confirmada": r.get("vuelta_confirmada"), "inicio": r.get("inicio"),
                                "objetos": [{"tipo": o["tipo"], "nombre": o["nombre"], "respaldo": o["respaldo"],
                                             "filas": o.get("filas"), "mb": o.get("mb")} for o in r.get("objetos", [])]}
        base.update(modo="script", consulta=sc.get("archivo", carpeta.parent.name), inicio=sc.get("inicio"),
                    original=metricas_script(sc), salidas=sc.get("salidas", []), modifica=sc.get("modifica", []))
    else:
        est = _leer_json(carpeta / "estadisticas.json")
        base.update(modo="query", consulta=est.get("consulta", carpeta.parent.name), inicio=est.get("inicio"),
                    original=metricas(est), modifica=[])
    return base

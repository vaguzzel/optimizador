"""
Aplicación de escritorio "Optimizador" (Oracle, PostgreSQL, MySQL/MariaDB, SQL Server o SQLite).
Abre una ventana propia de Windows (no el navegador). Internamente usa un servidor local en 127.0.0.1
con un puerto aleatorio, que solo esta ventana usa y que se apaga al cerrarla.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import urllib.request

import ejecutar_query as eq
import motores as mt
import optimizador as op
import repositorio as rp
import limpieza
import respaldo as rs

UI = eq.RECURSOS / "ui" / "index.html"
CONSULTAS = eq.DATOS / "consultas"
HOSTS_OK: set[str] = set()
VENTANA = None
REPO_PUBLICO = "vaguzzel/optimizador"
COMANDO_INSTALAR = f"irm https://raw.githubusercontent.com/{REPO_PUBLICO}/main/instalar.ps1 | iex"
VERSION = {"actual": None, "nueva": None}


def version_actual() -> str | None:
    p = eq.BASE / "VERSION"
    try:
        return p.read_text(encoding="ascii").strip() or None
    except OSError:
        return None


def _num_version(v: str | None) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)


def buscar_version_nueva():
    """Versión portátil: pregunta una vez a GitHub si hay un release más nuevo (sin token, 3 s como máximo).
    No envía nada del usuario; si no hay internet, no pasa nada."""
    VERSION["actual"] = version_actual()
    if not eq.PORTATIL or not VERSION["actual"] or VERSION["actual"] == "dev":
        return
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{REPO_PUBLICO}/releases/latest",
                                     headers={"User-Agent": "Optimizador", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=3) as r:
            tag = json.loads(r.read()).get("tag_name")
        if tag and _num_version(tag) > _num_version(VERSION["actual"]):
            VERSION["nueva"] = tag
    except Exception:
        pass

CAMPOS_CONFIG = {
    "conexion": ["motor"],
    "oracle": ["host", "puerto", "service_name", "sid", "dsn", "modo_thick", "instant_client_dir",
               "timeout_minutos"],
    "postgresql": ["host", "puerto", "base", "esquema", "sslmode", "timeout_minutos"],
    "mysql": ["host", "puerto", "base", "ssl", "timeout_minutos"],
    "sqlserver": ["host", "instancia", "puerto", "base", "autenticacion_windows", "driver", "cifrar",
                  "confiar_certificado", "timeout_minutos"],
    "sqlite": ["archivo", "foreign_keys"],
    "salida": ["separador", "decimal_coma", "formato_fecha", "encabezado", "filas_por_lote"],
    "estadisticas": ["detalladas", "notificar"],
    "optimizador": ["claude", "modelo"],
}


# --------------------------------------------------------------------------- trabajos en segundo plano

class Trabajo:
    """tipo: 'ejecucion' (consultas) | 'analisis' (optimizador) | 'validacion' (ejecutar y validar optimizada)."""

    def __init__(self, tipo: str, archivos: list[str] | None = None, carpeta: str | None = None, n: int | None = None):
        self.id = int(time.time() * 1000)
        self.tipo, self.carpeta, self.n = tipo, carpeta, n
        self.archivos = archivos or []
        self.rutas: dict[str, Path] = {}      # nombre -> archivo a ejecutar (consultas/ o copia de un repo)
        self.origenes: dict[str, dict] = {}   # nombre -> de qué repositorio/rama/archivo salió
        self.lineas: list[str] = []
        self.estado = "corriendo"      # corriendo | terminado | error | necesita_clave
        self.actual: str | None = None
        self.resultados: list[dict] = []
        self.error: str | None = None
        self.inicio = time.time()
        self.fin: float | None = None
        self.con = None
        self.aceptados: list[str] = []    # objetos que la persona aceptó renombrar/borrar antes de validar

    def resumen(self, desde: int = 0) -> dict:
        return {
            "id": self.id, "tipo": self.tipo, "carpeta": self.carpeta, "n": self.n,
            "estado": self.estado, "archivos": self.archivos, "actual": self.actual,
            "lineas": self.lineas[desde:], "total_lineas": len(self.lineas),
            "resultados": [resultado_ligero(r) for r in self.resultados], "error": self.error,
            "transcurrido": round((self.fin or time.time()) - self.inicio, 1),
        }


TRABAJO: Trabajo | None = None
LOCK = threading.Lock()
LOCK_GIT = threading.Lock()   # una sola operación de git a la vez


class HandlerLista(logging.Handler):
    def __init__(self, t: Trabajo):
        super().__init__()
        self.t = t
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record):
        marca = "✕ " if record.levelno >= logging.ERROR else ("⚠ " if record.levelno >= logging.WARNING else "")
        self.t.lineas.append(marca + self.format(record))


def resultado_ligero(r: dict) -> dict:
    claves = ["consulta", "estado", "inicio", "fin", "filas", "duracion_total_s", "tiempo_hasta_primera_fila_s",
              "csv_bytes", "sql_id", "plan_hash_value", "tipo_plan", "carpeta", "error", "advertencias",
              "publicado_en", "tipo", "sentencia", "filas_afectadas", "etiqueta", "script", "comparacion_anterior"]
    d = {k: r.get(k) for k in claves}
    mm = eq.metricas_de(r)
    d["lecturas_logicas"], d["cpu_s"] = mm.get("lecturas_logicas"), mm.get("cpu_s")
    d["tiene_paquete"] = (Path(r["carpeta"]) / "para_optimizar.md").exists() if r.get("carpeta") else False
    d["script_paquete"] = bool(r.get("script")) and (Path(r["script"]) / "para_optimizar.md").exists()
    return d


def _notificar(cfg, titulo, mensaje):
    if cfg.getboolean("estadisticas", "notificar", fallback=True):
        eq.notificar(titulo, mensaje)


def nombre_de_carpeta(carpeta) -> str:
    """Nombre de la consulta de una carpeta de ejecución (sirve también para Q1, Q2... de un archivo)."""
    sc = Path(carpeta) / "script.json"
    if sc.exists():
        try:
            return json.loads(sc.read_text(encoding="utf-8"))["archivo"] + " (script completo)"
        except Exception:
            pass
    try:
        return json.loads((Path(carpeta) / "estadisticas.json").read_text(encoding="utf-8"))["consulta"]
    except Exception:
        return Path(carpeta).parent.name


def correr(t: Trabajo):
    h = HandlerLista(t)
    eq.log.addHandler(h)
    eq.log.setLevel(logging.INFO)
    eq.CANCELAR.clear()
    cfg = None
    try:
        cfg = eq.leer_config()
        if t.tipo == "analisis":
            t.actual = nombre_de_carpeta(t.carpeta)
            st = op.analizar(Path(t.carpeta), cfg)
            _notificar(cfg, "Optimizador listo", st.get("resumen") or st.get("estado"))
        else:
            cfg = eq.cargar_config()
            t.con = eq.conectar(cfg)
            if t.tipo == "validacion":
                t.actual = nombre_de_carpeta(t.carpeta)
                comp = op.ejecutar_y_validar(t.con, cfg, Path(t.carpeta), t.n, t.aceptados)
                v = comp.get("validacion") or {}
                _notificar(cfg, "Validación terminada",
                           "Mismo resultado ✓" if v.get("equivalente") else "Revisa el resultado de la validación")
            else:
                detallado = cfg.getboolean("estadisticas", "detalladas", fallback=True)
                auto = cfg.getboolean("github", "automatico", fallback=False) and rp.conectado(cfg)
                for nombre in t.archivos:
                    if eq.CANCELAR.is_set():
                        break
                    t.actual = nombre
                    rs = eq.ejecutar_archivo(t.con, cfg, t.rutas.get(nombre, CONSULTAS / nombre), detallado,
                                             avisar=lambda x: setattr(t, "actual", x))
                    t.resultados += rs
                    if rs and nombre in t.origenes:
                        try:
                            u = rp.unidad(Path(rs[0]["carpeta"]))
                            (u / "origen.json").write_text(json.dumps(t.origenes[nombre], indent=2, ensure_ascii=False),
                                                           encoding="utf-8")
                        except Exception:
                            pass
                    if auto and rs and all(r["estado"] == "OK" for r in rs):
                        try:
                            with LOCK_GIT:
                                destino = rp.subir(cfg, Path(rs[0]["carpeta"]))   # evidencia, sin datos
                            for r in rs:
                                r["publicado_en"] = destino
                        except Exception as e:
                            eq.log.warning("No se pudo subir a GitHub: %s", str(e).splitlines()[0])
                if t.resultados:
                    ok = sum(r["estado"] == "OK" for r in t.resultados)
                    _notificar(cfg, "Consultas terminadas",
                               f"{ok} de {len(t.resultados)} OK" + ("" if ok == len(t.resultados) else " — revisa los errores"))
        t.estado = "terminado"
    except eq.NecesitaClave:
        t.estado = "necesita_clave"
    except (eq.ErrorConfig, eq.ErrorConexion, op.ErrorOptimizador, rp.ErrorRepo, ValueError) as e:
        t.estado, t.error = "error", str(e)
        eq.log.error(str(e))
    except Exception as e:
        t.estado, t.error = "error", str(e)
        eq.log.error("Error inesperado: %s", e)
        t.lineas.append(traceback.format_exc())
    finally:
        if t.con is not None:
            try:
                t.con.close()
            except Exception:
                pass
        t.con = None
        t.actual = None
        t.fin = time.time()
        eq.log.removeHandler(h)


def iniciar(t: Trabajo) -> dict:
    global TRABAJO
    with LOCK:
        if TRABAJO and TRABAJO.estado == "corriendo":
            raise RuntimeError("Ya hay algo en curso; espera a que termine.")
        TRABAJO = t
        threading.Thread(target=correr, args=(t,), daemon=True).start()
    return {"ok": True, "id": t.id}


# --------------------------------------------------------------------------- datos para la interfaz

def sentencias_que_modifican(p: Path) -> list[str]:
    """Tipos de sentencia del archivo que no son SELECT (para avisar antes de ejecutar)."""
    try:
        m = mt.de_config(eq.leer_config())
        partes = m.dividir(eq.leer_sql(p))
        return sorted({m.tipo(q) for _, q in partes if not m.es_consulta(q)})
    except Exception:
        return []


_CLAUDE: dict = {}


def claude_disponible(cfg, forzar: bool = False) -> bool:
    """¿Está Claude Code en este PC? Si no, el optimizador se usa solo con "copiar para Copilot"."""
    if forzar or "ok" not in _CLAUDE or time.time() - _CLAUDE["t"] > 60:
        try:
            _CLAUDE["ruta"] = op.ruta_claude(cfg)
            _CLAUDE["ok"] = True
        except Exception:
            _CLAUDE["ok"], _CLAUDE["ruta"] = False, ""
        _CLAUDE["t"] = time.time()
    return _CLAUDE["ok"]


_MODIFICA: dict[str, list] = {}   # sha del archivo -> tipos de sentencia que modifican (para no releerlo)


# --------------------------------------------------------------------------- archivar / ocultar consultas

def _ocultas_ruta() -> Path:
    return eq.DATOS / "ocultas.json"


def ocultas(repo: str) -> list[str]:
    """Rutas de un repositorio que la persona sacó de su lista (solo en este PC; el archivo sigue en el repo)."""
    try:
        return json.loads(_ocultas_ruta().read_text(encoding="utf-8")).get(repo, [])
    except Exception:
        return []


def _guardar_ocultas(repo: str, rutas: list[str]):
    try:
        todo = json.loads(_ocultas_ruta().read_text(encoding="utf-8"))
    except Exception:
        todo = {}
    todo[repo] = sorted(set(rutas))
    _ocultas_ruta().write_text(json.dumps(todo, indent=2, ensure_ascii=False), encoding="utf-8")


def archivadas_dir() -> Path:
    return CONSULTAS / "archivadas"


def archivar(nombres: list[str], rutas: list[str], restaurar: bool) -> int:
    """Carpeta consultas: mueve los .sql a consultas/archivadas (o de vuelta). Repositorio: los oculta de la lista."""
    f = fuente_actual(eq.leer_config())
    if f:
        actuales = set(ocultas(f[0]))
        rutas = [r for r in rutas if r]
        nuevas = actuales - set(rutas) if restaurar else actuales | set(rutas)
        _guardar_ocultas(f[0], list(nuevas))
        return len(rutas)
    origen, destino = (archivadas_dir(), CONSULTAS) if restaurar else (CONSULTAS, archivadas_dir())
    destino.mkdir(parents=True, exist_ok=True)
    hechos = 0
    for n in nombres:
        n = Path(n).name
        a = origen / n
        if not a.is_file() or not n.lower().endswith((".sql", ".txt")):
            continue
        b, k = destino / n, 2
        while b.exists():   # nunca pisa otro archivo con el mismo nombre
            b, k = destino / f"{Path(n).stem} ({k}){Path(n).suffix}", k + 1
        a.rename(b)
        hechos += 1
    return hechos


def lista_archivadas() -> list[dict]:
    f = fuente_actual(eq.leer_config())
    if f:
        todas = {c["ruta"]: c for c in rp.consultas_repo(*f)}
        return [{"nombre": todas[r]["nombre"], "ruta": r} for r in ocultas(f[0]) if r in todas]
    d = archivadas_dir()
    return [{"nombre": p.name} for p in sorted(d.glob("*.sql"), key=lambda x: x.name.lower())] if d.exists() else []


def fuente_actual(cfg) -> tuple[str, str] | None:
    """De dónde salen las consultas: None = carpeta consultas; (repositorio, rama) = un repositorio de queries."""
    f = cfg.get("github", "fuente", fallback="").strip()
    if "@" not in f:
        return None
    nombre, rama = f.rsplit("@", 1)
    if not any(r["nombre"] == nombre and r["listo"] for r in rp.conectados()):
        return None
    return nombre, rama


def consultas_de_repo(nombre: str, rama: str) -> list[dict]:
    lista = rp.consultas_repo(nombre, rama)
    faltan = [c["sha"] for c in lista if c["sha"] not in _MODIFICA]
    for sha, datos in rp.contenidos(nombre, faltan).items():
        try:
            t = datos.decode("utf-8-sig")
        except UnicodeDecodeError:
            t = datos.decode("cp1252", errors="replace")
        try:
            m = mt.de_config(eq.leer_config())
            partes = m.dividir(t.replace("\r\n", "\n"))
            _MODIFICA[sha] = sorted({m.tipo(q) for _, q in partes if not m.es_consulta(q)})
        except Exception:
            _MODIFICA[sha] = []
    return [{"nombre": c["nombre"], "ruta": c["ruta"], "modifica": _MODIFICA.get(c["sha"], [])} for c in lista]


def preparar_desde_repo(nombre_repo: str, rama: str, nombres: list[str]) -> tuple[dict, dict]:
    """Copia a la carpeta de la herramienta los .sql elegidos de una rama, tal cual (byte a byte), para ejecutarlos."""
    lista = {c["nombre"]: c for c in rp.consultas_repo(nombre_repo, rama)}
    commit = rp.commit_de(nombre_repo, rama)
    carpeta = eq.DATOS / "repos" / "_ejecutar" / nombre_repo.replace("/", "__")
    carpeta.mkdir(parents=True, exist_ok=True)
    datos = rp.contenidos(nombre_repo, [lista[n]["sha"] for n in nombres if n in lista])
    rutas, origenes = {}, {}
    for n in nombres:
        c = lista.get(n)
        if not c:
            raise ValueError(f"{n} ya no está en {nombre_repo} ({rama}). Presiona «traer lo último».")
        destino = carpeta / n
        destino.write_bytes(datos[c["sha"]])
        rutas[n] = destino
        origenes[n] = {"repositorio": nombre_repo, "rama": rama, "ruta": c["ruta"], "commit": commit, "sha_archivo": c["sha"]}
    return rutas, origenes


def info_subida(carpeta: Path) -> dict:
    """Lo que se puede subir de una ejecución y a dónde (para el diálogo «subir»)."""
    u = rp.unidad(carpeta)
    es_script = (u / "script.json").exists()
    origen = {}
    try:
        origen = json.loads((u / "origen.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    st = op.estado(u)
    versiones = [{"id": "original", "etiqueta": "original (la que se ejecutó)"}]
    for it in st["iteraciones"]:
        if not it.get("tiene_query"):
            continue
        comp = it.get("comparacion") or {}
        v = comp.get("validacion") or {}
        marca = "✓ mismas salidas" if v.get("equivalente") else ("✕ NO equivalente" if comp else "sin validar")
        versiones.append({"id": f"iteracion_{it['n']}", "etiqueta": f"optimizada · vuelta {it['n']} · {marca}",
                          "validada": bool(comp), "equivalente": bool(v.get("equivalente")), "resumen": it.get("resumen", "")})
    nombre = st.get("consulta") or u.parent.name
    archivo = Path(origen["ruta"]).name if origen.get("ruta") else (nombre.split(" · ")[0] if nombre.lower().endswith(".sql") else u.parent.name + ".sql")
    m = re.search(r"C(\d+)[_.](\d+)", (origen.get("ruta") or "") + " " + archivo)
    codigo = f"C{m.group(1)}.{m.group(2)}" if m else ""
    partes_ruta = (origen.get("ruta") or "").split("/")
    objeto = partes_ruta[1] if len(partes_ruta) > 2 and partes_ruta[0].lower() == "queries" else ""
    return {"unidad": str(u), "consulta": nombre, "es_script": es_script, "versiones": versiones, "origen": origen or None,
            "archivo": archivo, "carpeta": "/".join(partes_ruta[:-1]) if origen.get("ruta") else "",
            "prefijo_mensaje": " ".join(x for x in (codigo, objeto) if x) + (": " if codigo or objeto else ""),
            "repos": rp.conectados(), "evidencia": (rp.repo_evidencia() or {}).get("nombre", "")}


def texto_version(u: Path, version: str) -> tuple[str, list[str]]:
    """Texto de la versión elegida y las líneas para el CHANGELOG."""
    if version == "original":
        f = u / ("archivo_original.sql" if (u / "script.json").exists() else "query.sql")
        return eq.leer_sql(f), ["Versión ejecutada y medida con Ejecuta-Analiza-Optimiza."]
    it = op.carpeta_opt(u) / version
    prop = op._propuesta(it)
    if not prop:
        raise ValueError("Esa vuelta no tiene una versión optimizada.")
    st = json.loads((it / "estado.json").read_text(encoding="utf-8"))
    lineas = [f"Versión optimizada con Ejecuta-Analiza-Optimiza ({version.replace('_', ' ')}): {st.get('resumen', '')}".strip()]
    try:
        comp = json.loads((it / "comparacion.json").read_text(encoding="utf-8"))
        v, a, o = comp.get("validacion") or {}, comp.get("original") or {}, comp.get("optimizada") or {}
        lineas.append("Validación: " + ("mismas salidas ✓" if v.get("equivalente") else "NO equivalente ✕") +
                      (" (cada salida re-ejecutada en la misma foto de datos)" if v.get("metodo") == "sql" else ""))
        lineas.append(f"Medido: duración {a.get('duracion_s')} s → {o.get('duracion_s')} s; lecturas lógicas "
                      f"{a.get('lecturas_logicas')} → {o.get('lecturas_logicas')}")
    except Exception:
        lineas.append("Sin validar todavía con la herramienta.")
    return eq.leer_sql(prop), lineas


_CUENTA: dict = {}


def cuenta_github():
    """Cuenta de GitHub con sesión iniciada (se consulta a GitHub como mucho cada 2 minutos)."""
    if "t" not in _CUENTA or time.time() - _CUENTA["t"] > 120:
        try:
            _CUENTA["c"] = rp.cuenta()
        except Exception:
            _CUENTA["c"] = None
        _CUENTA["t"] = time.time()
    return _CUENTA["c"]


def estado_general() -> dict:
    cfg = eq.leer_config()
    hist = eq.leer_historial(cfg)
    ultima = {}   # por archivo .sql: su última ejecución (si traía varias consultas, error si falló alguna)
    for f in hist:
        base = eq.nombre_base(f["consulta"])
        if eq.SEP_PARTE in f["consulta"]:
            corrida = str(Path(f["carpeta"]).parent)
            prev = ultima.get(base)
            if prev and prev.get("_corrida") == corrida:
                if f["estado"] != "OK" and prev["estado"] == "OK":
                    prev["estado"] = f["estado"]
                continue
            ultima[base] = {**f, "_corrida": corrida}
        else:
            ultima[base] = f
    fuente = fuente_actual(cfg)
    error_fuente, n_archivadas = None, 0
    if fuente:
        try:
            fuera = set(ocultas(fuente[0]))
            todas = consultas_de_repo(*fuente)
            consultas = [{**c, "ultima": ultima.get(c["nombre"])} for c in todas if c["ruta"] not in fuera]
            n_archivadas = len(todas) - len(consultas)
        except Exception as e:
            consultas, error_fuente = [], str(e)
    else:
        consultas = []
        for p in sorted(CONSULTAS.glob("*.sql"), key=lambda x: x.name.lower()):
            st = p.stat()
            consultas.append({"nombre": p.name, "modificado": dt.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                              "bytes": st.st_size, "ultima": ultima.get(p.name), "modifica": sentencias_que_modifican(p)})
        n_archivadas = len(list(archivadas_dir().glob("*.sql"))) if archivadas_dir().exists() else 0
    motor = mt.de_config(cfg)
    o = cfg[motor.clave]
    pide = motor.necesita_clave(o)
    usuario = (eq.SESION["usuario"] or "") if pide and eq.SESION["motor"] == motor.clave else ""
    gh = rp.estado(cfg, con_cuenta=False)
    gh["cuenta"] = cuenta_github()
    gh["pendientes"] = len(pendientes_github(cfg, hist)) if gh["conectado"] else 0
    return {
        "claude": claude_disponible(cfg), "ruta_claude": _CLAUDE.get("ruta", ""),
        "conexion": {
            "faltan": eq.faltantes_config(cfg), "usuario": usuario, "destino": motor.destino(o),
            "ingresado": eq.sesion_activa(cfg), "necesita_clave": pide,
            "motor": motor.clave, "nombre_motor": motor.nombre, "etiquetas": motor.ETIQUETAS,
        },
        "motores": mt.lista(),
        "consultas": consultas,
        "fuente": {"repositorio": fuente[0], "rama": fuente[1]} if fuente else None, "error_fuente": error_fuente,
        "archivadas": n_archivadas,
        "carpeta_consultas": str(CONSULTAS),
        "carpeta_salidas": str(eq.carpeta_salidas(cfg)),
        "github": gh,
        "respaldos": _respaldos(cfg),
        "version": {**VERSION, "comando": COMANDO_INSTALAR},
        "trabajo": TRABAJO.resumen(len(TRABAJO.lineas)) if TRABAJO else None,
    }


def _respaldos(cfg) -> list[dict]:
    try:
        return rs.pendientes(eq.carpeta_salidas(cfg))
    except Exception:
        return []


def _vuelta_confirmable(u: Path) -> int:
    """La vuelta de la comparación pendiente, si dio los mismos CSV (si no, no se puede confirmar)."""
    st = op.estado(u)
    r = st.get("respaldo") or {}
    n = r.get("ultima_vuelta")
    it = next((x for x in st["iteraciones"] if x["n"] == n), None)
    comp = (it or {}).get("comparacion") or {}
    if comp.get("estado_ejecucion") != "OK" or not (comp.get("validacion") or {}).get("equivalente"):
        raise ValueError(f"La vuelta {n} no dio los mismos CSV que la original: no se puede usar. "
                         "Puedes dejar la original o pedir otra vuelta.")
    return n


def publicado(cfg, fila: dict) -> bool:
    return rp.ya_subido(cfg, Path(fila["carpeta"]))


def _no_subir_ruta() -> Path:
    return eq.DATOS / "no_subir.json"


def _clave_unidad(cfg, u: Path) -> str:
    """Ruta de la ejecución relativa a la carpeta de salidas (sigue valiendo si se mueve la carpeta completa)."""
    try:
        return Path(u).resolve().relative_to(eq.carpeta_salidas(cfg).resolve()).as_posix()
    except ValueError:
        return str(Path(u).resolve())


def no_subir(cfg) -> set[str]:
    """Ejecuciones que la persona sacó de «pendientes por subir» (no se borra nada: solo no se suben)."""
    try:
        return set(json.loads(_no_subir_ruta().read_text(encoding="utf-8")))
    except Exception:
        return set()


def marcar_no_subir(cfg, carpetas: list[str], descartar: bool) -> int:
    actual = no_subir(cfg)
    claves = {_clave_unidad(cfg, rp.unidad(ruta_permitida(c))) for c in carpetas}
    nuevo = (actual | claves) if descartar else (actual - claves)
    _no_subir_ruta().write_text(json.dumps(sorted(nuevo), indent=2, ensure_ascii=False), encoding="utf-8")
    return len(claves)


def pendientes_github(cfg, hist: list[dict], incluir_descartadas: bool = False) -> list[Path]:
    """Ejecuciones exitosas que todavía no están en GitHub (un script completo cuenta como una)."""
    errores = {str(rp.unidad(Path(f["carpeta"]))) for f in hist if f["estado"] != "OK"}
    fuera = set() if incluir_descartadas else no_subir(cfg)
    vistas, faltan = set(), []
    for f in hist:
        u = rp.unidad(Path(f["carpeta"]))
        if f["estado"] != "OK" or str(u) in vistas or str(u) in errores or not u.exists():
            continue
        vistas.add(str(u))
        if _clave_unidad(cfg, u) in fuera:
            continue
        if not rp.ya_subido(cfg, u):
            faltan.append(u)
    return faltan


def lista_pendientes(cfg) -> dict:
    """Para el diálogo: las pendientes y las que se sacaron de la lista (que siguen sin subir)."""
    descartadas = no_subir(cfg)
    filas = []
    for u in pendientes_github(cfg, eq.leer_historial(cfg), incluir_descartadas=True):
        fecha_dir, nombre = u, u.parent.name
        if not re.match(r"^\d{4}-\d{2}-\d{2}_", u.name) and re.match(r"^\d{4}-\d{2}-\d{2}_", u.parent.name):
            fecha_dir, nombre = u.parent, f"{u.parent.parent.name} · {u.name}"   # parte de un script antiguo
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})", fecha_dir.name)
        filas.append({"carpeta": str(u), "consulta": nombre, "es_script": (u / "script.json").exists(),
                      "fecha": f"{m[3]}-{m[2]}-{m[1]} {m[4]}:{m[5]}" if m else fecha_dir.name,
                      "optimizada": (u / "optimizacion").exists(),
                      "descartada": _clave_unidad(cfg, u) in descartadas})
    filas.sort(key=lambda x: (x["consulta"].lower(), Path(x["carpeta"]).name), reverse=False)
    return {"pendientes": [f for f in filas if not f["descartada"]], "descartadas": [f for f in filas if f["descartada"]]}


def historial() -> list[dict]:
    cfg = eq.leer_config()
    filas = eq.leer_historial(cfg)
    ultimo_plan: dict[str, str] = {}
    for f in filas:
        ph = f.get("plan_hash_value") or ""
        previo = ultimo_plan.get(f["consulta"])
        f["plan_cambio"] = bool(ph and previo and ph != previo)
        if ph:
            ultimo_plan[f["consulta"]] = ph
        f["publicado"] = publicado(cfg, f)
        c = Path(f["carpeta"])
        f["existe"] = c.exists()
        f["tiene_paquete"] = (c / "para_optimizar.md").exists()
        f["iteraciones"] = len(op.iteraciones(c)) if f["existe"] else 0
        if f["existe"] and op.es_script(c.parent):      # una sentencia de un script: se optimiza el script completo
            f["script"] = str(c.parent)
            f["script_paquete"] = (c.parent / "para_optimizar.md").exists()
            f["script_iteraciones"] = len(op.iteraciones(c.parent))
    return list(reversed(filas))


def leer_config_ui() -> dict:
    cfg = eq.leer_config()
    return {s: {k: cfg.get(s, k, fallback="") for k in ks} for s, ks in CAMPOS_CONFIG.items()}


def ruta_permitida(ruta: str) -> Path:
    p = Path(ruta).resolve()
    cfg = eq.leer_config()
    raices = [eq.BASE.resolve(), eq.DATOS.resolve(), eq.carpeta_salidas(cfg).resolve()]
    raices += [Path(r["carpeta"]).resolve() for r in rp.conectados()]
    if not any(p == r or r in p.parents for r in raices):
        raise PermissionError("Ruta fuera de las carpetas de la herramienta.")
    if not p.exists():
        raise FileNotFoundError(f"No existe: {p}")
    return p


def elegir_carpeta() -> str:
    import webview
    tipo = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or getattr(webview, "FOLDER_DIALOG")
    r = VENTANA.create_file_dialog(tipo) if VENTANA else None
    if not r:
        return ""
    return os.path.normpath(r[0] if isinstance(r, (list, tuple)) else r)


def copiar_al_portapapeles(ruta: Path):
    ps = f"Get-Content -Raw -Encoding UTF8 -LiteralPath '{str(ruta).replace(chr(39), chr(39) * 2)}' | Set-Clipboard"
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=20, capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


# --------------------------------------------------------------------------- servidor HTTP interno

class Manejador(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, datos, codigo=200):
        cuerpo = json.dumps(datos, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(cuerpo)

    def _host_ok(self) -> bool:
        if self.headers.get("Host") not in HOSTS_OK:
            self.send_error(403)
            return False
        return True

    def do_GET(self):
        if not self._host_ok():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                cuerpo = UI.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(cuerpo)
            elif re.fullmatch(r"/fuentes/[A-Za-z0-9_-]+\.ttf", u.path) and (UI.parent / u.path.lstrip("/")).is_file():
                cuerpo = (UI.parent / u.path.lstrip("/")).read_bytes()   # letras de la interfaz (ui/fuentes)
                self.send_response(200)
                self.send_header("Content-Type", "font/ttf")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(cuerpo)
            elif u.path == "/api/estado":
                self._json(estado_general())
            elif u.path == "/api/trabajo":
                desde = int(q.get("desde", ["0"])[0])
                self._json(TRABAJO.resumen(desde) if TRABAJO else None)
            elif u.path == "/api/historial":
                self._json(historial())
            elif u.path == "/api/config":
                self._json(leer_config_ui())
            elif u.path == "/api/optimizacion":
                self._json(op.estado(ruta_permitida(q.get("carpeta", [""])[0])))
            else:
                self.send_error(404)
        except (PermissionError, FileNotFoundError) as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def do_POST(self):
        if not self._host_ok():
            return
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self.send_error(415)
            return
        largo = int(self.headers.get("Content-Length") or 0)
        try:
            datos = json.loads(self.rfile.read(largo) or b"{}") if largo else {}
        except ValueError:
            return self._json({"error": "JSON inválido."}, 400)
        ruta = urlparse(self.path).path
        try:
            if ruta == "/api/ejecutar":
                cfg = eq.leer_config()
                fuente = fuente_actual(cfg)
                pedidos = [n for n in datos.get("archivos", []) if "/" not in n and "\\" not in n]
                if fuente:
                    with LOCK_GIT:
                        rutas, origenes = preparar_desde_repo(fuente[0], fuente[1], pedidos)
                    t = Trabajo("ejecucion", archivos=pedidos)
                    t.rutas, t.origenes = rutas, origenes
                    return self._json(iniciar(t))
                nombres = [n for n in pedidos if (CONSULTAS / n).is_file()]
                if not nombres:
                    return self._json({"error": "Elige al menos una consulta."}, 400)
                return self._json(iniciar(Trabajo("ejecucion", archivos=nombres)))

            if ruta in ("/api/limpieza-plan", "/api/limpiar"):
                if TRABAJO and TRABAJO.estado == "corriendo":
                    return self._json({"error": "Hay algo ejecutándose: espera a que termine para limpiar."}, 400)
                cfg = eq.leer_config()
                consulta = (datos.get("consulta") or "").strip() or None
                if ruta == "/api/limpieza-plan":
                    return self._json(limpieza.plan(cfg, consulta))
                return self._json(limpieza.limpiar(cfg, consulta))

            if ruta == "/api/archivar":
                n = archivar(datos.get("nombres") or [], datos.get("rutas") or [], bool(datos.get("restaurar")))
                return self._json({"ok": True, "cantidad": n})

            if ruta == "/api/archivadas":
                return self._json({"archivadas": lista_archivadas()})

            if ruta == "/api/fuente":
                f = (datos.get("fuente") or "").strip()
                if f and "@" not in f:
                    return self._json({"error": "Fuente no válida."}, 400)
                eq.actualizar_config({"github": {"fuente": f}})
                return self._json({"ok": True})

            if ruta == "/api/fuente-traer":
                f = fuente_actual(eq.leer_config())
                if f:
                    with LOCK_GIT:
                        rp.consultas_repo(f[0], f[1], traer=True)
                return self._json({"ok": True})

            if ruta == "/api/optimizar":
                carpeta = ruta_permitida(datos.get("carpeta", ""))
                return self._json(iniciar(Trabajo("analisis", carpeta=str(carpeta))))

            if ruta == "/api/validar":
                carpeta = ruta_permitida(datos.get("carpeta", ""))
                t = Trabajo("validacion", carpeta=str(carpeta), n=int(datos.get("n", 0)))
                t.aceptados = [str(x) for x in datos.get("aceptados") or []]
                return self._json(iniciar(t))

            if ruta in ("/api/respaldo-plan", "/api/respaldo-aplicar"):
                # tablas que creó la original: renombrarlas antes de validar, y después confirmar o restaurar
                if TRABAJO and TRABAJO.estado == "corriendo":
                    return self._json({"error": "Hay algo en curso; espera a que termine."}, 400)
                carpeta = rp.unidad(ruta_permitida(datos.get("carpeta", "")))
                accion = datos.get("accion", "")
                if accion not in ("validar", "confirmar", "restaurar") or (ruta.endswith("aplicar") and accion == "validar"):
                    return self._json({"error": "Acción no válida."}, 400)
                if accion == "confirmar":
                    _vuelta_confirmable(carpeta)
                cfg = eq.cargar_config()
                try:
                    con = eq.conectar(cfg)
                except eq.NecesitaClave:
                    return self._json({"necesita_clave": True})
                try:
                    if accion == "validar":
                        return self._json(op.plan_tablas(con, carpeta, int(datos.get("n", 0))))
                    if ruta.endswith("plan"):
                        return self._json(rs.plan_resolver(con, carpeta, accion))
                    return self._json(rs.resolver(con, carpeta, accion))
                except rs.ErrorRespaldo as e:
                    return self._json({"error": str(e)}, 400)
                finally:
                    con.close()

            if ruta == "/api/cancelar":
                if TRABAJO and TRABAJO.estado == "corriendo":
                    eq.CANCELAR.set()
                    if TRABAJO.con is not None:
                        try:
                            eq.motor_de(TRABAJO.con).cancelar(TRABAJO.con)
                        except Exception:
                            pass
                return self._json({"ok": True})

            if ruta == "/api/ingresar":
                usuario, clave = (datos.get("usuario") or "").strip(), datos.get("clave") or ""
                cfg = eq.cargar_config()
                m = mt.de_config(cfg)
                if m.necesita_clave(cfg[m.clave]):
                    if not usuario or not clave:
                        return self._json({"error": "Escribe tu usuario y contraseña."}, 400)
                    eq.conectar(cfg, usuario, clave).close()   # queda en memoria solo si funciona
                else:
                    eq.conectar(cfg).close()
                return self._json({"ok": True, "usuario": usuario})

            if ruta == "/api/buscar-claude":
                ok = claude_disponible(eq.leer_config(), forzar=True)
                return self._json({"ok": ok, "ruta": _CLAUDE.get("ruta", "")})

            if ruta == "/api/salir":
                if TRABAJO and TRABAJO.estado == "corriendo":
                    return self._json({"error": "Hay algo en curso; espera a que termine o cancélalo."}, 400)
                eq.cerrar_sesion()
                return self._json({"ok": True})

            if ruta == "/api/probar":
                cfg = eq.cargar_config()
                try:
                    con = eq.conectar(cfg)
                except eq.NecesitaClave:
                    return self._json({"necesita_clave": True})
                try:
                    return self._json(eq.probar(con))
                finally:
                    con.close()

            if ruta == "/api/config":
                cambios = {}
                for s, ks in CAMPOS_CONFIG.items():
                    for k in ks:
                        if k in datos.get(s, {}):
                            cambios.setdefault(s, {})[k] = str(datos[s][k])
                eq.actualizar_config(cambios)
                return self._json({"ok": True})

            if ruta == "/api/sql":
                nombre = re.sub(r"[^\w\-. áéíóúñÁÉÍÓÚÑ]", "_", Path(datos.get("nombre", "")).name).strip()
                if not nombre:
                    return self._json({"error": "Nombre inválido."}, 400)
                if not nombre.lower().endswith(".sql"):
                    nombre += ".sql"
                destino = CONSULTAS / nombre
                existia = destino.exists()
                CONSULTAS.mkdir(exist_ok=True)
                # newline="": tal cual llegó (si no, en Windows cada \r\n se guarda como \r\r\n y se duplican las líneas)
                destino.write_text(datos.get("contenido", ""), encoding="utf-8", newline="")
                return self._json({"ok": True, "nombre": nombre, "reemplazada": existia})

            if ruta == "/api/abrir":
                os.startfile(ruta_permitida(datos.get("ruta", "")))
                return self._json({"ok": True})

            if ruta == "/api/abrir-texto":
                p = ruta_permitida(datos.get("ruta", ""))
                subprocess.Popen(["notepad.exe", str(p)])
                return self._json({"ok": True})

            if ruta == "/api/abrir-consulta":
                f = fuente_actual(eq.leer_config())
                if f:   # una copia para mirarla: el original vive en el repositorio
                    with LOCK_GIT:
                        rutas, _ = preparar_desde_repo(f[0], f[1], [Path(datos.get("nombre", "")).name])
                    subprocess.Popen(["notepad.exe", str(next(iter(rutas.values())))])
                    return self._json({"ok": True, "copia": True})
                p = CONSULTAS / Path(datos.get("nombre", "")).name
                if not p.is_file():
                    return self._json({"error": "No existe esa consulta."}, 404)
                subprocess.Popen(["notepad.exe", str(p)])
                return self._json({"ok": True})

            if ruta == "/api/copiar":
                copiar_al_portapapeles(ruta_permitida(datos.get("ruta", "")))
                return self._json({"ok": True})

            if ruta == "/api/publicar":
                cfg = eq.leer_config()
                with LOCK_GIT:
                    return self._json({"ok": True, "destino": rp.subir(cfg, ruta_permitida(datos.get("carpeta", "")))})

            if ruta == "/api/pendientes-lista":
                return self._json(lista_pendientes(eq.leer_config()))

            if ruta == "/api/pendientes-descartar":
                cfg = eq.leer_config()
                n = marcar_no_subir(cfg, datos.get("carpetas") or [], bool(datos.get("descartar", True)))
                return self._json({"ok": True, "cambiadas": n})

            if ruta == "/api/publicar-pendientes":
                cfg = eq.leer_config()
                hechas, errores = 0, []
                elegidas = datos.get("carpetas")
                with LOCK_GIT:
                    todas = pendientes_github(cfg, eq.leer_historial(cfg))
                    if elegidas is not None:   # solo las marcadas en el diálogo (y que sigan pendientes)
                        quiero = {str(rp.unidad(ruta_permitida(c))) for c in elegidas}
                        todas = [u for u in todas if str(u) in quiero]
                    for u in todas:
                        try:
                            rp.subir(cfg, u)
                            hechas += 1
                        except Exception as e:
                            errores.append(str(e))
                            break
                return self._json({"ok": not errores, "subidas": hechas, "errores": errores})

            if ruta == "/api/github-conectar":
                with LOCK_GIT:
                    return self._json(rp.conectar(datos.get("repositorio", ""), datos.get("uso", "evidencia")))

            if ruta == "/api/github-quitar":
                rp.quitar(datos.get("repositorio", ""))
                return self._json({"ok": True})

            if ruta == "/api/github-evidencia":
                eq.actualizar_config({"github": {"evidencia": datos.get("repositorio", "")}})
                return self._json({"ok": True})

            if ruta == "/api/repo-ramas":
                with LOCK_GIT:
                    return self._json(rp.ramas(datos.get("repositorio", "")))

            if ruta == "/api/repo-carpetas":
                with LOCK_GIT:
                    return self._json(rp.carpetas(datos.get("repositorio", ""), datos.get("rama", "")))

            if ruta == "/api/repo-datos":
                ok, motivo = rp.datos_permitidos(datos.get("repositorio", ""))
                return self._json({"permitido": ok, "motivo": motivo})

            if ruta == "/api/subida-info":
                return self._json(info_subida(ruta_permitida(datos.get("carpeta", ""))))

            if ruta == "/api/subida-previa":
                u = rp.unidad(ruta_permitida(datos.get("carpeta", "")))
                texto, _ = texto_version(u, datos.get("version", "original"))
                with LOCK_GIT:
                    return self._json(rp.vista_previa(datos.get("repositorio", ""), datos.get("rama", ""),
                                                      datos.get("carpeta_repo", ""), datos.get("archivo", ""), texto))

            if ruta == "/api/subir":
                cfg = eq.leer_config()
                u = rp.unidad(ruta_permitida(datos.get("carpeta", "")))
                salida = {}
                with LOCK_GIT:
                    q = datos.get("query")
                    if q:
                        texto, lineas = texto_version(u, q.get("version", "original"))
                        salida["query"] = rp.publicar_query(q.get("repositorio", ""), q.get("rama", ""), q.get("carpeta", ""),
                                                            q.get("archivo", ""), texto, q.get("mensaje", ""),
                                                            lineas if q.get("changelog") else None,
                                                            confirmar_raro=bool(q.get("confirmar_raro")))
                    e = datos.get("evidencia")
                    if e:
                        salida["evidencia"] = rp.subir_evidencia(cfg, u, e.get("repositorio") or None, bool(e.get("datos")))
                return self._json({"ok": True, **salida})

            if ruta == "/api/github-sesion":
                (rp.cambiar_cuenta if datos.get("cambiar") else rp.iniciar_sesion)()
                _CUENTA.clear()
                return self._json({"ok": True})

            if ruta == "/api/github-revisar":
                _CUENTA.clear()
                return self._json({"cuenta": cuenta_github()})

            if ruta == "/api/github-repos":
                return self._json({"repos": rp.repos()})

            if ruta == "/api/github-crear":
                return self._json({"repositorio": rp.crear_repo(datos.get("nombre") or rp.REPO_SUGERIDO, datos.get("dueno", ""))})

            if ruta == "/api/github-automatico":
                eq.actualizar_config({"github": {"automatico": "si" if datos.get("automatico") else "no"}})
                return self._json({"ok": True})

            if ruta == "/api/abrir-url":
                url = (datos.get("url") or "").strip()
                if not url.startswith("https://github.com/"):
                    return self._json({"error": "Solo se abren direcciones de github.com."}, 400)
                os.startfile(url)
                return self._json({"ok": True})

            if ruta == "/api/abrir-github":
                url = rp.estado(eq.leer_config(), con_cuenta=False)["web"]
                if not url:
                    return self._json({"error": "Solo se puede abrir un repositorio de github.com."}, 400)
                os.startfile(url)
                return self._json({"ok": True})

            if ruta == "/api/elegir-carpeta":
                return self._json({"carpeta": elegir_carpeta()})

            self.send_error(404)
        except eq.NecesitaClave:
            self._json({"necesita_clave": True})
        except (eq.ErrorConfig, eq.ErrorConexion, op.ErrorOptimizador, rp.ErrorRepo, PermissionError, FileNotFoundError,
                ValueError, RuntimeError) as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)


def iniciar_servidor(puerto: int = 0) -> int:
    servidor = ThreadingHTTPServer(("127.0.0.1", puerto), Manejador)
    p = servidor.server_address[1]
    HOSTS_OK.update({f"127.0.0.1:{p}", f"localhost:{p}"})
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    return p


ICONO = eq.BASE / "build" / "icono.ico"


def preparar_portatil(escritorio: str | None = None):
    """Versión portátil: la primera vez (o si se movió la carpeta) crea el acceso directo en el escritorio
    y oculta la carpeta _app, para que solo se vean el acceso directo, consultas y salidas.
    Si ya hay un acceso directo "Optimizador" que no es de una copia portátil, no lo toca.
    (Si se instaló con instalar.ps1, el instalador ya creó los accesos y dejó la marca: aquí no se hace nada.)"""
    if not eq.PORTATIL or sys.platform != "win32":
        return
    marca = eq.BASE / "acceso_directo.txt"
    destino = str(eq.DATOS)
    try:
        if marca.exists() and marca.read_text(encoding="utf-8").strip() == destino:
            return
        pyw = Path(sys.executable).with_name("pythonw.exe")
        q = lambda x: str(x).replace("'", "''")
        d = f"'{q(escritorio)}'" if escritorio else "[Environment]::GetFolderPath('Desktop')"
        ps = (f"$d = {d}; $p = Join-Path $d 'Optimizador.lnk'; $w = New-Object -ComObject WScript.Shell; "
              "if ((Test-Path -LiteralPath $p) -and ($w.CreateShortcut($p).TargetPath -notlike '*\\_app\\python\\*')) { exit 0 }; "
              "$s = $w.CreateShortcut($p); "
              f"$s.TargetPath = '{q(pyw)}'; $s.Arguments = '\"{q(eq.BASE / 'app.py')}\"'; "
              f"$s.WorkingDirectory = '{q(eq.BASE)}'; $s.IconLocation = '{q(ICONO)}'; "
              "$s.Description = 'Optimizador'; $s.Save()")
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=30, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        subprocess.run(["attrib", "+h", str(eq.BASE)], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        marca.write_text(destino, encoding="utf-8")
    except Exception:
        pass


def main():
    global VENTANA
    threading.Thread(target=preparar_portatil, daemon=True).start()
    threading.Thread(target=buscar_version_nueva, daemon=True).start()
    import webview
    if sys.platform == "win32":
        try:  # agrupa la ventana con su propio ícono en la barra de tareas, separada de otros Python
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Optimizador.App")
        except Exception:
            pass
    puerto = iniciar_servidor(0)
    VENTANA = webview.create_window("Optimizador", f"http://127.0.0.1:{puerto}/", width=1240, height=880,
                                    min_size=(860, 620), background_color="#D8EAF9", text_select=True)
    webview.start(icon=str(ICONO) if ICONO.exists() else None)


def autoprueba():
    """Verifica que el .exe trae todo lo necesario. Escribe autoprueba.txt junto al .exe y termina."""
    L = []
    for nombre, f in [("oracledb", lambda: __import__("oracledb").__version__),
                      ("psycopg (PostgreSQL)", lambda: __import__("psycopg").__version__),
                      ("PyMySQL (MySQL/MariaDB)", lambda: __import__("pymysql").__version__),
                      ("pyodbc (SQL Server)", lambda: __import__("pyodbc").version + " · drivers: "
                       + ", ".join(d for d in __import__("pyodbc").drivers() if "SQL Server" in d)),
                                            ("pywebview", lambda: __import__("webview") and "ok"),
                      ("interfaz", lambda: f"{UI.stat().st_size} bytes"),
                      ("optimizador", lambda: f"{op.INSTRUCCIONES.exists()=}, {op.REGLAS.exists()=}"),
                      ("claude", lambda: op.ruta_claude(eq.leer_config())),
                      ("config", lambda: str(eq.CONFIG))]:
        try:
            L.append(f"OK    {nombre}: {f()}")
        except Exception as e:
            L.append(f"FALLA {nombre}: {type(e).__name__}: {e}")
    (eq.BASE / "autoprueba.txt").write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if "--autoprueba" in sys.argv:
        autoprueba()
    elif "--servidor" in sys.argv:          # solo para pruebas: sirve la interfaz sin abrir ventana
        print(iniciar_servidor(int(sys.argv[-1]) if sys.argv[-1].isdigit() else 0), flush=True)
        threading.Event().wait()
    else:
        main()

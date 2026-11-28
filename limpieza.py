"""
Limpieza de ejecuciones viejas (a mano, con vista previa; lo borrado va a la Papelera de Windows).

Por cada consulta (salidas/<consulta>/) se GUARDA:
  - la última ejecución normal (la más reciente que terminó bien), completa;
  - la parte optimizada más reciente que se ejecutó (su vuelta, con su CSV, informe, validación y comparación)
    y lo que explica esa optimización (query original, plan, métricas, paquete para optimizar);
  - los informes y análisis de TODAS las vueltas del optimizador (pesan poco).
Se BORRA:
  - las demás ejecuciones (más viejas, con error o canceladas);
  - los CSV (y archivos con datos) de las vueltas que no son la última ejecutada;
  - el CSV normal de la carpeta que se guarda solo por su optimización (ya hay uno más nuevo).
No toca las queries (carpeta consultas o el repositorio), ni lo subido a GitHub, ni el historial
(sus filas quedan, marcadas como borradas).
"""
from __future__ import annotations

import fnmatch
import json
import shutil
from pathlib import Path

import ejecutar_query as eq

DATOS_ARCHIVO = ["*.csv", "*.tsv", "diferencias_muestra.txt", "dbms_output.txt", "mensajes_servidor.txt"]


def _leer(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _estado(run: Path) -> str:
    if (run / "script.json").exists():
        return _leer(run / "script.json").get("estado", "ERROR")
    return _leer(run / "estadisticas.json").get("estado", "ERROR")


def _peso(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def _es_dato(p: Path) -> bool:
    return any(fnmatch.fnmatch(p.name.lower(), x) for x in DATOS_ARCHIVO)


def _vueltas_ejecutadas(run: Path) -> list[Path]:
    """Vueltas del optimizador cuya versión optimizada se ejecutó (tienen comparación)."""
    base = run / "optimizacion"
    if not base.exists():
        return []
    return [it for it in base.glob("iteracion_*") if (it / "comparacion.json").exists()]


def _datos_normales(run: Path) -> list[Path]:
    """CSV/datos de la ejecución normal (no los de optimizacion/)."""
    fuera = run / "optimizacion"
    return [f for f in run.rglob("*") if f.is_file() and _es_dato(f) and fuera not in f.parents]


def plan(cfg, consulta: str | None = None) -> dict:
    """Qué se borraría (sin borrar nada)."""
    raiz = eq.carpeta_salidas(cfg)
    resultado = []
    carpetas = sorted(d for d in raiz.iterdir() if d.is_dir()) if raiz.exists() else []
    for d in carpetas:
        if consulta and d.name.lower() != Path(consulta).stem.lower():
            continue
        runs = sorted((r for r in d.iterdir() if r.is_dir()), key=lambda r: r.name)
        if len(runs) == 0:
            continue
        ok = [r for r in runs if _estado(r) == "OK"]
        normal = ok[-1] if ok else runs[-1]
        vueltas = [(it.joinpath("comparacion.json").stat().st_mtime, it) for r in runs for it in _vueltas_ejecutadas(r)]
        ultima_vuelta = max(vueltas)[1] if vueltas else None
        run_opt = ultima_vuelta.parent.parent if ultima_vuelta else None
        guardar = {normal} | ({run_opt} if run_opt else set())
        borrar = [r for r in runs if r not in guardar]
        borrar_archivos: list[Path] = []
        for r in guardar:
            for _, it in vueltas:
                if it.parent.parent == r and it != ultima_vuelta:
                    borrar_archivos += [f for f in it.rglob("*") if f.is_file() and _es_dato(f)]
        if run_opt and run_opt != normal:
            borrar_archivos += _datos_normales(run_opt)
        if not borrar and not borrar_archivos:
            continue
        resultado.append({
            "consulta": d.name,
            "ejecuciones_borrar": [str(r) for r in borrar],
            "archivos_borrar": [str(f) for f in borrar_archivos],
            "bytes": sum(_peso(r) for r in borrar) + sum(_peso(f) for f in borrar_archivos),
            "guarda_normal": normal.name,
            "guarda_optimizada": (f"{ultima_vuelta.name.replace('_', ' ')} de {run_opt.name}" if ultima_vuelta else None),
            "total_ejecuciones": len(runs),
        })
    return {"consultas": resultado, "bytes": sum(x["bytes"] for x in resultado),
            "ejecuciones": sum(len(x["ejecuciones_borrar"]) for x in resultado),
            "archivos": sum(len(x["archivos_borrar"]) for x in resultado)}


def a_papelera(rutas: list[Path]):
    """Manda archivos y carpetas a la Papelera de reciclaje de Windows (se pueden recuperar)."""
    rutas = [str(Path(r).resolve()) for r in rutas if Path(r).exists()]
    if not rutas:
        return
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(None, FO_DELETE, "\0".join(rutas) + "\0\0", None,
                         FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI, False, None, None)
    r = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if r != 0 or op.fAnyOperationsAborted:
        raise OSError(f"Windows no pudo mandar todo a la Papelera (código {r}). ¿Hay un archivo abierto en Excel?")


def limpiar(cfg, consulta: str | None = None) -> dict:
    p = plan(cfg, consulta)
    raiz = eq.carpeta_salidas(cfg).resolve()
    rutas = [Path(x) for c in p["consultas"] for x in c["ejecuciones_borrar"] + c["archivos_borrar"]]
    for r in rutas:   # nunca fuera de la carpeta de salidas
        if raiz not in r.resolve().parents:
            raise PermissionError(f"Ruta fuera de la carpeta de salidas: {r}")
    a_papelera(rutas)
    eq.log.info("Limpieza: %d ejecuciones y %d archivos de datos a la Papelera (%.1f MB)",
                p["ejecuciones"], p["archivos"], p["bytes"] / 1e6)
    return p

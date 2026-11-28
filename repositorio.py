"""
GitHub: varios repositorios conectados, cada uno con la cuenta de GitHub de quien usa la herramienta.

Usos de un repositorio conectado:
  - "evidencia": guarda cada ejecución completa (query, plan, métricas, resumen, log, informe del resultado,
                 paquete para optimizar y todas las vueltas del optimizador) en <consulta>/<fecha_hora>/.
                 Sugerido: proceso-optimizacion-queries.
  - "queries":   repositorio de queries de un equipo (p. ej. queries-del-equipo). Se puede:
                 * ejecutar sus queries directo (elegir rama), y
                 * publicar una query (la original o la versión optimizada) en la rama y carpeta que se elija,
                   respetando sus reglas: mismo encoding y fin de línea que el archivo que reemplaza, SHA-256 y
                   bytes en su manifest*.csv, línea en su CHANGELOG.md, y Pull Request si la rama es la principal.

Datos (CSV, muestras de diferencias, DBMS_OUTPUT): se suben SOLO si quien sube lo pide y el .gitignore de ese
repositorio lo permite; si el repositorio es público, nunca. En el repositorio de evidencia que maneja la herramienta,
el .gitignore los bloquea.

El inicio de sesión lo hace GitHub CLI (gh) en el navegador. La herramienta no guarda tokens.
Cada repositorio se trabaja en una copia propia de la herramienta (repos/<dueño>__<nombre>), aparte de las copias
que la persona tenga para trabajar a mano.
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import ejecutar_query as eq

REPO_SUGERIDO = "proceso-optimizacion-queries"
MARCA_INICIO = "# --- Consultas Oracle (no borrar) ---"
ARCHIVOS_DATOS = ["*.csv", "*.tsv", "*.xls", "*.xlsx", "dbms_output.txt", "mensajes_servidor.txt", "diferencias_muestra.txt",
                  "*.db", "*.sqlite", "*.sqlite3"]
REGLAS_IGNORAR = ARCHIVOS_DATOS + ["_instrucciones_usadas.md", "__pycache__/"]
GITIGNORE = (MARCA_INICIO + "\n"
             "# Los resultados tienen datos de personas: se quedan solo en tu PC, nunca se suben a GitHub.\n"
             + "\n".join(REGLAS_IGNORAR) + "\n")
NO_COPIAR = ["__pycache__", "_instrucciones_usadas.md", "origen.json.tmp"]

README_EVIDENCIA = """# proceso-optimizacion-queries

Ejecuciones y optimizaciones de queries Oracle, subidas por la herramienta **Ejecuta-Analiza-Optimiza**.
Cada carpeta es una ejecución:

```
<consulta>/<fecha_hora>/
    query.sql / archivo_original.sql   lo que se ejecutó
    informe_resultado.md               filas, columnas, huellas y diferencias con la ejecución anterior (sin datos)
    plan_ejecucion.txt                 plan de ejecución
    estadisticas.json, resumen.txt     métricas (duración, lecturas, filas)
    ejecucion.log                      log paso a paso
    para_optimizar.md                  paquete que recibe el optimizador
    optimizacion/iteracion_N/          informe del optimizador, query o script optimizado,
                                       validación de equivalencia y comparación antes/después
    origen.json                        de qué repositorio/rama/archivo salió la query (si salió de uno)
```

Los archivos con datos (CSV, muestras de diferencias, DBMS_OUTPUT) **no se suben**: lo impide el `.gitignore`.
No lo modifiques.
"""

SIN_VENTANA = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ErrorRepo(Exception):
    pass


# =========================================================================== programas

def _buscar(nombre: str, extras: list[Path]) -> str | None:
    p = shutil.which(nombre)
    return p or next((str(x) for x in extras if x.exists()), None)


def ruta_git() -> str | None:
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    return _buscar("git", [pf / "Git" / "cmd" / "git.exe",
                           Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Git" / "cmd" / "git.exe"])


def ruta_gh() -> str | None:
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    return _buscar("gh", [pf / "GitHub CLI" / "gh.exe",
                          Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "GitHub CLI" / "gh.exe"])


FALTA_GIT = "Falta instalar Git para Windows. En PowerShell: winget install Git.Git (después cierra y abre la herramienta)."
FALTA_GH = "Falta instalar GitHub CLI. En PowerShell: winget install GitHub.cli (después cierra y abre la herramienta)."


def _correr(exe, falta, args, cwd=None, timeout=300, ok=False, binario=False) -> subprocess.CompletedProcess:
    if not exe:
        raise ErrorRepo(falta)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    git = ruta_git()
    if git:
        env["PATH"] = str(Path(git).parent) + os.pathsep + env.get("PATH", "")
    try:
        if binario:
            r = subprocess.run([exe, *args], cwd=str(cwd) if cwd else None, capture_output=True, timeout=timeout,
                               env=env, creationflags=SIN_VENTANA)
        else:
            r = subprocess.run([exe, *args], cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout, env=env, creationflags=SIN_VENTANA)
    except subprocess.TimeoutExpired:
        raise ErrorRepo("GitHub no respondió a tiempo. Revisa tu conexión y vuelve a intentar.") from None
    if r.returncode != 0 and not ok:
        err = r.stderr if not binario else r.stderr.decode("utf-8", "replace")
        out = r.stdout if not binario else r.stdout.decode("utf-8", "replace")
        raise ErrorRepo(_explicar(err or out))
    return r


def _git(args, cwd=None, timeout=300, ok=False, binario=False):
    return _correr(ruta_git(), FALTA_GIT, args, cwd, timeout, ok, binario)


def _gh(args, cwd=None, timeout=120, ok=False):
    return _correr(ruta_gh(), FALTA_GH, args, cwd, timeout, ok)


def _explicar(err: str) -> str:
    e = (err or "").strip()
    b = e.lower()
    if "author identity unknown" in b or "please tell me who you are" in b:
        return "Git no sabe tu nombre y correo. Vuelve a conectar el repositorio en la pestaña github."
    if "gh auth login" in b or "not logged" in b or "authentication required" in b:
        return "No has iniciado sesión en GitHub. En la pestaña github presiona «iniciar sesión con GitHub»."
    if any(x in b for x in ("authentication failed", "could not read username", "terminal prompts disabled",
                            "permission denied", "403", "access denied", "permission to")):
        return "GitHub no aceptó la operación: revisa que tu cuenta tenga permiso de escritura en ese repositorio.\n" + e[-300:]
    if "repository not found" in b or ("could not resolve" in b and "repository" in b):
        return "No encuentro ese repositorio con tu cuenta de GitHub.\n" + e[-200:]
    if "could not resolve host" in b or "unable to access" in b:
        return "No hay conexión con GitHub (¿internet o proxy de la empresa?).\n" + e[-200:]
    return e[-600:] or "La operación con GitHub falló sin mensaje."


# =========================================================================== cuenta

def cuenta() -> dict | None:
    if not ruta_gh():
        return None
    r = _gh(["api", "user", "--jq", "{login: .login, nombre: .name, id: .id, correo: .email}"], ok=True, timeout=30)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def _consola(titulo: str, pasos: str):
    subprocess.Popen(["cmd", "/c", f"title {titulo} & {pasos} & echo. & echo  Listo. Vuelve a la herramienta. & pause"],
                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def iniciar_sesion():
    gh = ruta_gh()
    if not gh:
        raise ErrorRepo(FALTA_GH)
    _consola("Iniciar sesion en GitHub",
             f'echo  Se abrira el navegador para entrar con TU cuenta de GitHub. & echo. & '
             f'"{gh}" auth login --hostname github.com --web --git-protocol https --scopes repo,read:org & "{gh}" auth setup-git')


def cambiar_cuenta():
    gh = ruta_gh()
    if not gh:
        raise ErrorRepo(FALTA_GH)
    _consola("Cambiar cuenta de GitHub",
             f'"{gh}" auth logout --hostname github.com & '
             f'"{gh}" auth login --hostname github.com --web --git-protocol https --scopes repo,read:org & "{gh}" auth setup-git')


def repos() -> list[dict]:
    """Repositorios donde la cuenta puede escribir: los propios y los de sus organizaciones."""
    duenos = [None] + [o for o in _gh(["api", "user/orgs", "--jq", ".[].login"], ok=True).stdout.split() if o]
    # también los repos donde es colaborador (p. ej. el de un compañero)
    vistos, lista = set(), []

    def agregar(nombre, privado, permiso, desc=""):
        if nombre in vistos or permiso not in ("ADMIN", "MAINTAIN", "WRITE", "admin", "maintain", "push", True):
            return
        vistos.add(nombre)
        lista.append({"nombre": nombre, "privado": privado, "descripcion": desc or ""})

    for d in duenos:
        r = _gh(["repo", "list", *([d] if d else []), "--limit", "300", "--json",
                 "nameWithOwner,visibility,description,viewerPermission"], ok=True)
        for x in json.loads(r.stdout or "[]") if r.returncode == 0 else []:
            agregar(x["nameWithOwner"], x.get("visibility") != "PUBLIC", x.get("viewerPermission"), x.get("description"))
    r = _gh(["api", "user/repos?affiliation=collaborator,organization_member&per_page=100", "--paginate", "--jq",
             ".[] | {n: .full_name, p: .private, w: .permissions.push, d: .description}"], ok=True)
    for ln in (r.stdout or "").splitlines():
        try:
            x = json.loads(ln)
            agregar(x["n"], x["p"], True if x.get("w") else None, x.get("d"))
        except ValueError:
            pass
    return sorted(lista, key=lambda x: (x["nombre"].split("/")[-1].lower() != REPO_SUGERIDO, x["nombre"].lower()))


def crear_repo(nombre: str = REPO_SUGERIDO, dueno: str = "") -> str:
    nombre = nombre.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", nombre):
        raise ErrorRepo("Nombre de repositorio no válido (solo letras, números, punto, guion y guion bajo).")
    c = cuenta()
    if not c:
        raise ErrorRepo("Primero inicia sesión con tu cuenta de GitHub.")
    completo = f"{dueno.strip() or c['login']}/{nombre}"
    _gh(["repo", "create", completo, "--private", "--description",
         "Ejecuciones y optimizaciones de queries Oracle (sin datos: los CSV no se suben)"])
    return completo


# =========================================================================== repositorios conectados (config)

SEC = "repo "


def _migrar():
    """Formato anterior ([github] repositorio/carpeta) -> [repo dueño/nombre] con uso evidencia."""
    cfg = eq.leer_config()
    viejo = cfg.get("github", "repositorio", fallback="").strip()
    if viejo and not cfg.has_section(SEC + viejo):
        eq.actualizar_config({SEC + viejo: {"uso": "evidencia",
                                            "carpeta": cfg.get("github", "carpeta", fallback="").strip() or "repositorio"},
                              "github": {"evidencia": cfg.get("github", "evidencia", fallback="").strip() or viejo,
                                         "repositorio": "", "carpeta": ""}})


def _carpeta(nombre: str, valor: str = "") -> Path:
    p = Path(valor) if valor else Path("repos") / nombre.replace("/", "__")
    return p if p.is_absolute() else eq.DATOS / p


def conectados(cfg=None) -> list[dict]:
    _migrar()
    cfg = eq.leer_config()
    ev = cfg.get("github", "evidencia", fallback="").strip()
    lista = []
    for s in cfg.sections():
        if not s.startswith(SEC):
            continue
        n = s[len(SEC):].strip()
        c = _carpeta(n, cfg.get(s, "carpeta", fallback=""))
        lista.append({"nombre": n, "uso": cfg.get(s, "uso", fallback="queries"), "carpeta": str(c),
                      "listo": (c / ".git").exists(), "evidencia_predeterminada": n == ev,
                      "web": f"https://github.com/{n}"})
    return sorted(lista, key=lambda x: (x["uso"] != "evidencia", x["nombre"].lower()))


def _info(nombre: str) -> dict:
    for r in conectados():
        if r["nombre"].lower() == nombre.lower():
            return r
    raise ErrorRepo(f"El repositorio {nombre} no está conectado. Conéctalo en la pestaña github.")


def repo_evidencia(cfg=None) -> dict | None:
    rs = [r for r in conectados() if r["uso"] == "evidencia" and r["listo"]]
    return next((r for r in rs if r["evidencia_predeterminada"]), rs[0] if rs else None)


def conectado(cfg=None) -> bool:
    """¿Hay un repositorio de evidencia listo? (para la subida automática y los botones)."""
    return repo_evidencia() is not None


def quitar(nombre: str):
    """Deja de usar el repositorio en esta herramienta (no borra nada en GitHub ni la copia local)."""
    lineas = eq.CONFIG.read_text(encoding="utf-8").splitlines()
    fuera, nuevas = False, []
    for ln in lineas:
        m = re.match(r"^\s*\[(.+?)\]\s*$", ln)
        if m:
            fuera = m.group(1).strip().lower() == (SEC + nombre).lower()
        if not fuera:
            nuevas.append(ln)
    eq.CONFIG.write_text("\n".join(nuevas).rstrip("\n") + "\n", encoding="utf-8", newline="\n")
    cfg = eq.leer_config()
    if cfg.get("github", "evidencia", fallback="").strip().lower() == nombre.lower():
        eq.actualizar_config({"github": {"evidencia": ""}})
    if cfg.get("github", "fuente", fallback="").lower().startswith(nombre.lower() + "@"):
        eq.actualizar_config({"github": {"fuente": ""}})


def _identidad(repo: Path, c: dict):
    _git(["config", "core.autocrlf", "false"], cwd=repo)      # los archivos se guardan byte a byte, sin convertir CRLF
    _git(["config", "user.name", c.get("nombre") or c["login"]], cwd=repo)
    _git(["config", "user.email", c.get("correo") or f"{c['id']}+{c['login']}@users.noreply.github.com"], cwd=repo)


def conectar(nombre: str, uso: str = "evidencia", carpeta: str = "", url: str | None = None,
             automatico: bool | None = None) -> dict:
    """Conecta un repositorio: lo descarga en una copia propia de la herramienta y lo deja listo.
    `url` solo para pruebas (un repositorio local en vez de github.com)."""
    nombre = nombre.strip()
    if uso not in ("evidencia", "queries"):
        raise ErrorRepo("Uso no válido.")
    if not url and not re.fullmatch(r"[\w.-]+/[\w.-]+", nombre):
        raise ErrorRepo("Elige un repositorio de la lista.")
    c = cuenta() if not url else {"login": "prueba", "nombre": "Prueba", "id": 0, "correo": None}
    if not c:
        raise ErrorRepo("Primero inicia sesión con tu cuenta de GitHub.")
    cfg = eq.leer_config()
    previa = cfg.get(SEC + nombre, "carpeta", fallback="") if cfg.has_section(SEC + nombre) else ""
    repo = _carpeta(nombre, carpeta.strip() or previa)
    try:   # la herramienta solo trabaja en copias propias (dentro de su carpeta), nunca en una copia de trabajo manual
        repo.resolve().relative_to(eq.DATOS.resolve())
    except ValueError:
        raise ErrorRepo("La copia del repositorio debe quedar dentro de la carpeta de la herramienta.") from None
    remoto = url or f"https://github.com/{nombre}.git"
    if (repo / ".git").exists():
        _git(["remote", "set-url", "origin", remoto], cwd=repo)
    else:
        if repo.exists() and any(repo.iterdir()):
            raise ErrorRepo(f"La carpeta {repo} ya tiene archivos. Elige una carpeta vacía (se crea sola si no existe).")
        repo.parent.mkdir(parents=True, exist_ok=True)
        eq.log.info("Descargando %s ...", nombre)
        if url:
            _git(["clone", url, str(repo)], timeout=900)
        else:
            _gh(["auth", "setup-git"], ok=True)
            _gh(["repo", "clone", nombre, str(repo)], timeout=900)
    _identidad(repo, c)
    try:
        rel = str(repo.relative_to(eq.DATOS))
    except ValueError:
        rel = str(repo)
    cambios = {SEC + nombre: {"uso": uso, "carpeta": rel}}
    if uso == "evidencia" and (not cfg.get("github", "evidencia", fallback="").strip() or automatico is not None):
        cambios["github"] = {"evidencia": nombre}
    if automatico is not None:
        cambios.setdefault("github", {})["automatico"] = "si" if automatico else "no"
    eq.actualizar_config(cambios)
    if uso == "evidencia":
        _preparar_evidencia(repo)
    return {"ok": True, "carpeta": str(repo), "repositorio": nombre, "uso": uso}


# =========================================================================== git: utilidades

def _rama_actual(repo: Path) -> str:
    return _git(["symbolic-ref", "--short", "HEAD"], cwd=repo, ok=True).stdout.strip() or "main"


def _rama_defecto(repo: Path) -> str:
    r = _git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=repo, ok=True).stdout.strip()
    if r:
        return r.split("/", 1)[1]
    r = _git(["remote", "show", "origin"], cwd=repo, ok=True).stdout
    m = re.search(r"HEAD branch:\s*(\S+)", r)
    return m.group(1) if m and m.group(1) != "(unknown)" else _rama_actual(repo)


def _fetch(repo: Path):
    _git(["fetch", "--prune", "origin"], cwd=repo, timeout=600)


def _hay_remota(repo: Path, rama: str) -> bool:
    return _git(["rev-parse", "--verify", "-q", f"origin/{rama}"], cwd=repo, ok=True).returncode == 0


def _ir_a(repo: Path, rama: str):
    """Deja la copia de la herramienta en `rama`, igual a GitHub (es una copia propia: no hay trabajo manual que cuidar)."""
    _git(["reset", "-q", "--hard"], cwd=repo, ok=True)
    if _hay_remota(repo, rama):
        _git(["checkout", "-q", "-B", rama, f"origin/{rama}"], cwd=repo)
    else:                       # repositorio vacío o rama nueva
        _git(["checkout", "-q", "-B", rama], cwd=repo, ok=True)


def _push(repo: Path, rama: str, destino: str | None = None):
    destino = destino or rama
    r = _git(["push", "-u", "origin", f"{rama}:{destino}"], cwd=repo, ok=True)
    if r.returncode != 0:
        if "rejected" in (r.stderr or "") or "fetch first" in (r.stderr or ""):
            _fetch(repo)              # alguien subió algo justo antes: integrar y reintentar una vez
            _git(["rebase", f"origin/{destino}"], cwd=repo)
            _git(["push", "-u", "origin", f"{rama}:{destino}"], cwd=repo)
        else:
            raise ErrorRepo(_explicar(r.stderr or r.stdout))


def _cambios_preparados(repo: Path) -> list[str]:
    return [x for x in _git(["-c", "core.quotepath=false", "diff", "--cached", "--name-only"], cwd=repo).stdout.splitlines()
            if x.strip()]


def es_dato(ruta: str) -> bool:
    nombre = ruta.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return any(fnmatch.fnmatch(nombre, r) for r in ARCHIVOS_DATOS)


def _ignorado(repo: Path, ruta_rel: str) -> bool:
    return _git(["check-ignore", "-q", "--no-index", ruta_rel], cwd=repo, ok=True).returncode == 0


def _privado(nombre: str) -> bool | None:
    r = _gh(["api", f"repos/{nombre}", "--jq", ".private"], ok=True, timeout=30) if ruta_gh() else None
    if not r or r.returncode != 0:
        return None
    return r.stdout.strip() == "true"


def _es_admin(nombre: str) -> bool:
    r = _gh(["api", f"repos/{nombre}", "--jq", ".permissions.admin"], ok=True, timeout=30) if ruta_gh() else None
    return bool(r and r.returncode == 0 and r.stdout.strip() == "true")


# =========================================================================== evidencia

def asegurar_gitignore(repo: Path) -> bool:
    gi = repo / ".gitignore"
    actual = gi.read_text(encoding="utf-8") if gi.exists() else ""
    faltan = [r for r in REGLAS_IGNORAR if r not in actual.splitlines()]
    if MARCA_INICIO in actual and not faltan:
        return False
    nuevo = actual.rstrip("\n") + ("\n\n" if actual.strip() else "") + (GITIGNORE if MARCA_INICIO not in actual
                                                                         else "\n".join(faltan) + "\n")
    gi.write_text(nuevo, encoding="utf-8", newline="\n")
    return True


def _preparar_evidencia(repo: Path):
    _fetch(repo)
    rama = _rama_defecto(repo)
    _ir_a(repo, rama)
    cambios = asegurar_gitignore(repo)
    if not (repo / "README.md").exists():
        (repo / "README.md").write_text(README_EVIDENCIA, encoding="utf-8")
        cambios = True
    if cambios:
        _git(["add", ".gitignore", "README.md"], cwd=repo)
        _git(["commit", "-m", "Configura el repositorio de evidencia (.gitignore: los datos no se suben)"], cwd=repo)
        _push(repo, rama)


def unidad(carpeta_ejecucion: Path) -> Path:
    """Lo que se sube junto: si la carpeta es una sentencia de un script, se sube el script completo."""
    c = Path(carpeta_ejecucion)
    return c.parent if (c.parent / "script.json").exists() else c


def destino_evidencia(cfg, carpeta_ejecucion: Path, nombre: str | None = None) -> Path | None:
    r = _info(nombre) if nombre else repo_evidencia()
    if not r:
        return None
    u = unidad(carpeta_ejecucion)
    try:
        rel = u.resolve().relative_to(eq.carpeta_salidas(cfg).resolve())
    except ValueError:
        rel = Path(u.parent.name) / u.name
    return Path(r["carpeta"]) / rel


def ya_subido(cfg, carpeta_ejecucion: Path) -> bool:
    d = destino_evidencia(cfg, carpeta_ejecucion)
    return bool(d and d.exists())


def datos_permitidos(nombre: str) -> tuple[bool, str]:
    """¿Se pueden subir CSV/archivos con datos a este repositorio? (según su .gitignore y si es privado)."""
    r = _info(nombre)
    repo = Path(r["carpeta"])
    if r["uso"] == "evidencia" and (repo / ".gitignore").exists() and MARCA_INICIO in (repo / ".gitignore").read_text(encoding="utf-8"):
        return False, "Este repositorio de evidencia bloquea los datos en su .gitignore."
    if _ignorado(repo, "x/resultado.csv"):
        return False, "El .gitignore de este repositorio bloquea los CSV."
    priv = _privado(nombre)
    if priv is False:
        return False, "El repositorio es público: los datos nunca se suben a un repositorio público."
    if priv is None and ruta_gh():
        return False, "No pude confirmar que el repositorio sea privado."
    return True, "Este repositorio permite datos. Ojo: los CSV tienen información de personas."


def subir_evidencia(cfg, carpeta_ejecucion: Path, nombre: str | None = None, incluir_datos: bool = False) -> str:
    """Copia la ejecución (con sus optimizaciones) al repositorio de evidencia y la sube."""
    r = _info(nombre) if nombre else repo_evidencia()
    if not r or not r["listo"]:
        raise ErrorRepo("Primero conecta un repositorio de evidencia en la pestaña github.")
    if r["uso"] != "evidencia":
        raise ErrorRepo(f"{r['nombre']} es un repositorio de queries del equipo: los informes solo se suben a un "
                        "repositorio de evidencia (a ese se sube la query, con «subir…» → query).")
    if incluir_datos:
        ok, motivo = datos_permitidos(r["nombre"])
        if not ok:
            raise ErrorRepo(motivo)
    repo = Path(r["carpeta"])
    u = unidad(carpeta_ejecucion)
    if not u.exists():
        raise ErrorRepo(f"No existe la carpeta {u}.")
    d = destino_evidencia(cfg, u, r["nombre"])
    rel = d.relative_to(repo).as_posix()
    _fetch(repo)
    rama = _rama_defecto(repo)
    _ir_a(repo, rama)
    if any(repo.glob("manifest*.csv")) or any(repo.glob("*/manifest*.csv")):
        raise ErrorRepo(f"{r['nombre']} parece un repositorio de queries del equipo (tiene manifest): ahí no se suben "
                        "informes. Conéctalo como «queries del equipo» y usa otro repositorio para la evidencia.")
    if r["uso"] == "evidencia" and (repo / ".gitignore").exists() and MARCA_INICIO in (repo / ".gitignore").read_text(encoding="utf-8"):
        asegurar_gitignore(repo)
    ignorar = NO_COPIAR + ([] if incluir_datos else ARCHIVOS_DATOS)
    shutil.copytree(u, d, dirs_exist_ok=True, ignore=shutil.ignore_patterns(*ignorar))
    _git(["add", "--", ".gitignore", rel] if (repo / ".gitignore").exists() else ["add", "--", rel], cwd=repo)
    preparados = _cambios_preparados(repo)
    malos = [x for x in preparados if es_dato(x)]
    if malos and not incluir_datos:   # defensa extra: nunca subir datos sin pedirlo
        _git(["reset", "-q", "--hard"], cwd=repo, ok=True)
        raise ErrorRepo("Se detuvo la subida: había archivos con datos preparados (" + ", ".join(malos[:3]) + ").")
    fuera = [x for x in preparados if x != ".gitignore" and not x.startswith(rel + "/")]
    if fuera:   # solo la carpeta de esta ejecución (y el .gitignore de la herramienta)
        _git(["reset", "-q", "--hard"], cwd=repo, ok=True)
        raise ErrorRepo("Se detuvo la subida: iban archivos fuera de la carpeta de la ejecución (" + ", ".join(fuera[:3]) + ").")
    if not preparados:
        eq.log.info("GitHub: %s ya estaba subido, sin cambios.", rel)
        return f"{r['nombre']}/{rel}"
    _git(["commit", "-m", _mensaje_evidencia(u) + (" · con datos" if incluir_datos and malos else "")], cwd=repo)
    eq.log.info("Subiendo a GitHub: %s/%s ...", r["nombre"], rel)
    _push(repo, rama)
    return f"{r['nombre']}/{rel}"


def subir(cfg, carpeta_ejecucion: Path) -> str:
    """Subida automática: solo la evidencia, sin datos, al repositorio de evidencia predeterminado."""
    return subir_evidencia(cfg, carpeta_ejecucion)


def _mensaje_evidencia(u: Path) -> str:
    nombre = u.parent.name
    try:
        if (u / "script.json").exists():
            nombre = json.loads((u / "script.json").read_text(encoding="utf-8"))["archivo"] + " (script completo)"
        else:
            nombre = json.loads((u / "estadisticas.json").read_text(encoding="utf-8"))["consulta"]
    except Exception:
        pass
    msg = f"{nombre} · ejecución {u.name}"
    its = sorted((u / "optimizacion").glob("iteracion_*")) if (u / "optimizacion").exists() else []
    if its:
        msg += f" · {len(its)} vuelta{'s' if len(its) > 1 else ''} de optimización"
    return msg


# =========================================================================== repositorio de queries: leer

def ramas(nombre: str) -> dict:
    r = _info(nombre)
    repo = Path(r["carpeta"])
    _fetch(repo)
    defecto = _rama_defecto(repo)
    salida = _git(["for-each-ref", "--format=%(refname:short)", "refs/remotes/origin"], cwd=repo).stdout.split()
    nombres = sorted({x.split("/", 1)[1] for x in salida if "/" in x and not x.endswith("/HEAD") and x != "origin"})
    admin = _es_admin(nombre)
    lista = []
    for n in nombres:
        nota = ""
        rama_md = _git(["show", f"origin/{n}:RAMA.md"], cwd=repo, ok=True)
        if rama_md.returncode == 0:
            m = re.search(r"^#\s*(.+)$", rama_md.stdout, flags=re.M)
            nota = m.group(1).strip() if m else ""
        lista.append({"nombre": n, "defecto": n == defecto, "via_pr": n == defecto and not admin, "nota": nota})
    lista.sort(key=lambda x: (x["defecto"], x["nombre"]))
    return {"ramas": lista, "defecto": defecto}


def _ls(repo: Path, rama: str) -> list[str]:
    if not _hay_remota(repo, rama):
        return []
    return _git(["ls-tree", "-r", "--name-only", f"origin/{rama}"], cwd=repo).stdout.splitlines()


def carpetas(nombre: str, rama: str) -> dict:
    """Carpetas y archivos .sql de una rama (para elegir dónde publicar)."""
    repo = Path(_info(nombre)["carpeta"])
    archivos = _ls(repo, rama)
    cs = {""}
    for a in archivos:
        partes = a.split("/")[:-1]
        for i in range(1, len(partes) + 1):
            cs.add("/".join(partes[:i]))
    return {"carpetas": sorted(cs), "sql": sorted(a for a in archivos if a.lower().endswith(".sql"))}


def nombre_local(ruta: str, rama: str, repetidos: set[str]) -> str:
    """Nombre con el que se ejecuta y se guarda en salidas/ un .sql del repositorio."""
    partes = ruta.split("/")
    base = partes[-1]
    if base.lower() in repetidos:     # p. ej. extract.sql en cada carpeta: se antepone su carpeta
        util = [p for p in partes[:-1] if p.lower() != "queries"]
        base = "_".join(util[-2:] + [base])
    stem, ext = os.path.splitext(base)
    return f"{stem} ({rama}){ext}"


def consultas_repo(nombre: str, rama: str, traer: bool = False) -> list[dict]:
    """Los .sql de una rama: ruta, nombre local y sha del contenido (para no releer lo que no cambió)."""
    repo = Path(_info(nombre)["carpeta"])
    if traer:
        _fetch(repo)
    if not _hay_remota(repo, rama):
        return []
    filas = []
    for ln in _git(["ls-tree", "-r", f"origin/{rama}"], cwd=repo).stdout.splitlines():
        meta, _, ruta = ln.partition("\t")
        partes = meta.split()
        if len(partes) == 3 and partes[1] == "blob" and ruta.lower().endswith(".sql"):
            filas.append((ruta, partes[2]))
    cuenta: dict[str, int] = {}
    for ruta, _ in filas:
        k = ruta.rsplit("/", 1)[-1].lower()
        cuenta[k] = cuenta.get(k, 0) + 1
    rep = {k for k, v in cuenta.items() if v > 1}
    return [{"ruta": ruta, "sha": sha, "nombre": nombre_local(ruta, rama, rep)} for ruta, sha in filas]


def contenidos(nombre: str, shas: list[str]) -> dict[str, bytes]:
    """Lee muchos archivos de una vez (git cat-file --batch)."""
    if not shas:
        return {}
    repo = Path(_info(nombre)["carpeta"])
    g = ruta_git()
    if not g:
        raise ErrorRepo(FALTA_GIT)
    r = subprocess.run([g, "cat-file", "--batch"], cwd=str(repo), input=("\n".join(shas) + "\n").encode(),
                       capture_output=True, timeout=120, creationflags=SIN_VENTANA)
    datos, i, out = r.stdout, 0, {}
    for sha in shas:
        fin = datos.index(b"\n", i)
        cab = datos[i:fin].split()
        i = fin + 1
        if len(cab) < 3 or cab[1] != b"blob":
            continue
        n = int(cab[2])
        out[sha] = datos[i:i + n]
        i += n + 1
    return out


def contenido(nombre: str, rama: str, ruta: str) -> bytes:
    repo = Path(_info(nombre)["carpeta"])
    return _git(["show", f"origin/{rama}:{ruta}"], cwd=repo, binario=True).stdout


def commit_de(nombre: str, rama: str) -> str:
    repo = Path(_info(nombre)["carpeta"])
    return _git(["rev-parse", f"origin/{rama}"], cwd=repo, ok=True).stdout.strip()


# =========================================================================== repositorio de queries: publicar

def formato_de(muestra: bytes | None) -> tuple[str, str, bool]:
    """(encoding, fin de línea, BOM) de un archivo existente, para escribir el nuevo igual (byte a byte)."""
    if not muestra:
        return "utf-8", "\r\n", False
    bom = muestra.startswith(b"\xef\xbb\xbf")
    try:
        muestra.decode("utf-8")
        enc = "utf-8"
    except UnicodeDecodeError:
        enc = "cp1252"
    fin = "\r\n" if b"\r\n" in muestra else "\n"
    return enc, fin, bom


def codificar(texto: str, enc: str, fin: str, bom: bool) -> bytes:
    t = texto.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    if fin == "\r\n":
        t = t.replace("\n", "\r\n")
    try:
        b = t.encode(enc)
    except UnicodeEncodeError:
        raise ErrorRepo(f"La query tiene caracteres que no existen en la codificación del archivo original ({enc}).") from None
    return (b"\xef\xbb\xbf" if bom and enc == "utf-8" else b"") + b


def _actualizar_manifests(repo: Path, ruta_rel: str, datos: bytes) -> list[str]:
    """Actualiza sha256/bytes de la fila del archivo en los manifest*.csv de su carpeta y de las de arriba."""
    hechos = []
    sha, largo = hashlib.sha256(datos).hexdigest(), str(len(datos))
    nombre = ruta_rel.rsplit("/", 1)[-1]
    carpeta = Path(ruta_rel).parent
    niveles = [carpeta] + list(carpeta.parents)
    for nivel in niveles:
        for man in sorted((repo / nivel).glob("manifest*.csv")):
            crudo = man.read_bytes()
            fin = "\r\n" if b"\r\n" in crudo else "\n"
            enc, _, bom = formato_de(crudo)
            texto = crudo.decode(enc).lstrip("\ufeff")
            lineas = texto.split(fin)
            if not lineas or not lineas[0]:
                continue
            sep = ";" if lineas[0].count(";") >= lineas[0].count(",") else ","
            cab = [c.strip().lower() for c in lineas[0].split(sep)]
            if "sha256" not in cab and "bytes" not in cab:
                continue
            rel_man = Path(ruta_rel).relative_to(nivel).as_posix() if nivel != Path(".") else ruta_rel
            cambio = False
            for i, ln in enumerate(lineas[1:], start=1):
                cols = ln.split(sep)
                if any(c.strip() in (nombre, rel_man) for c in cols):
                    for campo, valor in (("sha256", sha), ("bytes", largo)):
                        if campo in cab and cab.index(campo) < len(cols):
                            cols[cab.index(campo)] = valor
                    lineas[i] = sep.join(cols)
                    cambio = True
            if cambio:
                man.write_bytes(codificar(fin.join(lineas), enc, fin, bom))
                hechos.append(man.relative_to(repo).as_posix())
    return hechos


def _agregar_changelog(repo: Path, ruta_rel: str, titulo: str, lineas: list[str]) -> str | None:
    """Agrega una entrada al CHANGELOG.md más cercano (carpeta del archivo o de arriba, sin llegar a la raíz)."""
    carpeta = Path(ruta_rel).parent
    for nivel in [carpeta] + [p for p in carpeta.parents if p != Path(".")]:
        cl = repo / nivel / "CHANGELOG.md"
        if cl.exists():
            crudo = cl.read_bytes()
            enc, fin, bom = formato_de(crudo)
            texto = crudo.decode(enc).lstrip("\ufeff").replace("\r\n", "\n")
            entrada = f"## {titulo}\n\n" + "\n".join(f"- {x}" for x in lineas) + "\n\n"
            m = re.search(r"^## ", texto, flags=re.M)          # lo nuevo va primero, después del título
            texto = texto[:m.start()] + entrada + texto[m.start():] if m else texto.rstrip("\n") + "\n\n" + entrada
            cl.write_bytes(codificar(texto, enc, fin, bom))
            return cl.relative_to(repo).as_posix()
    return None


def vista_previa(nombre: str, rama: str, carpeta: str, archivo: str, texto: str) -> dict:
    """Qué cambiaría en GitHub si se publica (sin publicar): líneas agregadas/quitadas y un aviso si el cambio es raro."""
    import difflib
    carpeta = carpeta.strip().strip("/").replace("\\", "/")
    ruta_rel = f"{carpeta}/{archivo.strip()}" if carpeta else archivo.strip()
    repo = Path(_info(nombre)["carpeta"])
    r = _git(["show", f"origin/{rama}:{ruta_rel}"], cwd=repo, binario=True, ok=True)
    if r.returncode != 0:
        return {"ruta": ruta_rel, "existe": False, "lineas": len(texto.splitlines()), "sospechoso": False, "motivos": []}
    antes = r.stdout
    datos = codificar(texto, *formato_de(antes))
    a = antes.decode(formato_de(antes)[0], errors="replace").splitlines()
    d = datos.decode(formato_de(antes)[0], errors="replace").splitlines()
    diff = list(difflib.unified_diff(a, d, "en GitHub", "lo que subes", n=1, lineterm=""))
    agregadas = sum(1 for x in diff if x.startswith("+") and not x.startswith("+++"))
    quitadas = sum(1 for x in diff if x.startswith("-") and not x.startswith("---"))
    motivos = []
    if a and (agregadas + quitadas) > max(20, len(a) * 0.4):
        motivos.append(f"cambia {agregadas + quitadas} líneas de {len(a)}: casi todo el archivo")
    if a and abs(len(d) - len(a)) > max(10, len(a) * 0.3):
        motivos.append(f"pasa de {len(a)} a {len(d)} líneas")
    vacias_a = sum(1 for x in a if not x.strip()) / max(1, len(a))
    vacias_d = sum(1 for x in d if not x.strip()) / max(1, len(d))
    if vacias_d > 0.4 and vacias_d > vacias_a * 1.5:
        motivos.append("tiene muchas más líneas en blanco que la versión de GitHub (¿saltos de línea duplicados?)")
    return {"ruta": ruta_rel, "existe": True, "igual": antes == datos, "lineas_antes": len(a), "lineas": len(d),
            "agregadas": agregadas, "quitadas": quitadas, "sospechoso": bool(motivos), "motivos": motivos,
            "diff": "\n".join(diff[2:80]) + ("\n…" if len(diff) > 82 else "")}


def publicar_query(nombre: str, rama: str, carpeta: str, archivo: str, texto: str, mensaje: str,
                   changelog: list[str] | None = None, via_pr: bool | None = None, confirmar_raro: bool = False) -> dict:
    """Publica una query en la rama/carpeta elegida del repositorio de queries."""
    r = _info(nombre)
    repo = Path(r["carpeta"])
    carpeta = carpeta.strip().strip("/").replace("\\", "/")
    archivo = archivo.strip()
    if not re.fullmatch(r"[^\\/:*?\"<>|]+\.sql", archivo, flags=re.I):
        raise ErrorRepo("El nombre del archivo debe terminar en .sql y no llevar / \\ : * ? \" < > |")
    if ".." in carpeta.split("/"):
        raise ErrorRepo("Carpeta no válida.")
    if not mensaje.strip():
        raise ErrorRepo("Escribe la descripción del cambio (será el mensaje del commit).")
    _fetch(repo)
    info_ramas = ramas(nombre)
    datos_rama = next((x for x in info_ramas["ramas"] if x["nombre"] == rama), None)
    if not datos_rama:
        raise ErrorRepo(f"La rama {rama} no existe en {nombre}.")
    pr = datos_rama["via_pr"] if via_pr is None else (via_pr or datos_rama["via_pr"])
    ruta_rel = f"{carpeta}/{archivo}" if carpeta else archivo
    vp = vista_previa(nombre, rama, carpeta, archivo, texto)
    if vp["sospechoso"] and not confirmar_raro:
        raise ErrorRepo("Se detuvo: el cambio se ve raro (" + "; ".join(vp["motivos"]) + "). Revísalo en la vista previa y, "
                        "si está bien, marca «sí, revisé el cambio».")
    _ir_a(repo, rama)
    destino = repo / ruta_rel
    # mismo formato que el archivo que reemplaza; si es nuevo, el de los .sql de su carpeta
    muestra = destino.read_bytes() if destino.exists() else next(
        (p.read_bytes() for p in sorted(destino.parent.glob("*.sql"))) if destino.parent.exists() else iter([]), None)
    datos = codificar(texto, *formato_de(muestra))
    if destino.exists() and destino.read_bytes() == datos:
        raise ErrorRepo("Esa versión ya es la que está en el repositorio: no hay nada que subir.")
    nueva_carpeta = not destino.parent.exists()
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_bytes(datos)
    tocados = [ruta_rel] + _actualizar_manifests(repo, ruta_rel, datos)
    if changelog:
        cl = _agregar_changelog(repo, ruta_rel, mensaje.strip(), changelog)
        if cl:
            tocados.append(cl)
    _git(["add", "--", *tocados], cwd=repo)
    malos = [x for x in _cambios_preparados(repo) if es_dato(x) and not x.lower().endswith("manifest.csv")
             and not fnmatch.fnmatch(x.rsplit("/", 1)[-1].lower(), "manifest*.csv")]
    if malos:
        _git(["reset", "-q", "--hard"], cwd=repo, ok=True)
        raise ErrorRepo("Se detuvo: había archivos con datos preparados (" + ", ".join(malos[:3]) + ").")
    extra = [x for x in _cambios_preparados(repo) if x not in tocados]
    if extra:   # solo la query, su manifest y su CHANGELOG: nada más llega a la rama del equipo
        _git(["reset", "-q", "--hard"], cwd=repo, ok=True)
        raise ErrorRepo("Se detuvo: iban a subirse archivos que no son la query (" + ", ".join(extra[:3]) + ").")
    _git(["commit", "-m", mensaje.strip()], cwd=repo)
    res = {"repositorio": nombre, "rama": rama, "ruta": ruta_rel, "archivos": tocados, "carpeta_nueva": nueva_carpeta,
           "manifest": [t for t in tocados if "manifest" in t.lower()], "changelog": [t for t in tocados if t.endswith("CHANGELOG.md")]}
    if pr:
        local = "optimizador/" + re.sub(r"[^\w.-]+", "-", Path(archivo).stem)[:40] + dt.datetime.now().strftime("-%Y%m%d-%H%M%S")
        _git(["branch", "-f", local], cwd=repo)
        _git(["push", "-u", "origin", f"{local}:{local}"], cwd=repo)
        cuerpo = ("Subido con Ejecuta-Analiza-Optimiza.\n\n" + "\n".join(f"- {x}" for x in (changelog or [])) +
                  "\n\nArchivos: " + ", ".join(f"`{t}`" for t in tocados))
        url = _gh(["pr", "create", "--repo", nombre, "--base", rama, "--head", local, "--title", mensaje.strip(),
                   "--body", cuerpo], cwd=repo).stdout.strip().splitlines()[-1]
        _git(["checkout", "-q", "-B", rama, f"origin/{rama}"], cwd=repo, ok=True)
        res.update(pr=url, rama_pr=local)
    else:
        _push(repo, rama)
        res["web"] = f"https://github.com/{nombre}/blob/{rama}/{ruta_rel}"
    eq.log.info("Publicada %s en %s (%s)%s", ruta_rel, nombre, rama, " vía Pull Request" if pr else "")
    return res


# =========================================================================== estado para la interfaz

def estado(cfg=None, con_cuenta: bool = True) -> dict:
    cfg = eq.leer_config()
    lista = conectados()
    ev = repo_evidencia()
    return {"git": bool(ruta_git()), "gh": bool(ruta_gh()), "cuenta": cuenta() if con_cuenta else None,
            "conectados": lista, "evidencia": ev["nombre"] if ev else "", "conectado": ev is not None,
            "repositorio": ev["nombre"] if ev else "", "web": ev["web"] if ev else "",
            "carpeta": ev["carpeta"] if ev else "",
            "automatico": cfg.getboolean("github", "automatico", fallback=False), "sugerido": REPO_SUGERIDO,
            "fuente": cfg.get("github", "fuente", fallback="").strip()}

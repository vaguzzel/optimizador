"""
Arma la versión portátil para compartir:  dist/ConsultasOracle/  y  dist/ConsultasOracle.zip

    ConsultasOracle/
        Abrir Consultas Oracle.bat   <- lo único que hay que abrir (la 1ª vez crea el acceso directo en el escritorio)
        README.md                    <- instrucciones completas
        config.ini                   <- conexión a la base (sin usuario ni contraseña)
        consultas/                   <- aquí van los .sql
        _app/                        <- código + Python propio (se oculta solo al primer uso)

Usa una copia del Python oficial instalado en este PC (firmado por la Python Software Foundation, así
Windows no lo bloquea) y las librerías del entorno .venv. No descarga nada.

Uso:  .venv\\Scripts\\python.exe build\\armar_portable.py
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

PRJ = Path(__file__).resolve().parent.parent
DIST = PRJ / "dist"
DEST = DIST / "ConsultasOracle"
APP = DEST / "_app"
PY = APP / "python"
VENV_SP = PRJ / ".venv" / "Lib" / "site-packages"
BASE_PY = Path(sys.base_prefix)

# librerías del .venv que la herramienta no usa (eran para armar el .exe o quedaron de antes)
SOBRAN_SP = re.compile(r"(?i)^(pyinstaller|_pyinstaller_hooks_contrib|altgraph|pefile|peutils|ordlookup|pil|pillow|"
                       r"keyring|jaraco|more_itertools|setuptools|_distutils_hack|distutils-precedence|_virtualenv|"
                       r"pywin32_ctypes|win32ctypes|pip|__pycache__)")
SOBRAN_LIB = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "site-packages", "__pycache__", "venv",
              "pydoc_data", "lib2to3"}
SOBRAN_DLLS = re.compile(r"(?i)^(_tkinter|tcl|tk|_test|xxlimited|_ctypes_test)")

BAT = '@echo off\r\nstart "" "%~dp0_app\\python\\pythonw.exe" "%~dp0_app\\app.py"\r\n'


def copiar_arbol(origen: Path, destino: Path, ignorar=None):
    shutil.copytree(origen, destino, ignore=ignorar, dirs_exist_ok=True)


def main():
    if DEST.exists():
        subprocess.run(["attrib", "-h", str(APP)], capture_output=True)
        shutil.rmtree(DEST)
    PY.mkdir(parents=True)

    # 1) Python oficial (copia relocalizable de la instalación de este PC)
    for f in BASE_PY.iterdir():
        if f.is_file() and f.suffix.lower() in (".exe", ".dll") and f.name.lower() in (
                "python.exe", "pythonw.exe", "python3.dll", f"python{sys.version_info[0]}{sys.version_info[1]}.dll",
                "vcruntime140.dll", "vcruntime140_1.dll"):
            shutil.copy2(f, PY / f.name)
    (PY / "DLLs").mkdir()
    for f in (BASE_PY / "DLLs").iterdir():
        if f.is_file() and not SOBRAN_DLLS.match(f.name):
            shutil.copy2(f, PY / "DLLs" / f.name)
    # aislado: ignora otros Python, PYTHONPATH y paquetes de usuario que tenga instalados el compañero
    (PY / f"python{sys.version_info[0]}{sys.version_info[1]}._pth").write_text(
        "Lib\nDLLs\nLib\\site-packages\n..\n", encoding="ascii")
    copiar_arbol(BASE_PY / "Lib", PY / "Lib",
                 lambda d, nombres: [n for n in nombres if n in SOBRAN_LIB and Path(d) == BASE_PY / "Lib" or n == "__pycache__"])

    # 2) librerías de la herramienta
    sp = PY / "Lib" / "site-packages"
    sp.mkdir()
    for f in VENV_SP.iterdir():
        if SOBRAN_SP.match(f.name):
            continue
        if f.is_dir():
            copiar_arbol(f, sp / f.name, shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(f, sp / f.name)

    # 3) la herramienta
    for f in ("app.py", "ejecutar_query.py", "motores.py", "optimizador.py", "repositorio.py", "limpieza.py", "respaldo.py"):
        shutil.copy2(PRJ / f, APP / f)
    copiar_arbol(PRJ / "ui", APP / "ui")
    copiar_arbol(PRJ / "optimizador", APP / "optimizador")
    (APP / "build").mkdir()
    shutil.copy2(PRJ / "build" / "icono.ico", APP / "build" / "icono.ico")

    # 4) lo que ve el usuario
    cfg = (PRJ / "config.ini").read_text(encoding="utf-8")
    # sin rutas de este PC (el repositorio sugerido del equipo se mantiene)
    ini = cfg.find("[github]")
    if ini >= 0:
        cfg = cfg[:ini] + re.sub(r"(?m)^(carpeta|claude)\s*=.*$", lambda m: f"{m.group(1)} =", cfg[ini:])
    (DEST / "config.ini").write_text(cfg, encoding="utf-8")
    (DEST / "consultas").mkdir()
    shutil.copy2(PRJ / "README.md", DEST / "README.md")
    (DEST / "Abrir Consultas Oracle.bat").write_bytes(BAT.encode("ascii"))

    # 5) precompilar (abre más rápido) y probar que todo carga con el Python copiado
    py = PY / "python.exe"
    subprocess.run([str(py), "-m", "compileall", "-q", "-j", "0", str(APP)], capture_output=True)
    r = subprocess.run([str(py), "-c", "import sys; sys.path.insert(0, r'%s'); import app, oracledb, webview, "
                        "webview.platforms.winforms; import ejecutar_query as eq; "
                        "print('PRUEBA OK', eq.PORTATIL, eq.CONFIG, oracledb.__version__)" % APP],
                       capture_output=True, text=True, cwd=str(DIST))
    print((r.stdout + r.stderr).strip()[-1500:])
    if "PRUEBA OK" not in r.stdout:
        sys.exit("La prueba de la copia portátil falló.")

    # 6) zip
    zip_ = shutil.make_archive(str(DIST / "ConsultasOracle"), "zip", DIST, "ConsultasOracle")
    tam = sum(f.stat().st_size for f in DEST.rglob("*") if f.is_file())
    print(f"Listo: {DEST}  ({tam / 1e6:.0f} MB)\n       {zip_}  ({Path(zip_).stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()

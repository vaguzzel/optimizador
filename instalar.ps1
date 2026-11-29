<#
Instala, actualiza o desinstala el Optimizador en Windows, sin administrador y sin instalar Python.

  Instalar o actualizar (PowerShell):
    irm https://raw.githubusercontent.com/vaguzzel/optimizador/main/instalar.ps1 | iex

  Desinstalar (la carpeta va a la Papelera de reciclaje):
    & ([scriptblock]::Create((irm https://raw.githubusercontent.com/vaguzzel/optimizador/main/instalar.ps1))) -Desinstalar

Qué hace:
  - Descarga Optimizador.zip del último Release de github.com/vaguzzel/optimizador y verifica su SHA-256.
  - Lo deja en %LOCALAPPDATA%\Programs\Optimizador y crea los accesos «Optimizador» en el menú Inicio y el escritorio.
  - Si ya estaba instalado, reemplaza solo el programa (_app): tus consultas, salidas, ajustes y repos se mantienen.
  - La app se abre con el Python oficial incluido (firmado), así Windows no la bloquea.
#>
param(
    [string]$Destino = (Join-Path $env:LOCALAPPDATA "Programs\Optimizador"),
    [string]$Zip,                        # instalar desde un .zip local (para probar)
    [switch]$Desinstalar,
    [switch]$Forzar,                     # no preguntar al desinstalar
    [string]$Escritorio = [Environment]::GetFolderPath("Desktop"),
    [string]$MenuInicio = [Environment]::GetFolderPath("Programs")
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Repo = "vaguzzel/optimizador"
$Nombre = "Optimizador"

function Escribir([string]$texto, [string]$color = "Cyan") { Write-Host $texto -ForegroundColor $color }

function Quitar-Accesos {
    foreach ($carpeta in @($Escritorio, $MenuInicio)) {
        $p = Join-Path $carpeta "$Nombre.lnk"
        if (Test-Path -LiteralPath $p) {
            $destinoLnk = (New-Object -ComObject WScript.Shell).CreateShortcut($p).TargetPath
            if ($destinoLnk -like "$Destino\*") { Remove-Item -LiteralPath $p -Force }
        }
    }
}

function Crear-Acceso([string]$carpeta) {
    if (-not (Test-Path -LiteralPath $carpeta)) { New-Item -ItemType Directory -Path $carpeta -Force | Out-Null }
    $p = Join-Path $carpeta "$Nombre.lnk"
    $w = New-Object -ComObject WScript.Shell
    if ((Test-Path -LiteralPath $p) -and ($w.CreateShortcut($p).TargetPath -notlike "$Destino\*")) {
        Escribir "  (ya hay otro acceso «$Nombre» en ${carpeta}: no lo toco)" "DarkGray"
        return
    }
    $s = $w.CreateShortcut($p)
    $s.TargetPath = Join-Path $Destino "_app\python\pythonw.exe"
    $s.Arguments = '"' + (Join-Path $Destino "_app\app.py") + '"'
    $s.WorkingDirectory = Join-Path $Destino "_app"
    $s.IconLocation = Join-Path $Destino "_app\build\icono.ico"
    $s.Description = "Optimizador: ejecutar, medir y optimizar consultas SQL"
    $s.Save()
}

function App-Abierta {
    $app = Join-Path $Destino "_app"
    return @(Get-Process -Name python, pythonw -ErrorAction SilentlyContinue |
             Where-Object { $_.Path -and $_.Path -like "$app\*" }).Count -gt 0
}

# ------------------------------------------------------------------ desinstalar
if ($Desinstalar) {
    if (-not (Test-Path -LiteralPath (Join-Path $Destino "_app\app.py"))) {
        Escribir "No encuentro el Optimizador instalado en $Destino." "Yellow"
        return
    }
    if (App-Abierta) { Escribir "El Optimizador está abierto: ciérralo y vuelve a intentarlo." "Yellow"; return }
    if (-not $Forzar) {
        Escribir "Se enviará a la Papelera la carpeta $Destino, con tus consultas, salidas y ajustes." "Yellow"
        if ((Read-Host "¿Seguir? (s/n)") -notmatch "^(s|si|sí|y|yes)$") { Escribir "No se desinstaló nada."; return }
    }
    Quitar-Accesos
    attrib -h (Join-Path $Destino "_app") 2>$null
    Add-Type -AssemblyName Microsoft.VisualBasic
    [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($Destino, "OnlyErrorDialogs", "SendToRecycleBin")
    Escribir "Listo: el Optimizador se desinstaló (la carpeta quedó en la Papelera de reciclaje)." "Green"
    return
}

# ------------------------------------------------------------------ instalar / actualizar
if ((Test-Path -LiteralPath (Join-Path $Destino "_app\app.py")) -and (App-Abierta)) {
    Escribir "El Optimizador está abierto: ciérralo y vuelve a correr el comando." "Yellow"
    return
}
$tmp = Join-Path $env:TEMP ("optimizador-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    if ($Zip) {
        $archivo = (Resolve-Path -LiteralPath $Zip).Path
        $sha = "$archivo.sha256"
        Escribir "Instalando desde $archivo..."
    } else {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Escribir "Buscando la última versión del Optimizador en GitHub..."
        $rel = Invoke-RestMethod "https://api.github.com/repos/$Repo/releases/latest" -Headers @{ "User-Agent" = "Optimizador-instalador" }
        $aZip = $rel.assets | Where-Object { $_.name -eq "$Nombre.zip" } | Select-Object -First 1
        $aSha = $rel.assets | Where-Object { $_.name -eq "$Nombre.zip.sha256" } | Select-Object -First 1
        if (-not $aZip -or -not $aSha) { throw "El release $($rel.tag_name) no trae $Nombre.zip y su .sha256." }
        Escribir "Descargando $($rel.tag_name) ($([math]::Round($aZip.size / 1MB)) MB)..."
        $archivo = Join-Path $tmp "$Nombre.zip"
        $sha = Join-Path $tmp "$Nombre.zip.sha256"
        Invoke-WebRequest $aZip.browser_download_url -OutFile $archivo -UseBasicParsing -Headers @{ "User-Agent" = "Optimizador-instalador" }
        Invoke-WebRequest $aSha.browser_download_url -OutFile $sha -UseBasicParsing -Headers @{ "User-Agent" = "Optimizador-instalador" }
    }

    # integridad: el .zip tiene que coincidir con su SHA-256 publicado
    if (Test-Path -LiteralPath $sha) {
        $esperado = ((Get-Content -LiteralPath $sha -Raw).Trim() -split "\s+")[0].ToLower()
        $real = (Get-FileHash -LiteralPath $archivo -Algorithm SHA256).Hash.ToLower()
        if ($esperado -ne $real) { throw "El archivo descargado no coincide con su SHA-256 (esperado $esperado, llegó $real). No instalo nada." }
        Escribir "  SHA-256 verificado."
    } elseif (-not $Zip) {
        throw "Falta el SHA-256 para verificar la descarga. No instalo nada."
    } else {
        Escribir "  (sin .sha256 junto al .zip: no se verificó)" "DarkGray"
    }

    $extraido = Join-Path $tmp "extraido"
    Escribir "  Descomprimiendo..."
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($archivo, $extraido)      # mucho más rápido que Expand-Archive
    $origen = Join-Path $extraido $Nombre
    if (-not (Test-Path -LiteralPath (Join-Path $origen "_app\app.py"))) { throw "El .zip no tiene la estructura esperada ($Nombre\_app\app.py)." }
    Get-ChildItem -LiteralPath $origen -Recurse -File | Unblock-File
    $version = (Get-Content -LiteralPath (Join-Path $origen "_app\VERSION") -ErrorAction SilentlyContinue | Select-Object -First 1)

    $actualizar = Test-Path -LiteralPath (Join-Path $Destino "_app\app.py")
    if ($actualizar) {
        if (App-Abierta) { throw "El Optimizador está abierto: ciérralo y vuelve a correr el comando." }
        $anterior = (Get-Content -LiteralPath (Join-Path $Destino "_app\VERSION") -ErrorAction SilentlyContinue | Select-Object -First 1)
        Escribir "Actualizando $(if ($anterior) { $anterior } else { 'la versión instalada' }) -> $version (tus consultas, salidas y ajustes se mantienen)..."
        $app = Join-Path $Destino "_app"
        $respaldo = Join-Path $tmp "_app_anterior"
        attrib -h $app 2>$null
        Move-Item -LiteralPath $app -Destination $respaldo
        try {
            Copy-Item -LiteralPath (Join-Path $origen "_app") -Destination $app -Recurse
        } catch {
            if (Test-Path -LiteralPath $app) { Remove-Item -LiteralPath $app -Recurse -Force }
            Move-Item -LiteralPath $respaldo -Destination $app
            throw "No se pudo copiar la versión nueva; dejé la anterior como estaba. $_"
        }
        foreach ($f in @("README.md", "Abrir $Nombre.bat")) {
            Copy-Item -LiteralPath (Join-Path $origen $f) -Destination (Join-Path $Destino $f) -Force
        }
    } else {
        Escribir "Instalando $version en $Destino..."
        New-Item -ItemType Directory -Path $Destino -Force | Out-Null
        Copy-Item -Path (Join-Path $origen "*") -Destination $Destino -Recurse -Force
    }

    Crear-Acceso $MenuInicio
    Crear-Acceso $Escritorio
    # la app no vuelve a crear el acceso en el escritorio: ya están, y _app queda oculta
    [IO.File]::WriteAllText((Join-Path $Destino "_app\acceso_directo.txt"), $Destino)   # sin BOM: la app la compara tal cual
    attrib +h (Join-Path $Destino "_app") 2>$null

    Escribir ""
    Escribir "Listo: Optimizador $version $(if ($actualizar) { 'actualizado' } else { 'instalado' })." "Green"
    Escribir "Ábrelo desde el menú Inicio o el acceso «$Nombre» del escritorio."
    Escribir "Tus consultas van en $(Join-Path $Destino 'consultas')"
} finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

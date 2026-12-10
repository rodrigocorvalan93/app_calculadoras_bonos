<#
Actualiza la app a la última versión de main y reinicia el servicio.

Uso (PowerShell, no requiere admin si el servicio corre con permisos de la cuenta):
  C:\apps\yieldvertex\deploy\deploy.ps1
  C:\apps\yieldvertex\deploy\deploy.ps1 -Branch main -Port 8000

Qué hace:
  1. git fetch + chequeo de working tree limpio (aborta si hay cambios locales).
  2. git merge --ff-only (nunca merges implícitos en el server).
  3. pip install -r backend\requirements.txt -c backend\constraints.txt (las versiones
     fijas probadas; si pip no puede con ellas reintenta sin el archivo y avisa).
  4. Renueva cert/CRL del add-in si hace falta (idempotente, no toca nada vigente).
  5. Reinicia el servicio y espera /healthz hasta 45 s.
  6. Si /healthz no responde: muestra el log y deja impreso el comando de ROLLBACK.
#>
param(
  [string]$ServiceName = "YieldVertex",
  [int]$Port = 8000,
  [string]$Branch = "main"
)
$ErrorActionPreference = "Stop"

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $repo
$py = Join-Path $repo ".venv\Scripts\python.exe"

git fetch origin $Branch
$local = (git rev-parse HEAD).Trim()
$remote = (git rev-parse "origin/$Branch").Trim()
if ($local -eq $remote) {
  Write-Host "Ya estas en la ultima version ($($local.Substring(0,7))). Nada que deployar."
  exit 0
}
$dirty = git status --porcelain
if ($dirty) {
  throw "Working tree con cambios locales - resolver antes de deployar:`n$dirty"
}

Write-Host "Deploy: $($local.Substring(0,7)) -> $($remote.Substring(0,7))"
# $ErrorActionPreference = "Stop" NO cubre el exit code de ejecutables nativos
# (git / pip / nssm): sin este chequeo un merge o un pip fallido seguia,
# reiniciaba el servicio y escribia "Deploy OK".
function Check-Exit([string]$paso) {
  if ($LASTEXITCODE -ne 0) { throw "$paso fallo (exit $LASTEXITCODE) - deploy abortado, el servicio sigue con la version anterior." }
}
git merge --ff-only "origin/$Branch"; Check-Exit "git merge --ff-only"
# Versiones fijas (backend\constraints.txt): las EXACTAS con las que pasa la suite,
# para todo el cierre de dependencias. Si pip no puede con ellas (el Python del
# server no tiene paquete compilado para alguna) se reintenta SIN el archivo y se
# avisa: el deploy no se corta por eso (el merge ya esta hecho).
& $py -m pip install -q -r backend\requirements.txt -c backend\constraints.txt
if ($LASTEXITCODE -ne 0) {
  Write-Warning "pip no pudo instalar las versiones fijas de backend\constraints.txt (exit $LASTEXITCODE): reintento SIN versiones fijas."
  & $py -m pip install -q -r backend\requirements.txt; Check-Exit "pip install"
  Write-Warning "Dependencias SIN versiones fijas: quedan las que ya tenia el entorno o las ultimas publicadas (constraints.txt esta probado con Python 3.12)."
}
& $py -m backend.tools.https_local --quiet; Check-Exit "https_local"

& nssm restart $ServiceName; Check-Exit "nssm restart"

# Espera hasta que la app este LISTA (ready = universo cargado), no solo viva.
$deadline = (Get-Date).AddSeconds(45)
$r = $null
do {
  Start-Sleep -Seconds 2
  try { $r = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/healthz" -TimeoutSec 3 } catch { $r = $null }
} while (-not ($r -and $r.status -eq "ok" -and $r.ready) -and (Get-Date) -lt $deadline)

if ($r -and $r.status -eq "ok" -and $r.ready) {
  Write-Host "Deploy OK -> $(git rev-parse --short HEAD) - bonds=$($r.bonds_loaded) feed_alive=$($r.feed_alive)"
} else {
  if ($r) { Write-Warning "La app responde pero NO esta lista: $($r.ready_motivo)" }
  Write-Warning "La app no respondio /healthz (ready) tras el deploy. Ultimas lineas del log:"
  Get-Content (Join-Path $repo "logs\service.log") -Tail 30 -ErrorAction SilentlyContinue
  Write-Warning "ROLLBACK:  git reset --hard $($local.Substring(0,7)) ; nssm restart $ServiceName"
  exit 1
}

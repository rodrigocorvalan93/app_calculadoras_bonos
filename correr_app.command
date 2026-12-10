#!/bin/zsh
# ============================================================
#  Corre el backend FastAPI (backend.main:app) en macOS.
#  Espejo del "run_backend (CORRER APP).bat" de Windows:
#    1) busca Python 3.11+ (python3 del PATH, Homebrew o python.org);
#    2) crea/usa un venv POR MAQUINA en ~/.venvs/bonos
#       (FUERA de OneDrive: un venv adentro de la carpeta sincronizada
#       se corrompe y ensucia el sync de todo el equipo);
#    3) instala/actualiza dependencias solo si requirements.txt o
#       constraints.txt (las versiones fijas probadas) cambiaron.
#  Navegador: http://127.0.0.1:8000  (se abre solo cuando levanta)
#  Modo DEV (auto-reload al editar .py):   ./correr_app.command dev
#  Si el doble click no abre (Gatekeeper/permisos):
#    boton derecho -> Abrir, o en Terminal:  zsh "correr_app.command"
# ============================================================
cd "$(dirname "$0")"

PORT="${PORT:-8000}"
export PORT        # el banner de la app muestra el puerto real
# El puente TLS del add-in (:8443) proxya al uvicorn de ESTE puerto.
export TLS_TARGET_PORT="${TLS_TARGET_PORT:-$PORT}"
# Archivos/sockets abiertos por proceso: en una terminal de macOS el tope es
# 256 (Windows/Linux no tienen ese techo). Feed del broker + pestañas del
# navegador + add-in (2 sockets por conexion) + bases abiertas lo pasan en
# una rueda larga -> "Too many open files". Subir el limite blando no pide sudo.
ulimit -S -n 4096 2>/dev/null || ulimit -S -n 2048 2>/dev/null || true
# Host de escucha: 127.0.0.1 (solo esta Mac) por default. Para entrar desde
# el celular via Tailscale, agregar en secrets.txt:  APP_HOST=0.0.0.0
if [ -z "${HOST:-}" ] && [ -f secrets.txt ]; then
  HOST="$(grep -E '^APP_HOST=' secrets.txt | tail -1 | cut -d= -f2 | tr -d '[:space:]')"
fi
HOST="${HOST:-127.0.0.1}"
URL="http://127.0.0.1:${PORT}"

# Si ya hay una instancia corriendo, solo abrir el navegador.
if curl -s -o /dev/null --max-time 1 "${URL}/healthz"; then
  echo "La app ya esta corriendo en ${URL} — abriendo el navegador."
  open "${URL}"
  exit 0
fi

# --- 1) Python base: 3.11+ (python3 del PATH, Homebrew o python.org) ---
# Nota: en una Mac sin Python, "python3" es un stub de Apple que abre un
# dialogo de instalacion de las Command Line Tools — por eso se verifica
# que el candidato REALMENTE corra y sea 3.11+.
PYBASE=""
for cand in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if command -v "$cand" >/dev/null 2>&1 && \
     "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    PYBASE="$cand"
    break
  fi
done
if [ -z "$PYBASE" ]; then
  echo "[ERROR] No hay Python 3.11+ en esta Mac."
  echo
  echo "Instalarlo con UNA de estas opciones y volver a correr este archivo:"
  echo "  a) brew install python                    (si usas Homebrew)"
  echo "  b) https://www.python.org/downloads/      (instalador oficial macOS)"
  echo
  read -r -s -k 1 "?Presiona una tecla para cerrar..." || true
  exit 1
fi

# --- 2) venv por maquina, FUERA de OneDrive ---
VENVDIR="$HOME/.venvs/bonos"
PY="$VENVDIR/bin/python"
# .pyc fuera de la carpeta del codigo (15/10; en Windows evita que OneDrive los
# reparta entre PCs): Python los regenera solo.
export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-$HOME/.cache/bonos/pycache}"
if [ ! -x "$PY" ]; then
  echo "Primera vez en esta Mac: creando entorno en $VENVDIR ..."
  "$PYBASE" -m venv "$VENVDIR" || {
    echo "[ERROR] No se pudo crear el entorno virtual."
    read -r -s -k 1 "?Presiona una tecla para cerrar..." || true
    exit 1
  }
fi
if [ -d .venv ]; then
  echo "(hay un .venv viejo ADENTRO del repo/OneDrive: ya no se usa;"
  echo " conviene borrarlo con:  rm -rf .venv )"
fi

# --- 3) dependencias: instalar solo si backend/requirements.txt o las
#     versiones fijas (backend/constraints.txt) cambiaron ---
# constraints.txt = las versiones EXACTAS con las que pasa la suite, para todo
# el cierre de dependencias (04/12: una version nueva de una dependencia
# indirecta rompio toda instalacion nueva). Con -c se instalan esas; si pip no
# puede (este Python no tiene paquete compilado para alguna version fijada: un
# Python mas nuevo o mas viejo que los probados) se reintenta SIN el archivo,
# como siempre, y se avisa: la app arranca igual. --only-binary en el intento
# con versiones fijas: que falle en segundos en vez de ponerse a compilar.
if ! cmp -s backend/requirements.txt "$VENVDIR/requirements.instalado" || \
   ! cmp -s backend/constraints.txt "$VENVDIR/constraints.instalado"; then
  echo "Instalando/actualizando dependencias (1-3 min la primera vez)..."
  "$PY" -m pip install --upgrade pip >/dev/null 2>&1
  rm -f "$VENVDIR/versiones.sin_fijar"
  if ! "$PY" -m pip install -r backend/requirements.txt -c backend/constraints.txt --only-binary=:all:; then
    echo
    echo "[AVISO] pip no pudo instalar las versiones fijas de backend/constraints.txt (ver arriba)."
    echo "        Reintento SIN versiones fijas: la app arranca igual, con las ultimas publicadas."
    "$PY" -m pip install -r backend/requirements.txt || {
      echo "[ERROR] La instalacion de dependencias fallo. Revisar la salida de pip."
      read -r -s -k 1 "?Presiona una tecla para cerrar..." || true
      exit 1
    }
    echo "sin versiones fijas" > "$VENVDIR/versiones.sin_fijar"
  fi
  cp backend/requirements.txt "$VENVDIR/requirements.instalado"
  cp backend/constraints.txt "$VENVDIR/constraints.instalado"
fi
echo "============================================================"
echo "  YieldVertex  -  arranque local (macOS)"
echo "============================================================"
echo "  Carpeta : $(pwd)"
echo "  Python  : $("$PY" --version)  (entorno $VENVDIR)"
if [ -f "$VENVDIR/versiones.sin_fijar" ]; then
  echo "  [AVISO] : dependencias SIN versiones fijas (pip no pudo con las de constraints.txt; estan probadas con Python 3.12)"
fi
# --- Certificado HTTPS local para el add-in de Excel (puente TLS :8443) ---
# Mismo generador que en Windows (cryptography puro). La primera vez pide la
# clave del usuario para confiar la CA en el keychain de login (Safari,
# Chrome y Excel para Mac la leen); si se cancela, la app arranca igual sin
# el puente (las funciones =OMS.* de Excel no van a andar hasta confiarla).
"$PY" -m backend.tools.https_local --quiet || echo "(sin HTTPS local: el add-in de Excel no va a cargar; el resto sigue igual)"
# El Python de python.org no trae CAs: usar el bundle de certifi para
# treasury.gov / RSS / SMTP (el feed del broker ya lo hace por su cuenta).
# Solo si certifi contesta: un SSL_CERT_FILE vacio deja a OpenSSL SIN CAs.
if [ -z "${SSL_CERT_FILE:-}" ]; then
  CERTIFI="$("$PY" -c 'import certifi,sys;sys.stdout.write(certifi.where())' 2>/dev/null)"
  [ -n "$CERTIFI" ] && export SSL_CERT_FILE="$CERTIFI"
fi

# --- Modo de ejecucion: ESTABLE por default; "dev" -> auto-reload ---
# Con la carpeta compartida por OneDrive, cada git pull del equipo hace
# llegar archivos de a uno y el auto-reload reiniciaba la app una y otra
# vez, en plena rueda. Igual que el .bat: estable salvo pedido explicito.
RELOAD=""
case "${1:-}" in
  dev|DEV|reload|RELOAD) RELOAD="--reload"; export OMS_RELOAD=1;;   # la app no chequea el puerto: lo tiene el supervisor
esac
if [ -n "$RELOAD" ]; then
  echo "  Modo    : DEV, auto-reload al tocar un .py"
else
  echo "  Modo    : estable, sin auto-reload  (dev: ./correr_app.command dev)"
  echo "            tras un git pull o un cambio en especies.py: Ctrl+C y volver a abrir"
fi
echo "  App     : ${URL}  (se abre solo cuando levanta)"
echo "  Add-in  : https://localhost:8443  (Excel =OMS.*, solo si hay certs)"
echo "  Ctrl+C para detener"
echo "------------------------------------------------------------"

# Abrir el navegador apenas el server responda (hasta ~30 s).
(
  for _ in {1..60}; do
    sleep 0.5
    if curl -s -o /dev/null --max-time 1 "${URL}/healthz"; then
      open "${URL}"
      exit 0
    fi
  done
) &

exec "$PY" -m uvicorn backend.main:app --host "${HOST}" --port "${PORT}" ${RELOAD:+--reload} --timeout-graceful-shutdown 10 --timeout-keep-alive 75

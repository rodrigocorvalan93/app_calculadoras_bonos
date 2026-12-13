"""Make the repo root importable so `import especies / rentafija` resolves.

También configura el entorno de auth ANTES de que se importe el backend:
- store en un archivo temporal (no toca el auth_store.json real),
- secret de sesión fijo (así importar la app no escribe nada),
- superuser sembrado desde env,
- AUTH_ENABLED=0 por defecto → la suite existente sigue sin muro de login.
  Los tests de auth lo prenden con monkeypatch (settings.auth_enabled = True).

Y deja los índices como en una app con el BCRA al día, sin salir a la red
(bloque "Índices del BCRA y curva del Tesoro", más abajo).
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("AUTH_ENABLED", "0")
# el cache local de símbolos rechazados por el broker (primary_ws) no se toca
# desde la suite: un test que lo necesite lo apunta a un tmp_path
os.environ.setdefault("PRIMARY_REJECTED_CACHE", "0")
# Journal LOCAL por máquina (historico_writer.journal_dir: px_tasas_*, marcas
# sin_rueda, memoria de la base `base_vista.json`): la suite nunca toca el
# real — un tmp nuevo por corrida (los tests que lo necesitan aislado por test
# lo apuntan a su tmp_path).
os.environ.setdefault("HISTORICO_JOURNAL_DIR", tempfile.mkdtemp(prefix="bonos_test_journal_"))
# Estado LOCAL por máquina (estado_local.dir_local: snapshot del store, dump
# CER de indices, riesgo país, BNA): nunca el %LOCALAPPDATA%\bonos real de
# quien corre la suite; y el snapshot con override explícito para que la
# migración no lea el data/market_snapshot.json viejo del clon.
os.environ.setdefault("BONOS_LOCAL_DIR", tempfile.mkdtemp(prefix="bonos_test_local_"))
os.environ.setdefault("MARKET_SNAPSHOT_PATH", os.path.join(os.environ["BONOS_LOCAL_DIR"], "market_snapshot.json"))
# Riesgo país (Inicio): la suite nunca sale a ArgentinaDatos ni toca el
# riesgo_pais.json real — poller apagado y archivo en un tmp.
os.environ.setdefault("RIESGO_PAIS", "0")
os.environ.setdefault("RIESGO_PAIS_PATH", os.path.join(tempfile.gettempdir(), "bonos_test_riesgo_pais.json"))
# Dólar BNA del add-in: sin red en la suite y sin tocar el bna_fx.json real.
os.environ.setdefault("BNA_FX", "0")
os.environ.setdefault("BNA_FX_PATH", os.path.join(tempfile.gettempdir(), "bonos_test_bna_fx.json"))
# Pizarra de Inicio (cuadros por usuario): nunca el data/pizarra.json real.
os.environ.setdefault("PIZARRA_PATH", os.path.join(tempfile.mkdtemp(prefix="bonos_test_pizarra_"), "pizarra.json"))
# Prefs de interfaz por usuario (glow-up D): nunca el data/prefs.json real.
os.environ.setdefault("PREFS_PATH", os.path.join(tempfile.mkdtemp(prefix="bonos_test_prefs_"), "prefs.json"))
# carteras teóricas guardadas (Diseño de Portafolio): nunca en data/ del repo
os.environ.setdefault("PORTAFOLIOS_PATH", os.path.join(tempfile.mkdtemp(prefix="bonos_test_portafolios_"), "portafolios.json"))
# Proyecciones (inflación / A3500) editables: archivo compartido en un tmp (sin
# archivo = las tablas de indices.py) y sin el vigilante de otras PCs.
os.environ.setdefault("PROYECCIONES_PATH", os.path.join(tempfile.mkdtemp(prefix="bonos_test_proy_"), "proyecciones.json"))
os.environ.setdefault("PROYECCIONES_WATCH", "0")
# Fondos (superuser): los fondos seguidos por usuario nunca van al
# data/fondos_prefs.json real; los tests que cargan datos apuntan
# FONDOS_BASES_DIR a su tmp_path.
os.environ.setdefault("FONDOS_PREFS_PATH", os.path.join(tempfile.mkdtemp(prefix="bonos_test_fondos_"), "fondos_prefs.json"))
# Atribución de Fondos: el caché de carteras en un tmp y el conversor en el
# mismo proceso (un test ejercita el proceso aparte de verdad).
os.environ.setdefault("FONDOS_ATTR_CACHE", tempfile.mkdtemp(prefix="bonos_test_fondos_attr_"))
os.environ.setdefault("FONDOS_ATTR_SUBPROCESO", "0")
os.environ.setdefault("FONDOS_PRECARGA", "0")       # Inicio no dispara la lectura de los archivos de fondos
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key-fixed-for-suite-0123456789")
os.environ.setdefault("APP_USERS_PATH", os.path.join(tempfile.gettempdir(), "bonos_test_auth_store.json"))
# Bootstrap del superuser de la suite: valores SINTÉTICOS (nunca una cuenta
# real — el repo se comparte y el historial de git no se limpia).
os.environ.setdefault("APP_SUPERUSER_USER", "su_test")
os.environ.setdefault("APP_SUPERUSER_PASSWORD", "clave-de-test-2026!")
os.environ.setdefault("APP_SUPERUSER_EMAIL", "su_test@example.com")


# ── Índices del BCRA y curva del Tesoro: la suite no depende de la red ──────
#
# `indices.main()` (lo dispara el primer acceso a `rentafija.inputs`, o sea
# importar `especies`) lee `bcra_data_backup.json` y le pide al BCRA lo que
# falta hasta hoy. Sin red quedaba sólo el backup versionado, que envejece: un
# bono CER necesita el CER OBSERVADO de (liquidación − 10 ruedas) y
# `rentafija.generate_cashflows` tiraba `KeyError: datetime.date(…)` en cuanto
# el backup tenía más de 10 ruedas (el 10/12, con el backup al 13/11: 23 tests
# rojos y otros 4 que se salteaban solos). La suite dependía de que el runner
# llegara a api.bcra.gob.ar.
#
# Acá, sin tocar `indices.py` ni `rentafija.py`:
#   1. la suite NO sale a la red por estos datos: el fetch del BCRA responde
#      "sin red" (None → main() sigue con el backup, el camino de siempre) y el
#      de la curva del Tesoro también (`ust` se queda con `ust_backup.json`).
#      Tampoco por httpx (el login al broker de /conexion): sólo hosts locales.
#      `TESTS_CON_RED=1` deja pasar los pedidos de verdad;
#   2. lo que devuelve `indices.main()` sale con CER y UVA observados hasta
#      HOY, como en una app con el BCRA al día (`completar_series_observadas`).
#      Si las series ya llegan a hoy (BCRA respondió) no toca nada.
#
# Los parches se aplican cuando el módulo se IMPORTA (no antes): importar
# `indices` desde acá le sumaba ~1,7 s (pandas, scipy, matplotlib) a cualquier
# `pytest tests/test_x.py` que no toca bonos, y cambiaba el orden en que
# `OMSsecrets` carga secrets.txt respecto de los módulos de test.
_TESTS_CON_RED = os.environ.get("TESTS_CON_RED", "").strip().lower() in ("1", "true", "si", "sí", "yes", "on")


def completar_series_observadas(data: dict, hoy) -> dict:
    """Completa EN EL LUGAR el CER y el UVA observados de `data` (el dict de
    `indices.main()` / `rentafija.inputs`) desde su última fecha hasta `hoy`.
    Devuelve {serie: (primera fecha agregada, última, filas)}; vacío si las
    series ya llegaban a hoy.

    Con los mismos criterios del proyecto, sin inventar otra serie:
    - CER: las filas de `cer_proyectado` (`indices.armar_proyecciones`: el
      observado y, de ahí en adelante, la metodología del BCRA con la
      inflación publicada / proyectada). Son los MISMOS floats, así que
      volver a proyectar desde el CER completado da `cer_proyectado` bit a bit
      (el producto acumulado sigue desde el mismo valor con los mismos
      factores) — lo vigila `test_proyecciones`.
    - UVA: el último publicado llevado con el CER y a 2 decimales, la fórmula
      de `rentafija.uva_sin_publicar` (no se la puede llamar desde acá: esto
      corre ADENTRO de la carga de `rentafija.inputs`).

    A3500 / TAMAR / BADLAR / inflación no se tocan: ningún cálculo los busca
    por fecha exacta (caen al último / a la proyección) y el A3500 "publicado"
    se decide con el backup (`pricing._a3500_bcra`,
    `bond_universe._sanear_inyeccion_a3500`), que tiene que seguir diciendo
    la verdad. Las series proyectadas quedan como estaban."""
    import pandas as pd

    hechos: dict = {}
    proy = data.get("cer_proyectado")
    if proy is None or not len(proy) or "CER" not in proy.columns:
        return hechos

    def _tramo(desde):
        """Filas de la proyección posteriores a `desde` y hasta hoy."""
        fechas = proy.index
        return proy[(fechas > desde) & (fechas <= hoy)]

    cer = data.get("CER")
    if cer is not None and len(cer) and cer.index[-1] < hoy:
        tramo = _tramo(cer.index[-1])
        if len(tramo):
            nuevo = pd.concat([cer, tramo[["CER"]]])
            nuevo.index.name = cer.index.name
            data["CER"] = nuevo
            hechos["CER"] = (tramo.index[0], tramo.index[-1], len(tramo))

    uva = data.get("UVA")
    if uva is not None and len(uva) and uva.index[-1] < hoy:
        t0 = uva.index[-1]
        tramo = _tramo(t0)
        if len(tramo) and t0 in proy.index:
            base = float(proy.loc[t0, "CER"])
            u0 = float(uva["UVA"].iloc[-1])
            if base > 0:
                valores = [round(u0 * float(c) / base, 2) for c in tramo["CER"]]
                nuevo = pd.concat([uva, pd.DataFrame({"UVA": valores}, index=tramo.index)])
                nuevo.index.name = uva.index.name
                data["UVA"] = nuevo
                hechos["UVA"] = (tramo.index[0], tramo.index[-1], len(tramo))
    return hechos


def _sin_red(*_a, **_k):
    """Lo que devuelven los fetch cuando no hay red: `indices.main()` sigue con
    el backup y `ust` con `ust_backup.json`."""
    return None


def _parche_indices(mod) -> None:
    original = mod.main
    if getattr(original, "_series_al_dia", False):
        return
    if not _TESTS_CON_RED:
        mod.fetch_variable_data_api_v4 = _sin_red

    def main():
        data = original()
        if isinstance(data, dict) and data:
            from datetime import datetime
            try:
                # mismo "hoy" con el que main() corta las series (`<= hoy`)
                completar_series_observadas(data, datetime.now().date())
            except Exception as exc:  # noqa: BLE001 — rentafija se traga un fallo de main(): que se vea
                print(f"[tests] no pude completar las series observadas: {exc!r}", file=sys.stderr)
        return data

    main.__doc__ = original.__doc__
    main._series_al_dia = True
    main._original = original
    mod.main = main


def _parche_ust(mod) -> None:
    if not _TESTS_CON_RED:
        mod._fetch_treasury = _sin_red


_HOSTS_LOCALES = ("127.0.0.1", "localhost", "::1")


def _parche_httpx(mod) -> None:
    """httpx no sale de la máquina: los transports de RED rechazan todo host
    que no sea local con `ConnectError`, lo que vería la app sin red. Los
    clientes de test van por `ASGITransport` / `MockTransport` (no pasan por
    acá) y el puente TLS se prueba contra 127.0.0.1. Sin esto
    `test_conexion_login_fallido_es_manejado` le mandaba al broker REAL un
    login con usuario y clave inventados en cada corrida con red (el CI)."""
    if _TESTS_CON_RED or getattr(mod.AsyncHTTPTransport.handle_async_request, "_solo_local", False):
        return
    red_async = mod.AsyncHTTPTransport.handle_async_request
    red_sync = mod.HTTPTransport.handle_request

    def _local(request) -> None:
        if request.url.host not in _HOSTS_LOCALES:
            raise mod.ConnectError(f"la suite no sale a la red: {request.url.host} "
                                   "(TESTS_CON_RED=1 lo permite)", request=request)

    async def handle_async_request(self, request):
        _local(request)
        return await red_async(self, request)

    def handle_request(self, request):
        _local(request)
        return red_sync(self, request)

    handle_async_request._solo_local = True
    mod.AsyncHTTPTransport.handle_async_request = handle_async_request
    mod.HTTPTransport.handle_request = handle_request


_PARCHES_AL_IMPORTAR = {"indices": _parche_indices, "backend.services.ust": _parche_ust,
                        "httpx": _parche_httpx}


class _ParcheAlImportar:
    """Finder de `sys.meta_path` que no encuentra nada por su cuenta: para los
    módulos de `_PARCHES_AL_IMPORTAR` pide el spec al finder normal y le
    engancha el parche al final de la ejecución del módulo. Vale también para
    un `importlib.reload` (vuelve a pasar por acá)."""

    @staticmethod
    def find_spec(nombre, path=None, target=None):
        parche = _PARCHES_AL_IMPORTAR.get(nombre)
        if parche is None:
            return None
        import importlib.machinery
        spec = importlib.machinery.PathFinder.find_spec(nombre, path, target)
        if spec is None or getattr(spec.loader, "exec_module", None) is None:
            return None                       # que lo resuelva (o falle) el import de siempre
        ejecutar = spec.loader.exec_module

        def exec_module(module):
            ejecutar(module)
            parche(module)

        spec.loader.exec_module = exec_module
        return spec


for _nombre, _parche in _PARCHES_AL_IMPORTAR.items():
    if _nombre in sys.modules:                # ya importado (un plugin, otra conftest)
        _parche(sys.modules[_nombre])
if not any(type(f).__name__ == "_ParcheAlImportar" for f in sys.meta_path):   # una sola vez por proceso
    sys.meta_path.insert(0, _ParcheAlImportar())


import pytest


@pytest.fixture(autouse=True)
def _seq_fresca_por_test():
    """Los paneles seq_cached comparten el render mientras la seq del store no
    avance; en tests la seq está CONGELADA (sin feed) y una respuesta cacheada
    en un test cruzaría al siguiente (TTL 2 s). Avanzar la seq por test aísla
    el cache — mismo mecanismo que un tick real, sin tocar producción."""
    from backend.services import marketdata_store
    st = marketdata_store.get_store()
    with st._lock:
        st._updates += 1
    yield

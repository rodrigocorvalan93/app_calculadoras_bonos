"""¿Por qué falla la conexión segura (TLS) con un servidor? — diagnóstico.

    python -m backend.tools.probar_tls                 (api.mae.com.ar)
    python -m backend.tools.probar_tls otro.host.com[:puerto]

15/12: la app dejó de traer datos de MAE con `[SSL: TLSV1_UNRECOGNIZED_NAME]
tlsv1 unrecognized name`. Ese error lo manda EL SERVIDOR (alerta 112): dice
que no atiende el nombre que se le pidió. Puede ser del lado de MAE (el host
cambió o está mal configurado), de la red de la PC (el nombre resuelve a otra
máquina) o de cómo saluda este Python (un saludo que el balanceador del otro
lado no sabe leer). Esta prueba repite el saludo de varias maneras y dice
cuál anda; con eso se sabe qué tocar.

Sólo lectura: resuelve el nombre, abre el puerto 443 y hace el saludo TLS. No
manda ninguna clave ni pide datos. Stdlib puro (+ certifi si está).
"""
from __future__ import annotations

import socket
import ssl
import sys
from typing import Callable, List, Optional, Tuple

HOST_DEFAULT = "api.mae.com.ar"
TIMEOUT_S = 8.0


def _contexto() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001 — sin certifi: los certificados del sistema
        return ssl.create_default_context()


def _solo_tls12(ctx: ssl.SSLContext) -> None:
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2


def _curva_clasica(ctx: ssl.SSLContext) -> None:
    ctx.set_ecdh_curve("prime256v1")         # saludo chico: una sola clave, sin las post-cuánticas


def _sin_verificar(ctx: ssl.SSLContext) -> None:
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE


# (clave, descripción, ajuste del contexto, ¿manda el nombre del sitio (SNI)?)
VARIANTES: List[Tuple[str, str, Optional[Callable[[ssl.SSLContext], None]], bool]] = [
    ("defecto", "como lo hace la app", None, True),
    ("tls12", "sólo TLS 1.2", _solo_tls12, True),
    ("clasica", "saludo corto (una curva clásica)", _curva_clasica, True),
    ("sin_sni", "sin mandar el nombre del sitio (no valida el certificado)", _sin_verificar, False),
]


def resolver(host: str, puerto: int = 443) -> List[str]:
    infos = socket.getaddrinfo(host, puerto, type=socket.SOCK_STREAM)
    return sorted({i[4][0] for i in infos})


def saludar(host: str, ajuste: Optional[Callable[[ssl.SSLContext], None]] = None, sni: bool = True,
            timeout: float = TIMEOUT_S, puerto: int = 443) -> Tuple[bool, str]:
    """Un saludo TLS → (anduvo, detalle). Nunca tira."""
    try:
        ctx = _contexto()
        if ajuste is not None:
            ajuste(ctx)
        with socket.create_connection((host, puerto), timeout=timeout) as crudo:
            with ctx.wrap_socket(crudo, server_hostname=host if sni else None) as s:
                cert = s.getpeercert() or {}
                sujeto = dict(x[0] for x in cert.get("subject", ())).get("commonName", "")
                return True, f"{s.version()} · {s.cipher()[0]}" + (f" · certificado de {sujeto}" if sujeto else "")
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:160]}"


def conclusion(res: dict) -> str:
    """Lectura de los resultados (`res[clave] = (anduvo, detalle)`)."""
    ok = {k for k, (anda, _) in res.items() if anda}
    if "defecto" in ok:
        return ("El saludo normal ANDA desde esta PC: si la app sigue sin datos de MAE, el problema ya no es "
                "la conexión (mirar la clave MAE_API_KEY y /salud).")
    if "tls12" in ok or "clasica" in ok:
        cual = "sólo TLS 1.2" if "tls12" in ok else "un saludo corto"
        return (f"El servidor contesta con {cual} y rechaza el saludo normal de este Python: es un problema de "
                "compatibilidad entre este Python / OpenSSL y el balanceador del otro lado. Se arregla en la "
                "app (pasar este resultado).")
    if "sin_sni" in ok:
        return ("El servidor contesta sólo si NO se le manda el nombre del sitio: del otro lado ya no atienden "
                "ese nombre (cambió el host o lo configuraron mal). Es de ellos: avisarles o pedir la dirección nueva.")
    return ("Ninguna variante anda: el servidor no atiende desde esta red (caído, host dado de baja, o la red "
            "de la PC lo corta). Probar desde otra red (el celular como módem); si ahí anda, es la red de la "
            "oficina; si tampoco, es del lado del servidor.")


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    host, _, p = (args[0] if args else HOST_DEFAULT).strip().partition(":")
    puerto = int(p) if p.isdigit() else 443
    print(f"[tls] Python {sys.version.split()[0]} · {ssl.OPENSSL_VERSION}")
    try:
        ips = resolver(host, puerto)
    except OSError as exc:
        print(f"[tls] {host}: el nombre no resuelve ({exc}). Sin red, o el DNS de esta PC no lo conoce.")
        return 2
    print(f"[tls] {host} → {', '.join(ips)}")
    res = {}
    for clave, desc, ajuste, sni in VARIANTES:
        res[clave] = saludar(host, ajuste, sni, puerto=puerto)
        anda, det = res[clave]
        print(f"[tls]   {'ok   ' if anda else 'FALLA'}  {desc}: {det}")
    print(f"[tls] {conclusion(res)}")
    return 0 if res["defecto"][0] else 1


if __name__ == "__main__":
    raise SystemExit(main())

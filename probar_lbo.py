# probar_lbo.py — prueba aislada del login + REST del broker. No escribe nada.
import getpass, os
from urllib.parse import urljoin
import requests

HOST = "https://api.lbo.xoms.com.ar/"
# HOST = "https://api.latinsecurities.matrizoms.com.ar/"   # para comparar
SIMBOLO = "MERV - XMEV - AL30 - 24hs"

user = os.getenv("OMS_USER") or input("Usuario: ")
pwd = os.getenv("OMS_PASS") or getpass.getpass("Clave (no se muestra): ")
s = requests.Session()

# 1) Login SIN seguir el redirect, para ver a dónde manda el broker
r = s.post(HOST + "j_spring_security_check",
           data={"j_username": user, "j_password": pwd},
           allow_redirects=False, timeout=15)
loc = r.headers.get("Location", "")
print(f"1) LOGIN  HTTP {r.status_code}  Location: {loc or '-'}  cookies: {[c.name for c in s.cookies]}")
if r.status_code == 429:
    raise SystemExit("   -> límite de pedidos (429): esperar unos minutos, NO es la clave")
if r.status_code not in (301, 302, 303) or any(k in loc.lower() for k in ("login", "error")):
    raise SystemExit(f"   -> LOGIN RECHAZADO en {HOST}. Cuerpo: {r.text[:200]!r}")
s.get(urljoin(r.url, loc), timeout=15)   # completar el redirect, como hace la app
print("   -> login OK")

def probar(n, path, **params):
    r = s.get(HOST + path, params=params, timeout=30)
    ct = r.headers.get("content-type", "")
    print(f"{n}) {path}  HTTP {r.status_code}  {ct!r}  {len(r.content)} bytes  URL final: {r.url}")
    if "json" not in ct:
        print("   NO ES JSON:", repr(r.text[:300]))
        return None
    d = r.json()
    print("   status:", d.get("status"), "| claves:", list(d)[:6])
    return d

d = probar(2, "rest/instruments/details")
if d and "instruments" in d:
    print("   instrumentos:", len(d["instruments"]))

d = probar(3, "rest/marketdata/get", marketId="ROFX", symbol=SIMBOLO, entries="LA,CL,BI,OF", depth=1)
if d:
    print("  ", str(d.get("marketData"))[:300])
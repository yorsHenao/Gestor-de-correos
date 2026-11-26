import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for ruta in (str(ROOT), str(ROOT / "scripts")):
    if ruta not in sys.path:
        sys.path.insert(0, ruta)

from autenticar import autenticar, servicio_google

if __name__ == "__main__":
    creds = autenticar()
    servicio = servicio_google("gmail", "v1", creds)
    etiquetas = servicio.users().labels().list(userId="me").execute()
    buscar = ("eliminar", "deuda", "rt")
    print("Etiquetas del buzón (nombre → id):\n")
    for e in sorted(etiquetas["labels"], key=lambda x: x["name"].lower()):
        nombre = e["name"]
        print(f"  {nombre} → {e['id']}")
        if all(fragmento in nombre.lower() for fragmento in buscar):
            print(
                f"    ↳ Copiar en .env: GMAIL_LABEL_ELIMINAR_DEUDA_RTS={e['id']}"
            )
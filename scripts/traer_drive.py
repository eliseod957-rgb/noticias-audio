"""Trae de Google Drive el texto de noticias del día y lo guarda en textos/.

La rutina de noticias deja cada mañana un documento "Noticias AAAA-MM-DD" en la
carpeta de Drive "Noticias para el podcast". La carpeta se comparte con
"cualquier persona con el enlace puede ver", así que esto la lee sin claves:
lista la carpeta con la vista embebida pública de Drive y baja cada documento
exportado como texto.

Solo crea archivos nuevos: si textos/AAAA-MM-DD.txt ya existe, no lo toca.
Escribe "nuevos=N" en GITHUB_OUTPUT.
"""

import datetime as dt
import html
import os
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

CARPETA = os.environ.get("CARPETA_DRIVE", "").strip() or "1DKB4N9F1kIcvZIjfPetpqjQZ338jtDfE"
DIAS_ATRAS = int(os.environ.get("DIAS_ATRAS", "2"))
TEXTOS = Path(__file__).resolve().parent.parent / "textos"
AGENTE = {"User-Agent": "Mozilla/5.0 (podcast de noticias)"}


def salida(nuevos):
    destino = os.environ.get("GITHUB_OUTPUT")
    if destino:
        with open(destino, "a", encoding="utf-8") as f:
            f.write(f"nuevos={nuevos}\n")
    print(f"Textos nuevos: {nuevos}")


def listar():
    url = f"https://drive.google.com/embeddedfolderview?id={CARPETA}"
    r = requests.get(url, headers=AGENTE, timeout=30)
    if r.status_code != 200:
        print(f"::warning::No pude leer la carpeta de Drive (HTTP {r.status_code}). "
              "¿Está compartida con cualquiera que tenga el enlace?")
        return {}
    docs = {}
    entradas = re.findall(
        r'<a href="https://docs\.google\.com/document/d/([A-Za-z0-9_-]+)[^"]*"[^>]*>.*?'
        r'<div class="flip-entry-title">(.*?)</div>', r.text, flags=re.S)
    for doc_id, titulo in entradas:
        titulo = html.unescape(titulo).strip()
        m = re.fullmatch(r"Noticias (\d{4}-\d{2}-\d{2})", titulo)
        if m:
            docs.setdefault(m.group(1), doc_id)
    print(f"Documentos de noticias en la carpeta: {sorted(docs)}")
    return docs


def bajar(doc_id):
    url = f"https://docs.google.com/document/d/{doc_id}/export?format=txt"
    r = requests.get(url, headers=AGENTE, timeout=60)
    r.raise_for_status()
    texto = r.content.decode("utf-8-sig").replace("\r\n", "\n").strip()
    if "<html" in texto[:500].lower():
        raise RuntimeError("Drive devolvió una página en vez del texto")
    return texto + "\n"


def main():
    if not CARPETA:
        print("Sin CARPETA_DRIVE, no hay nada que traer.")
        salida(0)
        return
    hoy = dt.datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).date()
    fechas = [(hoy - dt.timedelta(days=d)).isoformat() for d in range(DIAS_ATRAS + 1)]
    faltan = [f for f in fechas if not (TEXTOS / f"{f}.txt").exists()]
    docs = listar()
    if not faltan:
        print("Los textos de los últimos días ya están en el repositorio.")
        salida(0)
        return
    nuevos = 0
    for fecha in faltan:
        if fecha not in docs:
            continue
        try:
            texto = bajar(docs[fecha])
        except Exception as e:  # noqa: BLE001
            print(f"::warning::No pude bajar Noticias {fecha}: {e}")
            continue
        if len(texto) < 500:
            print(f"::warning::Noticias {fecha} está casi vacío, lo salteo.")
            continue
        TEXTOS.mkdir(exist_ok=True)
        (TEXTOS / f"{fecha}.txt").write_text(texto, encoding="utf-8")
        print(f"Guardado textos/{fecha}.txt ({len(texto)} caracteres)")
        nuevos += 1
    salida(nuevos)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"::warning::Falló la lectura de Drive: {e}")
        salida(0)
    sys.exit(0)

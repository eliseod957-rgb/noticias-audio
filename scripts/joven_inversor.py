"""Lo último que publicó Joven Inversor (Agustín Natoli) en YouTube.

Corre en GitHub Actions antes de la rutina de noticias. Lee el feed público del
canal (títulos, fechas y descripciones de los videos) y, si hay clave de Gemini,
le pide a Gemini un resumen de lo que dice en cada video nuevo. Deja todo en
fuentes/joven-inversor.md, que la rutina de las 5:47 lee para sumarlo al resumen.

Nunca hace fallar el flujo: si algo no anda, deja escrito qué pasó.
"""

import datetime as dt
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

CANAL = os.environ.get("CANAL_JOVEN_INVERSOR", "UCnOWLhk15P-gUV7RdehAI2Q")
FEED = f"https://www.youtube.com/feeds/videos.xml?channel_id={CANAL}"
HORAS_ATRAS = int(os.environ.get("HORAS_ATRAS", "36"))
MAX_VIDEOS = int(os.environ.get("MAX_VIDEOS", "4"))
CLAVE = os.environ.get("GEMINI_API_KEY", "").strip()
BASE = "https://generativelanguage.googleapis.com/v1beta"
PREFERIDOS = ["gemini-3-flash-preview", "gemini-3.1-flash-lite-preview",
              "gemini-2.5-flash", "gemini-2.5-flash-lite"]
SALIDA = Path(__file__).resolve().parent.parent / "fuentes" / "joven-inversor.md"
ZONA = dt.timezone(dt.timedelta(hours=-3))
NS = {"a": "http://www.w3.org/2005/Atom", "m": "http://search.yahoo.com/mrss/",
      "yt": "http://www.youtube.com/xml/schemas/2015"}
PEDIDO = (
    "Este es un video del youtuber argentino Joven Inversor (Agustín Natoli). "
    "Resumí en castellano rioplatense, en 4 a 8 viñetas cortas, qué dice: qué noticias "
    "o datos menciona, qué opina y qué hace o recomienda mirar (activos, bonos, dólar, "
    "acciones, cripto, tasas). Poné cifras y nombres tal como los dice. Si algo es "
    "opinión suya, decilo como opinión. No agregues nada que no esté en el video.")


def log(*a):
    print(*a, flush=True)


def videos():
    r = requests.get(FEED, timeout=30, headers={"User-Agent": "noticias-audio/1.0"})
    r.raise_for_status()
    raiz = ET.fromstring(r.content)
    lista = []
    for e in raiz.findall("a:entry", NS):
        lista.append({
            "id": e.findtext("yt:videoId", "", NS),
            "titulo": e.findtext("a:title", "", NS).strip(),
            "fecha": dt.datetime.fromisoformat(e.findtext("a:published", "", NS)),
            "descripcion": (e.findtext("m:group/m:description", "", NS) or "").strip(),
            "corto": "/shorts/" in (e.find("a:link", NS).get("href", "")
                                    if e.find("a:link", NS) is not None else ""),
        })
    return lista


def modelos(s):
    r = s.get(f"{BASE}/models", params={"pageSize": 200}, timeout=30)
    r.raise_for_status()
    nombres = [m["name"].split("/", 1)[1] for m in r.json().get("models", [])
               if "generateContent" in m.get("supportedGenerationMethods", [])
               and "flash" in m["name"]
               and not re.search(r"tts|image|live|audio|embed|thinking", m["name"])]
    return [p for p in PREFERIDOS if p in nombres] + [n for n in nombres if n not in PREFERIDOS]


def resumir(s, lista_modelos, video_id):
    cuerpo = {
        "contents": [{"parts": [
            {"file_data": {"file_uri": f"https://www.youtube.com/watch?v={video_id}"}},
            {"text": PEDIDO}]}],
        "generationConfig": {"mediaResolution": "MEDIA_RESOLUTION_LOW", "temperature": 0.2},
    }
    ultimo = ""
    for modelo in lista_modelos[:3]:
        for intento in range(2):
            r = s.post(f"{BASE}/models/{modelo}:generateContent", json=cuerpo, timeout=300)
            if r.status_code == 429 and intento == 0:
                time.sleep(60)
                continue
            break
        if r.ok:
            partes = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
            texto = "\n".join(p.get("text", "") for p in partes).strip()
            if texto:
                log(f"  resumen hecho con {modelo}")
                return texto
            ultimo = f"{modelo}: respuesta vacía"
        else:
            ultimo = f"{modelo}: HTTP {r.status_code} {r.text[:200]}"
        log(f"  ::warning::{ultimo}")
    raise RuntimeError(ultimo)


def main():
    ahora = dt.datetime.now(ZONA)
    lineas = [f"# Joven Inversor: lo último que publicó",
              f"Actualizado: {ahora:%Y-%m-%d %H:%M} (hora de Argentina)",
              f"Canal de YouTube: Joven Inversor (Agustín Natoli)", ""]
    try:
        todos = videos()
    except Exception as e:
        log(f"::warning::No pude leer el feed del canal: {e}")
        lineas.append(f"No se pudo leer el canal esta mañana ({type(e).__name__}).")
        SALIDA.write_text("\n".join(lineas) + "\n", encoding="utf-8")
        return
    log(f"Videos en el feed: {len(todos)}")
    nuevos = [v for v in todos if ahora - v["fecha"] <= dt.timedelta(hours=HORAS_ATRAS)]
    # Primero los videos largos; los cortos suelen ser recortes de esos.
    nuevos = sorted(nuevos, key=lambda v: v["corto"])[:MAX_VIDEOS]
    if not nuevos:
        lineas.append(f"No publicó videos nuevos en las últimas {HORAS_ATRAS} horas.")
        ultimo = todos[0] if todos else None
        if ultimo:
            lineas.append(f"El último fue \"{ultimo['titulo']}\", del "
                          f"{ultimo['fecha'].astimezone(ZONA):%d/%m}.")
    if SALIDA.exists() and nuevos:
        previo = SALIDA.read_text(encoding="utf-8")
        m = re.search(r"Actualizado: (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", previo)
        if m:
            hecho = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=ZONA)
            if ahora - hecho < dt.timedelta(hours=3) and all(
                    f"## {v['titulo']}" in previo for v in nuevos):
                log("Ya estaba al día, no lo vuelvo a resumir")
                return
    s = requests.Session()
    s.headers["x-goog-api-key"] = CLAVE
    lista_modelos = []
    if CLAVE and nuevos:
        try:
            lista_modelos = modelos(s)
            log(f"Modelos para resumir: {lista_modelos[:4]}")
        except Exception as e:
            log(f"::warning::No pude listar los modelos de Gemini: {e}")
    for i, v in enumerate(nuevos):
        log(f"Video {v['id']}: {v['titulo']}")
        tipo = "video corto" if v["corto"] else "video"
        lineas += [f"## {v['titulo']}",
                   f"Publicado: {v['fecha'].astimezone(ZONA):%d/%m %H:%M} ({tipo})", ""]
        if lista_modelos:
            if i:
                time.sleep(20)
            try:
                lineas += ["Lo que dice (resumen del video hecho por Gemini):",
                           resumir(s, lista_modelos, v["id"]), ""]
            except Exception as e:
                log(f"::warning::No pude resumir {v['id']}: {e}")
                lineas += ["(No se pudo resumir el video; queda la descripción.)", ""]
        if v["descripcion"]:
            lineas += ["Descripción del video:", v["descripcion"][:1500], ""]
    SALIDA.parent.mkdir(exist_ok=True)
    SALIDA.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    log(f"Escrito {SALIDA.name} con {len(nuevos)} videos")


if __name__ == "__main__":
    main()

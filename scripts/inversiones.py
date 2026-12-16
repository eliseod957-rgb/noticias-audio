"""Podcast aparte "Inversiones con mi analista": los guiones del analista de inversiones.

- Toma los guiones de guiones/ (.md o .txt). El primer renglón trae número, título y
  fecha: "PODCAST 31 DE 35: TÍTULO (lunes 21/12/2026, 5 a 8 minutos)".
- Cada episodio se publica el día que dice su encabezado (si no trae fecha, la del
  nombre del archivo AAAA-MM-DD-...). Antes de ese día no aparece.
- Dos voces (A y B) con Gemini si hay clave; si no, con las voces de edge-tts.
- No borra nunca un episodio: el feed conserva todos.

Arma _site/inversiones/ (feed.xml, index.html, audio/) después de generar.py.
Con --pendientes solo cuenta los episodios que ya tocan y no tienen audio, y lo
escribe como "pendientes=N" en GITHUB_OUTPUT.
"""

import datetime as dt
import email.utils
import hashlib
import html
import os
import re
import shutil
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gemini_tts  # noqa: E402
import generar as g  # noqa: E402

TITULO = "Inversiones con mi analista"
DESCRIPCION = ("Guiones del analista de inversiones, a dos voces: educación financiera para "
               "Argentina, un episodio por día hábil. No es asesoramiento ni recomendación.")
CARPETA = "inversiones"
PREFIJO = "inversiones-"
INDICACION = (
    "Leé en voz alta esta charla de un podcast de educación financiera de Argentina, con "
    "acento rioplatense, tono cálido, claro y tranquilo, como dos amigos que explican algo "
    "a alguien que recién empieza. A es un hombre y B es una mujer. No leas las letras A y B.\n\n")

FECHA_CABECERA = re.compile(r"\((?:[^)\d]*?)(\d{1,2})/(\d{1,2})(?:/(\d{4}))?")


def log(*a):
    print(*a, flush=True)


def fecha_del_guion(texto: str, nombre: str, hoy: dt.date):
    primera = next((l for l in texto.splitlines() if l.strip()), "")
    m_nombre = re.match(r"(\d{4}-\d{2}-\d{2})", nombre)
    del_nombre = dt.date.fromisoformat(m_nombre.group(1)) if m_nombre else None
    m = FECHA_CABECERA.search(primera)
    if m:
        dia, mes = int(m.group(1)), int(m.group(2))
        anio = int(m.group(3)) if m.group(3) else (del_nombre or hoy).year
        try:
            fecha = dt.date(anio, mes, dia)
        except ValueError:
            fecha = None
        if fecha and not m.group(3) and not del_nombre and (hoy - fecha).days > 180:
            fecha = fecha.replace(year=fecha.year + 1)   # diciembre -> enero
        if fecha:
            return fecha
    return del_nombre


def leer_todos(hoy: dt.date):
    """[(fecha, numero, titulo, segmentos, tag, archivo)] de todos los guiones."""
    lista = []
    if not g.GUIONES.exists():
        return lista
    for archivo in sorted(g.GUIONES.iterdir()):
        if archivo.suffix.lower() not in (".md", ".txt"):
            continue
        texto = archivo.read_text(encoding="utf-8")
        fecha = fecha_del_guion(texto, archivo.stem, hoy)
        if not fecha:
            log(f"{archivo.name}: no encontré la fecha, lo salteo")
            continue
        numero, titulo, segmentos = g.leer_guion(texto)
        if len(segmentos) < 3:
            log(f"{archivo.name}: no encontré diálogo, lo salteo")
            continue
        tag = f"{PREFIJO}{numero:03d}" if numero else f"{PREFIJO}{archivo.stem}"
        lista.append((fecha, numero, titulo, segmentos, tag, archivo))
    return lista


def releases():
    todas, pagina = [], 1
    while True:
        r = g.S.get(f"{g.API}/releases", params={"per_page": 100, "page": pagina})
        r.raise_for_status()
        lote = r.json()
        todas += lote
        if len(lote) < 100:
            return {x["tag_name"]: x for x in todas if x["tag_name"].startswith(PREFIJO)}
        pagina += 1


def huella_de(segmentos) -> str:
    marca = "|gemini-inv-1" if gemini_tts.disponible() else ""
    return hashlib.sha256((repr(segmentos) + marca).encode()).hexdigest()


def charla(segmentos, destino: Path):
    gemini_tts.INDICACION = INDICACION
    g.charla_con_gemini(segmentos, destino)


def armar_feed(base, episodios):
    ahora = email.utils.format_datetime(dt.datetime.now(g.ZONA))
    items = []
    for ep in episodios:
        numero = f"\n      <itunes:episode>{ep['numero']}</itunes:episode>" if ep["numero"] else ""
        items.append(f"""    <item>
      <title>{escape(ep['titulo'])}</title>
      <description>{escape(ep['resumen'])}</description>
      <itunes:summary>{escape(ep['resumen'])}</itunes:summary>
      <enclosure url="{escape(ep['url'])}" length="{ep['bytes']}" type="audio/mpeg"/>
      <guid isPermaLink="false">{escape(ep['guid'])}</guid>
      <pubDate>{email.utils.format_datetime(ep['pub'])}</pubDate>
      <itunes:duration>{ep['duracion']}</itunes:duration>{numero}
      <itunes:explicit>false</itunes:explicit>
      <itunes:episodeType>full</itunes:episodeType>
    </item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{escape(TITULO)}</title>
    <link>{escape(base)}</link>
    <atom:link href="{escape(base)}feed.xml" rel="self" type="application/rss+xml"/>
    <language>es-AR</language>
    <description>{escape(DESCRIPCION)}</description>
    <itunes:summary>{escape(DESCRIPCION)}</itunes:summary>
    <itunes:author>Claude</itunes:author>
    <itunes:image href="{escape(base)}portada.png"/>
    <image><url>{escape(base)}portada.png</url><title>{escape(TITULO)}</title><link>{escape(base)}</link></image>
    <itunes:category text="Business"><itunes:category text="Investing"/></itunes:category>
    <itunes:explicit>false</itunes:explicit>
    <itunes:type>episodic</itunes:type>
    <itunes:block>Yes</itunes:block>
    <lastBuildDate>{ahora}</lastBuildDate>
{chr(10).join(items)}
  </channel>
</rss>
"""


def armar_index(base, episodios):
    filas = "\n".join(
        f'<li><a href="audio/{e["archivo"]}">{html.escape(e["titulo"])}</a> ({e["duracion"]})</li>'
        for e in episodios)
    return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{html.escape(TITULO)}</title></head>
<body style="font-family:system-ui;max-width:40rem;margin:2rem auto;padding:0 1rem">
<h1>{html.escape(TITULO)}</h1>
<p>Para escucharlo en Podcasts: <code>{html.escape(base)}feed.xml</code></p>
<ul>
{filas}
</ul></body></html>
"""


def salida(nombre, valor):
    destino = os.environ.get("GITHUB_OUTPUT")
    if destino:
        with open(destino, "a", encoding="utf-8") as f:
            f.write(f"{nombre}={valor}\n")
    log(f"{nombre}={valor}")


def pendientes(hoy):
    existentes = releases()
    faltan = 0
    for fecha, _, _, segmentos, tag, archivo in leer_todos(hoy):
        if fecha > hoy:
            continue
        previa = existentes.get(tag)
        if not previa or huella_de(segmentos) not in (previa.get("body") or ""):
            log(f"Falta el audio de {archivo.name}")
            faltan += 1
    salida("pendientes", faltan)


def main(hoy):
    base = g.BASE_URL + CARPETA + "/"
    sitio = g.SITIO / CARPETA
    if sitio.exists():
        shutil.rmtree(sitio)
    (sitio / "audio").mkdir(parents=True)
    portada = g.RAIZ / CARPETA / "portada.png"
    if portada.exists():
        shutil.copy(portada, sitio / "portada.png")

    existentes = releases()
    episodios, errores, proximos = [], [], []
    for fecha, numero, titulo, segmentos, tag, archivo in leer_todos(hoy):
        if fecha > hoy:
            proximos.append(f"{numero or archivo.stem} ({fecha})")
            continue
        huella = huella_de(segmentos)
        mp3 = sitio / "audio" / f"{tag}-{huella[:8]}.mp3"
        if not g.audio_de(tag, mp3, huella, segmentos, existentes, charla):
            errores.append(archivo.name)
            continue
        etiqueta = f"{numero}. {titulo}" if numero else titulo
        resumen = next((t for _, t in segmentos[1:] if len(t) > 60), titulo)
        pub = dt.datetime.combine(fecha, dt.time(6, 0), g.ZONA) + dt.timedelta(minutes=numero or 0)
        ep = g.episodio(mp3, etiqueta, resumen, f"{tag}-{huella[:8]}", pub)
        ep["numero"] = numero
        ep["url"] = f"{base}audio/{mp3.name}"   # episodio() arma la dirección del feed de noticias
        episodios.append(ep)
    episodios.sort(key=lambda e: e["pub"], reverse=True)

    (sitio / "feed.xml").write_text(armar_feed(base, episodios), encoding="utf-8")
    (sitio / "index.html").write_text(armar_index(base, episodios), encoding="utf-8")
    log(f"Inversiones: {len(episodios)} episodios publicados; próximos: {', '.join(proximos) or 'ninguno'}")
    if errores:
        log(f"::error::No se pudo generar el audio de: {', '.join(errores)}")


if __name__ == "__main__":
    g.REPO = os.environ["GITHUB_REPOSITORY"]
    g.API = f"https://api.github.com/repos/{g.REPO}"
    dueno, nombre = g.REPO.split("/")
    g.BASE_URL = os.environ.get("BASE_URL", f"https://{dueno.lower()}.github.io/{nombre}/")
    g.S = requests.Session()
    g.S.headers.update({
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    hoy = dt.datetime.now(g.ZONA).date()
    if "--pendientes" in sys.argv:
        try:
            pendientes(hoy)
        except Exception as e:  # noqa: BLE001
            log(f"::warning::No pude revisar los episodios de inversiones: {e}")
            salida("pendientes", 0)
    else:
        main(hoy)

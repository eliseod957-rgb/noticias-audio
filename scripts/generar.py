"""Convierte los resúmenes de textos/AAAA-MM-DD.txt en MP3 y arma el feed del podcast.

Corre dentro de GitHub Actions. Los MP3 se guardan como borradores de release
(no ocupan lugar en el repositorio ni mandan avisos), y en cada corrida se
bajan los de los últimos días para publicarlos en GitHub Pages junto al feed.
"""

import asyncio
import datetime as dt
import email.utils
import hashlib
import html
import os
import re
import shutil
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape

import edge_tts
import requests
from mutagen.mp3 import MP3

VOZ = os.environ.get("VOZ", "es-AR-ElenaNeural")
VELOCIDAD = os.environ.get("VELOCIDAD", "+0%")
DIAS_A_CONSERVAR = int(os.environ.get("DIAS_A_CONSERVAR", "14"))
TITULO = "Noticias de la mañana"
DESCRIPCION = "Resumen diario de noticias: Azul, el país, el mundo, economía y lo que te interesa."
AUTOR = "Claude"
ZONA = dt.timezone(dt.timedelta(hours=-3))  # Argentina

RAIZ = Path(__file__).resolve().parent.parent
TEXTOS = RAIZ / "textos"
SITIO = RAIZ / "_site"
REPO = os.environ["GITHUB_REPOSITORY"]
TOKEN = os.environ["GH_TOKEN"]
API = f"https://api.github.com/repos/{REPO}"
DUENO, NOMBRE = REPO.split("/")
BASE_URL = os.environ.get("BASE_URL", f"https://{DUENO.lower()}.github.io/{NOMBRE}/")

S = requests.Session()
S.headers.update({
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
})

DIAS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def log(*a):
    print(*a, flush=True)


# ---------- texto ----------

def limpiar(texto: str) -> str:
    """Saca marcas de formato y links para que la voz no los lea."""
    lineas = []
    for linea in texto.replace("\r\n", "\n").split("\n"):
        l = linea.strip()
        if re.match(r"^fuentes\s*:", l, re.I):
            break  # todo lo que sigue son links
        l = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", l)  # [texto](link)
        l = re.sub(r"https?://\S+", "", l)
        l = re.sub(r"[*_#>`]+", "", l)
        l = re.sub(r"^[-•]\s+", "", l)
        l = l.strip()
        # Un título suelto ("Azul", "Mundo") lleva punto para que haga pausa.
        if l and len(l) < 40 and l[-1] not in ".:;!?…,":
            l += "."
        lineas.append(l)
    texto = "\n".join(lineas)
    return re.sub(r"\n{3,}", "\n\n", texto).strip()


def trozos(texto: str, maximo: int = 2500):
    """Parte el texto en párrafos agrupados de hasta `maximo` caracteres."""
    actual = ""
    for parrafo in [p.strip() for p in texto.split("\n\n") if p.strip()]:
        while len(parrafo) > maximo:  # párrafo enorme: cortar en una oración
            corte = parrafo.rfind(". ", 0, maximo)
            corte = corte + 1 if corte > 0 else maximo
            if actual:
                yield actual
                actual = ""
            yield parrafo[:corte].strip()
            parrafo = parrafo[corte:].strip()
        if actual and len(actual) + len(parrafo) + 2 > maximo:
            yield actual
            actual = parrafo
        else:
            actual = f"{actual}\n\n{parrafo}" if actual else parrafo
    if actual:
        yield actual


async def _sintetizar(texto: str) -> bytes:
    audio = bytearray()
    com = edge_tts.Communicate(texto, VOZ, rate=VELOCIDAD, receive_timeout=120)
    async for parte in com.stream():
        if parte["type"] == "audio":
            audio.extend(parte["data"])
    if not audio:
        raise RuntimeError("edge-tts no devolvió audio")
    return bytes(audio)


def a_mp3(texto: str, destino: Path):
    partes = list(trozos(texto))
    log(f"  {len(texto)} caracteres en {len(partes)} partes")
    with open(destino, "wb") as f:
        for i, parte in enumerate(partes, 1):
            for intento in range(1, 5):
                try:
                    f.write(asyncio.run(_sintetizar(parte)))
                    break
                except Exception as e:  # noqa: BLE001
                    log(f"  parte {i}: intento {intento} falló: {e!r}")
                    if intento == 4:
                        raise
                    time.sleep(5 * intento)
            log(f"  parte {i}/{len(partes)} lista")


# ---------- releases (guardan los MP3) ----------

def releases():
    todas, pagina = [], 1
    while True:
        r = S.get(f"{API}/releases", params={"per_page": 100, "page": pagina})
        r.raise_for_status()
        lote = r.json()
        todas += lote
        if len(lote) < 100:
            return {x["tag_name"]: x for x in todas if x["tag_name"].startswith("audio-")}
        pagina += 1


def subir(fecha: str, mp3: Path, huella: str, previa):
    if previa:
        S.delete(f"{API}/releases/{previa['id']}").raise_for_status()
    r = S.post(f"{API}/releases", json={
        "tag_name": f"audio-{fecha}",
        "name": f"Audio {fecha}",
        "body": f"texto-sha256: {huella}",
        "draft": True,
    })
    r.raise_for_status()
    rid = r.json()["id"]
    with open(mp3, "rb") as f:
        r = S.post(
            f"https://uploads.github.com/repos/{REPO}/releases/{rid}/assets",
            params={"name": mp3.name},
            headers={"Content-Type": "audio/mpeg"},
            data=f,
        )
    r.raise_for_status()


def bajar(release, destino: Path) -> bool:
    for asset in release.get("assets", []):
        if asset["name"] == destino.name:
            r = S.get(asset["url"], headers={"Accept": "application/octet-stream"}, stream=True)
            r.raise_for_status()
            with open(destino, "wb") as f:
                for b in r.iter_content(1 << 16):
                    f.write(b)
            return True
    return False


# ---------- feed ----------

def titulo_del_dia(d: dt.date) -> str:
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]}"


def duracion(seg: float) -> str:
    seg = int(round(seg))
    return f"{seg // 3600:d}:{seg % 3600 // 60:02d}:{seg % 60:02d}"


def armar_feed(episodios):
    ahora = email.utils.format_datetime(dt.datetime.now(ZONA))
    items = []
    for ep in episodios:
        items.append(f"""    <item>
      <title>{escape(ep['titulo'])}</title>
      <description>{escape(ep['resumen'])}</description>
      <itunes:summary>{escape(ep['resumen'])}</itunes:summary>
      <enclosure url="{escape(ep['url'])}" length="{ep['bytes']}" type="audio/mpeg"/>
      <guid isPermaLink="false">noticias-{ep['fecha']}-{ep['huella'][:8]}</guid>
      <pubDate>{ep['pub']}</pubDate>
      <itunes:duration>{ep['duracion']}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>
      <itunes:episodeType>full</itunes:episodeType>
    </item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{escape(TITULO)}</title>
    <link>{escape(BASE_URL)}</link>
    <atom:link href="{escape(BASE_URL)}feed.xml" rel="self" type="application/rss+xml"/>
    <language>es-AR</language>
    <description>{escape(DESCRIPCION)}</description>
    <itunes:summary>{escape(DESCRIPCION)}</itunes:summary>
    <itunes:author>{escape(AUTOR)}</itunes:author>
    <itunes:image href="{escape(BASE_URL)}portada.png"/>
    <image><url>{escape(BASE_URL)}portada.png</url><title>{escape(TITULO)}</title><link>{escape(BASE_URL)}</link></image>
    <itunes:category text="News"><itunes:category text="Daily News"/></itunes:category>
    <itunes:explicit>false</itunes:explicit>
    <itunes:type>episodic</itunes:type>
    <itunes:block>Yes</itunes:block>
    <lastBuildDate>{ahora}</lastBuildDate>
{chr(10).join(items)}
  </channel>
</rss>
"""


def armar_index(episodios):
    filas = "\n".join(
        f'<li><a href="audio/{e["fecha"]}.mp3">{html.escape(e["titulo"])}</a> ({e["duracion"]})</li>'
        for e in episodios
    )
    return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{html.escape(TITULO)}</title></head>
<body style="font-family:system-ui;max-width:40rem;margin:2rem auto;padding:0 1rem">
<h1>{html.escape(TITULO)}</h1>
<p>Para escucharlo en Podcasts: <code>{html.escape(BASE_URL)}feed.xml</code></p>
<ul>
{filas}
</ul></body></html>
"""


# ---------- principal ----------

def main():
    hoy = dt.datetime.now(ZONA).date()
    limite = hoy - dt.timedelta(days=DIAS_A_CONSERVAR - 1)
    existentes = releases()
    log(f"Releases de audio existentes: {sorted(existentes)}")

    if SITIO.exists():
        shutil.rmtree(SITIO)
    (SITIO / "audio").mkdir(parents=True)
    portada = RAIZ / "portada.png"
    if portada.exists():
        shutil.copy(portada, SITIO / "portada.png")

    episodios, errores = [], []
    for archivo in sorted(TEXTOS.glob("*.txt"), reverse=True):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", archivo.stem):
            continue
        fecha = archivo.stem
        dia = dt.date.fromisoformat(fecha)
        if dia < limite:
            continue
        texto = limpiar(archivo.read_text(encoding="utf-8"))
        if not texto:
            log(f"{fecha}: texto vacío, lo salteo")
            continue
        huella = hashlib.sha256(texto.encode()).hexdigest()
        mp3 = SITIO / "audio" / f"{fecha}.mp3"
        previa = existentes.get(f"audio-{fecha}")
        if previa and huella in (previa.get("body") or "") and bajar(previa, mp3):
            log(f"{fecha}: audio ya hecho, lo reutilizo")
        else:
            log(f"{fecha}: generando audio con {VOZ}")
            try:
                a_mp3(texto, mp3)
            except Exception as e:  # noqa: BLE001
                log(f"{fecha}: ERROR al generar el audio: {e!r}")
                errores.append(fecha)
                mp3.unlink(missing_ok=True)
                continue
            subir(fecha, mp3, huella, previa)
            log(f"{fecha}: audio guardado ({mp3.stat().st_size} bytes)")

        primer = next((p for p in texto.split("\n\n") if len(p) > 60), texto)
        episodios.append({
            "fecha": fecha,
            "titulo": titulo_del_dia(dia),
            "resumen": primer[:400],
            "url": f"{BASE_URL}audio/{fecha}.mp3",
            "bytes": mp3.stat().st_size,
            "duracion": duracion(MP3(mp3).info.length),
            "pub": email.utils.format_datetime(dt.datetime.combine(dia, dt.time(6, 0), ZONA)),
            "huella": huella,
        })

    # Borrar audios de más de DIAS_A_CONSERVAR días.
    for tag, rel in existentes.items():
        try:
            dia = dt.date.fromisoformat(tag.removeprefix("audio-"))
        except ValueError:
            continue
        if dia < limite:
            S.delete(f"{API}/releases/{rel['id']}").raise_for_status()
            log(f"Borrado el audio viejo {tag}")

    (SITIO / "feed.xml").write_text(armar_feed(episodios), encoding="utf-8")
    (SITIO / "index.html").write_text(armar_index(episodios), encoding="utf-8")
    (SITIO / ".nojekyll").write_text("")
    log(f"Feed con {len(episodios)} episodios")
    if errores:
        log(f"::error::No se pudo generar el audio de: {', '.join(errores)}")
        if not episodios:
            sys.exit(1)


if __name__ == "__main__":
    main()

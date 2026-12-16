"""Convierte los textos del repo en MP3 y arma el feed del podcast.

Noticias: textos/AAAA-MM-DD.txt (charla A:/B: con voces de Gemini). Solo queda el
episodio más reciente; los de días anteriores se borran.

Los guiones de inversiones (guiones/) van en otro podcast, "Inversiones con mi
analista", que arma scripts/inversiones.py con las funciones de este archivo.

Corre dentro de GitHub Actions. Los MP3 se guardan como borradores de release
(no ocupan lugar en el repositorio ni mandan avisos), y en cada corrida se
bajan los que siguen vigentes para publicarlos en GitHub Pages junto al feed.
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
from collections import Counter
from pathlib import Path
from xml.sax.saxutils import escape

import edge_tts
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gemini_tts  # noqa: E402
from mutagen.mp3 import MP3

VOZ = os.environ.get("VOZ", "es-AR-ElenaNeural")          # noticias y voz B
VOZ_A = os.environ.get("VOZ_A", "es-AR-TomasNeural")      # voz A de los guiones
VOZ_B = os.environ.get("VOZ_B", VOZ)
VELOCIDAD = os.environ.get("VELOCIDAD", "+0%")
# Solo el episodio de noticias más reciente: los de días anteriores se borran.
NOTICIAS_A_CONSERVAR = int(os.environ.get("NOTICIAS_A_CONSERVAR", "1"))
GUIONES_A_CONSERVAR = int(os.environ.get("GUIONES_A_CONSERVAR", "15"))
SIMULTANEOS = int(os.environ.get("SIMULTANEOS", "4"))
TITULO = "Noticias de la mañana"
DESCRIPCION = "Resumen diario de noticias: Azul, el país, el mundo, economía y lo que te interesa."
AUTOR = "Claude"
ZONA = dt.timezone(dt.timedelta(hours=-3))  # Argentina

RAIZ = Path(__file__).resolve().parent.parent
TEXTOS = RAIZ / "textos"
GUIONES = RAIZ / "guiones"
SITIO = RAIZ / "_site"

DIAS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def log(*a):
    print(*a, flush=True)


# ---------- texto de noticias ----------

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


def segmentos_noticias(texto: str):
    """Noticias con dos conductores (líneas "A:" y "B:") van a dos voces.

    Si el texto no tiene líneas de hablante, se lee entero con una sola voz.
    """
    lineas = texto.split("\n")
    if sum(1 for l in lineas if HABLANTE.match(l.strip())) < 4:
        return [(VOZ, texto)]
    segmentos, voz = [], None
    for linea in lineas:
        l = linea.strip()
        if not l:
            voz = None
            continue
        m = HABLANTE.match(l)
        if m:
            voz = VOZ_A if m.group(1) == "A" else VOZ_B
            frase = para_la_voz(m.group(2))
        else:
            frase = para_la_voz(l)
        actual = voz or VOZ_B
        if not frase:
            continue
        if segmentos and segmentos[-1][0] == actual and len(segmentos[-1][1]) + len(frase) < 2400:
            segmentos[-1][1] += "\n\n" + frase
        else:
            segmentos.append([actual, frase])
    return [tuple(x) for x in segmentos]


def charla_con_gemini(segmentos, destino: Path):
    """Charla de noticias con voces de Gemini; si no se puede, con edge-tts."""
    if gemini_tts.disponible():
        quien = {VOZ_A: "A", VOZ_B: "B"}
        try:
            gemini_tts.a_mp3([(quien.get(v, "B"), t) for v, t in segmentos], destino, log)
            log("  audio hecho con voces de Gemini")
            return
        except Exception as e:  # noqa: BLE001
            log(f"::warning::Voces de Gemini no disponibles hoy ({e}); uso las de siempre")
            destino.unlink(missing_ok=True)
    a_mp3(segmentos, destino)


# ---------- guiones de inversiones ----------

SEPARADOR = re.compile(r"^\s*[-=_*]{5,}\s*$")
# Desde estas secciones en adelante el guion es material de trabajo, no se lee.
FIN_DEL_GUION = re.compile(
    r"^(datos a verificar|fuentes|texto para .{0,3}personalizar|notas? para|personalizar en notebooklm)",
    re.I)
HABLANTE = re.compile(r"^\**\s*([AB])\s*\**\s*:\s*(.*)$")
CABECERA = re.compile(r"^\s*podcast\s+(\d+)(?:\s+de\s+\d+)?\s*[:.\-–]\s*(.+)$", re.I)


def fecha_hablada(m: re.Match) -> str:
    d, mes, anio = int(m.group(1)), int(m.group(2)), m.group(3)
    if not (1 <= d <= 31 and 1 <= mes <= 12):
        return m.group(0)
    texto = f"{d} de {MESES[mes - 1]}"
    return f"{texto} de {anio}" if anio else texto


def para_la_voz(t: str) -> str:
    """Limpia una línea del guion para que suene natural."""
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)     # links markdown
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"\s*\[[^\]]*\]", "", t)                 # marcas [P], [M, fuente]
    t = re.sub(r"[*_#>`|]+", "", t)
    t = re.sub(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:/(\d{4}))?(?![\d/])", fecha_hablada, t)
    t = re.sub(r"(?<![\w.,])-(\d)", r"menos \1", t)     # -4% -> menos 4%
    t = t.replace("S&P", "S y P").replace("&", " y ")
    t = re.sub(r"\s+([.,;:])", r"\1", t)
    return re.sub(r"\s{2,}", " ", t).strip()


def es_titulo_de_seccion(l: str) -> bool:
    l = re.sub(r"\s*\([^)]*\)\s*$", "", l)   # "(30 segundos)" no cuenta
    letras = [c for c in l if c.isalpha()]
    # Casi todo en mayúsculas cuenta: "CUENTA COMITENTE, ALyC Y COSTOS".
    return len(letras) >= 4 and sum(c.isupper() for c in letras) >= 0.9 * len(letras)


def forma_en_el_cuerpo(palabra: str, cuerpo: str):
    """Cómo se escribe una palabra en el texto (para no gritar en el título)."""
    formas, a_mitad = [], False
    for m in re.finditer(rf"(?<!\w){re.escape(palabra)}(?!\w)", cuerpo, re.I):
        antes = cuerpo[:m.start()].rstrip(" \t\"'«“(")
        if not antes or antes[-1] in ".:;!?¿¡\n":
            if not m.group(0).isupper() or len(m.group(0)) < 2:
                continue  # empieza oración: no dice si es nombre propio
        else:
            a_mitad = True
        formas.append(m.group(0))
    if formas and all(f[0].isupper() for f in formas) and (a_mitad or any(
            f.isupper() and len(f) > 1 for f in formas)):
        return Counter(formas).most_common(1)[0][0]
    return None


def oracion(texto: str, cuerpo: str) -> str:
    """Pasa un título en MAYÚSCULAS a tipo oración, respetando siglas y nombres."""
    if not es_titulo_de_seccion(texto):
        return texto
    palabras = []
    for i, p in enumerate(re.findall(r"\w+|\W+", texto)):
        if p.strip() and p[0].isalnum():
            forma = forma_en_el_cuerpo(p, cuerpo)
            if not forma and len(p) > 3 and p[-1] in "sS":   # CEDEARS -> CEDEARs
                singular = forma_en_el_cuerpo(p[:-1], cuerpo)
                forma = singular + "s" if singular and singular.isupper() else None
            p = forma if forma else p.lower()
        palabras.append(p)
    salida = "".join(palabras)
    return salida[:1].upper() + salida[1:]


def leer_guion(texto: str):
    """Devuelve (número, título, segmentos [(voz, texto)]) de un guion."""
    lineas = texto.replace("\r\n", "\n").replace("﻿", "").split("\n")
    cuerpo = "\n".join(l for l in lineas if HABLANTE.match(l.strip()))

    numero, titulo, inicio = None, "", 0
    for i, l in enumerate(lineas):
        l = l.strip().strip("#*").strip()
        if not l:
            continue
        m = CABECERA.match(l)
        cab = m.group(2) if m else l
        if m:
            numero = int(m.group(1))
        cab = re.sub(r"\s*\([^)]*\)\s*$", "", cab).strip()   # "(viernes 11/12, 5 a 8 minutos)"
        titulo = oracion(cab, cuerpo).rstrip(".")
        inicio = i + 1
        break

    # Lo que viene entre el título y el primer separador son reglas para quien
    # arma el audio ("Reglas del guion", marcas, fecha de búsqueda): no se lee.
    resto = lineas[inicio:]
    if any(SEPARADOR.match(l) for l in resto):
        primero = next(i for i, l in enumerate(resto) if SEPARADOR.match(l))
        if not any(HABLANTE.match(l.strip()) for l in resto[:primero]):
            resto = resto[primero:]

    segmentos = []
    presentacion = f"Inversiones, episodio {numero}: {titulo}." if numero else f"Inversiones: {titulo}."
    segmentos.append([VOZ_B, presentacion])
    voz_actual = None
    for linea in resto:
        l = linea.strip()
        if not l:
            voz_actual = None
            continue
        if SEPARADOR.match(l):
            continue
        sin_formato = l.strip("#*_ ").strip()
        if FIN_DEL_GUION.match(sin_formato):
            break
        m = HABLANTE.match(l)
        if m:
            voz_actual = VOZ_A if m.group(1) == "A" else VOZ_B
            frase = para_la_voz(m.group(2))
        elif es_titulo_de_seccion(sin_formato):
            voz_actual = None
            frase = re.sub(r"\s*\([^)]*\)\s*$", "", sin_formato)   # "(30 segundos)"
            frase = para_la_voz(oracion(frase, cuerpo))
            frase = re.sub(r"\s*:\s*(\w)", lambda m: ". " + m.group(1).upper(), frase, count=1)
            frase = frase.rstrip(".:") + "."
            segmentos.append([VOZ_B, frase])
            continue
        else:
            frase = para_la_voz(re.sub(r"^[-•]\s+", "", l))
            if voz_actual is None:
                if frase and frase[-1] not in ".:;!?…,":
                    frase += "."
                segmentos.append([VOZ_B, frase])
                continue
        if not frase:
            continue
        if voz_actual and segmentos and segmentos[-1][0] == voz_actual and not m:
            segmentos[-1][1] += " " + frase          # línea que sigue a la anterior
        else:
            segmentos.append([voz_actual, frase])

    # Juntar segmentos seguidos de la misma voz.
    juntos = []
    for voz, t in segmentos:
        if juntos and juntos[-1][0] == voz and len(juntos[-1][1]) + len(t) < 2400:
            juntos[-1][1] += "\n\n" + t
        else:
            juntos.append([voz, t])
    return numero, titulo, [tuple(s) for s in juntos if s[1].strip()]


# ---------- audio ----------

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


async def _sintetizar(texto: str, voz: str) -> bytes:
    audio = bytearray()
    com = edge_tts.Communicate(texto, voz, rate=VELOCIDAD, receive_timeout=120)
    async for parte in com.stream():
        if parte["type"] == "audio":
            audio.extend(parte["data"])
    if not audio:
        raise RuntimeError("edge-tts no devolvió audio")
    return bytes(audio)


async def _con_reintentos(i: int, total: int, voz: str, texto: str, sem) -> bytes:
    async with sem:
        for intento in range(1, 5):
            try:
                datos = await _sintetizar(texto, voz)
                if total > 20 and i % 10 and i != total:
                    return datos
                log(f"  parte {i}/{total} lista")
                return datos
            except Exception as e:  # noqa: BLE001
                log(f"  parte {i}: intento {intento} falló: {e!r}")
                if intento == 4:
                    raise
                await asyncio.sleep(5 * intento)


async def _todas(partes):
    sem = asyncio.Semaphore(SIMULTANEOS)
    return await asyncio.gather(*(
        _con_reintentos(i, len(partes), voz, t, sem) for i, (voz, t) in enumerate(partes, 1)))


def a_mp3(segmentos, destino: Path):
    """segmentos: lista de (voz, texto). Escribe un solo MP3 con todo, en orden."""
    partes = [(voz, t) for voz, texto in segmentos for t in trozos(texto)]
    log(f"  {sum(len(t) for _, t in partes)} caracteres en {len(partes)} partes")
    audios = asyncio.run(_todas(partes))
    with open(destino, "wb") as f:
        for a in audios:
            f.write(a)


# ---------- releases (guardan los MP3) ----------

def releases():
    todas, pagina = [], 1
    while True:
        r = S.get(f"{API}/releases", params={"per_page": 100, "page": pagina})
        r.raise_for_status()
        lote = r.json()
        todas += lote
        if len(lote) < 100:
            return {x["tag_name"]: x for x in todas
                    if x["tag_name"].startswith(("audio-", "guion-"))}
        pagina += 1


def subir(tag: str, mp3: Path, huella: str, previa):
    if previa:
        S.delete(f"{API}/releases/{previa['id']}").raise_for_status()
    r = S.post(f"{API}/releases", json={
        "tag_name": tag,
        "name": f"Audio {tag}",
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
    assets = release.get("assets", [])
    # Si cambió el nombre del archivo (y no el texto), sirve el MP3 que ya está.
    candidatos = [a for a in assets if a["name"] == destino.name] or \
        [a for a in assets if a["name"].endswith(".mp3")][:1]
    for asset in candidatos:
        if True:
            r = S.get(asset["url"], headers={"Accept": "application/octet-stream"}, stream=True)
            r.raise_for_status()
            with open(destino, "wb") as f:
                for b in r.iter_content(1 << 16):
                    f.write(b)
            return True
    return False


def audio_de(tag: str, mp3: Path, huella: str, segmentos, existentes, fabricar=None) -> bool:
    """Reutiliza el MP3 guardado si el texto no cambió; si no, lo genera."""
    previa = existentes.get(tag)
    if previa and huella in (previa.get("body") or "") and bajar(previa, mp3):
        log(f"{tag}: audio ya hecho, lo reutilizo")
        return True
    log(f"{tag}: generando audio")
    try:
        (fabricar or a_mp3)(segmentos, mp3)
    except Exception as e:  # noqa: BLE001
        log(f"{tag}: ERROR al generar el audio: {e!r}")
        mp3.unlink(missing_ok=True)
        return False
    subir(tag, mp3, huella, previa)
    log(f"{tag}: audio guardado ({mp3.stat().st_size} bytes)")
    return True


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
      <guid isPermaLink="false">{escape(ep['guid'])}</guid>
      <pubDate>{email.utils.format_datetime(ep['pub'])}</pubDate>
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
        f'<li><a href="audio/{e["archivo"]}">{html.escape(e["titulo"])}</a> ({e["duracion"]})</li>'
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


def episodio(mp3: Path, titulo: str, resumen: str, guid: str, pub: dt.datetime):
    return {
        "titulo": titulo,
        "resumen": resumen[:400],
        "archivo": mp3.name,
        "url": f"{BASE_URL}audio/{mp3.name}",
        "bytes": mp3.stat().st_size,
        "duracion": duracion(MP3(mp3).info.length),
        "pub": pub,
        "guid": guid,
    }


# ---------- principal ----------

def noticias(hoy, existentes, errores):
    episodios, vigentes = [], set()
    for archivo in sorted(TEXTOS.glob("*.txt"), reverse=True):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", archivo.stem):
            continue
        if len(episodios) >= NOTICIAS_A_CONSERVAR:
            break
        fecha = archivo.stem
        dia = dt.date.fromisoformat(fecha)
        if dia > hoy:
            continue
        texto = limpiar(archivo.read_text(encoding="utf-8"))
        if not texto:
            log(f"{fecha}: texto vacío, lo salteo")
            continue
        tag = f"audio-{fecha}"
        vigentes.add(tag)
        huella = hashlib.sha256(texto.encode()).hexdigest()
        segmentos = segmentos_noticias(texto)
        fabricar = charla_con_gemini if len({v for v, _ in segmentos}) > 1 else None
        if fabricar and gemini_tts.disponible():
            huella = hashlib.sha256((texto + "|gemini-1").encode()).hexdigest()
        # El nombre lleva la huella: si el texto cambia, la app ve un archivo nuevo.
        mp3 = SITIO / "audio" / f"{fecha}-{huella[:8]}.mp3"
        if not audio_de(tag, mp3, huella, segmentos, existentes, fabricar):
            errores.append(fecha)
            continue
        primer = next((p for p in texto.split("\n\n") if len(p) > 60), texto)
        primer = HABLANTE.sub(r"\2", primer.strip())
        episodios.append(episodio(
            mp3, titulo_del_dia(dia), primer, f"noticias-{fecha}-{huella[:8]}",
            dt.datetime.combine(dia, dt.time(6, 0), ZONA)))
    return episodios, vigentes


def guiones(existentes, errores):
    """Los últimos GUIONES_A_CONSERVAR guiones de guiones/ (AAAA-MM-DD-*.md o .txt)."""
    archivos = [a for a in GUIONES.glob("*") if a.suffix.lower() in (".md", ".txt")
                and re.match(r"\d{4}-\d{2}-\d{2}-[A-Za-z0-9._-]+$", a.stem)]
    archivos.sort(key=lambda a: a.stem, reverse=True)
    episodios, vigentes = [], set()
    for archivo in archivos[:GUIONES_A_CONSERVAR]:
        nombre = archivo.stem
        try:
            dia = dt.date.fromisoformat(nombre[:10])
        except ValueError:
            log(f"{archivo.name}: la fecha del nombre no es válida, lo salteo")
            continue
        numero, titulo, segmentos = leer_guion(archivo.read_text(encoding="utf-8"))
        if len(segmentos) < 3:
            log(f"{archivo.name}: no encontré diálogo, lo salteo")
            continue
        tag = f"guion-{nombre}"
        vigentes.add(tag)
        huella = hashlib.sha256(repr(segmentos).encode()).hexdigest()
        mp3 = SITIO / "audio" / f"guion-{nombre}.mp3"
        if not audio_de(tag, mp3, huella, segmentos, existentes):
            errores.append(archivo.name)
            continue
        etiqueta = f"Inversiones {numero}: {titulo}" if numero else f"Inversiones: {titulo}"
        resumen = next((t for v, t in segmentos[1:] if len(t) > 60), titulo)
        # Ordenados por número dentro del mismo día.
        pub = dt.datetime.combine(dia, dt.time(7, 0), ZONA) + dt.timedelta(minutes=numero or 0)
        episodios.append(episodio(mp3, etiqueta, resumen, f"{tag}-{huella[:8]}", pub))
    return episodios, vigentes


def main():
    hoy = dt.datetime.now(ZONA).date()
    existentes = releases()
    log(f"Releases de audio existentes: {sorted(existentes)}")

    if SITIO.exists():
        shutil.rmtree(SITIO)
    (SITIO / "audio").mkdir(parents=True)
    portada = RAIZ / "portada.png"
    if portada.exists():
        shutil.copy(portada, SITIO / "portada.png")

    errores = []
    ep_noticias, vig_noticias = noticias(hoy, existentes, errores)
    # Los guiones de inversiones van en su propio feed (scripts/inversiones.py).
    ep_guiones, vig_guiones = [], set()
    episodios = sorted(ep_noticias + ep_guiones, key=lambda e: e["pub"], reverse=True)

    # Borrar los audios que ya no van en el feed.
    vigentes = vig_noticias | vig_guiones
    for tag, rel in existentes.items():
        if tag not in vigentes:
            S.delete(f"{API}/releases/{rel['id']}").raise_for_status()
            log(f"Borrado el audio viejo {tag}")

    (SITIO / "feed.xml").write_text(armar_feed(episodios), encoding="utf-8")
    (SITIO / "index.html").write_text(armar_index(episodios), encoding="utf-8")
    (SITIO / ".nojekyll").write_text("")
    log(f"Feed con {len(ep_noticias)} noticias y {len(ep_guiones)} guiones")
    if errores:
        log(f"::error::No se pudo generar el audio de: {', '.join(errores)}")
        if not episodios:
            sys.exit(1)


if __name__ == "__main__":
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
    main()

"""Podcast "Lecturas": un libro elegido se convierte en una charla a dos voces.

Cómo funciona (todo dentro de GitHub Actions, con la API gratuita de Gemini):

1. La carpeta de Drive de lecturas (compartida para ver con el enlace) se revisa
   en cada corrida. Cada archivo nuevo (PDF, documento de Google, .txt, .docx o
   .epub) entra en la cola. Un documento corto con solo un título (y si se quiere
   alguna indicación) se arma con lo publicado sobre la obra.
2. Gemini lee la obra y arma un plan: una o más partes de 30 a 40 minutos.
3. Gemini escribe el guion de cada parte (A: y B:, con páginas citadas).
4. Las voces de Gemini lo leen. El nivel gratis da pocos pedidos por día, así que
   el audio se hace de a tramos a lo largo de la semana.
5. El sábado a la mañana se publican juntas todas las partes del libro que esté
   completo (uno por sábado, en el orden en que llegaron). Si un libro no llega a
   estar listo, sale el sábado siguiente.

El trabajo en curso se guarda en releases BORRADOR (solo los ve quien administra
el repositorio): ahí quedan el estado, los guiones y los tramos de audio. Al
publicar, los MP3 de cada parte van a un release publicado, y el feed
(_site/lecturas/feed.xml) apunta a esos archivos. Nunca se borra un episodio.

La carpeta de Drive y la descripción de para qué se lee no están en este código:
se guardan en el release borrador "config-lecturas" (acción "configurar").

Uso:
  lecturas.py --trabajar          revisa Drive, avanza la cola y publica los sábados
  lecturas.py --feed              arma _site/lecturas/ (lo llama podcast.yml)
  lecturas.py --configurar        guarda CARPETA y OYENTE en el release de configuración
  lecturas.py --prueba URL        episodio corto de prueba, publicado en el momento
  lecturas.py --borrar TAG        borra un episodio publicado (por ejemplo, la prueba)
"""

import base64
import datetime as dt
import email.utils
import hashlib
import html
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
import wave
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import lameenc
import requests
from mutagen.mp3 import MP3

RAIZ = Path(__file__).resolve().parent.parent
SITIO = RAIZ / "_site"
ZONA = dt.timezone(dt.timedelta(hours=-3))  # Argentina

TITULO = "Lecturas"
DESCRIPCION = ("Un libro por sábado, charlado a fondo a dos voces: ideas centrales, conceptos, "
               "autores con los que discute, críticas y qué sirve para investigar.")
CARPETA_WEB = "lecturas"
PREF_PUBLICADO = "lectura-"
PREF_TRABAJO = "trabajo-lectura-"
TAG_CONFIG = "config-lecturas"

CLAVE = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
MODELOS_TEXTO = [m.strip() for m in os.environ.get(
    "LECTURAS_MODELOS_TEXTO",
    "gemini-3.8-flash,gemini-3-flash-preview,gemini-3.1-flash-lite-preview,gemini-2.5-flash",
).split(",") if m.strip()]
# Las noticias usan gemini-3.1-flash-tts-preview: estos modelos tienen su propia cuota.
MODELOS_VOZ = [m.strip() for m in os.environ.get(
    "LECTURAS_MODELOS_VOZ", "gemini-3.8-flash-tts,gemini-3.8-flash-lite-tts").split(",") if m.strip()]
VOZ_A = os.environ.get("LECTURAS_VOZ_A", "Puck")   # él
VOZ_B = os.environ.get("LECTURAS_VOZ_B", "Kore")   # ella
TROZO = int(os.environ.get("LECTURAS_TROZO", "4500"))            # caracteres por pedido de voz
PAUSA_VOZ = int(os.environ.get("LECTURAS_PAUSA_VOZ", "62"))      # segundos entre pedidos de voz
MAX_PEDIDOS_VOZ = int(os.environ.get("LECTURAS_MAX_PEDIDOS_VOZ", "10"))  # por modelo y corrida
PALABRAS = (5500, 6500)          # unos 35 minutos por parte
PALABRAS_PRUEBA = (1600, 2000)
CARACTERES_POR_SEGUNDO = 19.5    # medido con las noticias (18 mil caracteres en 15 minutos)
TRAMO_TEXTO = 3000               # "páginas" para textos sin páginas
HORA_PUBLICACION = dt.time(6, 30)

# Carpeta de Drive "Lecturas para el podcast" (compartida para ver con el enlace, como la de noticias).
CARPETA_LECTURAS = "1LjJGpOjFV4vK_L2amldzzTTmjA-oGuO3"
OYENTE_GENERICO = ("Escucha alguien que investiga en comunicación y educación: cómo los jóvenes "
                   "consumen noticias, educomunicación y alfabetización mediática. Quiere entender "
                   "la obra a fondo para usarla en su tesis.")

S = requests.Session()
REPO = API = ""


def log(*a):
    print(*a, flush=True)


def ahora():
    return dt.datetime.now(ZONA)


# ---------------------------------------------------------------- GitHub

def gh(metodo, ruta, **kw):
    url = ruta if ruta.startswith("http") else f"{API}{ruta}"
    for intento in range(4):
        r = S.request(metodo, url, timeout=120, **kw)
        if r.status_code < 500:
            break
        time.sleep(5 * (intento + 1))
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub {metodo} {ruta}: HTTP {r.status_code} {r.text[:300]}")
    return r.json() if r.content and "json" in r.headers.get("Content-Type", "") else r


def releases():
    todas, pagina = [], 1
    while True:
        lote = gh("GET", "/releases", params={"per_page": 100, "page": pagina})
        todas += lote
        if len(lote) < 100:
            return todas
        pagina += 1


def datos_del_cuerpo(cuerpo, marca):
    m = re.search(rf"<!--\s*{marca}\s*(\{{.*\}})\s*-->", cuerpo or "", re.S)
    return json.loads(m.group(1)) if m else None


def crear_release(tag, nombre, cuerpo, borrador):
    return gh("POST", "/releases", json={
        "tag_name": tag, "name": nombre, "body": cuerpo, "draft": borrador})


def subir_asset(release, nombre, datos: bytes, tipo):
    url = f"https://uploads.github.com/repos/{REPO}/releases/{release['id']}/assets"
    for a in release.get("assets", []):
        if a["name"] == nombre:
            gh("DELETE", f"/releases/assets/{a['id']}")
    asset = gh("POST", url, params={"name": nombre}, headers={"Content-Type": tipo}, data=datos)
    release.setdefault("assets", [])
    release["assets"] = [a for a in release["assets"] if a["name"] != nombre] + [asset]
    return asset


def bajar_asset(asset) -> bytes:
    for intento in range(4):
        try:
            r = S.get(asset["url"], headers={"Accept": "application/octet-stream"},
                      stream=True, timeout=(30, 120))
            r.raise_for_status()
            datos = bytearray()
            for b in r.iter_content(1 << 16):
                datos.extend(b)
            return bytes(datos)
        except requests.RequestException as e:
            log(f"  no pude bajar {asset['name']} ({e.__class__.__name__}), reintento")
            time.sleep(10 * (intento + 1))
    raise RuntimeError(f"No pude bajar {asset['name']}")


def asset(release, nombre):
    return next((a for a in release.get("assets", []) if a["name"] == nombre), None)


def rama_principal():
    return gh("GET", "").get("default_branch", "main")


def avisar_al_podcast():
    """Vuelve a armar el sitio (los tres feeds) con el flujo de noticias."""
    try:
        gh("POST", "/actions/workflows/podcast.yml/dispatches", json={"ref": rama_principal()})
        log("Pedí que se vuelva a publicar el sitio con el feed de Lecturas.")
    except Exception as e:  # noqa: BLE001
        log(f"::warning::No pude pedir la publicación del sitio: {e}")


# ---------------------------------------------------------------- configuración

def leer_config(todas):
    rel = next((r for r in todas if r["draft"] and datos_del_cuerpo(r["body"], "config") is not None),
               None)
    datos = datos_del_cuerpo(rel["body"], "config") if rel else None
    return rel, datos or {}


def configurar():
    carpeta = os.environ.get("CARPETA", "").strip()
    oyente = os.environ.get("OYENTE", "").strip()
    m = re.search(r"folders/([A-Za-z0-9_-]{10,})", carpeta)
    carpeta = m.group(1) if m else carpeta
    todas = releases()
    rel, datos = leer_config(todas)
    if carpeta:
        datos["carpeta_drive"] = carpeta
    if oyente:
        datos["oyente"] = oyente
    cuerpo = ("Configuración privada del podcast Lecturas. Es un borrador: no se publica.\n\n"
              "<!-- config\n" + json.dumps(datos, ensure_ascii=False, indent=1) + "\n-->")
    if rel:
        gh("PATCH", f"/releases/{rel['id']}", json={"body": cuerpo})
    else:
        crear_release(TAG_CONFIG, "Configuración de Lecturas", cuerpo, True)
    log(f"Configuración guardada (carpeta: {'sí' if datos.get('carpeta_drive') else 'no'}, "
        f"oyente: {'sí' if datos.get('oyente') else 'no'}).")


# ---------------------------------------------------------------- Drive

AGENTE = {"User-Agent": "Mozilla/5.0 (podcast Lecturas)"}


def listar_carpeta(carpeta):
    r = requests.get(f"https://drive.google.com/embeddedfolderview?id={carpeta}",
                     headers=AGENTE, timeout=30)
    if r.status_code != 200:
        log(f"::warning::No pude leer la carpeta de Drive (HTTP {r.status_code}). "
            "¿Está compartida con cualquiera que tenga el enlace?")
        return None
    archivos = []
    entradas = re.findall(r'<a href="(https://[^"]+)"[^>]*>.*?<div class="flip-entry-title">(.*?)</div>',
                          r.text, flags=re.S)
    for url, nombre in entradas:
        url, nombre = html.unescape(url), html.unescape(nombre).strip()
        if "/folders/" in url:
            continue
        m = re.search(r"/document/d/([A-Za-z0-9_-]+)", url)
        if m:
            archivos.append({"id": m.group(1), "nombre": nombre, "clase": "doc"})
            continue
        m = re.search(r"/file/d/([A-Za-z0-9_-]+)", url) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", url)
        if m:
            archivos.append({"id": m.group(1), "nombre": nombre, "clase": "archivo"})
    log(f"Archivos en la carpeta de lecturas: {len(archivos)}")
    return archivos


def bajar_de_drive(fuente) -> tuple:
    """Devuelve (tipo, datos): tipo 'pdf' (bytes) o 'texto' (str)."""
    if fuente["clase"] == "doc":
        r = requests.get(f"https://docs.google.com/document/d/{fuente['id']}/export?format=txt",
                         headers=AGENTE, timeout=120)
        r.raise_for_status()
        texto = r.content.decode("utf-8-sig", "replace")
        if "<html" in texto[:500].lower():
            raise RuntimeError("Drive devolvió una página en vez del documento")
        return "texto", texto
    url = "https://drive.usercontent.google.com/download"
    r = requests.get(url, params={"id": fuente["id"], "export": "download", "confirm": "t"},
                     headers=AGENTE, timeout=600)
    r.raise_for_status()
    datos = r.content
    if datos[:200].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        # Aviso de "no se pudo analizar en busca de virus": se confirma con el formulario.
        pagina = datos.decode("utf-8", "replace")
        campos = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', pagina))
        accion = re.search(r'action="([^"]+)"', pagina)
        if not campos or not accion:
            raise RuntimeError("Drive no dejó bajar el archivo (¿está compartido?)")
        r = requests.get(html.unescape(accion.group(1)), params=campos, headers=AGENTE, timeout=600)
        r.raise_for_status()
        datos = r.content
    return tipo_de(datos, fuente.get("nombre", ""))


def tipo_de(datos: bytes, nombre: str):
    nombre = nombre.lower()
    if datos[:5] == b"%PDF-":
        return "pdf", datos
    if datos[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(datos))
        nombres = z.namelist()
        if "word/document.xml" in nombres:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
            xml = re.sub(r"</w:p>", "\n", xml)
            return "texto", html.unescape(re.sub(r"<[^>]+>", "", xml))
        partes = sorted(n for n in nombres if n.lower().endswith((".xhtml", ".html", ".htm")))
        if partes:   # epub
            textos = []
            for n in partes:
                h = z.read(n).decode("utf-8", "replace")
                h = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", h, flags=re.S | re.I)
                h = re.sub(r"</(p|div|h\d|li|br)\s*>|<br\s*/?>", "\n", h, flags=re.I)
                textos.append(html.unescape(re.sub(r"<[^>]+>", "", h)))
            return "texto", "\n".join(textos)
        raise RuntimeError("Archivo comprimido que no es .docx ni .epub")
    try:
        return "texto", datos.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "texto", datos.decode("latin-1")


# ---------------------------------------------------------------- material del libro

class Material:
    """El libro listo para mandarle a Gemini, partido en 'páginas'."""

    def __init__(self, tipo, datos, nombre=""):
        self.tipo, self.nombre, self.pdf, self.paginas = tipo, nombre, None, []
        if tipo == "pdf":
            from pypdf import PdfReader
            self.pdf = datos
            lector = PdfReader(io.BytesIO(datos))
            self.lector = lector
            for p in lector.pages:
                try:
                    self.paginas.append(p.extract_text() or "")
                except Exception:  # noqa: BLE001
                    self.paginas.append("")
            total = sum(len(t.strip()) for t in self.paginas)
            self.con_texto = total > 400 * max(1, len(self.paginas)) * 0.5
        else:
            texto = re.sub(r"\r\n?", "\n", datos)
            texto = re.sub(r"\n{3,}", "\n\n", texto).strip()
            self.con_texto = True
            while texto:
                corte = texto.rfind("\n", 0, TRAMO_TEXTO) if len(texto) > TRAMO_TEXTO else len(texto)
                corte = corte if corte > TRAMO_TEXTO // 2 else min(len(texto), TRAMO_TEXTO)
                self.paginas.append(texto[:corte])
                texto = texto[corte:].lstrip()
        self.total = len(self.paginas)
        self.unidad = "página del PDF" if tipo == "pdf" else "tramo"

    def describir(self):
        if self.tipo == "pdf":
            return (f"un PDF de {self.total} páginas"
                    + ("" if self.con_texto else " escaneado (sin capa de texto)"))
        return f"un texto sin numeración de páginas, dividido en {self.total} tramos"

    def texto_marcado(self, desde=1, hasta=None, limite=None):
        hasta = min(hasta or self.total, self.total)
        partes, largo = [], 0
        for i in range(max(1, desde), hasta + 1):
            bloque = f"\n[[{self.unidad} {i}]]\n{self.paginas[i - 1].strip()}\n"
            if limite and largo + len(bloque) > limite:
                partes.append(f"\n[[... el texto sigue hasta la {self.unidad} {self.total} ...]]\n")
                break
            partes.append(bloque)
            largo += len(bloque)
        return "".join(partes)

    def sub_pdf(self, paginas):
        from pypdf import PdfWriter
        w = PdfWriter()
        for i in paginas:
            w.add_page(self.lector.pages[i - 1])
        salida = io.BytesIO()
        w.write(salida)
        return salida.getvalue()

    def partes_para_plan(self):
        if self.tipo == "pdf" and not self.con_texto:
            if self.total <= 150:
                return [pdf_parte(self.pdf)], "Te paso el PDF completo."
            inicio = list(range(1, 31))
            final = list(range(self.total - 14, self.total + 1))
            return ([pdf_parte(self.sub_pdf(inicio + final))],
                    f"Por el tamaño, te paso solo las páginas 1 a 30 y {final[0]} a {self.total} "
                    "del PDF (ahí suelen estar el índice y la introducción). Las páginas que "
                    "indiques tienen que ser las del PDF completo.")
        return [{"text": self.texto_marcado(limite=600_000)}], "Te paso el texto con sus marcas."

    def partes_para_guion(self, desde, hasta):
        desde, hasta = max(1, desde), min(self.total, hasta)
        if self.tipo == "pdf" and (hasta - desde) <= 250:
            datos = self.sub_pdf(range(desde, hasta + 1))
            aviso = (f"Te paso las páginas {desde} a {hasta} del PDF (en este archivo, la "
                     f"primera página es la {desde} del PDF).")
            return [pdf_parte(datos)], aviso
        return ([{"text": self.texto_marcado(desde, hasta, limite=700_000)}],
                f"Te paso el texto de esta parte ({self.unidad}s {desde} a {hasta}).")


def pdf_parte(datos: bytes):
    if len(datos) <= 12 * 1024 * 1024:
        return {"inline_data": {"mime_type": "application/pdf",
                                "data": base64.b64encode(datos).decode()}}
    return {"file_data": {"mime_type": "application/pdf", "file_uri": subir_a_gemini(datos)}}


def subir_a_gemini(datos: bytes) -> str:
    r = requests.post(f"https://generativelanguage.googleapis.com/upload/v1beta/files",
                      headers={"x-goog-api-key": CLAVE, "X-Goog-Upload-Protocol": "resumable",
                               "X-Goog-Upload-Command": "start",
                               "X-Goog-Upload-Header-Content-Length": str(len(datos)),
                               "X-Goog-Upload-Header-Content-Type": "application/pdf"},
                      json={"file": {"display_name": "lectura.pdf"}}, timeout=60)
    r.raise_for_status()
    url = r.headers["x-goog-upload-url"]
    r = requests.post(url, headers={"X-Goog-Upload-Command": "upload, finalize",
                                    "X-Goog-Upload-Offset": "0"}, data=datos, timeout=600)
    r.raise_for_status()
    archivo = r.json()["file"]
    for _ in range(60):
        if archivo.get("state") in (None, "ACTIVE"):
            return archivo["uri"]
        time.sleep(5)
        archivo = requests.get(f"{GEMINI}/{archivo['name']}", headers={"x-goog-api-key": CLAVE},
                               timeout=30).json()
    raise RuntimeError("Gemini no terminó de procesar el PDF")


# ---------------------------------------------------------------- Gemini (texto)

class SinCuota(Exception):
    """Se terminó la cuota diaria gratis: se sigue en la próxima corrida."""


def cuota_diaria(r) -> bool:
    texto = r.text
    return "PerDay" in texto or "per day" in texto.lower() or "daily" in texto.lower()


def espera_sugerida(r, defecto=65):
    m = re.search(r'"retryDelay":\s*"(\d+)', r.text)
    return min(int(m.group(1)) + 3, 180) if m else defecto


_modelos_disponibles = None


def modelos_disponibles():
    global _modelos_disponibles
    if _modelos_disponibles is None:
        try:
            r = requests.get(f"{GEMINI}/models", params={"pageSize": 500},
                             headers={"x-goog-api-key": CLAVE}, timeout=30)
            r.raise_for_status()
            _modelos_disponibles = {m["name"].split("/", 1)[1] for m in r.json().get("models", [])}
            log("Modelos de Gemini: " + ", ".join(sorted(
                m for m in _modelos_disponibles if "flash" in m or "tts" in m)))
        except Exception as e:  # noqa: BLE001
            log(f"No pude listar los modelos de Gemini: {e}")
            _modelos_disponibles = set()
    return _modelos_disponibles


def gemini_texto(contenidos, json_salida=False, buscar=False, temperatura=0.8):
    """contenidos: lista de mensajes {"role", "parts"}. Devuelve el texto de la respuesta."""
    disponibles = modelos_disponibles()
    modelos = [m for m in MODELOS_TEXTO if not disponibles or m in disponibles] or MODELOS_TEXTO
    agotados = 0
    for modelo in modelos:
        cuerpo = {"contents": contenidos,
                  "generationConfig": {"temperature": temperatura, "maxOutputTokens": 60000}}
        if json_salida and not buscar:
            cuerpo["generationConfig"]["responseMimeType"] = "application/json"
        if buscar:
            cuerpo["tools"] = [{"google_search": {}}]
        for intento in range(5):
            r = requests.post(f"{GEMINI}/models/{modelo}:generateContent", json=cuerpo,
                              headers={"x-goog-api-key": CLAVE}, timeout=900)
            if r.status_code == 200:
                break
            if r.status_code == 429 and not cuota_diaria(r) and intento < 4:
                espera = espera_sugerida(r)
                log(f"  {modelo}: límite por minuto, espero {espera} s")
                time.sleep(espera)
                continue
            if r.status_code in (500, 503) and intento < 4:
                time.sleep(30 * (intento + 1))
                continue
            if buscar and r.status_code == 400 and "tools" in cuerpo:
                log(f"  {modelo}: sin búsqueda web ({r.text[:150]})")
                cuerpo.pop("tools")
                continue
            break
        if r.status_code != 200:
            log(f"  {modelo}: HTTP {r.status_code} {r.text[:300]}")
            if r.status_code == 429:
                agotados += 1
            continue
        datos = r.json()
        try:
            partes = datos["candidates"][0]["content"]["parts"]
        except (KeyError, IndexError):
            log(f"  {modelo}: respuesta sin texto ({json.dumps(datos)[:300]})")
            continue
        texto = "".join(p.get("text", "") for p in partes if not p.get("thought"))
        if texto.strip():
            uso = datos.get("usageMetadata", {})
            log(f"  {modelo}: {len(texto)} caracteres (tokens entrada {uso.get('promptTokenCount')}, "
                f"salida {uso.get('candidatesTokenCount')})")
            return texto
    if agotados:
        raise SinCuota("cuota de texto de Gemini agotada por hoy")
    raise RuntimeError("Ningún modelo de Gemini pudo responder")


def json_de(texto):
    texto = texto.strip()
    m = re.search(r"\{.*\}", texto, re.S)
    return json.loads(m.group(0) if m else texto)


# ---------------------------------------------------------------- plan y guiones

FORMA_PLAN = """{
  "titulo": "título de la obra",
  "autor": "autor, autora o autores",
  "anio": "año de publicación si aparece",
  "resumen": "5 a 8 oraciones sobre de qué trata la obra y por qué importa",
  "partes": [
    {"numero": 1, "titulo": "título breve de la parte", "desde": 1, "hasta": 120,
     "capitulos": "qué capítulos o secciones cubre",
     "ideas": ["idea que no puede faltar", "..."]}
  ]
}"""


def pedir_plan(material, oyente, prueba, pedido="", nombre=""):
    if material is None:
        intro = ("No tenés el texto de la obra: armá el plan con lo que se sabe y está publicado "
                 "sobre ella (buscá en la web). En \"desde\" y \"hasta\" poné 0.")
        partes = []
    else:
        partes, aviso = material.partes_para_plan()
        intro = (f"Te paso {material.describir()}. {aviso} Las marcas [[...]] indican dónde empieza "
                 f"cada {material.unidad}; \"desde\" y \"hasta\" se refieren a esa numeración.")
    if prueba:
        reglas = "Es un episodio de prueba: una sola parte, con lo central de las primeras páginas."
    else:
        reglas = ("Cada parte es un episodio de 30 a 40 minutos (una charla de unas 6000 palabras). "
                  "Un texto corto o un artículo (hasta unas 80 páginas) va en una sola parte. Si es "
                  "más largo, una parte cada 80 a 150 páginas de texto, respetando capítulos o bloques "
                  "temáticos. Entre 1 y 8 partes, en orden y cubriendo toda la obra (podés dejar "
                  "afuera índices, bibliografía, agradecimientos y anexos).")
    texto = f"""Sos quien produce "Lecturas", un podcast en castellano rioplatense en el que dos \
conductores charlan a fondo sobre un libro. {oyente}

{intro}
{('Indicaciones de quien eligió la obra: ' + pedido) if pedido else ''}
{('El archivo se llama: "' + nombre + '".') if nombre else ''}

Importante: si el PDF trae varios textos (un número de revista, una compilación, actas) y el \
nombre del archivo señala uno de ellos, la obra es SOLO ese texto: ubicá sus páginas y armá el \
plan únicamente sobre él (título, autores y año de ese texto, no de la revista). Si el nombre no \
señala ninguno en particular, tomá la obra completa.

Tarea: armá el plan de episodios.
1. Identificá el título, el autor o la autora y el año, tal como aparecen.
2. {reglas}
3. Para cada parte: título breve, desde y hasta, qué capítulos cubre y de 3 a 6 ideas que no \
pueden faltar.
4. Un resumen de la obra.

Respondé solo con JSON con esta forma:
{FORMA_PLAN}"""
    respuesta = gemini_texto([{"role": "user", "parts": partes + [{"text": texto}]}],
                             json_salida=True, buscar=material is None, temperatura=0.4)
    plan = json_de(respuesta)
    partes_plan = [p for p in plan.get("partes", []) if isinstance(p, dict)]
    if prueba:
        partes_plan = partes_plan[:1]
    if not partes_plan:
        raise RuntimeError("El plan vino sin partes")
    if material is not None:
        arreglar_paginas(partes_plan, material.total, prueba)
    for i, p in enumerate(partes_plan, 1):
        p["numero"] = i
    plan["partes"] = partes_plan
    return plan


def arreglar_paginas(partes, total, prueba):
    """Si las páginas del plan no tienen sentido, reparte la obra en partes iguales."""
    ok = True
    anterior = 0
    for p in partes:
        try:
            p["desde"], p["hasta"] = int(p["desde"]), int(p["hasta"])
        except (KeyError, TypeError, ValueError):
            ok = False
            break
        if not (1 <= p["desde"] <= p["hasta"] <= total) or p["desde"] < anterior:
            ok = False
            break
        anterior = p["hasta"]
    if ok:
        return
    log("::warning::Las páginas del plan no cierran; reparto la obra en partes iguales")
    n = len(partes)
    for i, p in enumerate(partes):
        p["desde"] = 1 + i * total // n
        p["hasta"] = (i + 1) * total // n
    if prueba:
        partes[0]["desde"], partes[0]["hasta"] = 1, min(total, 40)


def instrucciones_guion(plan, parte, oyente, material, prueba, aviso):
    n = len(plan["partes"])
    minimo, maximo = PALABRAS_PRUEBA if prueba else PALABRAS
    otras = "\n".join(
        f"- Parte {p['numero']}: {p.get('titulo', '')} ({p.get('capitulos', '')})"
        for p in plan["partes"])
    ideas = "\n".join(f"- {i}" for i in parte.get("ideas", []))
    if material is None:
        fuente = ("No tenés el texto: armá la charla con lo que se sabe y está publicado sobre la "
                  "obra (buscá en la web: reseñas, estudios, entrevistas). Decilo con claridad al "
                  "principio: que el episodio se arma con lo publicado sobre el libro y no con el "
                  "texto completo. No inventes citas textuales ni números de página.")
        citas = "No cites páginas."
    else:
        fuente = aviso
        if material.tipo == "pdf":
            citas = ("Cuando menciones una idea puntual, decí en qué página está (\"en la página "
                     "cuarenta y cinco\"), con el número impreso en el libro si se ve; si no, el "
                     "del PDF.")
        else:
            citas = "Cuando menciones una idea puntual, decí en qué capítulo o sección está."
    primera = parte["numero"] == 1
    apertura = ("presentá la obra, quién la escribió, cuándo y en qué debate o tradición se "
                "inscribe" if primera else
                "hacé un repaso breve de lo que se vio en las partes anteriores y presentá esta")
    cierre = ("y contá qué viene en la parte siguiente" if parte["numero"] < n else
              "y una reflexión final sobre la obra completa")
    titulo_parte = f"la parte {parte['numero']} de {n}" if n > 1 else "el episodio"
    return f"""Escribí el guion completo de {titulo_parte} del podcast "Lecturas", sobre \
"{plan.get('titulo', '')}" de {plan.get('autor', '')}.

Quién escucha: {oyente}

{fuente}

Esta parte: "{parte.get('titulo', '')}" ({parte.get('capitulos', '')}).
Ideas que no pueden faltar:
{ideas}

Plan de toda la obra (para ubicarte; no adelantes en detalle lo que va en otras partes):
{otras}

Formato:
- Charla entre dos conductores: A es un hombre y B es una mujer; no tienen nombre.
- Cada intervención en su propia línea, que empieza con "A: " o "B: ". Nada fuera de esas líneas: \
sin títulos, viñetas, acotaciones entre paréntesis, emojis, markdown ni links.
- Extensión: entre {minimo} y {maximo} palabras. Es un episodio largo: no resumas de apuro, \
desarrollá cada idea con su argumento, los ejemplos del propio texto y discusión.

Qué tiene que tener, en este orden:
1. Apertura: un saludo breve y {apertura}.
2. El recorrido por los capítulos o secciones de esta parte, en orden: la tesis de cada uno, cómo \
la argumenta, los conceptos clave definidos con precisión y con las palabras que usa el texto, y \
los ejemplos, casos o datos que da.
3. Con quién discute o en quién se apoya: autores, escuelas y debates que aparecen en el texto, y \
cómo se ubica la obra en su campo.
4. Lectura crítica: tensiones, límites, qué envejeció, qué objeciones se le hacen.
5. Para tu tesis: un tramo largo y concreto sobre qué conceptos, herramientas, preguntas o \
hallazgos le sirven a quien escucha para su investigación y para pensar la educomunicación. Si \
algo no sirve o sirve poco, decilo con honestidad.
6. Cierre: tres ideas para llevarse {cierre}.

Idioma: si la obra está en otro idioma, la charla es igual en castellano y las citas se dicen \
traducidas, aclarando que es una traducción.

Citas: {citas} Las citas textuales, solo muy breves (una frase) y con su página o capítulo; todo \
lo demás, con tus palabras.

Tono: dos personas que leyeron la obra con atención y la charlan con ganas, en castellano \
rioplatense con voseo, claro y riguroso, sin solemnidad y sin condescendencia. Uno explica y el \
otro pregunta, repregunta, trae un ejemplo o discute. Intervenciones de una a cinco oraciones, sin \
monólogos largos. Le hablan a quien escucha de vos, sin nombrarlo, sin nombrar ciudades ni datos \
personales suyos. No inventes nada que no esté en el texto o en lo publicado sobre la obra; si \
algo no queda claro, decilo. Escribí los números, años y siglos para que se lean bien en voz alta."""


HABLANTE = re.compile(r"^\W*\**\s*([AB])\s*\**\s*[:：]\s*\**\s*(.*)$")


def limpiar_turno(t):
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"\[\[[^\]]*\]\]", "", t)
    t = re.sub(r"[*_#>`|]+", "", t)
    t = re.sub(r"\bpp?\.\s*(\d)", r"página \1", t)
    t = re.sub(r"\bpágs?\.\s*(\d)", r"página \1", t)
    return re.sub(r"\s{2,}", " ", t).strip()


def turnos_de(guion: str):
    turnos = []
    for linea in guion.replace("\r\n", "\n").split("\n"):
        l = linea.strip()
        if not l:
            continue
        m = HABLANTE.match(l)
        if m:
            texto = limpiar_turno(m.group(2))
            if texto:
                turnos.append([m.group(1), texto])
        elif turnos and not re.match(r"^[#*\-=]", l):
            texto = limpiar_turno(l)
            if texto:
                turnos[-1][1] += " " + texto
    return [tuple(t) for t in turnos]


def palabras(turnos):
    return sum(len(t.split()) for _, t in turnos)


def escribir_guion(plan, parte, oyente, material, prueba):
    if material is None:
        partes, aviso = [], ""
    else:
        partes, aviso = material.partes_para_guion(parte["desde"], parte["hasta"])
    pedido = instrucciones_guion(plan, parte, oyente, material, prueba, aviso)
    usuario = {"role": "user", "parts": partes + [{"text": pedido}]}
    guion = gemini_texto([usuario], buscar=material is None)
    turnos = turnos_de(guion)
    minimo = (PALABRAS_PRUEBA if prueba else PALABRAS)[0]
    for _ in range(2):
        if palabras(turnos) >= minimo * 0.85:
            break
        falta = minimo - palabras(turnos)
        log(f"  el guion quedó corto ({palabras(turnos)} palabras); pido que siga")
        texto = "\n".join(f"{q}: {t}" for q, t in turnos)
        sigue = gemini_texto([usuario, {"role": "model", "parts": [{"text": texto}]},
                              {"role": "user", "parts": [{"text": (
                                  f"Quedó corto. Seguí la charla exactamente desde donde quedó, sin "
                                  f"repetir nada ni volver a saludar, profundizando en lo que faltó de "
                                  f"esta parte, hasta sumar unas {falta} palabras más, y cerrá como se "
                                  f"indicó. Mismo formato: solo líneas que empiezan con \"A: \" o "
                                  f"\"B: \".")}]}], buscar=material is None)
        mas = turnos_de(sigue)
        if not mas:
            break
        turnos += mas
    if len(turnos) < 10:
        raise RuntimeError("El guion no vino en formato de charla")
    return turnos


# ---------------------------------------------------------------- voces

_voces = None


def voces():
    """Busca voces de Argentina en la biblioteca de Gemini; si no hay, Puck y Kore."""
    global _voces
    if _voces is not None:
        return _voces
    _voces = {"A": VOZ_A, "B": VOZ_B, "estilo": "charla cálida y natural, con acento rioplatense"}
    if os.environ.get("LECTURAS_VOZ_A") or os.environ.get("LECTURAS_VOZ_B"):
        return _voces
    try:
        r = requests.get(f"{GEMINI}/voices", params={"languageCode": "es-AR", "pageSize": 200},
                         headers={"x-goog-api-key": CLAVE}, timeout=30)
        if r.status_code != 200:
            log(f"Biblioteca de voces: HTTP {r.status_code} {r.text[:150]}")
            return _voces
        lista = [v for v in r.json().get("voices", [])
                 if str(v.get("languageCode", "")).lower() in ("es-ar", "es_ar")]
        log("Voces de Argentina: " + "; ".join(
            f"{v.get('id')} ({v.get('gender')}, {v.get('displayName')})" for v in lista[:20]))
        hombre = next((v["id"] for v in lista if "MALE" == str(v.get("gender", "")).upper()), None)
        mujer = next((v["id"] for v in lista if "FEMALE" == str(v.get("gender", "")).upper()), None)
        if hombre and mujer:
            _voces = {"A": hombre, "B": mujer, "estilo": "charla cálida y natural"}
    except Exception as e:  # noqa: BLE001
        log(f"No pude ver la biblioteca de voces: {e}")
    return _voces


def cortar(turnos, maximo=TROZO):
    """Agrupa turnos en tramos de hasta `maximo` caracteres: [[desde, hasta), ...]."""
    cortes, inicio, largo = [], 0, 0
    for i, (_, t) in enumerate(turnos):
        if i > inicio and largo + len(t) > maximo:
            cortes.append([inicio, i])
            inicio, largo = i, 0
        largo += len(t)
    cortes.append([inicio, len(turnos)])
    return cortes


def pcm_de(parte_inline):
    datos = base64.b64decode(parte_inline["data"])
    tipo = parte_inline.get("mimeType", "")
    if datos[:4] == b"RIFF":
        with wave.open(io.BytesIO(datos)) as w:
            return w.readframes(w.getnframes()), w.getframerate()
    m = re.search(r"rate=(\d+)", tipo)
    return datos, int(m.group(1)) if m else 24000


class Agotado(Exception):
    pass


_ultimo_pedido = 0.0
_pedidos = {}


def pedir_voz(modelo, turnos):
    """Un pedido a Gemini: devuelve (pcm, tasa)."""
    global _ultimo_pedido
    v = voces()
    cuerpo = {
        "contents": [{"role": "user", "parts": [
            {"text": t, "speech_metadata": {"speaker": q, "style": v["estilo"]}} for q, t in turnos]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": [
                {"speaker": "A", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": v["A"]}}},
                {"speaker": "B", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": v["B"]}}},
            ]}},
        },
    }
    for intento in range(4):
        if _pedidos.get(modelo, 0) >= MAX_PEDIDOS_VOZ:
            raise Agotado(modelo)
        espera = _ultimo_pedido + PAUSA_VOZ - time.time()
        if espera > 0:
            time.sleep(espera)
        _ultimo_pedido = time.time()
        _pedidos[modelo] = _pedidos.get(modelo, 0) + 1
        r = requests.post(f"{GEMINI}/models/{modelo}:generateContent", json=cuerpo,
                          headers={"x-goog-api-key": CLAVE}, timeout=600)
        if r.status_code == 200:
            datos, tasa = bytearray(), 24000
            for p in r.json()["candidates"][0]["content"]["parts"]:
                if p.get("inlineData"):
                    pcm, tasa = pcm_de(p["inlineData"])
                    datos.extend(pcm)
            if datos:
                return bytes(datos), tasa
            log(f"    {modelo}: respuesta sin audio")
            continue
        log(f"    {modelo}: HTTP {r.status_code} {r.text[:300]}")
        if r.status_code == 429:
            if cuota_diaria(r):
                raise Agotado(modelo)
            time.sleep(espera_sugerida(r))
            continue
        if r.status_code in (500, 503, 504):
            time.sleep(30)
            continue
        if r.status_code == 400 and v["A"] != VOZ_A and "voice" in r.text.lower():
            log("    las voces de la biblioteca no van con este modelo; uso Puck y Kore")
            v.update({"A": VOZ_A, "B": VOZ_B, "estilo": "charla cálida y natural, con acento rioplatense"})
            return pedir_voz(modelo, turnos)
        raise RuntimeError(f"{modelo}: HTTP {r.status_code}")
    raise RuntimeError(f"{modelo}: no devolvió audio")


def a_mp3(pcm: bytes, tasa: int) -> bytes:
    pcm = pcm + b"\x00\x00" * int(tasa * 0.35)
    cod = lameenc.Encoder()
    cod.set_bit_rate(64)
    cod.set_in_sample_rate(tasa)
    cod.set_channels(1)
    cod.set_quality(2)
    return bytes(cod.encode(pcm)) + bytes(cod.flush())


def duracion_mp3(datos: bytes) -> float:
    with tempfile.NamedTemporaryFile(suffix=".mp3") as f:
        f.write(datos)
        f.flush()
        return MP3(f.name).info.length


# ---------------------------------------------------------------- estado de cada libro

def clave_de(texto):
    return hashlib.sha256(texto.encode()).hexdigest()[:10]


def guardar(rel, estado):
    resumen = estado.get("plan", {}).get("titulo") or estado["fuente"].get("nombre") or "Lectura"
    partes = estado.get("partes", [])
    hechas = sum(1 for p in partes if p.get("audio_listo"))
    cuerpo = (f"Lecturas (en preparación, borrador privado): {resumen}\n"
              f"Fase: {estado['fase']}. Partes con audio: {hechas} de {len(partes)}.\n\n"
              "<!-- estado\n" + json.dumps(estado, ensure_ascii=False) + "\n-->")
    gh("PATCH", f"/releases/{rel['id']}", json={"body": cuerpo})
    rel["body"] = cuerpo


def nuevo_trabajo(fuente, prueba=False):
    clave = clave_de(fuente.get("id") or fuente.get("url"))
    estado = {"version": 1, "clave": clave, "fuente": fuente, "prueba": prueba,
              "visto": ahora().isoformat(timespec="seconds"), "fase": "en_cola", "errores": []}
    rel = crear_release(f"{PREF_TRABAJO}{clave}", f"Lectura en preparación {clave}", "", True)
    guardar(rel, estado)
    return rel, estado


def anotar_error(rel, estado, e):
    estado.setdefault("errores", []).append(f"{ahora():%Y-%m-%d %H:%M} {str(e)[:300]}")
    estado["errores"] = estado["errores"][-6:]
    estado["fallos"] = estado.get("fallos", 0) + 1
    if estado["fallos"] >= 8:
        estado["fase"] = "error"
        log(f"::error::Lectura {estado['clave']}: falló muchas veces, la dejo de lado")
    guardar(rel, estado)


def cargar_material(estado):
    f = estado["fuente"]
    if f["tipo"] == "url":
        r = requests.get(f["url"], headers=AGENTE, timeout=300)
        r.raise_for_status()
        tipo, datos = tipo_de(r.content, f["url"])
        if tipo == "texto":
            datos = sin_licencia_gutenberg(datos)
            if f.get("como_pdf"):
                try:
                    return Material("pdf", texto_a_pdf(datos[:f.get("limite", 60000)]), f["url"])
                except Exception as e:  # noqa: BLE001
                    log(f"No pude armar el PDF de prueba ({e}); sigo con el texto")
            datos = datos[:f.get("limite", 10 ** 9)]
        return Material(tipo, datos, f["url"])
    tipo, datos = bajar_de_drive(f)
    if tipo == "texto" and len(datos.strip()) < 1500:
        estado["pedido"] = datos.strip()[:1400]
        return None   # solo el título: se arma con lo publicado
    return Material(tipo, datos, f.get("nombre", ""))


def sin_licencia_gutenberg(texto):
    m = re.search(r"\*\*\* ?START OF.*?\*\*\*", texto)
    if m:
        texto = texto[m.end():]
    m = re.search(r"\*\*\* ?END OF", texto)
    return texto[:m.start()] if m else texto


def texto_a_pdf(texto):
    """Solo para la prueba: arma un PDF con un texto de dominio público."""
    from fpdf import FPDF
    pdf = FPDF(format="A5")
    fuente = "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"
    pdf.add_font("serif", fname=fuente)
    pdf.set_font("serif", size=10)
    pdf.set_auto_page_break(True, margin=18)
    pdf.add_page()
    for parrafo in re.split(r"\n\s*\n", texto):
        parrafo = re.sub(r"\s+", " ", parrafo).strip()
        if parrafo:
            pdf.multi_cell(0, 5, parrafo)
            pdf.ln(2)
    return bytes(pdf.output())


def avanzar(rel, estado, oyente, material_cache):
    """Hace lo que se pueda con un libro. Devuelve False si se agotó la cuota de texto."""
    prueba = estado.get("prueba", False)
    clave = estado["clave"]

    def material():
        if clave not in material_cache:
            material_cache[clave] = cargar_material(estado)
        return material_cache[clave]

    if estado["fase"] in ("en_cola", "plan"):
        log(f"[{clave}] armando el plan")
        mat = material()
        nombre = "" if estado["fuente"]["tipo"] == "url" else estado["fuente"].get("nombre", "")
        plan = pedir_plan(mat, oyente, prueba, estado.get("pedido", ""), nombre)
        estado["plan"] = {k: plan.get(k) for k in ("titulo", "autor", "anio", "resumen")}
        estado["plan"]["partes"] = plan["partes"]
        estado["sin_texto"] = mat is None
        estado["partes"] = [{"numero": p["numero"], "guion": False, "audio_listo": False}
                            for p in plan["partes"]]
        estado["fase"] = "guiones"
        guardar(rel, estado)
        log(f"[{clave}] plan: {plan.get('titulo')} de {plan.get('autor')}, "
            f"{len(plan['partes'])} partes")

    if estado["fase"] == "guiones":
        plan = estado["plan"]
        for parte in estado["partes"]:
            if parte["guion"]:
                continue
            datos_parte = plan["partes"][parte["numero"] - 1]
            log(f"[{clave}] guion de la parte {parte['numero']}")
            mat = None if estado.get("sin_texto") else material()
            turnos = escribir_guion(plan, datos_parte, oyente, mat, prueba)
            texto = "\n".join(f"{q}: {t}" for q, t in turnos)
            subir_asset(rel, f"guion-p{parte['numero']}.txt", texto.encode(), "text/plain")
            parte.update({"guion": True, "palabras": palabras(turnos), "turnos": len(turnos),
                          "caracteres": sum(len(t) for _, t in turnos),
                          "cortes": cortar(turnos), "hechos": [], "modelo": None})
            guardar(rel, estado)
            log(f"[{clave}] parte {parte['numero']}: {parte['palabras']} palabras, "
                f"{len(parte['cortes'])} pedidos de voz")
        estado["fase"] = "audio"
        guardar(rel, estado)


def hacer_audio(rel, estado, agotados):
    """Genera tramos de audio con la cuota que quede. Devuelve True si avanzó algo."""
    avanzo = False
    for parte in estado.get("partes", []):
        if parte.get("audio_listo") or not parte.get("guion"):
            continue
        modelos = [parte["modelo"]] if parte.get("modelo") else MODELOS_VOZ
        modelos = [m for m in modelos if m not in agotados]
        if not modelos:
            continue
        modelo = modelos[0]
        guion = bajar_asset(asset(rel, f"guion-p{parte['numero']}.txt")).decode()
        turnos = turnos_de(guion)
        hechos = {tuple(h) for h in parte["hechos"]}
        i = 0
        while i < len(parte["cortes"]):
            desde, hasta = parte["cortes"][i]
            if (desde, hasta) in hechos:
                i += 1
                continue
            tramo = turnos[desde:hasta]
            caracteres = sum(len(t) for _, t in tramo)
            log(f"[{estado['clave']}] parte {parte['numero']}, turnos {desde}-{hasta} "
                f"({caracteres} caracteres) con {modelo}")
            try:
                pcm, tasa = pedir_voz(modelo, tramo)
            except Agotado:
                agotados.add(modelo)
                log(f"  {modelo}: sin cuota por hoy")
                guardar(rel, estado)
                break
            segundos = len(pcm) / 2 / tasa
            esperado = caracteres / CARACTERES_POR_SEGUNDO
            log(f"  audio de {segundos:.0f} s (esperaba unos {esperado:.0f} s)")
            if segundos < esperado * 0.45 and hasta - desde > 1:
                medio = desde + (hasta - desde) // 2
                log("  el audio parece cortado: parto el tramo en dos")
                parte["cortes"][i:i + 1] = [[desde, medio], [medio, hasta]]
                guardar(rel, estado)
                continue
            parte["modelo"] = modelo
            subir_asset(rel, f"audio-p{parte['numero']}-{desde:04d}-{hasta:04d}.mp3",
                        a_mp3(pcm, tasa), "audio/mpeg")
            parte["hechos"].append([desde, hasta])
            parte["segundos"] = parte.get("segundos", 0) + segundos
            hechos.add((desde, hasta))
            avanzo = True
            guardar(rel, estado)
            i += 1
        if all(tuple(c) in hechos for c in parte["cortes"]):
            parte["audio_listo"] = True
            guardar(rel, estado)
            log(f"[{estado['clave']}] parte {parte['numero']}: audio completo "
                f"({parte.get('segundos', 0) / 60:.1f} min)")
    if estado.get("partes") and all(p.get("audio_listo") for p in estado["partes"]):
        estado["fase"] = "listo"
        guardar(rel, estado)
        log(f"[{estado['clave']}] listo para publicar")
    return avanzo


# ---------------------------------------------------------------- publicar

def slug(texto, largo=40):
    t = unicodedata.normalize("NFKD", texto or "lectura").encode("ascii", "ignore").decode()
    t = re.sub(r"[^A-Za-z0-9]+", "-", t).strip("-").lower()
    return (t[:largo].rstrip("-")) or "lectura"


def publicar(rel, estado, fecha: dt.date):
    plan = estado["plan"]
    n = len(estado["partes"])
    titulo = plan.get("titulo") or estado["fuente"].get("nombre") or "Lectura"
    tag = f"{PREF_PUBLICADO}{fecha:%Y%m%d}-{estado['clave']}"
    episodios = []
    archivos = []
    for parte in estado["partes"]:
        trozos = sorted((a for a in rel["assets"]
                         if a["name"].startswith(f"audio-p{parte['numero']}-")),
                        key=lambda a: a["name"])
        datos = b"".join(bajar_asset(a) for a in trozos)
        nombre = f"{slug(titulo)}-parte-{parte['numero']}.mp3" if n > 1 else f"{slug(titulo)}.mp3"
        datos_parte = plan["partes"][parte["numero"] - 1]
        ideas = "; ".join(datos_parte.get("ideas", [])[:4])
        if n > 1:
            titulo_ep = f"{titulo} (parte {parte['numero']} de {n}): {datos_parte.get('titulo', '')}"
        else:
            titulo_ep = titulo
        resumen = (f"{plan.get('autor') or ''}. {datos_parte.get('capitulos') or ''}. {ideas}"
                   ).strip(" .")
        if estado.get("sin_texto"):
            resumen = "Armado con lo publicado sobre la obra, sin el texto completo. " + resumen
        episodios.append({"parte": parte["numero"], "titulo": titulo_ep, "resumen": resumen[:900],
                          "archivo": nombre, "bytes": len(datos),
                          "segundos": round(duracion_mp3(datos))})
        archivos.append((nombre, datos))
    meta = {"libro": titulo, "autor": plan.get("autor"), "fecha": fecha.isoformat(),
            "resumen": (plan.get("resumen") or "")[:1500], "episodios": episodios}
    cuerpo = (f"{titulo}" + (f", de {plan['autor']}" if plan.get("autor") else "") +
              f". {n} {'partes' if n > 1 else 'episodio'}.\n\n"
              "<!-- lectura\n" + json.dumps(meta, ensure_ascii=False) + "\n-->")
    publicado = crear_release(tag, f"Lecturas: {titulo}"[:120], cuerpo, True)
    for nombre, datos in archivos:
        subir_asset(publicado, nombre, datos, "audio/mpeg")
    gh("PATCH", f"/releases/{publicado['id']}", json={"draft": False})
    log(f"Publicado {tag}: {', '.join(n for n, _ in archivos)}")
    # El trabajo queda como borrador con el plan y los guiones; los tramos de audio se borran.
    for a in list(rel["assets"]):
        if a["name"].startswith("audio-p"):
            gh("DELETE", f"/releases/assets/{a['id']}")
    estado["fase"] = "publicado"
    estado["publicado"] = tag
    guardar(rel, estado)


def publicados(todas):
    lista = []
    for r in todas:
        if r["draft"] or not r["tag_name"].startswith(PREF_PUBLICADO):
            continue
        meta = datos_del_cuerpo(r["body"], "lectura")
        if meta:
            lista.append((r, meta))
    return lista


# ---------------------------------------------------------------- acciones

def trabajos(todas):
    lista = []
    for r in todas:
        if r["draft"]:   # los borradores aparecen como "untagged-...": se reconocen por el cuerpo
            estado = datos_del_cuerpo(r["body"], "estado")
            if estado:
                lista.append((r, estado))
    lista.sort(key=lambda x: x[1]["visto"])
    return lista


def trabajar():
    todas = releases()
    _, config = leer_config(todas)
    oyente = config.get("oyente") or OYENTE_GENERICO
    carpeta = os.environ.get("CARPETA", "").strip() or config.get("carpeta_drive") or CARPETA_LECTURAS
    lista = trabajos(todas)

    # 1. Archivos nuevos de la carpeta.
    if carpeta:
        archivos = listar_carpeta(carpeta)
        if archivos is not None:
            conocidos = {e["fuente"].get("id") for _, e in lista}
            for f in archivos:
                if f["id"] in conocidos:
                    continue
                log(f"Nuevo en la carpeta: {f['nombre']}")
                fuente = {"tipo": "drive", "id": f["id"], "nombre": f["nombre"], "clase": f["clase"]}
                lista.append(nuevo_trabajo(fuente))
            presentes = {f["id"] for f in archivos}
            for rel, estado in lista:
                if (estado["fuente"]["tipo"] == "drive" and estado["fuente"]["id"] not in presentes
                        and estado["fase"] in ("en_cola", "plan")):
                    log(f"[{estado['clave']}] ya no está en la carpeta: lo saco de la cola")
                    estado["fase"] = "quitado"
                    guardar(rel, estado)
    else:
        log("::warning::Falta la carpeta de Drive (acción configurar).")

    if not CLAVE:
        log("::error::Falta la clave de Gemini (GEMINI_API_KEY)")
        return
    activos = [(r, e) for r, e in lista if e["fase"] in ("en_cola", "plan", "guiones", "audio")]

    # 2. Planes y guiones, en orden de llegada.
    material_cache = {}
    for rel, estado in activos:
        try:
            avanzar(rel, estado, oyente, material_cache)
        except SinCuota as e:
            log(f"{e}; sigo en la próxima corrida")
            break
        except Exception as e:  # noqa: BLE001
            log(f"::warning::[{estado['clave']}] {e!r}")
            anotar_error(rel, estado, e)

    # 3. Audio con la cuota del día, también en orden de llegada.
    agotados = set()
    for rel, estado in activos:
        if estado["fase"] != "audio":
            continue
        try:
            hacer_audio(rel, estado, agotados)
        except Exception as e:  # noqa: BLE001
            log(f"::warning::[{estado['clave']}] audio: {e!r}")
            anotar_error(rel, estado, e)
        if len(agotados) >= len(MODELOS_VOZ):
            break

    # 4. Los sábados, publicar el primer libro completo (uno por sábado).
    hoy = ahora()
    if hoy.weekday() == 5 and hoy.time() >= HORA_PUBLICACION:
        if any(m.get("fecha") == hoy.date().isoformat() for _, m in publicados(releases())):
            log("Hoy ya salió un libro.")
            return
        listos = [(r, e) for r, e in trabajos(releases()) if e["fase"] == "listo"]
        if listos:
            rel, estado = listos[0]
            publicar(rel, estado, hoy.date())
            avisar_al_podcast()
        else:
            log("Sábado sin ningún libro listo para publicar.")
    resumen_cola(trabajos(releases()))


def resumen_cola(lista):
    for _, e in lista:
        if e["fase"] in ("publicado", "quitado"):
            continue
        partes = e.get("partes", [])
        log(f"Cola: {(e.get('plan') or {}).get('titulo') or e['fuente'].get('nombre')} -> {e['fase']}"
            f" ({sum(1 for p in partes if p.get('audio_listo'))}/{len(partes)} partes con audio)")


def prueba(url):
    fuente = {"tipo": "url", "url": url, "nombre": "Prueba", "como_pdf": url.endswith(".txt") or
              "txt" in url, "limite": 60000}
    todas = releases()
    _, config = leer_config(todas)
    oyente = config.get("oyente") or OYENTE_GENERICO
    clave = clave_de(url)
    previo = [(r, e) for r, e in trabajos(todas) if e["clave"] == clave and e["fase"] != "publicado"]
    rel, estado = previo[0] if previo else nuevo_trabajo(fuente, prueba=True)
    avanzar(rel, estado, oyente, {})
    agotados = set()
    hacer_audio(rel, estado, agotados)
    if estado["fase"] != "listo":
        raise SystemExit(f"La prueba no terminó el audio (fase {estado['fase']})")
    publicar(rel, estado, ahora().date())
    avisar_al_podcast()


def rehacer(clave):
    """Vuelve a armar un libro desde cero (plan, guiones y audio)."""
    for rel, estado in trabajos(releases()):
        if estado["clave"] != clave:
            continue
        for a in list(rel.get("assets", [])):
            gh("DELETE", f"/releases/assets/{a['id']}")
        rel["assets"] = []
        nuevo = {k: estado[k] for k in ("version", "clave", "fuente", "prueba", "visto")}
        nuevo.update({"fase": "en_cola", "errores": []})
        guardar(rel, nuevo)
        log(f"[{clave}] vuelve a la cola para rehacerse")


def borrar(tag):
    for r in releases():
        if r["tag_name"] == tag:
            gh("DELETE", f"/releases/{r['id']}")
            log(f"Borrado el release {r['tag_name']}")
    try:
        gh("DELETE", f"/git/refs/tags/{tag}")
    except Exception:  # noqa: BLE001
        pass
    if tag.startswith(PREF_PUBLICADO):
        clave = tag.rsplit("-", 1)[-1]
        for r, e in trabajos(releases()):
            if e["clave"] == clave:
                gh("DELETE", f"/releases/{r['id']}")
                log(f"Borrado también el trabajo de {clave}")
        avisar_al_podcast()


# ---------------------------------------------------------------- feed

def duracion(seg):
    seg = int(seg)
    return f"{seg // 3600:d}:{seg % 3600 // 60:02d}:{seg % 60:02d}"


def armar_feed(base):
    sitio = SITIO / CARPETA_WEB
    if sitio.exists():
        shutil.rmtree(sitio)
    sitio.mkdir(parents=True)
    portada = RAIZ / CARPETA_WEB / "portada.png"
    if portada.exists():
        shutil.copy(portada, sitio / "portada.png")
    episodios = []
    for rel, meta in publicados(releases()):
        fecha = dt.date.fromisoformat(meta["fecha"])
        urls = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
        n = len(meta["episodios"])
        for ep in meta["episodios"]:
            if ep["archivo"] not in urls:
                continue
            # La parte 1 queda arriba: un minuto más tarde que la 2, y así.
            pub = dt.datetime.combine(fecha, dt.time(7, 0), ZONA) + dt.timedelta(
                minutes=n - ep["parte"])
            episodios.append({**ep, "url": urls[ep["archivo"]], "pub": pub,
                              "guid": f"{rel['tag_name']}-{ep['parte']}"})
    episodios.sort(key=lambda e: e["pub"], reverse=True)
    items = []
    for ep in episodios:
        items.append(f"""    <item>
      <title>{escape(ep['titulo'])}</title>
      <description>{escape(ep['resumen'])}</description>
      <itunes:summary>{escape(ep['resumen'])}</itunes:summary>
      <enclosure url="{escape(ep['url'])}" length="{ep['bytes']}" type="audio/mpeg"/>
      <guid isPermaLink="false">{escape(ep['guid'])}</guid>
      <pubDate>{email.utils.format_datetime(ep['pub'])}</pubDate>
      <itunes:duration>{duracion(ep['segundos'])}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>
      <itunes:episodeType>full</itunes:episodeType>
    </item>""")
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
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
    <itunes:category text="Education"/>
    <itunes:explicit>false</itunes:explicit>
    <itunes:type>episodic</itunes:type>
    <itunes:block>Yes</itunes:block>
    <lastBuildDate>{email.utils.format_datetime(ahora())}</lastBuildDate>
{chr(10).join(items)}
  </channel>
</rss>
"""
    (sitio / "feed.xml").write_text(feed, encoding="utf-8")
    filas = "\n".join(f'<li><a href="{html.escape(e["url"])}">{html.escape(e["titulo"])}</a> '
                      f'({duracion(e["segundos"])})</li>' for e in episodios)
    (sitio / "index.html").write_text(f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{TITULO}</title></head>
<body style="font-family:system-ui;max-width:40rem;margin:2rem auto;padding:0 1rem">
<h1>{TITULO}</h1>
<p>Para escucharlo en Podcasts: <code>{html.escape(base)}feed.xml</code></p>
<ul>
{filas}
</ul></body></html>
""", encoding="utf-8")
    log(f"Lecturas: feed con {len(episodios)} episodios")


# ---------------------------------------------------------------- principal

def preparar():
    global REPO, API
    REPO = os.environ["GITHUB_REPOSITORY"]
    API = f"https://api.github.com/repos/{REPO}"
    S.headers.update({"Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                      "Accept": "application/vnd.github+json",
                      "X-GitHub-Api-Version": "2022-11-28"})
    dueno, nombre = REPO.split("/")
    return os.environ.get("BASE_URL", f"https://{dueno.lower()}.github.io/{nombre}/")


def main():
    base = preparar()
    args = sys.argv[1:]
    if "--feed" in args:
        for intento in range(3):
            try:
                armar_feed(base + CARPETA_WEB + "/")
                return
            except Exception as e:  # noqa: BLE001
                log(f"::warning::No pude armar el feed de Lecturas: {e}")
                time.sleep(10)
        shutil.rmtree(SITIO / CARPETA_WEB, ignore_errors=True)
        return
    if "--configurar" in args:
        configurar()
    elif "--prueba" in args:
        prueba(args[args.index("--prueba") + 1])
    elif "--rehacer" in args:
        rehacer(args[args.index("--rehacer") + 1])
        trabajar()
    elif "--borrar" in args:
        borrar(args[args.index("--borrar") + 1])
    else:
        trabajar()


if __name__ == "__main__":
    main()

"""Voces de Gemini para las noticias en formato charla (líneas A: y B:).

Usa la API gratuita de Gemini con la clave GEMINI_API_KEY (secreto del repo).
El nivel gratis permite pocos pedidos por minuto y por día, así que el texto se
manda en pocos trozos grandes, con pausas entre pedidos. Si algo falla, quien
llama vuelve a las voces de edge-tts.
"""

import base64
import os
import re
import time
from pathlib import Path

import lameenc
import requests

CLAVE = os.environ.get("GEMINI_API_KEY", "").strip()
MODELO = os.environ.get("GEMINI_TTS_MODEL", "").strip()
VOZ_GEMINI_A = os.environ.get("VOZ_GEMINI_A", "Puck")    # él
VOZ_GEMINI_B = os.environ.get("VOZ_GEMINI_B", "Kore")    # ella
MAX_CARACTERES = int(os.environ.get("GEMINI_TROZO", "2600"))
PAUSA_ENTRE_PEDIDOS = int(os.environ.get("GEMINI_PAUSA", "35"))
MAX_PEDIDOS = int(os.environ.get("GEMINI_MAX_PEDIDOS", "9"))
PREFERIDOS = ["gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"]
BASE = "https://generativelanguage.googleapis.com/v1beta"
INDICACION = (
    "Leé en voz alta esta charla de un podcast de noticias de Argentina, con acento "
    "rioplatense, tono cálido y natural, y ritmo de conversación entre dos conductores "
    "que se conocen bien. A es un hombre y B es una mujer. No leas las letras A y B.\n\n")


def disponible() -> bool:
    return bool(CLAVE)


def _modelos(sesion):
    if MODELO:
        return [MODELO]
    r = sesion.get(f"{BASE}/models", params={"pageSize": 200}, timeout=30)
    r.raise_for_status()
    nombres = [m["name"].split("/", 1)[1] for m in r.json().get("models", [])
               if "tts" in m["name"].lower()
               and "generateContent" in m.get("supportedGenerationMethods", ["generateContent"])]

    def orden(n):
        version = [int(x) for x in re.findall(r"\d+", n)[:2]] or [0]
        return ("flash" not in n, "pro" in n, [-v for v in version])
    nombres.sort(key=orden)
    # Este modelo acepta la charla de dos voces tal como la mandamos; los más
    # nuevos piden otro formato (speech_metadata), así que van después.
    for preferido in reversed(PREFERIDOS):
        if preferido in nombres:
            nombres.remove(preferido)
            nombres.insert(0, preferido)
    if not nombres:
        raise RuntimeError("La API no ofrece ningún modelo de voz (tts)")
    return nombres


def _trozos(segmentos):
    """segmentos: [(quien, texto)] con quien en {"A","B"}. Devuelve textos de charla."""
    lineas = []
    for quien, texto in segmentos:
        for parrafo in [p.strip() for p in texto.split("\n\n") if p.strip()]:
            while len(parrafo) > MAX_CARACTERES:
                corte = parrafo.rfind(". ", 0, MAX_CARACTERES)
                corte = corte + 1 if corte > 0 else MAX_CARACTERES
                lineas.append(f"{quien}: {parrafo[:corte].strip()}")
                parrafo = parrafo[corte:].strip()
            lineas.append(f"{quien}: {parrafo}")
    trozos, actual = [], ""
    for l in lineas:
        if actual and len(actual) + len(l) + 1 > MAX_CARACTERES:
            trozos.append(actual)
            actual = l
        else:
            actual = f"{actual}\n{l}" if actual else l
    if actual:
        trozos.append(actual)
    return trozos


def _pedir(sesion, modelo, texto):
    cuerpo = {
        "contents": [{"parts": [{"text": INDICACION + texto}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": [
                {"speaker": "A", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": VOZ_GEMINI_A}}},
                {"speaker": "B", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": VOZ_GEMINI_B}}},
            ]}},
        },
    }
    r = sesion.post(f"{BASE}/models/{modelo}:generateContent", json=cuerpo, timeout=300)
    if r.status_code != 200:
        raise requests.HTTPError(f"HTTP {r.status_code}: {r.text[:300]}", response=r)
    datos, tasa = bytearray(), 24000
    for parte in r.json()["candidates"][0]["content"]["parts"]:
        inline = parte.get("inlineData")
        if inline:
            m = re.search(r"rate=(\d+)", inline.get("mimeType", ""))
            tasa = int(m.group(1)) if m else tasa
            datos.extend(base64.b64decode(inline["data"]))
    if not datos:
        raise RuntimeError("Gemini no devolvió audio")
    return bytes(datos), tasa


def a_mp3(segmentos, destino: Path, log=print):
    sesion = requests.Session()
    sesion.headers["x-goog-api-key"] = CLAVE
    modelos = _modelos(sesion)
    trozos = _trozos(segmentos)
    log(f"  Gemini: {len(trozos)} trozos, modelos posibles {modelos[:3]}")
    pcm, tasa, pedidos, modelo = bytearray(), 24000, 0, modelos[0]
    for i, trozo in enumerate(trozos, 1):
        for intento in range(1, 4):
            if pedidos >= MAX_PEDIDOS:
                raise RuntimeError("Se terminaron los pedidos previstos para hoy")
            if pedidos:
                time.sleep(PAUSA_ENTRE_PEDIDOS)
            pedidos += 1
            try:
                datos, tasa = _pedir(sesion, modelo, trozo)
                break
            except requests.HTTPError as e:
                codigo = e.response.status_code if e.response is not None else 0
                log(f"  Gemini trozo {i}: {e}")
                if codigo == 429 and intento < 3:
                    time.sleep(60)
                    continue
                if codigo in (400, 403, 404) and i == 1 and modelo != modelos[-1]:
                    modelo = modelos[modelos.index(modelo) + 1]
                    log(f"  Gemini: pruebo con {modelo}")
                    continue
                raise
            except (requests.RequestException, KeyError, IndexError, RuntimeError) as e:
                log(f"  Gemini trozo {i}: {e!r}")
                if intento == 3:
                    raise
        pcm.extend(datos)
        pcm.extend(b"\x00\x00" * int(tasa * 0.35))   # respiro entre trozos
        log(f"  Gemini trozo {i}/{len(trozos)} listo ({modelo})")
    codificador = lameenc.Encoder()
    codificador.set_bit_rate(64)
    codificador.set_in_sample_rate(tasa)
    codificador.set_channels(1)
    codificador.set_quality(2)
    destino.write_bytes(bytes(codificador.encode(bytes(pcm))) + bytes(codificador.flush()))

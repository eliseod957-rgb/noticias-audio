# Noticias de la mañana

Podcast diario con el resumen de noticias, leído con la voz argentina gratuita de Microsoft (es-AR-ElenaNeural, a través de edge-tts).

## Cómo funciona

1. Cada mañana se sube el resumen del día como texto en `textos/AAAA-MM-DD.txt` (texto plano en UTF-8, sin título ni lista de fuentes).
2. Al llegar el archivo, GitHub Actions lo convierte en MP3, arma el feed del podcast y lo publica en GitHub Pages.
3. La app Podcasts del iPhone ve el episodio nuevo y lo baja.

Feed para suscribirse: `https://eliseod957-rgb.github.io/noticias-audio/feed.xml`

## Detalles

- Los MP3 se guardan como borradores de release (no ocupan lugar en el repositorio ni mandan avisos) y se conservan los últimos 14 días.
- Si se vuelve a subir el texto de un día con cambios, el audio de ese día se rehace.
- Para rehacer todo a mano: pestaña **Actions** > **Podcast de noticias** > **Run workflow**.
- La voz y la velocidad se cambian con las variables `VOZ` y `VELOCIDAD` en `scripts/generar.py`.

# Noticias de la mañana

Podcast diario con el resumen de noticias, leído con la voz argentina gratuita de Microsoft (es-AR-ElenaNeural, a través de edge-tts), y episodios de inversiones para la caminata, leídos a dos voces (es-AR-TomasNeural para A y es-AR-ElenaNeural para B).

## Cómo funciona

1. Cada mañana se sube el resumen del día como texto en `textos/AAAA-MM-DD.txt` (texto plano en UTF-8, sin título ni lista de fuentes).
2. Al llegar el archivo, GitHub Actions lo convierte en MP3, arma el feed del podcast y lo publica en GitHub Pages.
3. La app Podcasts del iPhone ve el episodio nuevo y lo baja.

Feed para suscribirse: `https://eliseod957-rgb.github.io/noticias-audio/feed.xml`

## Podcast aparte: Inversiones con mi analista

Feed: `https://eliseod957-rgb.github.io/noticias-audio/inversiones/feed.xml`

1. Se sube el guion como `guiones/podcast-NN.md` (NN = número del episodio). Es el formato del analista: primera línea `PODCAST NN DE TT: TÍTULO (lunes 21/12/2026, 5 a 8 minutos)`, secciones entre líneas de guiones y diálogo con `A:` y `B:`.
2. Cada episodio sale el día que dice su primera línea, a las 6 de la mañana (la corrida de las 6 lo arma). Antes de ese día no aparece.
3. El audio es a dos voces (Gemini si hay clave, si no edge-tts) y deja afuera las reglas del encabezado, las marcas como `[P]` o `[M, fuente]`, las líneas de separación, "Datos a verificar" y el texto para NotebookLM.
4. No se borra nunca un episodio. Lo arma `scripts/inversiones.py`.

## Detalles

- Los MP3 se guardan como borradores de release (no ocupan lugar en el repositorio ni mandan avisos) y de noticias queda solo el episodio más reciente: los de días anteriores se borran solos.
- Si se vuelve a subir el texto de un día con cambios, el audio de ese día se rehace.
- Para rehacer todo a mano: pestaña **Actions** > **Podcast de noticias** > **Run workflow**.
- La voz y la velocidad se cambian con las variables `VOZ` y `VELOCIDAD` en `scripts/generar.py`.

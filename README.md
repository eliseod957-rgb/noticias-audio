# Noticias de la mañana

Podcast diario con el resumen de noticias, leído con la voz argentina gratuita de Microsoft (es-AR-ElenaNeural, a través de edge-tts), y episodios de inversiones para la caminata, leídos a dos voces (es-AR-TomasNeural para A y es-AR-ElenaNeural para B).

## Cómo funciona

1. Cada mañana se sube el resumen del día como texto en `textos/AAAA-MM-DD.txt` (texto plano en UTF-8, sin título ni lista de fuentes).
2. Al llegar el archivo, GitHub Actions lo convierte en MP3, arma el feed del podcast y lo publica en GitHub Pages.
3. La app Podcasts del iPhone ve el episodio nuevo y lo baja.

Feed para suscribirse: `https://eliseod957-rgb.github.io/noticias-audio/feed.xml`

## Episodios de inversiones

1. Se sube el guion como `guiones/AAAA-MM-DD-podcast-NN.md` (la fecha es la del día en que se sube y NN el número del episodio). Es el mismo formato de guion que usa el analista para NotebookLM: primera línea `PODCAST NN DE TT: TÍTULO (día, duración)`, secciones entre líneas de guiones y diálogo con `A:` y `B:`.
2. El audio se arma solo: lee el título, las secciones y el diálogo, y deja afuera las reglas del encabezado, las marcas como `[P]` o `[M, fuente]`, la sección "Datos a verificar" y el texto para personalizar en NotebookLM.
3. En el feed aparece como "Inversiones NN: título". Se conservan los últimos 15 guiones.

## Detalles

- Los MP3 se guardan como borradores de release (no ocupan lugar en el repositorio ni mandan avisos) y de noticias queda solo el episodio más reciente: los de días anteriores se borran solos.
- Si se vuelve a subir el texto de un día con cambios, el audio de ese día se rehace.
- Para rehacer todo a mano: pestaña **Actions** > **Podcast de noticias** > **Run workflow**.
- La voz y la velocidad se cambian con las variables `VOZ` y `VELOCIDAD` en `scripts/generar.py`.

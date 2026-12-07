# Reportes de CS2

`main.py` es el unico punto de entrada. Sin argumentos sincroniza, valida, exporta
y genera automaticamente las graficas y `export/report/cs2_informe.pdf` con Quarto.

```bash
python -m pip install -r requirements.txt
python main.py
```

Para procesar un perfil adicional, pasa su vanity, SteamID64 o URL publica. Los
datos se guardan en una base y carpeta de exportacion separadas por SteamID64,
sin mezclarse con el perfil configurado en `.env`:

```bash
python main.py --os "perfilsteam"
python main.py --os "76561198000000001"
python main.py --os "https://steamcommunity.com/id/perfilsteam/"
```

Resolver un vanity requiere `STEAM_API_KEY`; las llamadas a Steam y Leetify
tambien dependen de que el perfil sea publico y la API permita consultarlo.

Para ver los comandos opcionales:

```bash
python main.py --help
```

`python main.py report` regenera el informe con la base de datos local, sin
sincronizar con las API. Tambien se guardan la fuente Quarto
(`export/report/cs2_report.qmd`) y las graficas en `export/report/charts/`.
Si Quarto no esta instalado, esos archivos se generan igualmente y se informa
el requisito pendiente.

En `leetify_matches.csv`, `rating` se conserva por compatibilidad y contiene
el decimal original de la API; `leetify_rating_raw` lo identifica explícitamente
y `leetify_rating_points` lo presenta multiplicado por 100. El informe muestra
el Leetify Rating en puntos, centrado en cero; Aim, Positioning y Utility del
perfil conservan su escala de 0 a 100.
`leetify_profile_snapshots.csv` mantiene los ratings originales y agrega columnas
`*_points` para los ratings centrados en cero; `analysis_bundle.json` conserva
`ratings` originales y agrega `ratings_display` con valor y unidad.

## Dependencias para PDF

Instala [Quarto](https://quarto.org/docs/get-started/) y despues su distribucion
LaTeX para PDF:

```bash
quarto install tinytex
```

Los subcomandos `sync`, `validate`, `analyze`, `export`, `status`, `dump` y `run`
siguen disponibles a traves de `main.py`.

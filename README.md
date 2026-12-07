# CS2 Info Scraper

Herramienta en Python para sincronizar estadísticas de Counter-Strike 2 desde la Steam Web API y la API pública de Leetify, validar la calidad de los datos en SQLite, exportar archivos CSV/JSON y generar un informe en PDF con gráficas usando Quarto.

## Requisitos

- Python 3.10+
- Dependencias Python:
  ```bash
  python -m pip install -r requirements.txt
  ```
- Opcional (para generar el PDF): [Quarto](https://quarto.org/docs/get-started/) y TinyTeX (`quarto install tinytex`).

## Configuración

1. Copia `.env.example` a `.env`:
   ```bash
   cp .env.example .env
   ```
2. Completa tus claves y perfil en `.env`:
   - `STEAM_API_KEY`: clave de Steam Web API.
   - `LEETIFY_API_KEY`: clave de Leetify API.
   - `STEAM_ID`: tu SteamID64 de 17 dígitos (recomendado) y/o `STEAM_VANITY` (opcional).
3. Asegúrate de que tu perfil de Steam tenga **Detalles del juego** en **Público**.

> **Privacidad:** `.gitignore` excluye `.env`, las bases de datos `*.db` y la carpeta `/export/` para evitar subir claves o datos personales al repositorio.

## Uso

Ejecuta el flujo completo (sincronizar, validar, exportar y generar reporte):

```bash
python main.py
```

Otros comandos útiles:

```bash
python main.py status     # Ver cuántos datos locales hay guardados
python main.py validate   # Validar identidad, rangos y cobertura
python main.py analyze    # Mostrar resumen en consola
python main.py export     # Exportar CSVs y analysis_bundle.json en ./export
python main.py report     # Regenerar gráficas y PDF sin consultar las APIs
python main.py --os "perfilsteam"  # Procesar otro perfil en una BD y carpeta aisladas
```

Consulta [REPORTING.md](REPORTING.md) para más detalles sobre las métricas, escalas y dependencias del reporte.

## Pruebas

```bash
python -m unittest discover -s tests -v
```

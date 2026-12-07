#!/usr/bin/env python3
"""Genera graficas y el informe PDF de rendimiento de CS2."""
import csv
import json
import shutil
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from .pipeline import PROFILE_RATINGS_0100, leetify_rating_points, profile_rating_display


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _date(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _read_matches(path):
    with path.open(newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    for row in rows:
        row["_date"] = _date(row.get("finished_at"))
        for field in ("kills", "deaths", "assists", "rounds_won", "rounds_lost",
                      "preaim", "reaction_ms"):
            row[field] = _number(row.get(field))
        raw_rating = row.get("leetify_rating_raw", row.get("rating"))
        row["rating"] = _number(raw_rating)
        row["leetify_rating_points"] = _number(
            row.get("leetify_rating_points"))
        if row["leetify_rating_points"] is None:
            row["leetify_rating_points"] = leetify_rating_points(row["rating"])
    return rows


def _summary(rows):
    outcomes = [str(row["outcome"]).lower() for row in rows if row.get("outcome")]
    wins = sum(value.startswith("win") for value in outcomes)
    losses = sum(value.startswith("loss") for value in outcomes)
    ties = sum(value.startswith(("tie", "draw")) for value in outcomes)

    def total(field):
        values = [row[field] for row in rows if row.get(field) is not None]
        return sum(values) if values else None

    kills, deaths = total("kills"), total("deaths")
    rating = _mean(rows, "rating")
    return {
        "matches": len(rows),
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "winrate": 100 * wins / len(outcomes) if outcomes else None,
        "kills": kills,
        "deaths": deaths,
        "assists": total("assists"),
        "kd": kills / deaths if kills is not None and deaths else None,
        "rating": rating,
        "leetify_rating_points": leetify_rating_points(rating),
    }


def _mean(rows, field):
    values = [row[field] for row in rows if row.get(field) is not None]
    return sum(values) / len(values) if values else None


def _fmt(value, digits=2):
    return "n/d" if value is None else f"{value:,.{digits}f}"


def _fmt_signed(value, digits=2):
    return "n/d" if value is None else f"{value:+,.{digits}f}"


def _cell(value):
    return str(value).replace("|", r"\|").replace("$", r"\$").replace("\n", " ")


def _table(headers, rows):
    if not rows:
        return "Sin datos suficientes."
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    lines.extend("| " + " | ".join(_cell(value) for value in row) + " |"
                 for row in rows)
    return "\n".join(lines)


def _map_summaries(rows):
    maps = defaultdict(list)
    for row in rows:
        maps[row.get("map") or "Sin mapa"].append(row)
    results = []
    for name, matches in maps.items():
        if len(matches) < 3:
            continue
        summary = _summary(matches)
        results.append({
            "map": name,
            **summary,
            "rating": _mean(matches, "rating"),
            "leetify_rating_points": _mean(matches, "leetify_rating_points"),
        })
    return sorted(results, key=lambda item: (
        item["winrate"] is None, item["winrate"] or 0, item["map"]))


def _save_charts(rows, maps, chart_dir, overall):
    plt.rcParams.update({"font.family": "DejaVu Sans", "axes.titleweight": "bold"})

    names = ["Victorias", "Derrotas", "Empates"]
    values = [overall["wins"], overall["losses"], overall["ties"]]
    fig, ax = plt.subplots(figsize=(7, 4))
    bars = ax.bar(names, values, color=["#2e8b57", "#c94c4c", "#e0a526"])
    ax.bar_label(bars, padding=3)
    ax.set_title("Resultados de partidas")
    ax.set_ylabel("Partidas")
    ax.set_ylim(0, max(values + [1]) * 1.18)
    fig.tight_layout()
    fig.savefig(chart_dir / "resultados.png", dpi=180)
    plt.close(fig)

    labels = ["Muestra completa", "10 previas", "10 recientes"]
    chronological = sorted(
        (row for row in rows if row["_date"] is not None),
        key=lambda row: row["_date"])
    windows = [rows, chronological[-20:-10], chronological[-10:]]
    fields = [("kills", "Kills", "#3b82f6"), ("deaths", "Deaths", "#ef4444"),
              ("assists", "Asistencias", "#22a06b")]
    positions = list(range(len(labels)))
    width = 0.24
    fig, ax = plt.subplots(figsize=(8, 4.5))
    for index, (field, label, color) in enumerate(fields):
        values = [_mean(window, field) for window in windows]
        values = [value or 0 for value in values]
        offset = (index - 1) * width
        bars = ax.bar([position + offset for position in positions], values,
                      width, label=label, color=color)
        ax.bar_label(bars, fmt="%.1f", padding=2, fontsize=8)
    ax.set_xticks(positions, labels)
    ax.set_ylabel("Promedio por partida")
    ax.set_title("Kills, deaths y asistencias por partida")
    ax.legend()
    fig.tight_layout()
    fig.savefig(chart_dir / "kda_promedio.png", dpi=180)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(8, max(3.5, 0.42 * len(maps))))
    if maps:
        ordered = list(reversed(maps))
        bars = ax.barh([item["map"] for item in ordered],
                       [item["winrate"] or 0 for item in ordered],
                       color="#5279b8")
        ax.bar_label(bars, labels=[
            f"{item['winrate']:.0f}% (n={item['matches']})"
            if item["winrate"] is not None else f"n/d (n={item['matches']})"
            for item in ordered], padding=4)
        ax.set_xlim(0, max(100, max(item["winrate"] or 0 for item in maps) * 1.2))
    else:
        ax.text(0.5, 0.5, "No hay mapas con 3 o mas partidas",
                ha="center", va="center", transform=ax.transAxes)
        ax.set_yticks([])
    ax.set_xlabel("Porcentaje de victorias")
    ax.set_title("Victorias por mapa (minimo 3 partidas)")
    fig.tight_layout()
    fig.savefig(chart_dir / "mapas.png", dpi=180)
    plt.close(fig)

    rated = [row for row in chronological if row.get("rating") is not None]
    fig, ax = plt.subplots(figsize=(9, 4.5))
    if rated:
        x = list(range(1, len(rated) + 1))
        ratings = [row["leetify_rating_points"] for row in rated]
        ax.plot(x, ratings, color="#7c4dff", alpha=0.45, label="LR por partida")
        averages = [
            sum(ratings[max(0, index - 4):index + 1]) /
            len(ratings[max(0, index - 4):index + 1])
            for index in range(len(ratings))
        ]
        ax.plot(x, averages, color="#4527a0", linewidth=2,
                label="Promedio movil de 5")
        ax.axhline(0, color="gray", linewidth=0.8, linestyle="--")
        ax.legend()
    else:
        ax.text(0.5, 0.5, "No hay ratings de partida",
                ha="center", va="center", transform=ax.transAxes)
        ax.set_xticks([])
    ax.set_title("Evolucion del Leetify Rating")
    ax.set_xlabel("Partidas en orden cronologico")
    ax.set_ylabel("Puntos LR (0 = promedio)")
    fig.tight_layout()
    fig.savefig(chart_dir / "rating.png", dpi=180)
    plt.close(fig)


def build_report_assets(export_dir, template_path):
    export_dir = Path(export_dir)
    bundle_path = export_dir / "analysis_bundle.json"
    matches_path = export_dir / "leetify_matches.csv"
    if not bundle_path.is_file() or not matches_path.is_file():
        raise FileNotFoundError(
            "Faltan analysis_bundle.json o leetify_matches.csv; ejecuta primero export.")

    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    analysis = bundle.get("analysis", {})
    rows = _read_matches(matches_path)
    if not rows:
        raise ValueError("No hay partidas para incluir en el informe.")

    dated_rows = sorted(
        (row for row in rows if row["_date"] is not None),
        key=lambda row: row["_date"])
    maps = _map_summaries(rows)
    overall = _summary(rows)
    report_dir = export_dir / "report"
    chart_dir = report_dir / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    _save_charts(rows, maps, chart_dir, overall)
    period = "fechas no disponibles"
    if dated_rows:
        period = (f"{dated_rows[0]['_date'].date()} a "
                  f"{dated_rows[-1]['_date'].date()}")
    outcomes = f"{overall['wins']}-{overall['losses']}-{overall['ties']}"
    executive = (
        f"Se analizaron **{overall['matches']} partidas** ({period}). "
        f"El balance es **{outcomes} W-L-E**, con **{_fmt(overall['winrate'], 1)}%** "
        f"de victorias. En la muestra: **{_fmt(overall['kills'], 0)} kills**, "
        f"**{_fmt(overall['deaths'], 0)} deaths** y "
        f"**{_fmt(overall['assists'], 0)} asistencias** "
        f"(K/D agregado: **{_fmt(overall['kd'])}**). "
        f"El Leetify Rating medio fue **{_fmt_signed(overall['leetify_rating_points'])} "
        f"puntos LR**."
    )

    windows = analysis.get("matches", {})
    recent_rows = []
    for title, key in (("10 recientes", "recent_10"), ("10 previas", "previous_10")):
        item = windows.get(key)
        if item:
            recent_rows.append([
                title, item.get("n"), f"{item.get('wins', 0)}-"
                f"{item.get('losses', 0)}-{item.get('ties', 0)}",
                f"{_fmt(item.get('winrate_pct'), 1)}%",
                f"{_fmt(item.get('kills'), 0)}/"
                f"{_fmt(item.get('deaths'), 0)}/"
                f"{_fmt(item.get('assists'), 0)}",
                _fmt(item.get("kd_ratio")),
                _fmt_signed(item.get(
                    "leetify_rating_points",
                    leetify_rating_points(item.get("rating")))),
            ])

    map_rows = [[
        item["map"], item["matches"],
        f"{item['wins']}-{item['losses']}-{item['ties']}",
        f"{_fmt(item['winrate'], 1)}%",
        f"{_fmt(item['kills'], 0)}/{_fmt(item['deaths'], 0)}/"
        f"{_fmt(item['assists'], 0)}",
        _fmt(item["kd"]), _fmt_signed(item["leetify_rating_points"]),
    ] for item in maps]

    profile_rows = []
    leetify = analysis.get("leetify", {})
    if leetify.get("winrate") is not None:
        profile_rows.append(["Winrate del perfil", f"{leetify['winrate'] * 100:.1f}%"])
    if leetify.get("total_matches") is not None:
        profile_rows.append(["Partidas del perfil", _fmt(leetify["total_matches"], 0)])
    for key, value in analysis.get("steam", {}).get("global", {}).items():
        profile_rows.append([f"Steam · {key}", _fmt(value)])
    for key, value in leetify.get("ratings", {}).items():
        shown = profile_rating_display(key, value)
        is_0100 = key in PROFILE_RATINGS_0100
        unit = "/100" if is_0100 else " puntos LR"
        formatted = _fmt(shown) if is_0100 else _fmt_signed(shown)
        profile_rows.append([f"Leetify · {key[len('rating.'):]}", f"{formatted}{unit}"])

    weak_rows = []
    for item in leetify.get("weak_spots", []):
        area = item.get("area", "")
        key = f"rating.{area}"
        shown = profile_rating_display(key, item.get("rating"))
        is_0100 = key in PROFILE_RATINGS_0100
        unit = "escala 0-100" if is_0100 else "puntos LR"
        formatted = _fmt(shown) if is_0100 else _fmt_signed(shown)
        weak_rows.append([
            area, formatted, unit, item.get("tip", ""),
        ])
    validation_rows = [[item.get("level", ""), item.get("check", ""),
                        item.get("detail", "")]
                       for item in bundle.get("validation", [])
                       if item.get("level") in {"WARN", "FAIL"}]

    template = Path(template_path).read_text(encoding="utf-8")
    generated = {
        "@@DATE@@": datetime.now().strftime("%Y-%m-%d"),
        "@@PERIOD@@": period,
        "@@EXECUTIVE@@": executive,
        "@@RECENT_TABLE@@": _table(
            ["Ventana", "Partidas", "W-L-E", "Victorias", "K/D/A total",
             "K/D", "LR medio (puntos)"], recent_rows),
        "@@MAP_TABLE@@": _table(
            ["Mapa", "Partidas", "W-L-E", "Victorias", "K/D/A total",
             "K/D", "LR medio (puntos)"], map_rows),
        "@@PROFILE_TABLE@@": _table(["Indicador", "Valor"], profile_rows),
        "@@WEAK_TABLE@@": _table(["Area", "Valor presentado", "Escala", "Sugerencia"], weak_rows),
        "@@VALIDATION_TABLE@@": _table(
            ["Nivel", "Validacion", "Detalle"], validation_rows)
            if validation_rows else "No se registraron advertencias en la ultima validacion.",
    }
    for token, value in generated.items():
        template = template.replace(token, value)
    if "@@" in template:
        raise ValueError("Quedaron campos sin sustituir en la plantilla del informe.")

    qmd_path = report_dir / "cs2_report.qmd"
    qmd_path.write_text(template, encoding="utf-8")
    return qmd_path


def generate_report(export_dir, template_path):
    qmd_path = build_report_assets(export_dir, template_path)
    quarto = shutil.which("quarto")
    if not quarto:
        raise RuntimeError(
            f"Quarto no esta instalado. Ya se generaron las graficas y "
            f"{qmd_path}. Instala Quarto y TinyTeX para producir el PDF.")
    try:
        subprocess.run(
            [quarto, "render", qmd_path.name, "--to", "pdf",
             "--output", "cs2_informe.pdf", "--output-dir", str(qmd_path.parent)],
            cwd=str(qmd_path.parent),
            check=True,
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            "Quarto no pudo renderizar el PDF. Verifica la instalacion de TinyTeX "
            "y revisa el error mostrado arriba.") from error
    return qmd_path.parent / "cs2_informe.pdf"

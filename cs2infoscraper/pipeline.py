#!/usr/bin/env python3
"""
pipeline.py - Logica de extraccion, validacion y analisis de CS2
(Steam Web API + Leetify API)

CONFIG: archivo `.env` en la raiz del proyecto (no lo subas a GitHub):
    STEAM_API_KEY=...
    LEETIFY_API_KEY=...
    STEAM_ID=...
    STEAM_VANITY=...          (opcional, para verificar identidad)

Requisitos: python -m pip install -r requirements.txt
            Steam: "Detalles del juego" en Publico

COMANDOS
    sync       Descarga Steam + Leetify, guarda crudo + normalizado
    validate   Revisa calidad de los datos (identidad, rangos, coherencia)
    analyze    Resumen: tendencias, puntos debiles, rendimiento por mapa
    export     CSVs + analysis_bundle.json en ./export (para analizar o compartir)
    report     Actualiza exportaciones y genera graficas + PDF con Quarto
    dump       Guarda las ultimas respuestas crudas en ./export/raw/
    status     Cuantos datos tienes guardados
    run        sync + validate + export
    run-report sync + validate + export + informe PDF

Capas de datos (SQLite, cs2_stats.db):
    raw_responses  JSON crudo de cada respuesta (solo si cambio). Nada se pierde:
                   si mejora la normalizacion, se puede reprocesar.
    snapshots / lf_snapshots   series temporales de contadores (Steam / Leetify)
    lf_match_stats             una fila por partida (resultado, score, K/D/A, rondas)
"""
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests


# =====================================================================
# Config
# =====================================================================
def load_dotenv():
    project_dir = Path(__file__).resolve().parent.parent
    for p in (project_dir / ".env", Path(".env")):
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return


load_dotenv()
STEAM_KEY = os.getenv("STEAM_API_KEY")
LEETIFY_KEY = os.getenv("LEETIFY_API_KEY")
STEAM_ID = os.getenv("STEAM_ID", "")
VANITY = os.getenv("STEAM_VANITY", "")
DEFAULT_DB_PATH = os.getenv("CS2_DB", "cs2_stats.db")
DEFAULT_EXPORT_DIR = Path(os.getenv("CS2_EXPORT_DIR", "export"))
DB_PATH = DEFAULT_DB_PATH
EXPORT_DIR = DEFAULT_EXPORT_DIR
APPID = 730

LF_BASE = os.getenv("LEETIFY_BASE", "https://api-public.cs-prod.leetify.com")
LF_PROFILE_PATH = os.getenv("LEETIFY_PROFILE_PATH", "/v3/profile")
LF_MATCHES_PATH = os.getenv("LEETIFY_MATCHES_PATH", "/v3/profile/matches")

# Estos tres ratings ya vienen en escala 0-100; los demas ratings tipo LR se
# reciben como fracciones centradas en cero y se multiplican por 100 al mostrarlos.
PROFILE_RATINGS_0100 = {
    "rating.aim", "rating.positioning", "rating.utility",
}


def leetify_rating_points(value):
    return None if value is None else value * 100


def profile_rating_display(key, value):
    if value is None or key in PROFILE_RATINGS_0100:
        return value
    return leetify_rating_points(value)


# Campos que ESPERAMOS en el perfil de Leetify (el validador te dice cuales faltan)
LF_EXPECTED = {  # campo: (min, max) plausible
    "winrate": (0, 1),
    "total_matches": (0, 1e6),
    "rating.aim": (0, 100), "rating.positioning": (0, 100), "rating.utility": (0, 100),
    "rating.clutch": (-100, 100), "rating.opening": (-100, 100),
    "stats.reaction_time_ms": (100, 1500), "stats.preaim": (0, 90),
    "stats.spray_accuracy": (0, 100), "stats.accuracy_head": (0, 100),
    "stats.accuracy_enemy_spotted": (0, 100),
}
LOWER_IS_BETTER = {"stats.reaction_time_ms", "stats.preaim", "stats.utility_on_death_avg",
                   "stats.he_friends_damage_avg", "stats.flashbang_hit_friend_per_flashbang"}
TIPS = {
    "aim": "Aim: 15 min diarios de aim training (Aim Lab/Kovaak's o mapas workshop), "
           "mira a altura de cabeza y counter-strafe antes de disparar.",
    "positioning": "Posicionamiento: revisa tus muertes en demo, evita peeks a descubierto, "
                   "juega angulos con cobertura y apoyo de companeros.",
    "utility": "Utilidad: aprende 3-4 granadas fijas por mapa (smokes, flashes de apoyo) "
               "y evita el dano a companeros.",
    "clutch": "Clutch: practica manejo de tiempo e informacion, y no tomes duelos "
              "innecesarios en 1vX; separa a los rivales.",
    "opening": "Aperturas: define con tu equipo quien abre cada ronda; usa flash de apoyo "
               "y evita los duelos de apertura sin informacion.",
}


# =====================================================================
# Utilidades
# =====================================================================
def num(x):
    if isinstance(x, bool):
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def div(a, b):
    return a / b if b else 0.0


def iso(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def parse_iso(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def sort_matches_chronologically(matches):
    def sort_key(match):
        finished_at = parse_iso(match.get("finished_at"))
        if finished_at is None:
            return False, datetime.min.replace(tzinfo=timezone.utc)
        if finished_at.tzinfo is None:
            finished_at = finished_at.replace(tzinfo=timezone.utc)
        return True, finished_at.astimezone(timezone.utc)

    return sorted(matches, key=sort_key)


def flatten(obj, prefix=""):
    """Aplana dicts anidados y conserva solo valores numericos (listas se ignoran)."""
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(flatten(v, f"{prefix}{k}."))
    elif num(obj) is not None and not isinstance(obj, str):
        out[prefix.rstrip(".")] = float(obj)
    return out


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


# =====================================================================
# HTTP + almacenamiento crudo
# =====================================================================
def http_json(url, params=None, headers=None, retries=3):
    """Devuelve (status, json|None, texto). Reintenta en 429/5xx/red."""
    last = "sin respuesta"
    for i in range(retries):
        try:
            r = requests.get(url, params=params, headers=headers, timeout=25)
        except requests.RequestException as e:
            last = f"red: {e.__class__.__name__}"
            time.sleep(2 ** i)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            last = f"HTTP {r.status_code}"
            time.sleep(2 ** (i + 1))
            continue
        try:
            data = r.json()
        except ValueError:
            data = None
        return r.status_code, data, r.text
    return 0, None, last


def db():
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS raw_responses(
        ts INTEGER, endpoint TEXT, status INTEGER, sha256 TEXT, body TEXT);
    CREATE TABLE IF NOT EXISTS fetch_log(
        ts INTEGER, endpoint TEXT, status INTEGER, changed INTEGER);
    CREATE TABLE IF NOT EXISTS snapshots(
        ts INTEGER, name TEXT, value REAL, PRIMARY KEY(ts, name));
    CREATE TABLE IF NOT EXISTS lf_snapshots(
        ts INTEGER, name TEXT, value REAL, PRIMARY KEY(ts, name));
    CREATE TABLE IF NOT EXISTS lf_match_stats(
        id TEXT PRIMARY KEY, finished_at TEXT, map TEXT, outcome TEXT, rating REAL,
        preaim REAL, reaction_ms REAL, acc_spotted REAL, acc_head REAL, spray REAL,
        data_source TEXT, rank_value TEXT, rank_type TEXT, score_a REAL, score_b REAL,
        kills INTEGER, deaths INTEGER, assists INTEGER, rounds_won INTEGER, rounds_lost INTEGER,
        raw TEXT);
    """)
    extra_columns = {
        "kills": "INTEGER",
        "deaths": "INTEGER",
        "assists": "INTEGER",
        "rounds_won": "INTEGER",
        "rounds_lost": "INTEGER",
    }
    columns = {row[1] for row in con.execute("PRAGMA table_info(lf_match_stats)")}
    added = []
    for name, kind in extra_columns.items():
        if name not in columns:
            con.execute(f"ALTER TABLE lf_match_stats ADD COLUMN {name} {kind}")
            added.append(name)
    if added:
        for match_id, raw in con.execute(
                "SELECT id, raw FROM lf_match_stats WHERE raw IS NOT NULL").fetchall():
            normalized = normalize_match(json.loads(raw))
            if normalized:
                con.execute(
                    "UPDATE lf_match_stats SET outcome=COALESCE(outcome,?), "
                    "score_a=COALESCE(score_a,?), score_b=COALESCE(score_b,?), "
                    "kills=COALESCE(?,kills), deaths=COALESCE(?,deaths), "
                    "assists=COALESCE(?,assists), rounds_won=COALESCE(?,rounds_won), "
                    "rounds_lost=COALESCE(?,rounds_lost) WHERE id=?",
                    (normalized["outcome"], normalized["score_a"], normalized["score_b"],
                     normalized["kills"], normalized["deaths"], normalized["assists"],
                     normalized["rounds_won"], normalized["rounds_lost"], match_id))
        con.commit()
    if {"reaction_ms", "acc_spotted", "acc_head", "spray"}.issubset(columns):
        legacy_scaled = con.execute(
            "SELECT id, raw FROM lf_match_stats "
            "WHERE raw LIKE '%\"reaction_time\":%' AND ("
            "(reaction_ms > 0 AND reaction_ms < 10) "
            "OR (acc_spotted > 0 AND acc_spotted < 1) "
            "OR (acc_head > 0 AND acc_head < 1) "
            "OR (spray > 0 AND spray < 1))"
        ).fetchall()
        if legacy_scaled:
            for match_id, raw in legacy_scaled:
                normalized = normalize_match(json.loads(raw))
                if normalized:
                    con.execute(
                        "UPDATE lf_match_stats SET "
                        "reaction_ms=COALESCE(?,reaction_ms), "
                        "acc_spotted=COALESCE(?,acc_spotted), "
                        "acc_head=COALESCE(?,acc_head), "
                        "spray=COALESCE(?,spray) WHERE id=?",
                        (normalized["reaction_ms"], normalized["acc_spotted"],
                         normalized["acc_head"], normalized["spray"], match_id))
            con.commit()
    return con


def fetch(con, endpoint, url, params=None, headers=None):
    """GET + guarda el JSON crudo si cambio. Devuelve (status, data, changed)."""
    status, data, text = http_json(url, params, headers)
    ts = int(time.time())
    h = hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()
    prev = con.execute("SELECT sha256 FROM raw_responses WHERE endpoint=? "
                       "ORDER BY ts DESC LIMIT 1", (endpoint,)).fetchone()
    changed = int(status == 200 and (not prev or prev[0] != h))
    if changed:
        con.execute("INSERT INTO raw_responses VALUES (?,?,?,?,?)",
                    (ts, endpoint, status, h, text[:8_000_000]))
    con.execute("INSERT INTO fetch_log VALUES (?,?,?,?)", (ts, endpoint, status, changed))
    con.commit()
    return status, data, bool(changed)


def latest_raw(con, endpoint):
    r = con.execute("SELECT ts, body FROM raw_responses WHERE endpoint=? "
                    "ORDER BY ts DESC LIMIT 1", (endpoint,)).fetchone()
    if not r:
        return None, None
    try:
        return r[0], json.loads(r[1])
    except ValueError:
        return r[0], None


def last_fetch(con, endpoint):
    return con.execute("SELECT ts, status FROM fetch_log WHERE endpoint=? "
                       "ORDER BY ts DESC LIMIT 1", (endpoint,)).fetchone()


# =====================================================================
# Snapshots
# =====================================================================
def load_snapshots(con, table, n=None):
    tss = [r[0] for r in con.execute(f"SELECT DISTINCT ts FROM {table} ORDER BY ts")]
    if n:
        tss = tss[-n:]
    return [(ts, dict(con.execute(f"SELECT name, value FROM {table} WHERE ts=?",
                                  (ts,)).fetchall())) for ts in tss]


def save_if_changed(con, table, stats):
    stats = {k: float(v) for k, v in stats.items()}
    last = load_snapshots(con, table, 1)
    if last and last[0][1] == stats:
        return None
    ts = int(time.time())
    if last and ts <= last[-1][0]:
        ts = last[-1][0] + 1
    con.executemany(f"INSERT OR REPLACE INTO {table} VALUES (?,?,?)",
                    [(ts, k, v) for k, v in stats.items()])
    con.commit()
    return ts


# =====================================================================
# Normalizacion de partidas de Leetify
# =====================================================================
MATCH_COLS = ["finished_at", "map", "outcome", "rating", "preaim", "reaction_ms",
              "acc_spotted", "acc_head", "spray", "data_source", "rank_value",
              "rank_type", "score_a", "score_b", "kills", "deaths", "assists",
              "rounds_won", "rounds_lost"]


def normalize_match(m):
    if not isinstance(m, dict):
        return None
    raw_stats = m.get("stats")
    if isinstance(raw_stats, dict):
        nested = raw_stats
    elif isinstance(raw_stats, list):
        player_stats = [entry for entry in raw_stats if isinstance(entry, dict)]
        nested = next((entry for entry in player_stats
                       if STEAM_ID and str(entry.get("steam64_id")) == str(STEAM_ID)), None)
        if nested is None and len(player_stats) == 1:
            nested = player_stats[0]
        nested = nested or {}
    else:
        nested = {}

    def g(*keys):
        for src in (m, nested):
            for k in keys:
                if src.get(k) is not None:
                    return src[k]
        return None

    mid = g("id", "game_id", "data_source_id")
    if mid is None:
        mid = hashlib.sha1(json.dumps(m, sort_keys=True).encode()).hexdigest()[:16]
    score = m.get("score")
    sa = sb = None
    if isinstance(score, (list, tuple)) and len(score) == 2:
        sa, sb = num(score[0]), num(score[1])
    rounds_won = num(g("rounds_won"))
    rounds_lost = num(g("rounds_lost"))
    if sa is None and rounds_won is not None:
        sa = rounds_won
    if sb is None and rounds_lost is not None:
        sb = rounds_lost
    team_scores = m.get("team_scores")
    team_number = num(g("initial_team_number", "team_number"))
    if isinstance(team_scores, list) and team_number is not None:
        scores_by_team = {
            num(team.get("team_number")): num(team.get("score"))
            for team in team_scores if isinstance(team, dict)
        }
        own_score = scores_by_team.get(team_number)
        opponent_scores = [value for key, value in scores_by_team.items()
                           if key != team_number and value is not None]
        if own_score is not None and opponent_scores:
            sa = own_score if sa is None else sa
            sb = opponent_scores[0] if sb is None else sb
    outcome = g("outcome", "result")
    if outcome is None and rounds_won is not None and rounds_lost is not None:
        outcome = "win" if rounds_won > rounds_lost else (
            "loss" if rounds_won < rounds_lost else "tie")
    if outcome is None and sa is not None and sb is not None:
        outcome = "win" if sa > sb else ("loss" if sa < sb else "tie")

    # /v3/profile (recent_matches) devuelve reaction_time_ms en ms y precisiones en 0-100;
    # /v3/profile/matches (stats) devuelve reaction_time en segundos y precisiones en 0-1.
    reaction_ms = num(g("reaction_time_ms"))
    uses_match_detail_scales = reaction_ms is None and (
        isinstance(raw_stats, list) or g("reaction_time") is not None
    )
    if reaction_ms is None:
        reaction_s = num(g("reaction_time"))
        reaction_ms = reaction_s * 1000 if reaction_s is not None else None

    def pct(val):
        parsed = num(val)
        if parsed is None:
            return None
        return parsed * 100 if uses_match_detail_scales else parsed

    rank = g("rank")
    return {
        "id": str(mid),
        "finished_at": str(g("finished_at", "started_at") or ""),
        "map": str(g("map_name", "map") or ""),
        "outcome": str(outcome).lower() if outcome is not None else None,
        "rating": num(g("leetify_rating")),
        "preaim": num(g("preaim")),
        "reaction_ms": reaction_ms,
        "acc_spotted": pct(g("accuracy_enemy_spotted")),
        "acc_head": pct(g("accuracy_head")),
        "spray": pct(g("spray_accuracy")),
        "data_source": str(g("data_source")) if g("data_source") is not None else None,
        "rank_value": str(rank) if rank is not None else None,
        "rank_type": str(g("rank_type")) if g("rank_type") is not None else None,
        "score_a": sa, "score_b": sb,
        "kills": num(g("total_kills", "kills")),
        "deaths": num(g("total_deaths", "deaths")),
        "assists": num(g("total_assists", "assists")),
        "rounds_won": rounds_won, "rounds_lost": rounds_lost,
        "raw": json.dumps(m),
    }


def extract_matches(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("matches", "games", "recent_matches", "data"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


UPSERT = ("INSERT INTO lf_match_stats(id," + ",".join(MATCH_COLS) + ",raw) VALUES ("
          + ",".join(["?"] * (len(MATCH_COLS) + 2)) + ") ON CONFLICT(id) DO UPDATE SET "
          + ",".join(f"{c}=COALESCE(excluded.{c},{c})" for c in MATCH_COLS)
          + ",raw=excluded.raw")


def store_matches(con, matches):
    new = 0
    for m in matches:
        n = normalize_match(m)
        if not n:
            continue
        exists = con.execute("SELECT 1 FROM lf_match_stats WHERE id=?", (n["id"],)).fetchone()
        con.execute(UPSERT, [n["id"]] + [n[c] for c in MATCH_COLS] + [n["raw"]])
        new += 0 if exists else 1
    con.commit()
    return new


# =====================================================================
# SYNC
# =====================================================================
def resolve_steamid(vanity=None):
    if vanity is None and STEAM_ID:
        return STEAM_ID
    target_vanity = vanity or VANITY
    if not target_vanity:
        sys.exit("Falta STEAM_ID o STEAM_VANITY en .env para identificar el perfil de Steam.")
    if not STEAM_KEY:
        sys.exit("Falta STEAM_API_KEY en .env para resolver el perfil de Steam.")
    st, data, _ = http_json("https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/",
                            {"key": STEAM_KEY, "vanityurl": target_vanity})
    resp = (data or {}).get("response", {})
    if st != 200 or resp.get("success") != 1:
        sys.exit(f"No pude resolver '{target_vanity}' (HTTP {st}).")
    return resp["steamid"]


def parse_steam_profile(profile):
    value = str(profile).strip()
    if not value:
        raise ValueError("El perfil de Steam no puede estar vacio.")
    if re.fullmatch(r"[0-9]{17}", value):
        return value, None
    if value.isdecimal():
        raise ValueError("El SteamID64 debe contener exactamente 17 digitos.")

    url_value = value
    if "://" not in url_value and url_value.lower().startswith(
            ("steamcommunity.com/", "www.steamcommunity.com/")):
        url_value = "https://" + url_value
    if "://" in url_value:
        parsed = urlsplit(url_value)
        if parsed.hostname not in {"steamcommunity.com", "www.steamcommunity.com"}:
            raise ValueError("Usa una URL de steamcommunity.com.")
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        if len(parts) != 2:
            raise ValueError("La URL debe tener el formato /id/vanity o /profiles/SteamID64.")
        if parts[0] == "profiles" and re.fullmatch(r"[0-9]{17}", parts[1]):
            return parts[1], None
        if parts[0] == "id" and parts[1]:
            return None, parts[1]
        raise ValueError("La URL debe tener el formato /id/vanity o /profiles/SteamID64.")

    if "/" in value or "?" in value or "#" in value:
        raise ValueError("Pasa un vanity de Steam o una URL de perfil valida.")
    return None, value


def configure_profile(profile):
    global STEAM_ID, VANITY, DB_PATH, EXPORT_DIR
    steam_id, vanity = parse_steam_profile(profile)
    if steam_id is None:
        steam_id = resolve_steamid(vanity)

    STEAM_ID = steam_id
    VANITY = vanity or ""
    db_path = Path(DEFAULT_DB_PATH)
    if str(db_path) == ":memory:":
        raise ValueError("No se puede aislar un perfil adicional con CS2_DB=:memory:.")
    DB_PATH = str(db_path.with_name(
        f"{db_path.stem}_{steam_id}{db_path.suffix or '.db'}"))
    EXPORT_DIR = DEFAULT_EXPORT_DIR / "profiles" / steam_id
    return steam_id


def sync_steam(con, sid):
    if not STEAM_KEY:
        print("Steam: sin STEAM_API_KEY, omitido")
        return
    fetch(con, "steam.summary",
          "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/",
          {"key": STEAM_KEY, "steamids": sid})
    st, data, _ = fetch(
        con, "steam.stats",
        "https://api.steampowered.com/ISteamUserStats/GetUserStatsForGame/v2/",
        {"key": STEAM_KEY, "steamid": sid, "appid": APPID})
    if st != 200:
        hint = " (pon 'Detalles del juego' en Publico)" if st in (403, 500) else ""
        print(f"Steam stats: HTTP {st}{hint}")
        return
    try:
        stats = {s["name"]: s["value"] for s in data["playerstats"]["stats"]}
    except (KeyError, TypeError):
        print("Steam stats: respuesta con formato inesperado (revisa 'validate')")
        return
    ts = save_if_changed(con, "snapshots", stats)
    print(f"Steam: {len(stats)} stats | " +
          (f"snapshot nuevo [{iso(ts)}]" if ts else "sin cambios desde el ultimo snapshot"))


def sync_leetify(con, sid):
    if not LEETIFY_KEY:
        print("Leetify: sin LEETIFY_API_KEY, omitido")
        return
    hdr = {"_leetify_key": LEETIFY_KEY}
    st, prof, _ = fetch(con, "leetify.profile", LF_BASE + LF_PROFILE_PATH,
                        {"steam64_id": sid}, hdr)
    if st != 200:
        msg = {401: "key invalida", 403: "key invalida o sin permiso", 404:
               "ruta incorrecta o perfil sin partidas importadas",
               429: "limite de peticiones"}.get(st, "error")
        print(f"Leetify perfil: HTTP {st} ({msg})")
    else:
        flat = flatten(prof)
        ts = save_if_changed(con, "lf_snapshots", flat)
        recent = extract_matches(prof.get("recent_matches") if isinstance(prof, dict) else None)
        n_prof = store_matches(con, recent)
        print(f"Leetify perfil: {len(flat)} campos | " +
              (f"snapshot nuevo [{iso(ts)}]" if ts else "sin cambios") +
              f" | {n_prof} partidas nuevas (recent_matches)")
    st, data, _ = fetch(con, "leetify.matches", LF_BASE + LF_MATCHES_PATH,
                        {"steam64_id": sid}, hdr)
    if st != 200:
        print(f"Leetify partidas: HTTP {st}")
    else:
        ms = extract_matches(data)
        print(f"Leetify partidas: {len(ms)} recibidas | {store_matches(con, ms)} nuevas")


def cmd_sync():
    global STEAM_ID
    sid = resolve_steamid()
    STEAM_ID = sid
    print(f"SteamID: {sid}")
    with closing(db()) as con:
        sync_steam(con, sid)
        sync_leetify(con, sid)


# =====================================================================
# VALIDATE
# =====================================================================
STEAM_REQUIRED = ["total_kills", "total_deaths", "total_kills_headshot", "total_shots_fired",
                  "total_shots_hit", "total_rounds_played", "total_damage_done",
                  "total_matches_played", "total_matches_won", "total_mvps"]


def validate(con):
    R = []

    def add(level, check, detail=""):
        R.append({"level": level, "check": check, "detail": detail})

    # ---------- Steam ----------
    _, summ = latest_raw(con, "steam.summary")
    players = ((summ or {}).get("response") or {}).get("players") or []
    p = players[0] if players else None
    if not p:
        add("WARN", "Steam perfil", "sin datos de GetPlayerSummaries")
    else:
        vis = p.get("communityvisibilitystate")
        add("OK" if vis == 3 else "WARN", "Steam perfil publico",
            f"communityvisibilitystate={vis}")
        same = str(p.get("steamid")) == str(STEAM_ID) if STEAM_ID else None
        url = str(p.get("profileurl", "")).lower()
        vanity_ok = (not VANITY or VANITY.lower() in url
                     or str(p.get("steamid")) in url)
        level = "OK" if same is True and vanity_ok else (
            "INFO" if same is None and vanity_ok else "WARN")
        detail = f"{p.get('personaname')} | {p.get('profileurl')}"
        if not vanity_ok:
            detail += f"  <- no coincide con STEAM_VANITY='{VANITY}'"
        if same is None:
            detail += "  <- STEAM_ID no configurado; no se pudo comparar el ID"
        add(level, "Identidad Steam", detail)

    snaps = load_snapshots(con, "snapshots")
    if not snaps:
        add("WARN", "Steam stats", "sin snapshots (corre sync; verifica privacidad)")
    else:
        ts, s = snaps[-1]
        add("OK", "Steam snapshots", f"{len(snaps)} guardados, ultimo {iso(ts)}")
        miss = [k for k in STEAM_REQUIRED if k not in s]
        add("OK" if not miss else "WARN", "Steam campos clave",
            "completos" if not miss else f"faltan: {', '.join(miss)}")
        bad = []
        if s.get("total_kills_headshot", 0) > s.get("total_kills", 0):
            bad.append("headshots > kills")
        if s.get("total_shots_hit", 0) > s.get("total_shots_fired", 0):
            bad.append("aciertos > disparos")
        if s.get("total_matches_won", 0) > s.get("total_matches_played", 0):
            bad.append("victorias > partidas")
        add("OK" if not bad else "FAIL", "Steam coherencia interna", "; ".join(bad) or "ok")
        d = derived(s)
        odd = []
        if not 0.2 <= d["K/D"] <= 5:
            odd.append(f"K/D={d['K/D']:.2f}")
        if d["ADR"] and not 20 <= d["ADR"] <= 150:
            odd.append(f"ADR={d['ADR']:.0f}")
        add("OK" if not odd else "WARN", "Steam rangos plausibles", ", ".join(odd) or "ok")
        if len(snaps) >= 2:
            a, b = snaps[-2][1], snaps[-1][1]
            dec = [k for k in b if k.startswith("total_") and k in a and b[k] < a[k]]
            add("OK" if not dec else "FAIL", "Steam contadores monotonos",
                "ok" if not dec else f"{len(dec)} bajaron, ej: {dec[:3]}")

    # ---------- Leetify ----------
    lf = last_fetch(con, "leetify.profile")
    _, prof = latest_raw(con, "leetify.profile")
    if not lf:
        add("WARN", "Leetify perfil", "nunca descargado")
    elif lf[1] != 200:
        add("FAIL", "Leetify perfil", f"ultima descarga HTTP {lf[1]}")
    if isinstance(prof, dict):
        sid_lf = str(prof.get("steam64_id", ""))
        if sid_lf:
            same = sid_lf == str(STEAM_ID) if STEAM_ID else None
            level = "OK" if same is True else ("INFO" if same is None else "FAIL")
            detail = f"steam64_id={sid_lf} nombre={prof.get('name')}"
            if same is None:
                detail += "  <- STEAM_ID no configurado; no se pudo comparar el ID"
            add(level, "Identidad Leetify", detail)
        if p and prof.get("name"):
            same_name = str(prof["name"]).lower() == str(p.get("personaname", "")).lower()
            add("OK" if same_name else "INFO", "Nombre Steam vs Leetify",
                f"{p.get('personaname')} vs {prof.get('name')}")
        flat = flatten(prof)
        miss = [k for k in LF_EXPECTED if k not in flat]
        add("OK" if not miss else "WARN", "Leetify campos esperados",
            f"{len(LF_EXPECTED) - len(miss)}/{len(LF_EXPECTED)} presentes"
            + (f"; faltan: {', '.join(miss)}" if miss else ""))
        out = []
        for k, (lo, hi) in LF_EXPECTED.items():
            if k in flat and not lo <= flat[k] <= hi:
                out.append(f"{k}={flat[k]:.3g} (esperado {lo}-{hi})")
        add("OK" if not out else "WARN", "Leetify rangos / escala", "; ".join(out) or "ok")
        add("INFO", "Leetify privacidad", f"privacy_mode={prof.get('privacy_mode')}")

    rows = con.execute("SELECT * FROM lf_match_stats").fetchall()
    cols = [c[1] for c in con.execute("PRAGMA table_info(lf_match_stats)")]
    ms = [dict(zip(cols, r)) for r in rows]
    if not ms:
        add("WARN", "Leetify partidas", "ninguna guardada")
    else:
        add("OK", "Leetify partidas", f"{len(ms)} guardadas")
        dates = [parse_iso(m["finished_at"]) for m in ms]
        valid = [d for d in dates if d]
        add("OK" if len(valid) == len(ms) else "WARN", "Partidas con fecha valida",
            f"{len(valid)}/{len(ms)}")
        if valid:
            newest = max(valid)
            if newest.tzinfo is None:
                newest = newest.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - newest).days
            add("OK" if age <= 30 else "WARN", "Frescura de partidas",
                f"la mas reciente es de hace {age} dias")
        for c, label in (("rating", "leetify_rating"), ("preaim", "preaim"),
                         ("reaction_ms", "reaction_time"), ("acc_head", "accuracy_head"),
                         ("spray", "spray_accuracy"), ("outcome", "outcome"),
                         ("map", "map")):
            cov = sum(1 for m in ms if m[c] not in (None, "")) / len(ms)
            add("OK" if cov >= 0.8 else "WARN", f"Cobertura {label}", f"{cov:.0%}")
        r = [m["rating"] for m in ms if m["rating"] is not None]
        if r:
            add("INFO", "Leetify Rating (puntos; 0=promedio)",
                f"min={min(r) * 100:+.2f} max={max(r) * 100:+.2f} "
                f"media={sum(r) / len(r) * 100:+.2f}")
    return R


def cmd_validate(con=None, quiet=False):
    owns_con = con is None
    con = con or db()
    try:
        R = validate(con)
    finally:
        if owns_con:
            con.close()
    if not quiet:
        for r in R:
            print(f"[{r['level']:<4}] {r['check']:<36} {r['detail']}")
        n = {lv: sum(1 for r in R if r["level"] == lv) for lv in ("FAIL", "WARN")}
        print(f"\nResumen: {n['FAIL']} FAIL, {n['WARN']} WARN, {len(R)} chequeos")
    return R


# =====================================================================
# ANALYZE
# =====================================================================
NOT_WEAPONS = {"headshot", "enemy_weapon", "enemy_blinded", "knife_fight",
               "against_zoomed_sniper"}


def derived(s):
    return {
        "K/D": div(s.get("total_kills", 0), s.get("total_deaths", 0)),
        "HS%": 100 * div(s.get("total_kills_headshot", 0), s.get("total_kills", 0)),
        "Precision%": 100 * div(s.get("total_shots_hit", 0), s.get("total_shots_fired", 0)),
        "ADR": div(s.get("total_damage_done", 0), s.get("total_rounds_played", 0)),
        "Kills/ronda": div(s.get("total_kills", 0), s.get("total_rounds_played", 0)),
        "MVP/ronda": div(s.get("total_mvps", 0), s.get("total_rounds_played", 0)),
        "Winrate%": 100 * div(s.get("total_matches_won", 0), s.get("total_matches_played", 0)),
    }


def steam_weapons(s):
    rows = []
    for k, kills in s.items():
        if k.startswith("total_kills_"):
            w = k[len("total_kills_"):]
            if w in NOT_WEAPONS or kills < 20:
                continue
            rows.append({"weapon": w, "kills": int(kills), "accuracy_pct": round(
                100 * div(s.get(f"total_hits_{w}", 0), s.get(f"total_shots_{w}", 0)), 1)})
    return sorted(rows, key=lambda r: -r["kills"])[:15]


def steam_maps(s):
    rows = []
    for k, rounds in s.items():
        if k.startswith("total_rounds_map_") and rounds >= 50:
            m = k[len("total_rounds_map_"):]
            rows.append({"map": m, "rounds": int(rounds), "round_win_pct": round(
                100 * div(s.get(f"total_wins_map_{m}", 0), rounds), 1)})
    return sorted(rows, key=lambda r: -r["round_win_pct"])


def window_stats(ms):
    if not ms:
        return None
    outcomes = [str(m["outcome"]).lower() for m in ms if m["outcome"] is not None]
    wins = sum(outcome.startswith("win") for outcome in outcomes)
    losses = sum(outcome.startswith("loss") for outcome in outcomes)
    ties = sum(outcome.startswith(("tie", "draw")) for outcome in outcomes)

    def total(field):
        values = [m[field] for m in ms if m[field] is not None]
        return sum(values) if values else None

    kills, deaths = total("kills"), total("deaths")
    rating = mean([m["rating"] for m in ms])
    return {"n": len(ms), "wins": wins, "losses": losses, "ties": ties,
            "winrate_pct": round(100 * wins / len(outcomes), 1) if outcomes else None,
            "kills": kills, "deaths": deaths, "assists": total("assists"),
            "kd_ratio": div(kills, deaths) if kills is not None and deaths is not None else None,
            "rating": rating, "leetify_rating_points": leetify_rating_points(rating),
            "preaim": mean([m["preaim"] for m in ms]),
            "reaction_ms": mean([m["reaction_ms"] for m in ms]),
            "acc_head": mean([m["acc_head"] for m in ms]),
            "spray": mean([m["spray"] for m in ms])}


def build_analysis(con):
    A = {"generated": iso(time.time())}

    snaps = load_snapshots(con, "snapshots")
    if snaps:
        ts, s = snaps[-1]
        S = {"as_of": iso(ts), "global": derived(s),
             "weapons": steam_weapons(s), "maps": steam_maps(s), "snapshots": len(snaps)}
        for label, base in (("last_window", snaps[-2] if len(snaps) >= 2 else None),
                            ("since_tracking", snaps[0] if len(snaps) >= 2 else None)):
            if base:
                delta = {k: s.get(k, 0) - base[1].get(k, 0) for k in s}
                if delta.get("total_rounds_played", 0) > 0:
                    S[label] = {"from": iso(base[0]),
                                "rounds": int(delta["total_rounds_played"]),
                                **derived(delta)}
        A["steam"] = S

    lfs = load_snapshots(con, "lf_snapshots")
    if lfs:
        ts, cur = lfs[-1]
        ratings = {k: v for k, v in cur.items() if k.startswith("rating.")}
        L = {"as_of": iso(ts),
             "ratings": ratings,
             "ratings_display": {
                 key: {
                     "value": profile_rating_display(key, value),
                     "unit": "0-100" if key in PROFILE_RATINGS_0100 else "LR points",
                 }
                 for key, value in ratings.items()
             },
             "stats": {k: v for k, v in cur.items() if k.startswith("stats.")},
             "winrate": cur.get("winrate"), "total_matches": cur.get("total_matches")}
        if len(lfs) >= 2:
            first = lfs[0][1]
            L["trend_since"] = iso(lfs[0][0])
            L["trend"] = {}
            for k in sorted(cur):
                if k in first and (k.startswith("rating.") or k.startswith("stats.")):
                    d = cur[k] - first[k]
                    better = (d < 0) if k in LOWER_IS_BETTER else (d > 0)
                    L["trend"][k] = {"first": first[k], "last": cur[k], "delta": d,
                                     "direction": "mejora" if better and d else
                                     ("empeora" if d else "igual")}
        core = {k.split(".")[1]: v for k, v in cur.items() if k.startswith("rating.")
                and k.split(".")[1] in TIPS}
        big = {a: v for a, v in core.items()
               if f"rating.{a}" in PROFILE_RATINGS_0100}
        small = {a: v for a, v in core.items()
                 if f"rating.{a}" not in PROFILE_RATINGS_0100}
        weak = [(a, v, "escala 0-100") for a, v in sorted(big.items(), key=lambda x: x[1])[:2]]
        weak += [(a, v, "Leetify Rating centrado en cero")
                 for a, v in small.items() if v < 0]
        L["weak_spots"] = [{
            "area": area,
            "rating": value,
            "scale": scale,
            "rating_display": profile_rating_display(f"rating.{area}", value),
            "display_unit": ("0-100" if f"rating.{area}" in PROFILE_RATINGS_0100
                             else "LR points"),
            "tip": TIPS[area],
        } for area, value, scale in weak]
        A["leetify"] = L

    cols = [c[1] for c in con.execute("PRAGMA table_info(lf_match_stats)")]
    ms = [dict(zip(cols, r)) for r in con.execute(
        "SELECT * FROM lf_match_stats WHERE finished_at != ''")]
    if ms:
        dated_ms = sort_matches_chronologically(
            [m for m in ms if parse_iso(m["finished_at"]) is not None])
        M = {"total": len(ms), "recent_10": window_stats(dated_ms[-10:]) if dated_ms else None,
             "previous_10": window_stats(dated_ms[-20:-10]) if len(dated_ms) > 10 else None}
        by_map = {}
        for m in ms:
            by_map.setdefault(m["map"] or "?", []).append(m)
        M["by_map"] = sorted(
            [{"map": k, **window_stats(v)} for k, v in by_map.items() if len(v) >= 3],
            key=lambda r: (r["winrate_pct"] is None, r["winrate_pct"] or 0))
        A["matches"] = M
    return A


def fmt(v, nd=2):
    return "n/d" if v is None else f"{v:.{nd}f}"


def fmt_signed(v, nd=2):
    return "n/d" if v is None else f"{v:+.{nd}f}"


def print_analysis(A):
    S = A.get("steam")
    if S:
        print(f"== STEAM (al {S['as_of']}, {S['snapshots']} snapshots) ==")
        print("  Global:      " + "  ".join(f"{k}={v:.2f}" for k, v in S["global"].items()))
        for label in ("last_window", "since_tracking"):
            if label in S:
                w = S[label]
                print(f"  {label:<13}({w['rounds']} rondas desde {w['from']}): " +
                      "  ".join(f"{k}={w[k]:.2f}" for k in S["global"]))
    L = A.get("leetify")
    if L:
        print(f"\n== LEETIFY PERFIL (al {L['as_of']}) ==")
        rating_text = []
        for key, value in L["ratings"].items():
            points = profile_rating_display(key, value)
            is_0100 = key in PROFILE_RATINGS_0100
            unit = "/100" if is_0100 else " LR pts"
            display = fmt(points) if is_0100 else fmt_signed(points)
            rating_text.append(f"{key.split('.')[1]}={display}{unit}")
        print("  Ratings: " + "  ".join(rating_text))
        for w in L.get("weak_spots", []):
            key = f"rating.{w['area']}"
            points = profile_rating_display(key, w["rating"])
            is_0100 = key in PROFILE_RATINGS_0100
            unit = "/100" if is_0100 else " LR pts"
            display = fmt(points) if is_0100 else fmt_signed(points)
            print(f"  Punto debil -> {w['area']} ({display}{unit}): {w['tip']}")
        if "trend" in L:
            print(f"  Tendencia desde {L['trend_since']}:")
            for k, t in L["trend"].items():
                if t["delta"]:
                    if k.startswith("rating."):
                        first = profile_rating_display(k, t["first"])
                        last = profile_rating_display(k, t["last"])
                        delta = profile_rating_display(k, t["delta"])
                        unit = "/100" if k in PROFILE_RATINGS_0100 else " LR pts"
                    else:
                        first, last, delta, unit = (
                            t["first"], t["last"], t["delta"], "")
                    print(f"    {k:<40}{first:>9.2f} -> {last:>9.2f}  "
                          f"({delta:+.2f}{unit}; {t['direction']})")
    M = A.get("matches")
    if M:
        print(f"\n== PARTIDAS ({M['total']}) ==")
        for label in ("recent_10", "previous_10"):
            w = M.get(label)
            if w:
                print(f"  {label:<12} n={w['n']}  W-L-T={w['wins']}-{w['losses']}-{w['ties']}  "
                      f"win%={fmt(w['winrate_pct'], 0)}  K/D={fmt(w['kd_ratio'])}  "
                      f"K/D/A={fmt(w['kills'], 0)}/{fmt(w['deaths'], 0)}/"
                      f"{fmt(w['assists'], 0)}  LR={fmt_signed(w['leetify_rating_points'])} pts  "
                      f"preaim={fmt(w['preaim'])}  "
                      f"reaccion={fmt(w['reaction_ms'], 0)}ms  HS acc={fmt(w['acc_head'], 1)}%")
        if M["by_map"]:
            print("  Por mapa (peor -> mejor, min. 3 partidas):")
            for r in M["by_map"]:
                print(f"    {r['map']:<14} n={r['n']:<3} "
                      f"W-L-T={r['wins']}-{r['losses']}-{r['ties']}  "
                      f"K/D/A={fmt(r['kills'], 0)}/{fmt(r['deaths'], 0)}/"
                      f"{fmt(r['assists'], 0)}  win%={fmt(r['winrate_pct'], 0):<5}"
                      f" LR={fmt_signed(r['leetify_rating_points'])} pts")
    if not (S or L or M):
        print("Sin datos todavia. Corre 'sync'.")


def cmd_analyze():
    with closing(db()) as con:
        print_analysis(build_analysis(con))


# =====================================================================
# EXPORT / DUMP / STATUS
# =====================================================================
STEAM_COUNTERS = ["total_kills", "total_deaths", "total_rounds_played", "total_matches_played",
                  "total_matches_won", "total_mvps", "total_damage_done", "total_shots_fired",
                  "total_shots_hit", "total_kills_headshot", "total_time_played"]


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def cmd_export():
    con = db()
    try:
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        snaps = load_snapshots(con, "snapshots")
        dk = list(derived({}).keys())
        write_csv(EXPORT_DIR / "steam_snapshots.csv", ["ts", "fecha"] + STEAM_COUNTERS + dk,
                  [[ts, iso(ts)] + [s.get(c) for c in STEAM_COUNTERS] +
                   [round(derived(s)[k], 4) for k in dk] for ts, s in snaps])
        lfs = load_snapshots(con, "lf_snapshots")
        names = sorted({k for _, s in lfs for k in s})
        rating_columns = [
            name for name in names
            if name.startswith("rating.") and name not in PROFILE_RATINGS_0100
        ]
        profile_headers = (["ts", "fecha"] + names
                           + [f"{name}_points" for name in rating_columns])
        profile_rows = [
            [ts, iso(ts)] + [snapshot.get(name) for name in names]
            + [leetify_rating_points(snapshot.get(name)) for name in rating_columns]
            for ts, snapshot in lfs
        ]
        write_csv(EXPORT_DIR / "leetify_profile_snapshots.csv",
                  profile_headers, profile_rows)
        cur = con.execute("SELECT * FROM lf_match_stats")
        cols = [c[0] for c in cur.description if c[0] != "raw"]
        idx = [i for i, c in enumerate(c[0] for c in cur.description) if c != "raw"]
        raw_rows = [dict(zip(cols, (row[i] for i in idx))) for row in cur.fetchall()]
        sorted_rows = sort_matches_chronologically(raw_rows)
        rating_position = cols.index("rating") if "rating" in cols else None
        export_cols = list(cols)
        if rating_position is not None:
            export_cols.insert(rating_position + 1, "leetify_rating_raw")
            export_cols.insert(rating_position + 2, "leetify_rating_points")
        export_rows = []
        for match in sorted_rows:
            values = [match[col] for col in cols]
            if rating_position is not None:
                values.insert(rating_position + 1, match["rating"])
                values.insert(rating_position + 2,
                              leetify_rating_points(match["rating"]))
            export_rows.append(values)
        write_csv(EXPORT_DIR / "leetify_matches.csv", export_cols, export_rows)
        bundle = {"validation": validate(con), "analysis": build_analysis(con)}
        (EXPORT_DIR / "analysis_bundle.json").write_text(
            json.dumps(bundle, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    finally:
        con.close()
    print(f"Exportado en {EXPORT_DIR}/: steam_snapshots.csv, leetify_profile_snapshots.csv, "
          "leetify_matches.csv, analysis_bundle.json")


def cmd_report():
    cmd_export()
    from .report import generate_report

    template = Path(__file__).resolve().parent.parent / "cs2_report_template.qmd"
    try:
        pdf_path = generate_report(EXPORT_DIR, template)
    except (RuntimeError, ValueError) as error:
        sys.exit(str(error))
    print(f"Informe PDF generado: {pdf_path}")


def cmd_dump():
    with closing(db()) as con:
        d = EXPORT_DIR / "raw"
        d.mkdir(parents=True, exist_ok=True)
        for ep in ("steam.summary", "steam.stats", "leetify.profile", "leetify.matches"):
            _, data = latest_raw(con, ep)
            if data is not None:
                (d / f"{ep}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                              encoding="utf-8")
                print(f"  {d / (ep + '.json')}")


def cmd_status():
    with closing(db()) as con:
        q = lambda sql: con.execute(sql).fetchone()[0]
        print(f"Snapshots Steam:    {q('SELECT COUNT(DISTINCT ts) FROM snapshots')}")
        print(f"Snapshots Leetify:  {q('SELECT COUNT(DISTINCT ts) FROM lf_snapshots')}")
        print(f"Partidas Leetify:   {q('SELECT COUNT(*) FROM lf_match_stats')}")
        print(f"Respuestas crudas:  {q('SELECT COUNT(*) FROM raw_responses')}")


def cmd_run():
    cmd_sync()
    print()
    cmd_validate()
    print()
    cmd_export()


def cmd_run_report():
    cmd_sync()
    print()
    cmd_validate()
    print()
    cmd_report()


COMMANDS = {"sync": cmd_sync, "validate": cmd_validate, "analyze": cmd_analyze,
            "export": cmd_export, "report": cmd_report, "dump": cmd_dump,
            "status": cmd_status, "run": cmd_run, "run-report": cmd_run_report}


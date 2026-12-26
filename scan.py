#!/usr/bin/env python3
"""
Sincroniza el universo de artistas (Muspy ∪ Airsonic ∪ Last.fm por encima de
un umbral de scrobbles), trae la discografia (Album/EP) de cada uno desde
MusicBrainz, y marca que discos ya se tienen (Airsonic + qBittorrent/FLAC).

Uso:
    python scan.py                          # las 3 fases
    python scan.py --only universe
    python scan.py --only discography,have
    python scan.py --only discography --force-discography   # reescanea todo
"""
import argparse
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

from clients import airsonic_client, flac_scan, lastfm_client, lastfm_mirror_client, muspy_client, musicbrainz_client, qbittorrent_client
from clients.normalize import normalize
from config import (
    AIRSONIC_API_VERSION, AIRSONIC_PASSWORD, AIRSONIC_URL, AIRSONIC_USER,
    DB_PATH,
    LASTFM_API_KEY, LASTFM_MIN_PLAYCOUNT, LASTFM_SCROBBLES_DB, LASTFM_USERNAME,
    MB_EMAIL,
    MUSPY_PASSWORD, MUSPY_USERNAME,
    QB_CATEGORY, QB_HOST, QB_LOCAL_PATH, QB_PASS, QB_PORT, QB_REMOTE_PATH, QB_USER,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS artists (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    name                  TEXT NOT NULL,
    norm_name             TEXT NOT NULL UNIQUE,
    mbid                  TEXT,
    discography_synced_at TEXT,
    mbid_gone             TEXT  -- MBID que MusicBrainz ya no tiene (404); no se vuelve a coger de Muspy
);

CREATE TABLE IF NOT EXISTS artist_sources (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    source    TEXT NOT NULL CHECK(source IN ('muspy', 'airsonic', 'lastfm')),
    UNIQUE(artist_id, source)
);

CREATE TABLE IF NOT EXISTS release_groups (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    artist_id           INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    mbid                TEXT UNIQUE,
    title               TEXT NOT NULL,
    norm_title          TEXT NOT NULL,
    primary_type        TEXT,
    first_release_date  TEXT,
    have                INTEGER NOT NULL DEFAULT 0,
    have_sources        TEXT
);
CREATE INDEX IF NOT EXISTS idx_rg_artist ON release_groups(artist_id);

CREATE TABLE IF NOT EXISTS availability (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    release_group_id INTEGER NOT NULL REFERENCES release_groups(id) ON DELETE CASCADE,
    source            TEXT NOT NULL CHECK(source IN ('orpheus', 'youtube', 'bandcamp')),
    url               TEXT,
    meta              TEXT,
    checked_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_avail_rg ON availability(release_group_id);

CREATE TABLE IF NOT EXISTS have_sync (
    source   TEXT PRIMARY KEY,
    last_ok  TEXT NOT NULL  -- última vez que se pudo leer la fuente entera
);
"""

# Re-sincroniza la discografia de un artista si la ultima sync tiene mas de
# esto -- evita repetir cientos de llamadas a MusicBrainz en cada
# "Sincronizar" una vez que ya esta poblado.
DISCOGRAPHY_REFRESH_DAYS = 30
MB_RATE_LIMIT_SECONDS = 1.0
# Tope por pasada (los más atrasados primero): sin él, los ~3000 artistas que
# se bajaron el mismo día caducan también a la vez y una sola pasada acapara
# durante horas o días la cola de mb_proxy.
DISCOGRAPHY_MAX_PER_RUN = 1000
# Fallos pasajeros seguidos tras los que se da MusicBrainz por caído y se para.
MB_MAX_CONSECUTIVE_FAILURES = 5
# Los fallos pasajeros solo son un ERROR si duran: ninguna discografía
# sincronizada en dos pasadas semanales, o artistas con la suya muy atrasada.
MB_OUTAGE_ERROR_DAYS = 13
DISCOGRAPHY_STALE_ERROR_DAYS = 75


def init_db(conn):
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(artists)")}
    if "mbid_gone" not in cols:
        conn.execute("ALTER TABLE artists ADD COLUMN mbid_gone TEXT")
    conn.commit()


def upsert_artist(conn, name, mbid=None):
    norm = normalize(name)
    if not norm:
        return None
    conn.execute(
        """INSERT INTO artists(name, norm_name, mbid) VALUES(?, ?, ?)
           ON CONFLICT(norm_name) DO UPDATE SET mbid=COALESCE(mbid, NULLIF(excluded.mbid, mbid_gone))""",
        (name, norm, mbid),
    )
    return conn.execute("SELECT id FROM artists WHERE norm_name=?", (norm,)).fetchone()[0]


def _artist_id_by_name(conn, name):
    row = conn.execute("SELECT id FROM artists WHERE norm_name=?", (normalize(name),)).fetchone()
    return row[0] if row else None


def replace_source_artists(conn, source, rows):
    """rows: [{name, mbid?}, ...]. Reemplaza por completo los artistas
    vinculados a esta fuente (borra el enlace en artist_sources + reinserta),
    igual filosofia que artist-sync/scan.py::replace_source -- si un artista
    desaparece de la fuente (deja de seguirse en Muspy, sale de la
    biblioteca...), su enlace con esa fuente desaparece tambien de aqui."""
    conn.execute("DELETE FROM artist_sources WHERE source=?", (source,))
    for row in rows:
        artist_id = upsert_artist(conn, row["name"], row.get("mbid"))
        if artist_id is None:
            continue
        conn.execute(
            "INSERT INTO artist_sources(artist_id, source) VALUES(?, ?) ON CONFLICT(artist_id, source) DO NOTHING",
            (artist_id, source),
        )
    conn.commit()
    print(f"  [{source}] {len(rows)} artistas")


def prune_orphan_artists(conn):
    """Artistas que se quedaron sin ninguna fuente (union vacia) -- el
    ON DELETE CASCADE se lleva por delante sus release_groups/availability."""
    cur = conn.execute("DELETE FROM artists WHERE id NOT IN (SELECT DISTINCT artist_id FROM artist_sources)")
    conn.commit()
    if cur.rowcount:
        print(f"  [universo] {cur.rowcount} artistas sin ninguna fuente, eliminados")


def sync_artist_universe(conn):
    if MUSPY_USERNAME and MUSPY_PASSWORD:
        try:
            user_id = muspy_client.get_user_id(MUSPY_USERNAME, MUSPY_PASSWORD)
            artists = muspy_client.list_followed_artists(MUSPY_USERNAME, MUSPY_PASSWORD, user_id)
            replace_source_artists(conn, "muspy", [{"name": a["name"], "mbid": a.get("mbid")} for a in artists])
        except Exception as exc:
            print(f"  [muspy] ERROR: {exc}", file=sys.stderr)
    else:
        print("  [muspy] sin credenciales, omitido")

    if AIRSONIC_PASSWORD:
        try:
            artists = airsonic_client.list_artists(AIRSONIC_URL, AIRSONIC_USER, AIRSONIC_PASSWORD, AIRSONIC_API_VERSION)
            replace_source_artists(conn, "airsonic", [{"name": a["name"]} for a in artists])
        except Exception as exc:
            print(f"  [airsonic] ERROR: {exc}", file=sys.stderr)
    else:
        print("  [airsonic] sin credenciales, omitido")

    if LASTFM_MIN_PLAYCOUNT > 0:
        try:
            if lastfm_mirror_client.available(LASTFM_SCROBBLES_DB):
                artists = lastfm_mirror_client.top_artists(LASTFM_SCROBBLES_DB, min_playcount=LASTFM_MIN_PLAYCOUNT)
            elif LASTFM_API_KEY and LASTFM_USERNAME:
                artists = lastfm_client.top_artists(LASTFM_API_KEY, LASTFM_USERNAME, min_playcount=LASTFM_MIN_PLAYCOUNT)
            else:
                print("  [lastfm] umbral de scrobbles activado pero sin espejo compartido ni credenciales de API, omitido")
                artists = None
            if artists is not None:
                replace_source_artists(conn, "lastfm", [{"name": a["name"], "mbid": a.get("mbid")} for a in artists])
        except Exception as exc:
            print(f"  [lastfm] ERROR: {exc}", file=sys.stderr)
    else:
        # Filtro desactivado (umbral 0) -- se limpia cualquier artista que
        # solo estuviera aqui por Last.fm de una configuracion anterior.
        replace_source_artists(conn, "lastfm", [])
        print("  [lastfm] filtro de scrobbles desactivado (LASTFM_MIN_PLAYCOUNT=0)")

    prune_orphan_artists(conn)


def sync_discography(conn, force=False, stale_hours=None):
    if force:
        rows = conn.execute("SELECT id, name, mbid FROM artists WHERE mbid IS NOT NULL").fetchall()
    elif stale_hours is not None:
        # Reintentar solo lo que falló en un sync reciente (no actualizó discography_synced_at)
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=stale_hours)).isoformat()
        rows = conn.execute(
            """SELECT id, name, mbid FROM artists WHERE mbid IS NOT NULL
               AND (discography_synced_at IS NULL OR discography_synced_at < ?)""",
            (cutoff,),
        ).fetchall()
    else:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=DISCOGRAPHY_REFRESH_DAYS)).isoformat()
        rows = conn.execute(
            """SELECT id, name, mbid FROM artists WHERE mbid IS NOT NULL
               AND (discography_synced_at IS NULL OR discography_synced_at < ?)
               ORDER BY discography_synced_at""",
            (cutoff,),
        ).fetchall()

    down = 0  # fallos pasajeros seguidos

    # Artistas sin MBID (tipicamente venidos solo de Airsonic/Last.fm) --
    # intenta resolverlo antes de descartarlos de la discografia.
    for artist_id, name in conn.execute("SELECT id, name FROM artists WHERE mbid IS NULL").fetchall():
        try:
            mbid = musicbrainz_client.search_mbid(name, MB_EMAIL)
            down = 0
        except Exception as exc:
            mbid = None
            reason = musicbrainz_client.transient_reason(exc)
            if reason:
                print(f"    AVISO: MBID de '{name}' sin resolver ({reason}); se reintenta en la próxima pasada")
                down += 1
                if down >= MB_MAX_CONSECUTIVE_FAILURES:
                    break
            else:
                print(f"    ERROR resolviendo MBID de '{name}': {exc}", file=sys.stderr)
        time.sleep(MB_RATE_LIMIT_SECONDS)
        if mbid:
            conn.execute("UPDATE artists SET mbid=? WHERE id=?", (mbid, artist_id))
            conn.commit()
            rows.append((artist_id, name, mbid))

    # Various Artists y demás comodines de MusicBrainz no tienen discografía
    # propia que completar: se saltan y se borra lo que se bajó antes.
    special = musicbrainz_client.SPECIAL_PURPOSE_MBIDS
    rows = [r for r in rows if r[2] not in special]
    marks = ",".join("?" * len(special))
    purged = conn.execute(
        f"""DELETE FROM release_groups WHERE artist_id IN
            (SELECT id FROM artists WHERE mbid IN ({marks}))""",
        tuple(special),
    ).rowcount
    conn.commit()
    if purged:
        print(f"  [discografia] {purged} discos de artistas comodín (Various Artists…) borrados")

    if not force and stale_hours is None and len(rows) > DISCOGRAPHY_MAX_PER_RUN:
        print(f"  [discografia] {len(rows)} artistas pendientes; en esta pasada, los {DISCOGRAPHY_MAX_PER_RUN} más atrasados")
        rows = rows[:DISCOGRAPHY_MAX_PER_RUN]

    print(f"  [discografia] {len(rows)} artistas a sincronizar")
    # Lo que falla por algo pasajero se reintenta una vez al final.
    pending = rows
    for _ in range(2):
        failed = []
        for i, (artist_id, name, mbid) in enumerate(pending):
            if down >= MB_MAX_CONSECUTIVE_FAILURES:
                failed.extend(pending[i:])
                break
            try:
                _sync_artist(conn, artist_id, name, mbid)
                down = 0
            except Exception as exc:
                reason = musicbrainz_client.transient_reason(exc)
                if reason:
                    print(f"    AVISO: discografía de '{name}' sin bajar ({reason})")
                    failed.append((artist_id, name, mbid))
                    down += 1
                else:
                    print(f"    ERROR discografia de '{name}': {exc}", file=sys.stderr)
        pending = failed
        if not pending or down >= MB_MAX_CONSECUTIVE_FAILURES:
            break

    if down >= MB_MAX_CONSECUTIVE_FAILURES:
        print(f"  [discografia] AVISO: MusicBrainz no responde ({down} intentos seguidos); se para aquí")
    if pending:
        print(f"  [discografia] AVISO: {len(pending)} artistas quedan pendientes para la próxima pasada")
        _report_long_outage(conn)


def _report_long_outage(conn):
    """ERROR (que sí avisa) si los fallos pasajeros han dejado de serlo."""
    now = datetime.now(timezone.utc)
    last = conn.execute("SELECT MAX(discography_synced_at) FROM artists").fetchone()[0]
    if last and last < (now - timedelta(days=MB_OUTAGE_ERROR_DAYS)).isoformat():
        print(f"  [discografia] ERROR: ninguna discografía sincronizada desde {last[:10]}; "
              f"revisa MusicBrainz y mb_proxy", file=sys.stderr)
        return
    special = tuple(musicbrainz_client.SPECIAL_PURPOSE_MBIDS)
    stale = conn.execute(
        f"""SELECT COUNT(*) FROM artists WHERE discography_synced_at < ?
            AND mbid IS NOT NULL AND mbid NOT IN ({",".join("?" * len(special))})""",
        ((now - timedelta(days=DISCOGRAPHY_STALE_ERROR_DAYS)).isoformat(), *special),
    ).fetchone()[0]
    if stale:
        print(f"  [discografia] ERROR: {stale} artistas llevan más de {DISCOGRAPHY_STALE_ERROR_DAYS} días "
              f"sin poder sincronizarse", file=sys.stderr)


def _sync_artist(conn, artist_id, name, mbid):
    try:
        releases = musicbrainz_client.discography(mbid, MB_EMAIL)
    except musicbrainz_client.ArtistNotFound:
        mbid = _replace_gone_mbid(conn, artist_id, name, mbid)
        if not mbid:
            return
        releases = musicbrainz_client.discography(mbid, MB_EMAIL)
    for r in releases:
        conn.execute(
            """INSERT INTO release_groups(artist_id, mbid, title, norm_title, primary_type, first_release_date)
               VALUES(?, ?, ?, ?, ?, ?)
               ON CONFLICT(mbid) DO UPDATE SET
                   title=excluded.title, norm_title=excluded.norm_title,
                   primary_type=excluded.primary_type, first_release_date=excluded.first_release_date""",
            (artist_id, r["mbid"], r["title"], normalize(r["title"]), r["primary_type"], r["first_release_date"]),
        )
    conn.execute(
        "UPDATE artists SET discography_synced_at=? WHERE id=?",
        (datetime.now(timezone.utc).isoformat(), artist_id),
    )
    conn.commit()
    time.sleep(MB_RATE_LIMIT_SECONDS)


def _replace_gone_mbid(conn, artist_id, name, old_mbid):
    """El MBID del artista ya no existe en MusicBrainz (404). No es un fallo
    del job, sino un dato caducado: se busca el vigente (fusión o nombre
    exacto) y, si no hay uno claro, se deja sin MBID. Devuelve el nuevo MBID
    o None. Se apunta el viejo en mbid_gone para que la siguiente sync de
    Muspy no lo vuelva a meter."""
    time.sleep(MB_RATE_LIMIT_SECONDS)
    new = musicbrainz_client.current_mbid(old_mbid, MB_EMAIL)
    how = "fusionado en"
    if not new:
        time.sleep(MB_RATE_LIMIT_SECONDS)
        new = musicbrainz_client.search_mbid(name, MB_EMAIL)
        how = "por nombre:"
    if new == old_mbid:
        new = None
    conn.execute("UPDATE artists SET mbid=?, mbid_gone=? WHERE id=?", (new, old_mbid, artist_id))
    conn.commit()
    if new:
        print(f"    AVISO: '{name}' tenía un MBID que ya no existe en MusicBrainz ({old_mbid}); {how} {new}")
        time.sleep(MB_RATE_LIMIT_SECONDS)
    else:
        print(f"    AVISO: '{name}' tenía un MBID que ya no existe en MusicBrainz ({old_mbid}) y no hay un "
              f"único artista con ese nombre; queda sin discografía hasta que se corrija (p. ej. en Muspy)")
    return new


# qBittorrent se pausa a propósito (p. ej. mientras Mixxx está abierto): que no
# responda solo es un ERROR si lleva más de estos días sin poder leerse.
QB_OUTAGE_ERROR_DAYS = 3


def _replace_have(conn, source, albums):
    """albums: {(artist_id, norm_title), ...}. Sustituye de una vez las marcas
    de esta fuente, sin tocar las de las demás."""
    for rg_id, have_sources in conn.execute(
        "SELECT id, have_sources FROM release_groups WHERE have_sources IS NOT NULL"
    ).fetchall():
        sources = set(have_sources.split(","))
        if source in sources:
            sources.discard(source)
            _set_have(conn, rg_id, sources)
    for artist_id, norm_title in albums:
        row = conn.execute(
            "SELECT id, have_sources FROM release_groups WHERE artist_id=? AND norm_title=?",
            (artist_id, norm_title),
        ).fetchone()
        if row:
            _set_have(conn, row[0], {s for s in (row[1] or "").split(",") if s} | {source})
    conn.execute("INSERT OR REPLACE INTO have_sync(source, last_ok) VALUES(?, ?)",
                 (source, datetime.now(timezone.utc).isoformat()))
    conn.commit()


def _set_have(conn, rg_id, sources):
    conn.execute("UPDATE release_groups SET have=?, have_sources=? WHERE id=?",
                 (1 if sources else 0, ",".join(sorted(sources)) or None, rg_id))


def _airsonic_albums(conn):
    albums = set()
    for a in airsonic_client.list_artists(AIRSONIC_URL, AIRSONIC_USER, AIRSONIC_PASSWORD, AIRSONIC_API_VERSION):
        artist_id = _artist_id_by_name(conn, a["name"])
        if not artist_id:
            continue
        for album in airsonic_client.list_albums(AIRSONIC_URL, AIRSONIC_USER, AIRSONIC_PASSWORD, AIRSONIC_API_VERSION, a["id"]):
            albums.add((artist_id, normalize(album["name"])))
    return albums


def _qbittorrent_albums(conn):
    paths = qbittorrent_client.list_content_paths(QB_HOST, QB_PORT, QB_USER, QB_PASS, QB_CATEGORY, QB_REMOTE_PATH, QB_LOCAL_PATH)
    albums = set()
    for entry in flac_scan.scan_artist_albums(paths):
        artist_id = _artist_id_by_name(conn, entry["artist"])
        if artist_id:
            albums.add((artist_id, normalize(entry["album"])))
    return albums


def _report_qbittorrent_down(conn):
    """AVISO si qBittorrent lleva poco sin responder; ERROR (que sí avisa) si dura."""
    now = datetime.now(timezone.utc)
    # Sin ninguna lectura buena apuntada, se cuenta desde este primer fallo.
    conn.execute("INSERT OR IGNORE INTO have_sync(source, last_ok) VALUES('qbittorrent', ?)", (now.isoformat(),))
    conn.commit()
    last_ok = conn.execute("SELECT last_ok FROM have_sync WHERE source='qbittorrent'").fetchone()[0]
    if last_ok < (now - timedelta(days=QB_OUTAGE_ERROR_DAYS)).isoformat():
        print(f"  [have/qbittorrent] ERROR: {QB_HOST}:{QB_PORT} no responde y no se ha podido leer "
              f"desde {last_ok[:10]}", file=sys.stderr)
    else:
        print(f"  [have/qbittorrent] AVISO: {QB_HOST}:{QB_PORT} no responde (¿en pausa?); "
              f"se conservan las marcas anteriores")


def sync_have_status(conn):
    # Cada fuente se lee entera antes de tocar la base: si falla, se conservan
    # las marcas que dejó la última lectura buena.
    if AIRSONIC_PASSWORD:
        try:
            _replace_have(conn, "airsonic", _airsonic_albums(conn))
            print("  [have/airsonic] hecho")
        except Exception as exc:
            conn.rollback()
            print(f"  [have/airsonic] ERROR: {exc}", file=sys.stderr)
    else:
        _replace_have(conn, "airsonic", set())
        print("  [have/airsonic] sin credenciales, omitido")

    if QB_PASS:
        try:
            _replace_have(conn, "qbittorrent", _qbittorrent_albums(conn))
            print("  [have/qbittorrent] hecho")
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            _report_qbittorrent_down(conn)
        except Exception as exc:
            conn.rollback()
            print(f"  [have/qbittorrent] ERROR: {exc}", file=sys.stderr)
    else:
        _replace_have(conn, "qbittorrent", set())
        print("  [have/qbittorrent] sin credenciales, omitido")


PHASES = {
    "universe": sync_artist_universe,
    "discography": sync_discography,
    "have": sync_have_status,
}


def main():
    parser = argparse.ArgumentParser(description="Sincroniza universo de artistas + discografia + estado de biblioteca")
    parser.add_argument("--only", help="Lista separada por comas: universe,discography,have")
    parser.add_argument("--force-discography", action="store_true",
                         help="Reescanea la discografia de TODOS los artistas, no solo los pendientes/caducados")
    parser.add_argument("--stale-hours", type=float,
                         help="Reescanea la discografia de los artistas no sincronizados en las ultimas N horas "
                              "(p.ej. los que fallaron en un --force-discography reciente)")
    args = parser.parse_args()

    phases = list(PHASES)
    if args.only:
        phases = [p.strip() for p in args.only.split(",") if p.strip()]
        unknown = set(phases) - set(PHASES)
        if unknown:
            print(f"Fases desconocidas: {unknown}", file=sys.stderr)
            sys.exit(1)

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    init_db(conn)

    for phase in phases:
        print(f"Sincronizando {phase}...")
        try:
            if phase == "discography":
                sync_discography(conn, force=args.force_discography, stale_hours=args.stale_hours)
            else:
                PHASES[phase](conn)
        except Exception as exc:
            print(f"  [{phase}] ERROR: {exc}", file=sys.stderr)

    conn.close()


if __name__ == "__main__":
    main()

"""Resuelve el MBID de un artista por nombre, y trae su discografia completa
(release-groups: Album/EP/Single) desde MusicBrainz."""
import time

import requests

from .normalize import normalize
import os
MB_WS = os.environ.get("MB_BASE_URL", "http://127.0.0.1:8800/ws/2")  # mb_proxy (~/gits/pollo/mb_proxy)

SEARCH_URL = MB_WS + "/artist/"
ARTIST_URL = MB_WS + "/artist/{}"
RELEASE_GROUP_URL = MB_WS + "/release-group"
PAGE_SIZE = 100

# «Special purpose artists» de MusicBrainz: no son artistas, sino comodines
# para recopilatorios y créditos desconocidos. Various Artists tiene decenas
# de miles de release-groups: su discografía no es un «disco que me falta»,
# tarda horas en bajarse y acababa en un 503 a mitad de paginación.
SPECIAL_PURPOSE_MBIDS = {
    "89ad4ac3-39f7-470e-963a-56509c546377",  # Various Artists
    "125ec42a-7229-4250-afc5-e057484327fe",  # [unknown]
    "f731ccc4-e22a-43af-a747-64213329e088",  # [anonymous]
    "33cf029c-63b0-41a0-9855-be2a3665fb3b",  # [data]
    "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61",  # [no artist]
    "9be7f096-97ec-4615-8957-8d40b5dcbc41",  # [traditional]
    "314e1c25-dde7-4e4d-b2f4-0a7b9f7c56dc",  # [dialogue]
}

# Secondary-types que NO cuentan como "disco que me falta" en un uso
# habitual de completismo -- directos/recopilatorios/remixes/BSOs no son el
# mismo tipo de lanzamiento que un album o EP de estudio "nuevo".
_EXCLUDED_SECONDARY_TYPES = {
    "Live", "Compilation", "Remix", "DJ-mix", "Mixtape/Street",
    "Soundtrack", "Interview", "Audiobook", "Spokenword", "Demo",
}


def _headers(contact_email):
    return {"User-Agent": f"discografia-gaps/1.0 ({contact_email})"}


# mb_proxy ya reintenta por su cuenta (hasta ~10 min por petición): si una
# llamada ha gastado más que esto, no se vuelve a pedir en el momento.
RETRY_BUDGET_SECONDS = 120


def _get(url, params, headers, timeout, retries=4):
    """GET con reintentos: cuando la IP se pasa de ritmo, MusicBrainz responde
    503 (a veces 429) o directamente corta la conexión (SSLEOFError /
    ConnectionError) -- sin esto, un sync completo se saltaba cientos de
    artistas, sobre todo si otro servicio del mismo servidor consulta MB a la vez."""
    start = time.monotonic()
    for attempt in range(retries):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        except requests.exceptions.ConnectionError:
            if attempt == retries - 1 or time.monotonic() - start > RETRY_BUDGET_SECONDS:
                raise
            time.sleep(5 * (attempt + 1))
            continue
        if (resp.status_code not in (429, 502, 503, 504) or attempt == retries - 1
                or time.monotonic() - start > RETRY_BUDGET_SECONDS):
            resp.raise_for_status()
            return resp
        time.sleep(5 * (attempt + 1))


def transient_reason(exc):
    """Motivo corto si el fallo es pasajero (MusicBrainz o mb_proxy caídos o
    saturados: sin conexión, timeout, 429 o 5xx); None si es otra cosa."""
    if isinstance(exc, requests.exceptions.Timeout):
        return "sin respuesta a tiempo"
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError)):
        return "sin conexión"
    resp = getattr(exc, "response", None)
    if resp is not None and (resp.status_code == 429 or resp.status_code >= 500):
        return f"HTTP {resp.status_code}"
    return None


class ArtistNotFound(Exception):
    """El MBID no existe en MusicBrainz (404 «Not Found»): el artista se
    borró o el MBID venía mal (de Muspy o de una búsqueda antigua)."""


def _is_not_found(exc):
    resp = getattr(exc, "response", None)
    if resp is None or resp.status_code != 404:
        return False
    # Solo el 404 «de verdad»: MB a veces contesta «busy» con códigos raros.
    try:
        return resp.json().get("error") == "Not Found"
    except ValueError:
        return False


def current_mbid(artist_mbid, contact_email="admin@localhost"):
    """MBID vigente de un artista. Si se fusionó con otro, el lookup redirige
    y devuelve el id del destino (el browse de release-groups no redirige: da
    404). None si ya no existe."""
    try:
        resp = _get(ARTIST_URL.format(artist_mbid), {"fmt": "json"}, _headers(contact_email), 600)
    except requests.exceptions.HTTPError as exc:
        if _is_not_found(exc):
            return None
        raise
    return resp.json().get("id")


def _lucene_phrase(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def search_mbid(artist_name, contact_email="admin@localhost"):
    """MBID del artista cuyo nombre (o un alias) coincide EXACTAMENTE con
    artist_name tras normalize(). Si no hay ninguno, o hay varios (p. ej.
    cuatro grupos «Floaters»), devuelve None: mejor sin discografía que con la
    de otro artista. Antes se cogía el primer resultado de una búsqueda sin
    comillas, y «Ichiko Aoba» acababa siendo el grupo «AOBA»."""
    norm = normalize(artist_name)
    if not norm:
        return None
    phrase = _lucene_phrase(artist_name)
    params = {"query": f"artist:{phrase} OR alias:{phrase}", "fmt": "json", "limit": 25}
    resp = _get(SEARCH_URL, params, _headers(contact_email), 600)
    by_name, by_alias = set(), set()
    for a in resp.json().get("artists", []):
        if normalize(a.get("name")) == norm:
            by_name.add(a.get("id"))
        elif any(normalize(al.get("name")) == norm for al in a.get("aliases", [])):
            by_alias.add(a.get("id"))
    # Primero el nombre principal: «Radiohead» también es alias de «On a
    # Friday» (su grupo anterior), y eso no la hace ambigua.
    by_name -= SPECIAL_PURPOSE_MBIDS
    by_alias -= SPECIAL_PURPOSE_MBIDS
    for matches in (by_name, by_alias):
        if matches:
            return matches.pop() if len(matches) == 1 else None
    return None


def discography(artist_mbid, contact_email="admin@localhost", types=("album", "ep", "single")):
    """Devuelve [{mbid, title, primary_type, first_release_date}, ...] para
    un artista, paginando y filtrando los secondary-types de
    _EXCLUDED_SECONDARY_TYPES (salvo que ese sea el UNICO tipo listado para
    el release-group, en cuyo caso no hay un primary-type "limpio" que
    prefereir y se deja pasar)."""
    headers = _headers(contact_email)
    type_param = "|".join(types)
    results = []
    offset = 0

    while True:
        params = {
            "artist": artist_mbid,
            "type": type_param,
            "fmt": "json",
            "limit": PAGE_SIZE,
            "offset": offset,
        }
        try:
            resp = _get(RELEASE_GROUP_URL, params, headers, 600)
        except requests.exceptions.HTTPError as exc:
            if _is_not_found(exc):
                raise ArtistNotFound(artist_mbid) from exc
            raise
        data = resp.json()

        for rg in data.get("release-groups", []):
            secondary = set(rg.get("secondary-types", []))
            if secondary and secondary.issubset(_EXCLUDED_SECONDARY_TYPES):
                continue
            results.append({
                "mbid": rg.get("id"),
                "title": rg.get("title"),
                "primary_type": rg.get("primary-type"),
                "first_release_date": rg.get("first-release-date") or None,
            })

        total = data.get("release-group-count", len(results))
        offset += PAGE_SIZE
        if offset >= total:
            break
        # Rate limit cortes de MusicBrainz (~1 req/s) solo hace falta entre
        # paginas del mismo artista -- el espaciado ENTRE artistas lo hace
        # scan.py.
        time.sleep(1)

    return results

"""Nearby mosques and halal food from OpenStreetMap (Overpass API).

Privacy and load, by design:
- The client sends its position rounded to ~1 km (2 decimals) and sorts by distance from its
  exact position itself, so the server never learns where the user stands.
- Rounding also makes results shareable: one cached answer per ~1 km cell (7 days in memory,
  and CDN-cacheable), so the free Overpass service is queried rarely.

Reliability: public Overpass servers are often overloaded (seen: 504s and 20 s timeouts on
all three at once). One bounded query per request, a mirror tried if the main server fails,
all inside a time budget below the function limit, and the last good answer for the cell is
served when every server fails.
"""

import math
import time
from collections import OrderedDict
from threading import Lock
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.core.limiter import limiter

router = APIRouter()

_SERVERS = ("https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter")
_BUDGET_S = 8.5  # stay well inside the serverless function's time limit
_USER_AGENT = "NoorSafar/1.0 (+https://noor-travels-chi.vercel.app)"
_http = httpx.Client(limits=httpx.Limits(max_keepalive_connections=4))

_CACHE_TTL_S = 7 * 24 * 3600
_CACHE_MAX = 512
_cache: OrderedDict[tuple, tuple[float, list[dict]]] = OrderedDict()
_lock = Lock()

RADIUS_M = 2500
MAX_PLACES = 60

_FOOD_TYPES = {"restaurant", "fast_food", "cafe", "food_court"}
_SHOP_TYPES = {"butcher", "supermarket", "convenience", "deli"}

Kind = Literal["mosque", "halal"]


def _query(kind: Kind, lat: float, lng: float, radius: int) -> str:
    around = f"(around:{radius},{lat},{lng})"
    if kind == "mosque":
        body = f'nwr["amenity"="place_of_worship"]["religion"="muslim"]{around};'
    else:
        body = f'nwr["diet:halal"~"^(yes|only)$"]{around};nwr["halal"~"^(yes|only)$"]{around};'
    return f"[out:json][timeout:7];({body});out center tags {MAX_PLACES * 2};"


def _parse(kind: Kind, elements: list[dict]) -> list[dict]:
    places = []
    for el in elements:
        tags = el.get("tags") or {}
        if kind == "halal" and not (tags.get("amenity") in _FOOD_TYPES or tags.get("shop") in _SHOP_TYPES):
            continue  # halal-tagged but not somewhere to eat or buy food
        lat = el.get("lat", (el.get("center") or {}).get("lat"))
        lng = el.get("lon", (el.get("center") or {}).get("lon"))
        if lat is None or lng is None:
            continue
        address = ", ".join(
            p for p in (tags.get("addr:housenumber"), tags.get("addr:street"), tags.get("addr:suburb") or tags.get("addr:city")) if p
        )
        places.append(
            {
                "id": f"{el.get('type', 'n')[0]}{el.get('id')}",
                "name": tags.get("name:en") or tags.get("name") or "",
                "lat": round(float(lat), 6),
                "lng": round(float(lng), 6),
                "type": tags.get("amenity") or tags.get("shop") or "",
                "address": address,
                "cuisine": tags.get("cuisine", "").replace(";", ", "),
                "opening_hours": tags.get("opening_hours", ""),
            }
        )
    return places


def _distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    rad = math.pi / 180
    h = math.sin((lat2 - lat1) * rad / 2) ** 2 + math.cos(lat1 * rad) * math.cos(lat2 * rad) * math.sin((lng2 - lng1) * rad / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def _fetch(kind: Kind, lat: float, lng: float) -> list[dict]:
    """First server that answers within the budget; raises if none does."""
    deadline = time.monotonic() + _BUDGET_S
    last_error: Exception = httpx.ConnectError("no server tried")
    for server in _SERVERS:
        remaining = deadline - time.monotonic()
        if remaining < 1.5:
            break
        try:
            resp = _http.post(
                server, data={"data": _query(kind, lat, lng, RADIUS_M)}, headers={"User-Agent": _USER_AGENT}, timeout=remaining
            )
            if resp.status_code != 200:
                raise httpx.HTTPStatusError(f"overpass {resp.status_code}", request=resp.request, response=resp)
            places = _parse(kind, resp.json().get("elements", []))
            # Nearest to the cell centre first; the client re-sorts from the user's exact position.
            places.sort(key=lambda p: _distance_m(lat, lng, p["lat"], p["lng"]))
            return places[:MAX_PLACES]
        except (httpx.HTTPError, ValueError) as exc:
            last_error = exc
    raise last_error


@router.get("/nearby")
@limiter.limit("20/minute")
def nearby(
    request: Request,
    response: Response,
    kind: Kind = Query(...),
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
):
    # Coarsen here too, so the cache stays per-cell even if a client sends a precise position.
    lat, lng = round(lat, 2), round(lng, 2)
    key = (kind, lat, lng)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL_S:
            _cache.move_to_end(key)
            response.headers["Cache-Control"] = "public, max-age=3600, s-maxage=86400"
            return {"places": hit[1], "source": "OpenStreetMap"}
    try:
        places = _fetch(kind, lat, lng)
    except (httpx.HTTPError, ValueError) as exc:
        if hit:  # expired, but a week-old list of mosques beats an error
            response.headers["Cache-Control"] = "no-store"
            return {"places": hit[1], "source": "OpenStreetMap", "stale": True}
        raise HTTPException(503, "Nearby places are unavailable right now") from exc
    with _lock:
        _cache[key] = (now, places)
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
    response.headers["Cache-Control"] = "public, max-age=3600, s-maxage=86400"
    return {"places": places, "source": "OpenStreetMap"}

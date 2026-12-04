"""Speed and red light cameras from open data, as a Flare plugin.

Fixed cameras do not come and go like a police report, so there is no
upstream to poll: the plugin serves a small file (cameras.json, rebuilt
by refresh.py from OpenStreetMap and from cities that publish their own
camera lists) and answers the read endpoints of the Flare
specification. Nothing is reported to it and nothing is confirmed
through it; a camera that is wrong is fixed where the data lives, and
every alert links there.

The data is the same for everyone: no alert here exists because some
person was somewhere. So besides ``alerts`` near a point, the plugin
offers ``snapshot``, the whole list in one response, which lets a map
show cameras at any zoom without asking about every place in turn.

Run it:

    pip install -r requirements.txt
    python server.py

Check it:

    python -m ca_roads.flare check http://127.0.0.1:8310
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import math
import os
import time
from datetime import UTC, datetime
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

ID = "osm-cameras"
VERSION = "1.1.0"
PLUGIN = {
    "protocol": "flare/1",
    "id": ID,
    "name": "Speed and red light cameras",
    "version": VERSION,
    "description": ("Fixed speed and red light cameras from OpenStreetMap and from cities that "
                    "publish their own lists (Chicago, Washington DC, San Francisco). Complete "
                    "in those cities; elsewhere, whatever has been mapped."),
    "capabilities": {"alerts": True, "report": False, "confirm": False, "notify": False,
                     "snapshot": True},
    "kinds": ["CAMERA_RED_LIGHT", "CAMERA_SPEED"],
    # [south, west, north, east]: the fifty states.
    "coverage": {"bbox": [18.0, -168.0, 71.5, -66.5]},
    # The file changes monthly; an hour keeps a caller's copy inside the
    # day-long ttl with room to spare.
    "refresh_s": 3600,
    "attribution": {"name": "OpenStreetMap contributors and city open data",
                    "url": "https://github.com/nicglazkov/commutescout-plugins/tree/main/osm-cameras"},
    "contact": os.environ.get("FLARE_CONTACT", "mailto:hello@commutescout.com"),
    "auth": "none",
}
MAX_ALERTS = 500
MAX_RADIUS_M = 100_000
TTL_S = 86_400
RATE_PER_MIN = 120
# A bearer a trusted caller may present to be exempt from the per-address
# limit. The CommuteScout backend polls the snapshot for everyone, so a
# stranger sharing its address must not be able to 429 it into an hour of
# backoff. Put the same value in the catalog manifest's "token" field; the
# backend sends that as a bearer header. Unset means nobody is exempt.
TRUSTED_TOKEN = os.environ.get("FLARE_TRUSTED_TOKEN") or None
LABEL = {"CAMERA_SPEED": "Speed camera", "CAMERA_RED_LIGHT": "Red light camera"}


def meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    kx = 111_320 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lat2 - lat1) * 111_320, (lon2 - lon1) * kx)


def error(status: int, code: str, message: str, hint: str | None = None) -> JSONResponse:
    body = {"code": code, "message": message}
    if hint:
        body["hint"] = hint
    return JSONResponse({"error": body}, status_code=status)


class Cameras:
    """The file in memory, in one-degree buckets so a lookup reads a few
    hundred records, not all of them."""

    def __init__(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        self.as_of: str = data.get("as_of") or datetime.now(UTC).isoformat()
        self.all: list[dict] = data["cameras"]
        self.count = len(self.all)
        self.buckets: dict[tuple[int, int], list[dict]] = {}
        for cam in self.all:
            key = (math.floor(cam["lat"]), math.floor(cam["lon"]))
            self.buckets.setdefault(key, []).append(cam)

    def near(self, lat: float, lon: float, r: float) -> list[dict]:
        dlat = r / 111_320
        dlon = r / (111_320 * max(0.1, math.cos(math.radians(lat))))
        hits = []
        for by in range(math.floor(lat - dlat), math.floor(lat + dlat) + 1):
            for bx in range(math.floor(lon - dlon), math.floor(lon + dlon) + 1):
                for cam in self.buckets.get((by, bx), ()):
                    d = meters(lat, lon, cam["lat"], cam["lon"])
                    if d <= r:
                        hits.append((d, cam["ref"], cam))
        hits.sort(key=lambda h: h[:2])
        return [cam for _, _, cam in hits[:MAX_ALERTS]]


def alert(cam: dict, report_ts: str) -> dict:
    """One camera as a Flare alert record."""
    text = LABEL[cam["kind"]]
    if cam.get("mph"):
        text += f", limit {cam['mph']} mph"
    text += "."
    if cam.get("where"):
        text += f" {cam['where']}."
    out = {
        "id": f"{ID}:{cam['ref']}",
        "kind": cam["kind"],
        "lat": cam["lat"],
        "lon": cam["lon"],
        "description": text[:200],
        # A fixed camera has no report time of its own. The start of the
        # current hour keeps the record inside its day-long ttl on every
        # poll without the timestamp changing on each one.
        "report_ts": report_ts,
        "ttl_s": TTL_S,
        "reliability": 0.9 if cam.get("by") != "OpenStreetMap" else 0.7,
        "notify": False,
        "extra": {"data": cam.get("by") or "OpenStreetMap"},
    }
    if cam.get("url"):
        out["source_url"] = cam["url"]
    if cam.get("mph"):
        out["extra"]["limit_mph"] = cam["mph"]
    return out


store = Cameras(Path(os.environ.get("CAMERAS_FILE") or Path(__file__).with_name("cameras.json")))
_buckets: dict[str, list[float]] = {}
MAX_CLIENTS = 10_000


def client_key(forwarded_for: str | None, peer: str | None) -> str:
    """The address a limit is counted against.

    On Cloud Run every request reaches the app from the same front-end
    address, so the peer address is one bucket for the whole world and one
    scraper's 429s land on everyone. Cloud Run appends the address it
    actually saw to X-Forwarded-For, so the last entry is the one to use;
    an earlier entry is whatever the caller wrote. An IPv6 client is folded
    to its /64, the allocation a home gets, so rotating the low bits does
    not mint buckets. The same two rules as the relay's clientip.py, kept
    here because each plugin ships on its own.
    """
    ip = peer or "unknown"
    if forwarded_for:
        entries = [e.strip() for e in forwarded_for.split(",") if e.strip()]
        if entries:
            ip = entries[-1]
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        mapped = addr.ipv4_mapped
        if mapped is not None:
            return str(mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return ip


def _trusted(request: Request) -> bool:
    if not TRUSTED_TOKEN:
        return False
    return hmac.compare_digest((request.headers.get("authorization") or "").encode("utf-8"),
                               f"Bearer {TRUSTED_TOKEN}".encode())


def _make_room(now: float) -> None:
    """Forget whoever has been quiet for a minute, then the lightest users.

    Never everyone at once: clearing the whole table let a caller with a
    large IPv6 block rotate through /64s until it emptied, and come back
    to a fresh limit. A scraper already at its limit has the most hits,
    so it is the last to be forgotten.
    """
    for k in [k for k, v in _buckets.items() if not v or now - v[-1] >= 60]:
        del _buckets[k]
    if len(_buckets) > MAX_CLIENTS:
        lightest = sorted(_buckets, key=lambda k: len(_buckets[k]))
        for k in lightest[: len(_buckets) - MAX_CLIENTS // 2]:
            del _buckets[k]


def _limited(request: Request) -> bool:
    if _trusted(request):
        return False
    ip = client_key(request.headers.get("x-forwarded-for"),
                    request.client.host if request.client else None)
    now = time.monotonic()
    if len(_buckets) > MAX_CLIENTS:
        _make_room(now)
    hits = [t for t in _buckets.get(ip, []) if now - t < 60]
    if len(hits) >= RATE_PER_MIN:
        _buckets[ip] = hits
        return True
    hits.append(now)
    _buckets[ip] = hits
    return False


def _hour() -> str:
    return datetime.now(UTC).replace(minute=0, second=0, microsecond=0).isoformat()


async def handshake(_: Request) -> JSONResponse:
    return JSONResponse(PLUGIN, headers={"Cache-Control": "public, max-age=3600"})


async def alerts(request: Request) -> JSONResponse:
    if _limited(request):
        return error(429, "rate_limited", "Slow down.", f"{RATE_PER_MIN} requests a minute.")
    try:
        lat = float(request.query_params["lat"])
        lon = float(request.query_params["lon"])
        r = min(float(request.query_params.get("r", 25_000)), MAX_RADIUS_M)
    except (KeyError, ValueError):
        return error(400, "bad_request", "lat, lon and r (meters) are required.")
    if not (math.isfinite(lat) and math.isfinite(lon) and math.isfinite(r) and r > 0):
        return error(400, "bad_request", "lat, lon and r must be finite numbers.")
    s, w, n, e = PLUGIN["coverage"]["bbox"]
    if not (s - 1 <= lat <= n + 1 and w - 1 <= lon <= e + 1):
        return error(422, "outside_coverage", "That point is outside this plugin's coverage.")
    hour = _hour()
    return JSONResponse({"alerts": [alert(c, hour) for c in store.near(lat, lon, r)],
                         "ttl_s": PLUGIN["refresh_s"], "as_of": store.as_of})


async def snapshot(request: Request) -> JSONResponse:
    """Every camera, in one response: the same records ``alerts`` returns."""
    if _limited(request):
        return error(429, "rate_limited", "Slow down.", f"{RATE_PER_MIN} requests a minute.")
    hour = _hour()
    return JSONResponse({"alerts": [alert(c, hour) for c in store.all],
                         "ttl_s": PLUGIN["refresh_s"], "as_of": store.as_of},
                        headers={"Cache-Control": "public, max-age=600"})


async def status(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "version": VERSION, "cameras": store.count,
                         "as_of": store.as_of})


app = Starlette(routes=[
    Route("/flare/v1/handshake", handshake),
    Route("/flare/v1/alerts", alerts),
    Route("/flare/v1/snapshot", snapshot),
    Route("/status", status),
])


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    # No access log: its request lines carry the caller's lat and lon, and
    # Cloud Run already logs every request.
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8310")),  # noqa: S104
                access_log=False)

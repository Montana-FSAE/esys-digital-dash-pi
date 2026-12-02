"""
Race Dash - Map tiles for the GPS page (hybrid: satellite imagery + streets + labels).

Free sources, no API key:
  imagery 'usgs'  USGS The National Map orthoimagery. Public domain, US only, tiles to z16
                  (deeper zooms are upscaled from z16).
  imagery 'esri'  Esri World Imagery. Global and sharper (to z19); Esri's terms allow free
                  non-commercial use with attribution.
  overlays        Esri World Transportation (roads) and World Boundaries and Places (labels),
                  transparent PNGs drawn over the imagery.

The Pi in the car is usually offline, so every tile is kept on disk (config map.cache_dir) and
read from there first. Seed the cache for a track while on Wi-Fi:

    python race_dash_map.py --lat 45.6625 --lon -111.0480 --radius 1500

Tiles are fetched on a background thread; the GPS page never waits on the network.
"""

import argparse
import collections
import hashlib
import io
import math
import os
import queue
import threading
import time
import urllib.request

import pygame

TILE = 256
USER_AGENT = 'RaceDash/1.0 (FSAE dash; offline tile cache)'

_ESRI = 'https://server.arcgisonline.com/ArcGIS/rest/services'
IMAGERY = {
    'usgs': {'url': 'https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}',
             'max_zoom': 16, 'credit': 'USGS'},
    'esri': {'url': _ESRI + '/World_Imagery/MapServer/tile/{z}/{y}/{x}',
             'max_zoom': 19, 'credit': 'Esri, Maxar'},
}
OVERLAYS = [
    {'url': _ESRI + '/Reference/World_Transportation/MapServer/tile/{z}/{y}/{x}',
     'max_zoom': 19, 'credit': 'Esri'},
    {'url': _ESRI + '/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}',
     'max_zoom': 19, 'credit': 'Esri'},
]


def layers_for(imagery):
    """Imagery layer first, then the street and label overlays."""
    return [IMAGERY.get(imagery, IMAGERY['usgs'])] + OVERLAYS


def credit_for(imagery):
    names = []
    for layer in layers_for(imagery):
        if layer['credit'] not in names:
            names.append(layer['credit'])
    return ', '.join(names)


# ── Web Mercator ─────────────────────────────────────────────

def world_px(lat, lon, zoom):
    """Lat/lon to Web Mercator pixel coordinates at a (possibly fractional) zoom."""
    lat = max(-85.0511, min(85.0511, lat))
    n = TILE * (2.0 ** zoom)
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n
    return x, y


# ── Tile store ───────────────────────────────────────────────

def _layer_dir(root, layer):
    return os.path.join(root, hashlib.sha1(layer['url'].encode()).hexdigest()[:10])


def _fetch_bytes(layer, root, z, x, y, online):
    """Raw tile bytes for one layer at its own zoom (z <= layer max). Disk first, then network.
    Returns b'' for a tile the server says does not exist, None if it could not be had now."""
    path = os.path.join(_layer_dir(root, layer), str(z), str(x), f'{y}.tile')
    if os.path.exists(path):
        with open(path, 'rb') as fh:
            return fh.read()
    if not online:
        return None
    req = urllib.request.Request(layer['url'].format(z=z, x=x, y=y),
                                 headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read()
            ctype = resp.headers.get('Content-Type', '')
    except urllib.error.HTTPError as e:
        if e.code == 404:
            data, ctype = b'', 'image/none'   # no coverage here: remember that, don't ask again
        else:
            return None
    except (OSError, ValueError):
        return None
    if data and not ctype.startswith('image/'):
        return None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.part'
    with open(tmp, 'wb') as fh:
        fh.write(data)
    os.replace(tmp, path)
    return data


def _layer_tile(layer, root, z, x, y, online):
    """One layer's 256 px surface for tile z/x/y (upscaled from the layer's deepest zoom if
    needed). Returns a Surface, False when the layer has nothing there, or None to retry later."""
    lz = min(z, layer['max_zoom'])
    d = z - lz
    data = _fetch_bytes(layer, root, lz, x >> d, y >> d, online)
    if data is None:
        return None
    if not data:
        return False
    try:
        img = pygame.image.load(io.BytesIO(data))
    except pygame.error:
        return False
    if d:
        part = TILE >> d
        sub = img.subsurface(((x & ((1 << d) - 1)) * part, (y & ((1 << d) - 1)) * part, part, part))
        img = pygame.transform.smoothscale(sub.convert_alpha() if img.get_alpha() else
                                           sub.convert(32), (TILE, TILE))
    return img


def compose_tile(layers, root, z, x, y, online):
    """All layers stacked into one surface. None means try again later (network down)."""
    out = pygame.Surface((TILE, TILE), pygame.SRCALPHA, 32)
    out.fill((0, 0, 0, 0))
    got_base = False
    for i, layer in enumerate(layers):
        img = _layer_tile(layer, root, z, x, y, online)
        if img is None:
            return None
        if img is False:
            continue
        out.blit(img, (0, 0))
        got_base = got_base or i == 0
    return out if got_base else False


class TileCache:
    """Non-blocking tile source for the draw loop.

    get() returns a ready Surface or None and queues a fetch; the worker thread reads the disk
    cache or the network and hands back composed surfaces. Kept small enough for a Pi."""

    MEM_TILES = 80          # ~20 MB of 256x256 RGBA
    RETRY_S = 30.0          # after a failed download, wait this long before trying that tile again

    def __init__(self, cache_dir, imagery='usgs', online=True):
        self.root = cache_dir
        self.imagery = imagery
        self.layers = layers_for(imagery)
        self.online = online
        self._mem = collections.OrderedDict()      # key -> Surface (main thread only)
        self._done = queue.Queue()                  # worker -> main: (key, surface|False|None)
        self._jobs = queue.LifoQueue()              # newest request first: the current view
        self._pending = set()
        self._failed = {}                           # key -> time of last failure
        self._empty = set()                         # no imagery there at all
        self.last_error_t = 0.0
        self.version = 0                            # bumps whenever a tile becomes ready
        threading.Thread(target=self._worker, daemon=True, name='map-tiles').start()

    def configure(self, imagery, online):
        if imagery != self.imagery:
            self.imagery = imagery
            self.layers = layers_for(imagery)
            self._mem.clear()
            self.version += 1
            self._failed.clear()
            self._empty.clear()
        self.online = online

    @property
    def credit(self):
        return credit_for(self.imagery)

    def offline(self):
        """True if a download failed in the last RETRY_S seconds."""
        return time.monotonic() - self.last_error_t < self.RETRY_S

    def get(self, z, x, y):
        n = 1 << z
        if not 0 <= y < n:
            return None
        key = (self.imagery, z, x % n, y)
        self._drain()
        surf = self._mem.get(key)
        if surf is not None:
            self._mem.move_to_end(key)
            return surf
        if key in self._pending or key in self._empty:
            return None
        if time.monotonic() - self._failed.get(key, -1e9) < self.RETRY_S:
            return None
        self._pending.add(key)
        self._jobs.put((key, self.layers, self.online))
        return None

    def poll(self):
        """Collect tiles the worker has finished (bumps version). Call once per frame: a cached
        map image is only rebuilt when version changes, and get() is not called in between."""
        self._drain()

    def _drain(self):
        while True:
            try:
                key, surf = self._done.get_nowait()
            except queue.Empty:
                return
            self._pending.discard(key)
            if key[0] != self.imagery:
                continue
            if surf is None:
                self._failed[key] = time.monotonic()
                self.last_error_t = time.monotonic()
            elif surf is False:
                self._empty.add(key)
            else:
                if pygame.display.get_surface() is not None:
                    surf = surf.convert_alpha()
                self._mem[key] = surf
                self.version += 1
                while len(self._mem) > self.MEM_TILES:
                    self._mem.popitem(last=False)

    def _worker(self):
        while True:
            key, layers, online = self._jobs.get()
            _, z, x, y = key
            try:
                surf = compose_tile(layers, self.root, z, x, y, online)
            except Exception as e:      # never let a bad tile kill the thread
                print(f'# map tile {z}/{x}/{y}: {e}')
                surf = None
            self._done.put((key, surf))


# ── Seeding the cache for a track (run on Wi-Fi) ─────────────

def prefetch(cache_dir, lat, lon, radius_m, imagery='usgs', zmin=13, zmax=18, delay=0.05):
    """Download every tile within radius_m of lat/lon for zoom zmin..zmax into cache_dir."""
    layers = layers_for(imagery)
    m_per_deg_lat = 111320.0
    dlat = radius_m / m_per_deg_lat
    dlon = radius_m / (m_per_deg_lat * max(0.01, math.cos(math.radians(lat))))
    total = got = 0
    for z in range(zmin, zmax + 1):
        x0, y0 = world_px(lat + dlat, lon - dlon, z)
        x1, y1 = world_px(lat - dlat, lon + dlon, z)
        tiles = [(tx, ty) for tx in range(int(x0) // TILE, int(x1) // TILE + 1)
                 for ty in range(int(y0) // TILE, int(y1) // TILE + 1)]
        for tx, ty in tiles:
            ok = True
            for layer in layers:
                lz = min(z, layer['max_zoom'])
                d = z - lz
                if _fetch_bytes(layer, cache_dir, lz, tx >> d, ty >> d, True) is None:
                    ok = False
                time.sleep(delay)
            total += 1
            got += ok
        print(f'z{z}: {len(tiles)} tiles')
    print(f'{got}/{total} tiles cached in {cache_dir}')
    return got == total


def default_cache_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'map_tiles')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description='Download map tiles around a track for offline use.')
    ap.add_argument('--lat', type=float, required=True)
    ap.add_argument('--lon', type=float, required=True)
    ap.add_argument('--radius', type=float, default=1500, help='metres (default 1500)')
    ap.add_argument('--imagery', choices=sorted(IMAGERY), default=None,
                    help='default: config map.imagery')
    ap.add_argument('--zmin', type=int, default=13)
    ap.add_argument('--zmax', type=int, default=18)
    a = ap.parse_args()
    imagery, cache = a.imagery, None
    try:
        from race_dash_config import config
        imagery = imagery or config.get('map', 'imagery')
        cache = config.get('map', 'cache_dir')
    except Exception:
        pass
    cache = cache or default_cache_dir()
    if not os.path.isabs(cache):
        cache = os.path.join(os.path.dirname(os.path.abspath(__file__)), cache)
    prefetch(cache, a.lat, a.lon, a.radius, imagery or 'usgs', a.zmin, a.zmax)

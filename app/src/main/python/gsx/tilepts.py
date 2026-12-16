"""
tilepts.py - read point features (e.g. traffic lights) straight from the offline map file.

The offline map (maps/<region>.pmtiles, see mapdl.py) is a set of Mapbox Vector Tiles. This module has a tiny
protobuf reader that understands just enough of the format to pull POINT features of one kind out of one layer -
no extra libraries, so it also runs on the phone.

Used by nav.py to count traffic lights along a route, and to spot expressways (no two-wheelers) on a route, from the
offline map (works without internet).
"""
import gzip
import math

from pmtiles.reader import Reader, MmapSource


def _varint(b, i):
    """Read a protobuf varint at b[i]; returns (value, next index)."""
    v = s = 0
    while True:
        c = b[i]
        i += 1
        v |= (c & 0x7F) << s
        if c < 0x80:
            return v, i
        s += 7


def _fields(b):
    """Yield (field number, wire type, value) for one protobuf message. Length-delimited values are bytes."""
    i, n = 0, len(b)
    while i < n:
        key, i = _varint(b, i)
        f, w = key >> 3, key & 7
        if w == 0:
            v, i = _varint(b, i)
        elif w == 2:
            ln, i = _varint(b, i)
            v, i = b[i:i + ln], i + ln
        elif w == 1:
            v, i = b[i:i + 8], i + 8
        elif w == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise ValueError("bad protobuf wire type")
        yield f, w, v


def _packed(b):
    out, i = [], 0
    while i < len(b):
        v, i = _varint(b, i)
        out.append(v)
    return out


def _value(b):
    """A tile Value message -> Python value (string / number / bool)."""
    for f, w, v in _fields(b):
        if f == 1:
            return v.decode("utf-8", "replace")
        if f in (4, 5):
            return v
        if f == 6:
            return (v >> 1) ^ -(v & 1)
        if f == 7:
            return bool(v)
    return None


def points(tile, layer, kind):
    """Points of `kind` in `layer` of one vector tile -> [(px, py, extent)] in tile pixels."""
    if tile[:2] == b"\x1f\x8b":
        tile = gzip.decompress(tile)
    out = []
    for f, w, lay in _fields(tile):
        if f != 3:
            continue
        name, keys, vals, feats, ext = None, [], [], [], 4096
        for g, _w, v in _fields(lay):
            if g == 1:
                name = v.decode()
            elif g == 2:
                feats.append(v)
            elif g == 3:
                keys.append(v.decode())
            elif g == 4:
                vals.append(v)
            elif g == 5:
                ext = v
        if name != layer or "kind" not in keys:
            continue
        kk = keys.index("kind")
        want = {j for j, v in enumerate(vals) if _value(v) == kind}
        for ft in feats:
            tags = geom = None
            typ = 0
            for g, _w, v in _fields(ft):
                if g == 2:
                    tags = _packed(v)
                elif g == 3:
                    typ = v
                elif g == 4:
                    geom = _packed(v)
            if typ != 1 or not tags or not geom:
                continue
            if not any(tags[j] == kk and tags[j + 1] in want for j in range(0, len(tags) - 1, 2)):
                continue
            x = y = 0
            cnt = geom[0] >> 3
            for j in range(cnt):
                x += (geom[1 + 2 * j] >> 1) ^ -(geom[1 + 2 * j] & 1)
                y += (geom[2 + 2 * j] >> 1) ^ -(geom[2 + 2 * j] & 1)
                out.append((x, y, ext))
    return out


def road_kinds(tile, names):
    """{road name: set of kind_detail} for roads in one tile whose name is in `names` (e.g. {"X Flyover": {"motorway"}})."""
    if tile[:2] == b"\x1f\x8b":
        tile = gzip.decompress(tile)
    out = {}
    for f, w, lay in _fields(tile):
        if f != 3:
            continue
        name, keys, vals, feats = None, [], [], []
        for g, _w, v in _fields(lay):
            if g == 1:
                name = v.decode()
            elif g == 2:
                feats.append(v)
            elif g == 3:
                keys.append(v.decode())
            elif g == 4:
                vals.append(_value(v))
        if name != "roads" or "name" not in keys or "kind_detail" not in keys:
            continue
        kn, kd = keys.index("name"), keys.index("kind_detail")
        for ft in feats:
            for g, _w, v in _fields(ft):
                if g == 2:
                    tags = _packed(v)
                    t = {tags[j]: vals[tags[j + 1]] for j in range(0, len(tags) - 1, 2)}
                    if t.get(kn) in names and kd in t:
                        out.setdefault(t[kn], set()).add(t[kd])
    return out


def road_kinds_near(path, places, z=15):
    """{road name: kinds} from the offline map for roads named in places [(lat, lon, name)], looking in the tile of each
    place and its neighbours. None when the map can't be read or doesn't cover any of them."""
    try:
        with open(path, "rb") as fh:
            rd = Reader(MmapSource(fh))
            z = min(z, rd.header()["max_zoom"])
            names = {n for _la, _lo, n in places if n}
            tiles = {(x + dx, y + dy) for la, lo, _n in places for x, y in [tile_of(la, lo, z)] for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
            out, found_any = {}, False
            for x, y in tiles:
                d = rd.get(z, x, y)
                if not d:
                    continue
                found_any = True
                for k, v in road_kinds(d, names).items():
                    out.setdefault(k, set()).update(v)
            return out if found_any else None
    except Exception:                            # noqa: BLE001 - unreadable map
        return None


def tile_of(lat, lon, z):
    n = 2 ** z
    r = math.radians(lat)
    return int((lon + 180) / 360 * n), int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n)


def to_ll(z, x, y, px, py, ext):
    n = 2 ** z
    lon = (x + px / ext) / n * 360 - 180
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + py / ext) / n))))
    return lat, lon


def points_near(path, coords, layer="pois", kind="traffic_signals", z=15):
    """All `kind` points in the tiles the route `coords` [(lat, lon)] passes through -> [(lat, lon)].
    Returns None when the map file can't be read or doesn't cover the route (caller then asks the internet)."""
    try:
        with open(path, "rb") as fh:
            rd = Reader(MmapSource(fh))
            h = rd.header()
            z = min(z, h["max_zoom"])
            tiles = set()
            for la, lo in coords:
                x, y = tile_of(la, lo, z)
                tiles.add((x, y))
            # neighbours too: a light 25 m from the route can sit just over a tile edge
            tiles = {(x + dx, y + dy) for x, y in tiles for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
            out, found_any = [], False
            for x, y in tiles:
                d = rd.get(z, x, y)
                if not d:
                    continue
                found_any = True
                out += [to_ll(z, x, y, px, py, ext) for px, py, ext in points(d, layer, kind)]
            return out if found_any else None
    except Exception:                            # noqa: BLE001 - unreadable map: fall back to online
        return None

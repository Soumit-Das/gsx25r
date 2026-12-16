"""Offline map download: copy one region (e.g. South India) out of the free Protomaps world map.

HOW IT WORKS
Protomaps publishes the whole OpenStreetMap world as one big PMTiles file (~120 GB) that can be read in
pieces with HTTP range requests. We never download the world: we read its small index (directories),
pick only the map tiles inside the region's box, download those byte ranges in large merged chunks and
write a new, small PMTiles file on the phone (a few hundred MB). The dashboard then shows the map fully
offline, served by server.py from that file.

Hilbert trick: in PMTiles, tile ids follow a Hilbert curve, so all descendants of one zoom-12 tile form
ONE continuous id range at every deeper zoom. That turns "every tile in the box at zoom 13-15" (millions
of tiles) into a few thousand ranges, which keeps planning fast enough for a phone.

Steps (MapJob): plan() -> find the newest build, read header + directories, list needed tiles, add up the
size  ->  start() -> download merged chunks, write tiles in order, finalize, rename into place.
Files live in maps/ (GSX_MAPS), shared by Test ride and bike mode so the map is downloaded once.
"""
import bisect, gzip, json, logging, os, re, shutil, ssl, threading, time, urllib.request
from datetime import date, timedelta

from pmtiles.tile import Compression, deserialize_directory, deserialize_header, tileid_to_zxy, zxy_to_tileid
from pmtiles.writer import Writer

log = logging.getLogger("gsx.map")

MAPS = os.environ.get("GSX_MAPS") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "maps")

# Regions you can download. bbox = (west, south, east, north) in degrees.
REGIONS = {
    "south-india": {"name": "South India", "note": "Karnataka, Kerala, Tamil Nadu, Andhra Pradesh, Telangana, Goa, Puducherry",
                    "bbox": (73.5, 7.9, 84.9, 19.95), "center": (77.59, 12.97)},
    "india": {"name": "All of India", "note": "Whole country (large download)", "bbox": (68.0, 6.5, 97.5, 35.7), "center": (78.9, 21.1)},
}
BUILDS_JSON = "https://build-metadata.protomaps.dev/builds.json"
BUILD_BASE = "https://build.protomaps.com/"
PARENT_Z = 12                 # tiles deeper than this are taken as whole zoom-12 blocks (see module docstring)
CHUNK_GAP = 256 * 1024        # merge byte ranges closer than this into one request (fewer, bigger requests)
CHUNK_MAX = 8 * 1024 * 1024   # but never ask for more than 8 MB in one request
UA = "GSX25R-app/0.12 (personal offline map, one-time region download)"


def maps_dir():
    """The maps folder (created if missing)."""
    os.makedirs(MAPS, exist_ok=True)
    return MAPS


def _ctx():
    """TLS context with certifi's certificates, so HTTPS works the same on the phone and the laptop."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def http_get(url, start=None, length=None, timeout=60, tries=4):
    """GET a URL (or bytes start..start+length-1 of it) and return the body. Retries with back-off on network errors."""
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            if start is not None:
                req.add_header("Range", f"bytes={start}-{start + length - 1}")
            with urllib.request.urlopen(req, timeout=timeout, context=_ctx() if url.startswith("https") else None) as r:
                body = r.read()
                if start is not None and r.status == 200:          # server ignored Range: slice it ourselves
                    body = body[start:start + length]
                if start is not None and len(body) != length:
                    raise IOError(f"short read {len(body)}/{length}")
                return body
        except Exception as e:                                       # noqa: BLE001 - any network problem is retried
            err = e
            time.sleep(1.5 * (i + 1))
    raise IOError(f"download failed: {err}")


def latest_build():
    """URL of the newest Protomaps world build. Uses the builds list, else tries the last 14 dates."""
    if os.environ.get("GSX_MAP_SOURCE"):                             # tests / a self-hosted copy
        return os.environ["GSX_MAP_SOURCE"]
    try:
        names = sorted(set(re.findall(r"\d{8}\.pmtiles", http_get(BUILDS_JSON, timeout=20).decode("utf-8", "replace"))))
        if names:
            return BUILD_BASE + names[-1]
    except Exception as e:                                           # noqa: BLE001
        log.info("builds list unavailable (%s), trying recent dates", e)
    for d in range(14):
        url = BUILD_BASE + (date.today() - timedelta(days=d)).strftime("%Y%m%d") + ".pmtiles"
        try:
            if http_get(url, 0, 7, timeout=15, tries=1) == b"PMTiles":
                return url
        except Exception:                                            # noqa: BLE001
            pass
    raise IOError("couldn't find the online world map (no internet, or the map site is down)")


def _base(z):
    """First tile id of zoom z."""
    return (4 ** z - 1) // 3


def tiles_in_bbox(z, bbox):
    """All (x, y) tiles of zoom z that touch the bbox (web-mercator tile scheme)."""
    import math
    w, s, e, n = bbox
    n2 = 2 ** z

    def tx(lon):
        return min(n2 - 1, max(0, int((lon + 180) / 360 * n2)))

    def ty(lat):
        r = math.radians(lat)
        return min(n2 - 1, max(0, int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n2)))

    for x in range(tx(w), tx(e) + 1):
        for y in range(ty(n), ty(s) + 1):
            yield x, y


def needed_ranges(bbox, maxzoom):
    """Sorted, merged list of [start, end) tile-id ranges covering the bbox from zoom 0 to maxzoom."""
    out = []
    for z in range(0, min(maxzoom, PARENT_Z) + 1):
        out += [(t, t + 1) for t in (zxy_to_tileid(z, x, y) for x, y in tiles_in_bbox(z, bbox))]
    if maxzoom > PARENT_Z:
        parents = [zxy_to_tileid(PARENT_Z, x, y) - _base(PARENT_Z) for x, y in tiles_in_bbox(PARENT_Z, bbox)]
        for z in range(PARENT_Z + 1, maxzoom + 1):
            k = 4 ** (z - PARENT_Z)
            out += [(_base(z) + p * k, _base(z) + (p + 1) * k) for p in parents]
    out.sort()
    merged = []
    for a, b in out:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


class Ranges:
    """Fast 'does [a, b) overlap a needed range?' and 'which ids of [a, b) are needed?' over the sorted range list."""

    def __init__(self, ranges):
        self.r = ranges
        self.starts = [a for a, _ in ranges]

    def overlaps(self, a, b):
        """True if any needed id lies in [a, b)."""
        i = bisect.bisect_right(self.starts, a) - 1
        if i >= 0 and self.r[i][1] > a:
            return True
        return i + 1 < len(self.r) and self.r[i + 1][0] < b

    def clip(self, a, b):
        """The needed parts of [a, b) as a list of [start, end) pieces."""
        i = max(0, bisect.bisect_right(self.starts, a) - 1)
        out = []
        while i < len(self.r) and self.r[i][0] < b:
            s, e = max(a, self.r[i][0]), min(b, self.r[i][1])
            if s < e:
                out.append((s, e))
            i += 1
        return out


class MapJob:
    """One region download at a time: plan (size check) -> start -> progress -> done / error / cancelled.

    status() is what the Settings card shows. Everything heavy runs on a background thread.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.state = "idle"            # idle | planning | ready | downloading | finishing | done | error | cancelled
        self.msg = ""
        self.region = None
        self.maxzoom = 14
        self.plan = None               # dict made by _plan(): url, header, entries, chunks, total bytes
        self.done_bytes = 0
        self.t0 = 0
        self.cancel_flag = False

    # ---------------------------------------------------------------- public
    def status(self):
        """Installed maps + the current job, for the dashboard."""
        with self.lock:
            p = self.plan or {}
            job = {"state": self.state, "msg": self.msg, "region": self.region, "maxzoom": self.maxzoom,
                   "total": p.get("total"), "tiles": p.get("tiles"), "done": self.done_bytes, "build": p.get("build"),
                   "rate": round(self.done_bytes / max(1, time.time() - self.t0)) if self.state == "downloading" else None}
        return {"regions": {k: {"name": v["name"], "note": v["note"]} for k, v in REGIONS.items()}, "installed": installed(), "job": job,
                "free": shutil.disk_usage(maps_dir()).free}

    def start_plan(self, region, maxzoom):
        """Begin the size check for a region (background). maxzoom 14 = standard, 15 = every building and shop."""
        if region not in REGIONS:
            raise ValueError("unknown region")
        with self.lock:
            if self.state in ("planning", "downloading", "finishing"):
                raise ValueError("a map download is already running")
            self.state, self.msg, self.region, self.maxzoom = "planning", "Checking the online map…", region, max(10, min(15, int(maxzoom)))
            self.plan, self.done_bytes, self.cancel_flag = None, 0, False
        threading.Thread(target=self._guard, args=(self._plan,), daemon=True, name="map-plan").start()

    def start_download(self):
        """Download the planned region (background). Needs a finished plan."""
        with self.lock:
            if self.state != "ready" or not self.plan:
                raise ValueError("check the size first")
            need = self.plan["total"] * 2.1                 # tile data copy + final file
            if shutil.disk_usage(maps_dir()).free < need:
                raise ValueError(f"not enough free space: needs about {need / 1e9:.1f} GB")
            self.state, self.msg, self.done_bytes, self.t0, self.cancel_flag = "downloading", "Downloading…", 0, time.time(), False
        threading.Thread(target=self._guard, args=(self._download,), daemon=True, name="map-download").start()

    def cancel(self):
        """Stop a size check or download (partial files are deleted), or dismiss a finished size check / message."""
        with self.lock:
            if self.state in ("planning", "downloading", "finishing"):
                self.cancel_flag = True
            else:
                self.state, self.msg, self.plan = "idle", "", None

    # ---------------------------------------------------------------- work
    def _guard(self, fn):
        """Run fn and turn any exception into a readable error state."""
        try:
            fn()
        except _Cancelled:
            with self.lock:
                self.state, self.msg = "cancelled", "Cancelled."
        except Exception as e:                                      # noqa: BLE001
            log.exception("map job failed")
            with self.lock:
                self.state, self.msg = "error", str(e)

    def _check(self):
        """Raise _Cancelled if the user pressed Cancel."""
        if self.cancel_flag:
            raise _Cancelled()

    def _plan(self):
        """Read the online index and list every byte range the region needs (sets state 'ready' with the total size)."""
        reg = REGIONS[self.region]
        url = latest_build()
        head = http_get(url, 0, 16384)
        h = deserialize_header(head)
        if h["internal_compression"] != Compression.GZIP:
            raise IOError("unsupported map format")
        need = Ranges(needed_ranges(reg["bbox"], min(self.maxzoom, h["max_zoom"])))
        self.msg = "Reading the map index…"

        def dir_bytes(off, ln):
            if off + ln <= len(head):
                return head[off:off + ln]
            return http_get(url, off, ln)

        tiles = []                     # (tile_id, offset, length, run_length) for needed tiles
        todo = [(h["root_offset"], h["root_length"])]
        while todo:
            self._check()
            entries_lists = []
            # fetch this round's directories, merging neighbours into one request
            todo.sort()
            i = 0
            while i < len(todo):
                j, a = i, todo[i][0]
                end = todo[i][0] + todo[i][1]
                while j + 1 < len(todo) and todo[j + 1][0] - end < CHUNK_GAP and todo[j + 1][0] + todo[j + 1][1] - a < CHUNK_MAX:
                    j += 1
                    end = max(end, todo[j][0] + todo[j][1])
                blob = dir_bytes(a, end - a)
                for k in range(i, j + 1):
                    o, ln = todo[k]
                    entries_lists.append(deserialize_directory(blob[o - a:o - a + ln]))
                i = j + 1
            todo = []
            for entries in entries_lists:
                for n, e in enumerate(entries):
                    nxt = entries[n + 1].tile_id if n + 1 < len(entries) else 1 << 62
                    if e.run_length == 0:                            # leaf directory covering [tile_id, next)
                        if need.overlaps(e.tile_id, nxt):
                            todo.append((h["leaf_directory_offset"] + e.offset, e.length))
                    elif need.overlaps(e.tile_id, e.tile_id + e.run_length):
                        tiles.append((e.tile_id, h["tile_data_offset"] + e.offset, e.length, e.run_length))
        tiles.sort()
        spans = sorted({(o, ln) for _, o, ln, _ in tiles})
        chunks = []
        for o, ln in spans:
            if chunks and o - (chunks[-1][0] + chunks[-1][1]) < CHUNK_GAP and o + ln - chunks[-1][0] <= CHUNK_MAX:
                chunks[-1][1] = max(chunks[-1][1], o + ln - chunks[-1][0])
            else:
                chunks.append([o, ln])
        meta = {}
        try:
            meta = json.loads(gzip.decompress(http_get(url, h["metadata_offset"], h["metadata_length"])) if h["metadata_length"] else b"{}")
        except Exception:                                            # noqa: BLE001 - metadata is optional
            pass
        total = sum(ln for _, ln in chunks)
        with self.lock:
            self.plan = {"url": url, "build": url.rsplit("/", 1)[-1], "header": h, "tiles": len(tiles), "entries": tiles,
                         "chunks": chunks, "total": total, "need": need, "meta": meta}
            self.state, self.msg = "ready", f"{reg['name']}: about {total / 1e6:.0f} MB to download."

    def _download(self):
        """Download the planned chunks and write the region's PMTiles file."""
        p, reg = self.plan, REGIONS[self.region]
        out_dir = maps_dir()
        final = os.path.join(out_dir, f"{self.region}.pmtiles")
        tmp, tmp_data = final + ".part", final + ".data"
        refs = {}
        for _, o, _, _ in p["entries"]:
            refs[o] = refs.get(o, 0) + 1
        cache = {}                                                   # tiles used again later (repeated sea / land tiles)
        try:
            with open(tmp, "wb") as f, open(tmp_data, "w+b") as tile_f:
                w = Writer(f)
                w.tile_f = tile_f                                    # keep tile data in the maps folder, not the small cache folder
                ci, chunk, cstart = 0, b"", -1
                need = p["need"]
                for tid, off, ln, run in p["entries"]:              # tile-id order
                    if off in cache:
                        data = cache[off]
                    else:
                        while not (cstart <= off and off + ln <= cstart + len(chunk)):
                            if ci >= len(p["chunks"]) or p["chunks"][ci][0] > off:
                                chunk, cstart = http_get(p["url"], off, ln), off      # out-of-order tile: fetch alone
                                break
                            self._check()
                            a, cl = p["chunks"][ci]
                            ci += 1
                            if a + cl <= off:
                                continue
                            chunk, cstart = http_get(p["url"], a, cl), a
                            with self.lock:
                                self.done_bytes += cl
                        data = chunk[off - cstart:off - cstart + ln]
                        if refs[off] > 1:
                            cache[off] = data
                    for s, e in need.clip(tid, tid + run):
                        for t in range(s, e):
                            w.write_tile(t, data)
                self._check()
                with self.lock:
                    self.state, self.msg = "finishing", "Saving the map…"
                h = dict(p["header"])
                west, south, east, north = reg["bbox"]
                h.update(min_lon_e7=int(west * 1e7), min_lat_e7=int(south * 1e7), max_lon_e7=int(east * 1e7), max_lat_e7=int(north * 1e7),
                         center_zoom=8, center_lon_e7=int(reg["center"][0] * 1e7), center_lat_e7=int(reg["center"][1] * 1e7))
                meta = dict(p["meta"] or {})
                meta["gsx_region"] = {"id": self.region, "name": reg["name"], "build": p["build"], "maxzoom": self.maxzoom,
                                      "downloaded": time.strftime("%Y-%m-%d")}
                w.finalize(h, meta)
            os.replace(tmp, final)
        finally:
            for x in (tmp, tmp_data):
                if os.path.exists(x):
                    os.remove(x)
        with self.lock:
            self.state, self.msg = "done", f"{reg['name']} map ready ({os.path.getsize(final) / 1e6:.0f} MB)."


class _Cancelled(Exception):
    """The user pressed Cancel."""


def installed():
    """Maps on this phone: [{id, name, bytes, build, maxzoom, downloaded, bbox}]."""
    out = []
    d = maps_dir()
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".pmtiles"):
            continue
        path = os.path.join(d, fn)
        info = {"id": fn[:-8], "name": REGIONS.get(fn[:-8], {}).get("name", fn[:-8]), "bytes": os.path.getsize(path)}
        try:
            with open(path, "rb") as f:
                head = f.read(127)
                h = deserialize_header(head)
                f.seek(h["metadata_offset"])
                meta = json.loads(gzip.decompress(f.read(h["metadata_length"]))) if h["metadata_length"] else {}
            info.update(meta.get("gsx_region", {}))
            info["bbox"] = [h["min_lon_e7"] / 1e7, h["min_lat_e7"] / 1e7, h["max_lon_e7"] / 1e7, h["max_lat_e7"] / 1e7]
        except Exception:                                            # noqa: BLE001 - a damaged file is still listed so it can be deleted
            info["damaged"] = True
        out.append(info)
    return out


def delete(region):
    """Delete a downloaded map (frees its space)."""
    path = os.path.join(maps_dir(), f"{os.path.basename(region)}.pmtiles")
    if os.path.exists(path):
        os.remove(path)


JOB = MapJob()

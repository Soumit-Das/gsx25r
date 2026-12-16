"""Navigation: place search, routes, turn-by-turn guidance, voice prompts, rerouting, fuel and food along the way.

ONLINE PIECES (free OpenStreetMap services, used lightly, need mobile data only when called):
  search  -> Photon (photon.komoot.io)              place names -> coordinates
  route   -> OSRM on routing.openstreetmap.de        road route with turn steps (car router: see _pick_bike_route)
  places  -> Overpass API (overpass-api.de)          petrol pumps and places to eat along the route
The map itself is offline (mapdl.py). If there's no signal, the current route keeps working; only a new search,
a reroute or the places list need the internet.

GUIDANCE (runs on the phone, no internet): every GPS fix is snapped onto the route line. From that we know the
distance travelled, the next turn and how far it is, the time and distance left, the % done and the current
speed limit. Voice prompts for each turn are spoken at most three times (far / near / now), at distances that
grow with your speed. Off the route for 2 fixes in a row (and at least 6 s) -> a new route is fetched (at most
every 15 s).

SPEED CAMERAS: cameras you report (button or "speed camera" by voice) are kept on the phone in maps/cameras.json, with
the direction you were riding, so they warn only riders going that way. OpenStreetMap cameras along a planned route are
added when online. Approaching one (ahead of you, within ~30°, in its direction) -> a spoken warning at 250-350 m, plus
the limit when known. Works with or without a route, whenever GPS is on.

TRAFFIC SIGNALS (Soumit's favourite look only): traffic lights within ~25 m of the route, from OpenStreetMap - read
from the offline map when it covers the route (tilepts.py, no internet), otherwise asked online once per route. Lights at one junction are counted once. OSM in India misses many signals, so the count is a
rough guide, never exact.

SPEED LIMITS: looked up for the road you are on from OpenStreetMap every ~300 m while online (Overpass), with or
without a route. (The public OSRM server does not return limits - it rejects "annotations=maxspeed" - so route
limits are used only if a route ever comes with them.) Many Indian roads have no limit in the map: then nothing is shown.

POSITION: fixes come from the phone's GPS (Android RideService, or the browser on a laptop) through POST /api/gps.
In Test ride, if there is a route and no real GPS, a simulated position drives along the route at the test
bike's speed, so you can try navigation at home.
"""
import json, logging, math, os, ssl, threading, time, urllib.parse, urllib.request, uuid

import paths
import mapdl
import tilepts

log = logging.getLogger("gsx.nav")

PHOTON = "https://photon.komoot.io/api/"
OSRM = "https://routing.openstreetmap.de/routed-car/route/v1/driving/"
OVERPASS = "https://overpass-api.de/api/interpreter"
UA = "GSX25R-app/0.12 (personal motorcycle navigation)"
INDIA_BBOX = "68,6,98,36"
ORD = ["", "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth"]


# ------------------------------------------------------------------------------------------------ helpers
def _ctx():
    """TLS context with certifi's certificates (same behaviour on phone and laptop)."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def fetch_json(url, data=None, timeout=25):
    """GET (or POST form data) and parse JSON. Raises IOError with a plain message when offline."""
    try:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise IOError(f"server said {e.code}") from e
    except Exception as e:                                           # noqa: BLE001
        raise IOError("no internet connection (or the service is busy)") from e


def hav(a, b):
    """Distance in metres between (lat, lon) points a and b."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371000 * math.asin(min(1, math.sqrt(h)))


def bearing(a, b):
    """Compass bearing in degrees from point a to point b."""
    la1, la2, dl = math.radians(a[0]), math.radians(b[0]), math.radians(b[1] - a[1])
    y = math.sin(dl) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def project(p, a, b):
    """Closest point to p on segment a-b (all (lat, lon)): returns (fraction 0..1 along a-b, distance in metres)."""
    k = math.cos(math.radians(p[0])) * 111320
    ax, ay, bx, by, px, py = a[1] * k, a[0] * 110540, b[1] * k, b[0] * 110540, p[1] * k, p[0] * 110540
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0 if L == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / L))
    return t, math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def say_dist(m):
    """Distance as spoken: 'in 300 metres', 'in 1 kilometre', 'in 2.5 kilometres'."""
    if m < 1000:
        r = 50 if m < 200 else 100
        return f"in {max(r, int(round(m / r) * r))} metres"
    km = round(m / 1000, 1) if m < 10000 else round(m / 1000)
    return "in 1 kilometre" if km == 1 else f"in {km:g} kilometres"


def parse_maxspeed(v):
    """OSM maxspeed tag -> km/h int: '60' -> 60, '40 mph' -> 64; anything else (e.g. 'IN:urban', 'none') -> None."""
    if not v:
        return None
    v = str(v).split(";")[0].strip().lower()
    num = "".join(ch for ch in v.split(" ")[0] if ch.isdigit())
    if not num:
        return None
    n = int(num)
    return round(n * 1.609) if "mph" in v else (n if 5 <= n <= 150 else None)


def compass(deg):
    """'north', 'north-east', ... for a bearing."""
    return ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"][int((deg + 22.5) % 360 // 45)]


def instruction(step):
    """Plain-English instruction for one OSRM step, e.g. 'Turn left onto MG Road'."""
    m = step.get("maneuver", {})
    t, mod = m.get("type", ""), m.get("modifier", "") or ""
    road = step.get("name") or step.get("ref") or ""
    if step.get("ref") and step.get("name") and step["ref"] not in step["name"]:
        road = f"{step['name']} ({step['ref']})"
    onto = f" onto {road}" if road else ""
    side = "left" if "left" in mod else "right"
    if t == "depart":
        return f"Head {compass(m.get('bearing_after', 0))}" + (f" on {road}" if road else "")
    if t == "arrive":
        return "You have arrived" + (f", destination on the {side}" if mod in ("left", "right", "slight left", "slight right") else "")
    if t in ("roundabout", "rotary"):
        n = m.get("exit")
        return f"At the roundabout, take the {ORD[n] if n and n < len(ORD) else str(n) + 'th'} exit{onto}" if n else f"Enter the roundabout{onto}"
    if t in ("exit roundabout", "exit rotary"):
        return f"Exit the roundabout{onto}"
    if t == "roundabout turn":
        return f"At the roundabout, turn {mod}{onto}"
    if mod == "uturn":
        return f"Make a U-turn{onto}"
    if t == "merge":
        return f"Merge {side}{onto}"
    if t == "on ramp":
        return f"Take the ramp on the {side}{onto}"
    if t == "off ramp":
        return f"Take the exit on the {side}{onto}"
    if t == "fork":
        return f"Keep {side} at the fork{onto}"
    if t == "end of road":
        return f"At the end of the road, turn {side}{onto}"
    if t in ("continue", "new name", "notification", "use lane"):
        if mod.startswith("slight"):
            return f"Keep {side}{onto}"
        if mod in ("left", "right", "sharp left", "sharp right"):
            return f"Turn {mod}{onto}"
        return f"Continue{onto}" if road else "Continue straight"
    if t == "turn":
        if mod == "straight":
            return f"Go straight{onto}"
        if mod.startswith("slight"):
            return f"Bear {side}{onto}"
        return f"Turn {mod}{onto}"
    return f"Continue{onto}"


def icon(step):
    """Arrow name for the dashboard: straight, left, right, slight-left, sharp-right, uturn, roundabout, fork-left, arrive..."""
    m = step.get("maneuver", {})
    t, mod = m.get("type", ""), (m.get("modifier") or "straight").replace(" ", "-")
    if t == "arrive":
        return "arrive"
    if t in ("roundabout", "rotary", "roundabout turn", "exit roundabout", "exit rotary"):
        return "roundabout"
    if t == "fork":
        return "fork-left" if "left" in mod else "fork-right"
    if t == "depart":
        return "straight"
    return mod if mod in ("straight", "left", "right", "slight-left", "slight-right", "sharp-left", "sharp-right", "uturn") else "straight"


# ------------------------------------------------------------------------------------------------ speed cameras
def angle_diff(a, b):
    """Smallest difference between two compass bearings, 0..180 degrees."""
    return abs((a - b + 180) % 360 - 180)


class Cameras:
    """Speed cameras saved on the phone: [{id, lat, lon, heading, limit, src ('you' | 'osm'), t, seen}].

    Stored in the maps folder so Test ride and bike mode share them (and later the riding group can share them).
    """

    def __init__(self):
        d = os.environ.get("GSX_MAPS") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "maps")
        os.makedirs(d, exist_ok=True)
        self.path = os.path.join(d, "cameras.json")
        self.lock = threading.Lock()
        try:
            with open(self.path, encoding="utf-8") as f:
                self.items = json.load(f)
        except Exception:                                            # noqa: BLE001 - none yet / unreadable: start empty
            self.items = []

    def save(self):
        """Write the list (atomic .tmp write)."""
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.items, f)
        os.replace(self.path + ".tmp", self.path)

    def all(self):
        """A copy of every camera."""
        with self.lock:
            return [dict(c) for c in self.items]

    def add(self, lat, lon, heading=None, limit=None, src="you"):
        """Save a camera here. Reporting one that is already within 40 m (same direction) just confirms it."""
        with self.lock:
            for c in self.items:
                same_way = c.get("heading") is None or heading is None or angle_diff(c["heading"], heading) < 60
                if hav((c["lat"], c["lon"]), (lat, lon)) < 40 and same_way:
                    c["seen"] = c.get("seen", 1) + 1
                    if limit and not c.get("limit"):
                        c["limit"] = limit
                    self.save()
                    return dict(c), False
            c = {"id": uuid.uuid4().hex[:10], "lat": round(lat, 6), "lon": round(lon, 6), "heading": None if heading is None else round(heading),
                 "limit": limit, "src": src, "t": int(time.time()), "seen": 1}
            self.items.append(c)
            self.save()
            return dict(c), True

    def remove(self, cid):
        """Delete a camera (e.g. it was removed from the road)."""
        with self.lock:
            self.items = [c for c in self.items if c["id"] != cid]
            self.save()


# ------------------------------------------------------------------------------------------------ engine
class Nav:
    """The navigation state shared by the server, the stream and the background tick.

    Methods called by server.py: search(), plan(), start(), stop(), fix(), places(), frame(), route_geojson().
    """

    def __init__(self, speed_fn=lambda: None, sim_allowed=False, resume_file=None):
        self.lock = threading.RLock()
        self.speed_fn = speed_fn            # current road speed from the bike (km/h) for the Test ride simulation
        self.sim_allowed = sim_allowed      # True in Test ride: drive along the route when there's no real GPS
        self.pos = None                     # last fix: {lat, lon, acc, speed, heading, t, src}
        self.route = None                   # active or previewed route (see _load_route)
        self.active = False                 # navigating (prompts + rerouting) vs just previewing
        self.dest = None                    # {name, lat, lon}
        self.via = []                       # extra stops [{name, lat, lon}]
        self.prog = {}                      # progress along the route (see _progress)
        self.prompt = None                  # last voice prompt {id, text}
        self.prompt_seq = 0
        self.said = set()                   # (step index, 'far'|'near'|'now') already announced
        self.off_n, self.off_since, self.last_reroute = 0, 0, 0
        self.status = ""                    # short message for the screen (rerouting, offline...)
        self.places_cache = {}
        self.sim_d = 0.0                    # simulated distance along the route (Test ride)
        self.recent = self._load_recent()
        self.cams = Cameras()
        self.cam_warned = {}                # camera id -> time it was announced (one warning per pass)
        self.cam_ahead = None               # nearest camera ahead {id, dist, limit} for the screen
        self.roam = {"limit": None, "at": None, "t": 0, "busy": False}   # speed limit without a route (OSM lookup)
        self.signals = []                   # traffic lights on the current route [{lat, lon, along}] (see _signals_along)
        self.resume_file = resume_file      # data/nav-active.json from server.py (None: don't keep/resume routes)
        self.saved_id = None                # route id last written to resume_file (see _keep_active)
        self._resume()
        threading.Thread(target=self._tick_loop, daemon=True, name="nav").start()

    # ------------------------------------------------ recent destinations (data/nav.json)
    def _load_recent(self):
        """Last 8 destinations, newest first."""
        try:
            with open(paths.data() + "/nav.json", encoding="utf-8") as f:
                return json.load(f).get("recent", [])
        except Exception:                                            # noqa: BLE001
            return []

    def _remember(self, place):
        """Put a destination at the top of the recent list and save it."""
        self.recent = [place] + [r for r in self.recent if (r["lat"], r["lon"]) != (place["lat"], place["lon"])][:7]
        try:
            with open(paths.data() + "/nav.json", "w", encoding="utf-8") as f:
                json.dump({"recent": self.recent}, f)
        except Exception:                                            # noqa: BLE001
            pass

    # ------------------------------------------------ search + route
    def search(self, q):
        """Places matching q, nearest first when we know where you are. [{name, sub, lat, lon}]"""
        params = {"q": q, "limit": 8, "lang": "en", "bbox": INDIA_BBOX}
        if self.pos:
            params.update(lat=self.pos["lat"], lon=self.pos["lon"])
        js = fetch_json(PHOTON + "?" + urllib.parse.urlencode(params))
        out = []
        for f in js.get("features", []):
            p, (lon, lat) = f.get("properties", {}), f["geometry"]["coordinates"]
            sub = ", ".join(x for x in (p.get("street"), p.get("city") or p.get("county"), p.get("state")) if x and x != p.get("name"))
            out.append({"name": p.get("name") or sub or "Place", "sub": sub, "lat": lat, "lon": lon})
        return out

    def _fetch_route(self, start, dest, via):
        """Ask OSRM for a route start -> via... -> dest. Returns the raw OSRM route dict."""
        pts = [start] + [(v["lat"], v["lon"]) for v in via] + [(dest["lat"], dest["lon"])]
        coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in pts)
        alt = "&alternatives=3" if len(pts) == 2 else ""               # OSRM gives alternatives only without stops
        js = fetch_json(OSRM + coords + "?overview=full&geometries=geojson&steps=true&annotations=distance" + alt)
        if js.get("code") != "Ok" or not js.get("routes"):
            raise IOError("no road route found to that place")
        return self._pick_bike_route(js["routes"])

    def _pick_bike_route(self, routes):
        """The online router is for cars, so it happily uses expressways where two-wheelers are banned (e.g. the
        Electronic City elevated expressway). Find the expressway parts of each route by road name - the offline map
        says which named roads are motorways; without a map, names with "Expressway" count - and take the first route
        that stays (nearly) off them. If every route needs one, keep the fastest and warn on the preview card."""
        places = [(s["maneuver"]["location"][1], s["maneuver"]["location"][0], s.get("name") or "")
                  for r in routes for leg in r["legs"] for s in leg["steps"]]
        kinds = None
        for m in mapdl.installed():
            kinds = tilepts.road_kinds_near(os.path.join(mapdl.maps_dir(), m["id"] + ".pmtiles"), places)
            if kinds:
                break
        kinds = kinds or {}
        for r in routes:
            m, names = 0.0, []
            for leg in r["legs"]:
                for st in leg["steps"]:
                    n = st.get("name") or ""
                    if n and ("motorway" in kinds.get(n, ()) or "expressway" in n.lower()):
                        m += st.get("distance", 0)
                        if n not in names:
                            names.append(n)
            r["_xway"], r["_xway_names"] = m, names
        ok = [r for r in routes if r["_xway"] < 300]
        if ok and ok[0] is not routes[0]:
            log.info("route: skipped %s (expressway, no two-wheelers)", ", ".join(routes[0]["_xway_names"]))
        return ok[0] if ok else routes[0]

    def _load_route(self, r):
        """Turn an OSRM route into what guidance needs: coordinates, cumulative distances, steps with start distances,
        speed limit per segment."""
        coords = [(c[1], c[0]) for c in r["geometry"]["coordinates"]]
        cum = [0.0]
        for i in range(1, len(coords)):
            cum.append(cum[-1] + hav(coords[i - 1], coords[i]))
        steps, d = [], 0.0
        for leg in r["legs"]:
            for s in leg["steps"]:
                steps.append({"d0": d, "len": s.get("distance", 0), "dur": s.get("duration", 0), "text": instruction(s), "icon": icon(s),
                              "road": s.get("name") or s.get("ref") or "", "loc": s["maneuver"]["location"][::-1], "type": s["maneuver"]["type"]})
                d += s.get("distance", 0)
        scale = cum[-1] / d if d else 1                               # make step distances match the line we measure on
        for s in steps:
            s["d0"] *= scale
        limits = []
        for leg in r["legs"]:
            limits += leg.get("annotation", {}).get("maxspeed", [])
        if len(limits) != len(coords) - 1:
            limits = []
        return {"id": int(time.time() * 1000), "coords": coords, "cum": cum, "steps": steps, "limits": limits,
                "xway": r.get("_xway", 0), "xway_names": r.get("_xway_names", []),
                "dist": cum[-1], "dur": r.get("duration", 0), "summary": " · ".join(sorted({s["road"] for s in steps if s["road"]}, key=len)[:2])}

    def plan(self, dest, via=None, start=None):
        """Get a route to dest (preview; call start() to begin guidance). start defaults to your position."""
        start = (self.pos and (self.pos["lat"], self.pos["lon"])) or start
        if not start:
            raise ValueError("waiting for your location (GPS)")
        if not self.pos and self.sim_allowed:                        # Test ride with no GPS: the test bike starts here
            self.pos = {"lat": start[0], "lon": start[1], "acc": 50, "speed": 0, "heading": None, "t": time.time() - 60, "src": "sim"}
        r = self._load_route(self._fetch_route(start, dest, via or []))
        with self.lock:
            self.route, self.dest, self.via, self.active = r, dest, list(via or []), False
            self.prog, self.said, self.prompt, self.status, self.sim_d = {}, set(), None, "", 0.0
            self._progress()
        self._osm_cameras_along(r)
        self._signals_along(r)
        return self.summary()

    def start(self):
        """Begin turn-by-turn guidance on the previewed route."""
        with self.lock:
            if not self.route:
                raise ValueError("no route to start")
            self.active = True
            self._remember(self.dest)
            first = self.route["steps"][0]["text"] if self.route["steps"] else "Start"
            self._say(f"Starting navigation to {self.dest['name']}. {first}.")
        return self.summary()

    def add_stop(self, place):
        """Ride via this place (e.g. a petrol pump) on the way to the destination: reroute through it."""
        if not self.dest:
            raise ValueError("no destination")
        was = self.active
        self.plan(self.dest, self.via + [place])
        if was:
            with self.lock:
                self.active = True
                self._say(f"Added a stop at {place['name']}.")
        return self.summary()

    def stop(self):
        """End navigation and clear the route."""
        with self.lock:
            self.route, self.dest, self.via, self.active, self.prog, self.status = None, None, [], False, {}, ""

    def summary(self):
        """Route overview for the preview card: distance, time, main roads, destination, stops."""
        r = self.route
        if not r:
            return None
        return {"id": r["id"], "km": round(r["dist"] / 1000, 1), "min": round(r["dur"] / 60), "via": r["summary"], "dest": self.dest,
                "stops": self.via, "active": self.active, "has_limits": bool(r["limits"]),
                "xway": {"km": round(r["xway"] / 1000, 1), "roads": r["xway_names"]} if r.get("xway", 0) >= 300 else None}

    def route_geojson(self):
        """The route line + destination for the map."""
        r = self.route
        if not r:
            return {"type": "FeatureCollection", "features": []}
        feats = [{"type": "Feature", "properties": {"kind": "route"}, "geometry": {"type": "LineString", "coordinates": [[lo, la] for la, lo in r["coords"]]}}]
        for v in self.via:
            feats.append({"type": "Feature", "properties": {"kind": "stop", "name": v["name"]}, "geometry": {"type": "Point", "coordinates": [v["lon"], v["lat"]]}})
        if self.dest:
            feats.append({"type": "Feature", "properties": {"kind": "dest", "name": self.dest["name"]}, "geometry": {"type": "Point", "coordinates": [self.dest["lon"], self.dest["lat"]]}})
        return {"type": "FeatureCollection", "features": feats, "id": r["id"]}

    # ------------------------------------------------ position + guidance
    def fix(self, lat, lon, acc=None, speed=None, heading=None, src="gps"):
        """One GPS fix (from the phone or the simulation). Updates progress, prompts and rerouting."""
        now = time.time()
        with self.lock:
            prev = self.pos
            if heading is None and prev and hav((prev["lat"], prev["lon"]), (lat, lon)) > 3:
                heading = bearing((prev["lat"], prev["lon"]), (lat, lon))
            self.pos = {"lat": lat, "lon": lon, "acc": acc, "speed": speed, "heading": heading if heading is not None else (prev or {}).get("heading"),
                        "t": now, "src": src}
            if self.route:
                self._progress()
            self._camera_check()
        if self.active and self.prog.get("off_route"):
            self._maybe_reroute()
        if src != "sim" and not (self.route and self.route["limits"]):  # the public router has no limits: look them up
            self._roam_limit()

    def _progress(self):
        """Snap the position onto the route and work out the next turn, remaining distance/time and speed limit."""
        r, p = self.route, self.pos
        if not r or not p:
            return
        here, coords, cum = (p["lat"], p["lon"]), r["coords"], r["cum"]
        i0 = self.prog.get("seg", 0)
        best = None
        for rng in (range(max(0, i0 - 5), min(len(coords) - 1, i0 + 300)), range(len(coords) - 1)):
            for i in rng:
                t, d = project(here, coords[i], coords[i + 1])
                if best is None or d < best[1]:
                    best = (i, d, t)
            if best and best[1] < 80:
                break
        i, off, t = best
        along = cum[i] + t * (cum[i + 1] - cum[i])
        steps = r["steps"]
        k = max([n for n, s in enumerate(steps) if s["d0"] <= along + 1] or [0])
        nxt = steps[k + 1] if k + 1 < len(steps) else steps[-1]
        then = steps[k + 2] if k + 2 < len(steps) else None
        to_turn = max(0.0, nxt["d0"] - along)
        left = max(0.0, r["dist"] - along)
        rem_s = sum(s["dur"] for s in steps[k + 1:]) + (steps[k]["dur"] * min(1, to_turn / steps[k]["len"]) if steps[k]["len"] else 0)
        lim = None
        if r["limits"]:
            m = r["limits"][i]
            if m.get("speed"):
                lim = round(m["speed"] * (1.609 if m.get("unit") == "mph" else 1))
        acc = p.get("acc") or 10
        off_route = off > max(35, acc * 1.5)
        now = time.time()
        if off_route:
            self.off_n += 1
            self.off_since = self.off_since or now
        else:
            self.off_n, self.off_since = 0, 0
        self.prog = {"seg": i, "along": along, "off": off, "step": k + 1, "to_turn": to_turn, "left": left, "rem_s": rem_s,
                     "pct": round(100 * along / r["dist"]) if r["dist"] else 100, "limit": lim, "next": nxt, "then": then,
                     "off_route": self.off_n >= 2 and now - self.off_since >= 6, "arrived": left < 30}
        if self.active:
            self._prompts(k + 1, nxt, then, to_turn, left)

    def _prompts(self, k, nxt, then, to_turn, left):
        """Speak each turn at most three times: far, near and now. Distances grow with speed."""
        if self.prog["arrived"]:
            if ("arrive", 0) not in self.said:
                self.said.add(("arrive", 0))
                self._say(f"You have arrived at {self.dest['name']}." if self.dest else "You have arrived.")
                self.active = False
            return
        v = (self.pos.get("speed") or 0) * 3.6 if self.pos.get("speed") is not None else (self.speed_fn() or 30)
        far, near, now = max(500, v * 18), max(150, v * 6), max(40, v * 1.6)
        step_len = nxt["d0"] - (self.route["steps"][k - 1]["d0"] if k > 0 else 0)
        soon = f", then {then['text'][0].lower() + then['text'][1:]}" if then and then["d0"] - nxt["d0"] < 120 else ""
        if to_turn <= now and (k, "now") not in self.said:
            self.said |= {(k, "now"), (k, "near"), (k, "far")}
            self._say(nxt["text"] + soon + ".")
        elif to_turn <= near and (k, "near") not in self.said and to_turn > now:
            self.said |= {(k, "near"), (k, "far")}
            self._say(f"{say_dist(to_turn).capitalize()}, {nxt['text'][0].lower() + nxt['text'][1:]}{soon}.")
        elif to_turn <= far and (k, "far") not in self.said and to_turn > near * 1.5 and step_len > far * 0.8:
            self.said.add((k, "far"))
            self._say(f"{say_dist(to_turn).capitalize()}, {nxt['text'][0].lower() + nxt['text'][1:]}.")

    def _say(self, text):
        """Queue a voice prompt; the dashboard speaks each prompt id once."""
        self.prompt_seq += 1
        self.prompt = {"id": self.prompt_seq, "text": text, "t": time.time()}

    def _maybe_reroute(self):
        """Fetch a new route from here when off the route (at most every 15 s)."""
        if time.time() - self.last_reroute < 15 or not self.dest:
            return
        self.last_reroute = time.time()
        self.status = "Recalculating…"
        try:
            r = self._load_route(self._fetch_route((self.pos["lat"], self.pos["lon"]), self.dest, self.via))
            with self.lock:
                self.route, self.prog, self.said, self.off_n, self.off_since = r, {}, set(), 0, 0
                self._progress()
                self.status = ""
                self._say("Route recalculated.")
        except Exception as e:                                       # noqa: BLE001
            self.status = f"Off route. Can't recalculate: {e}"

    # ------------------------------------------------ speed cameras + limits without a route
    def report_camera(self, lat=None, lon=None, heading=None, limit=None):
        """Save a speed camera at your position (or the given point), facing the way you are riding."""
        p = self.pos or {}
        lat, lon = lat if lat is not None else p.get("lat"), lon if lon is not None else p.get("lon")
        if lat is None:
            raise ValueError("waiting for your location (GPS)")
        heading = heading if heading is not None else p.get("heading")
        cam, new = self.cams.add(lat, lon, heading, limit or self.current_limit())
        self.cam_warned[cam["id"]] = time.time()                     # you are at it: don't warn right now
        return {"camera": cam, "new": new}

    def current_limit(self):
        """Speed limit where you are: from the route, else from the OpenStreetMap lookup (None if unknown)."""
        if self.route and self.prog.get("limit"):
            return self.prog["limit"]
        return self.roam["limit"]

    def _camera_check(self):
        """Warn once when a camera is ahead in your direction of travel (caller holds the lock)."""
        p = self.pos
        hd, v = p.get("heading"), (p.get("speed") or 0)
        now = time.time()
        self.cam_warned = {k: t for k, t in self.cam_warned.items() if now - t < 180}
        best = None
        if hd is not None and v > 4:                                  # moving faster than ~15 km/h with a known heading
            for c in self.cams.items:
                d = hav((p["lat"], p["lon"]), (c["lat"], c["lon"]))
                if d > 900:
                    continue
                if angle_diff(bearing((p["lat"], p["lon"]), (c["lat"], c["lon"])), hd) > 30 and d > 25:
                    continue                                          # not in front of you
                if c.get("heading") is not None and angle_diff(c["heading"], hd) > 60:
                    continue                                          # camera watches the other direction
                if best is None or d < best[1]:
                    best = (c, d)
        self.cam_ahead = best and {"id": best[0]["id"], "dist": round(best[1]), "limit": best[0].get("limit")}
        if best:
            c, d = best
            warn_at = max(250, min(500, v * 12))
            if d <= warn_at and c["id"] not in self.cam_warned:
                self.cam_warned[c["id"]] = now
                lim = c.get("limit") or self.current_limit()
                self._say(f"Speed camera {say_dist(d)}" + (f", limit {lim}." if lim else "."))

    def _roam_limit(self):
        """Without a route: look up the speed limit of the road you are on (online, every ~300 m / 30 s)."""
        p, r = self.pos, self.roam
        if not p or (p.get("speed") or 0) < 3 or r["busy"]:
            return
        if r["at"] and hav(r["at"], (p["lat"], p["lon"])) < 300 and time.time() - r["t"] < 120:
            return
        if time.time() - r["t"] < 30:
            return
        r["busy"], r["t"] = True, time.time()
        at = (p["lat"], p["lon"])

        def work():
            try:
                q = f'[out:json][timeout:10];way(around:20,{at[0]:.6f},{at[1]:.6f})["highway"]["maxspeed"];out tags 4;'
                js = fetch_json(OVERPASS, {"data": q}, timeout=15)
                lim = None
                for e in js.get("elements", []):
                    lim = parse_maxspeed(e.get("tags", {}).get("maxspeed"))
                    if lim:
                        break
                r["limit"], r["at"] = lim, at
            except Exception as e:                                   # noqa: BLE001 - offline: keep the last value for a while
                log.info("speed limit lookup: %s", e)
                if r["at"] and hav(r["at"], at) > 600:
                    r["limit"] = None
            finally:
                r["busy"] = False
        threading.Thread(target=work, daemon=True, name="nav-limit").start()

    def _osm_cameras_along(self, route):
        """Add OpenStreetMap speed cameras within 80 m of the route (background, online)."""
        def work():
            try:
                pts, last = [], None
                for la, lo in route["coords"]:
                    if last is None or hav(last, (la, lo)) > 1500:
                        pts.append(f"{la:.5f},{lo:.5f}")
                        last = (la, lo)
                q = f'[out:json][timeout:25];node["highway"="speed_camera"](around:80,{",".join(pts[:600])});out 200;'
                for e in fetch_json(OVERPASS, {"data": q}, timeout=40).get("elements", []):
                    t = e.get("tags", {})
                    d = t.get("direction")
                    hd = float(d) if d and d.replace(".", "", 1).isdigit() else None
                    self.cams.add(e["lat"], e["lon"], hd, parse_maxspeed(t.get("maxspeed")), "osm")
            except Exception as e:                                   # noqa: BLE001
                log.info("osm cameras: %s", e)
        threading.Thread(target=work, daemon=True, name="nav-cams").start()

    def _signals_along(self, route):
        """Fetch traffic lights on the route (background, online); one per junction (lights within 40 m merged)."""
        self.signals = []

        def work():
            try:
                pts, last = [], None
                for la, lo in route["coords"]:                         # dense points: the search radius is only 25 m
                    if last is None or hav(last, (la, lo)) > 120:
                        pts.append(f"{la:.5f},{lo:.5f}")
                        last = (la, lo)
                found = None
                for m in mapdl.installed():                               # offline map first
                    b = m.get("bbox") or [0, 0, 0, 0]
                    if all(b[0] <= lo <= b[2] and b[1] <= la <= b[3] for la, lo in (route["coords"][0], route["coords"][-1])):
                        found = tilepts.points_near(os.path.join(mapdl.maps_dir(), m["id"] + ".pmtiles"), route["coords"])
                        if found is not None:
                            break
                for i in range(0, len(pts), 700) if found is None else ():   # no offline map here: ask OpenStreetMap online
                    found = found or []                       # long routes: several queries
                    chunk = pts[max(0, i - 1):i + 700]
                    q = f'[out:json][timeout:25];node["highway"="traffic_signals"](around:25,{",".join(chunk)});out 500;'
                    found += [(e["lat"], e["lon"]) for e in fetch_json(OVERPASS, {"data": q}, timeout=40).get("elements", [])]
                merged = []
                for la, lo in found:
                    if all(hav((la, lo), (m["lat"], m["lon"])) > 40 for m in merged):
                        merged.append({"lat": la, "lon": lo})
                for m in merged:                                          # where along the route each one is
                    best = None
                    for k in range(len(route["coords"]) - 1):
                        t, d = project((m["lat"], m["lon"]), route["coords"][k], route["coords"][k + 1])
                        if best is None or d < best[1]:
                            best = (k, d, t)
                    k, d, t = best
                    m["along"], m["off"] = route["cum"][k] + t * (route["cum"][k + 1] - route["cum"][k]), d
                if self.route is route:
                    self.signals = sorted((m for m in merged if m["off"] <= 25), key=lambda m: m["along"])
            except Exception as e:                                   # noqa: BLE001 - offline: no count
                log.info("traffic signals: %s", e)
        threading.Thread(target=work, daemon=True, name="nav-signals").start()

    # ------------------------------------------------ places along the way
    def places(self, kind):
        """Petrol pumps ('fuel') or places to eat ('food') along the route ahead (or near you without a route).

        Returns [{name, kind, brand, lat, lon, ahead_km, off_m}] sorted by distance ahead.
        """
        if not self.pos and not self.route:
            raise ValueError("waiting for your location (GPS)")
        key = (kind, self.route["id"] if self.route else round(self.pos["lat"], 2), round(self.pos["lon"], 2) if self.pos and not self.route else 0)
        if key not in self.places_cache:
            sel = '["amenity"="fuel"]' if kind == "fuel" else '["amenity"~"^(restaurant|fast_food|cafe|food_court|dhaba)$"]'
            rad = 500 if kind == "fuel" else 250
            if self.route:
                pts, last = [], None
                for la, lo in self.route["coords"]:                  # one point every ~1.5 km is enough for 'around'
                    if last is None or hav(last, (la, lo)) > 1500:
                        pts.append(f"{la:.5f},{lo:.5f}")
                        last = (la, lo)
                where = f"(around:{rad},{','.join(pts[:600])})"
            else:
                where = f"(around:8000,{self.pos['lat']:.5f},{self.pos['lon']:.5f})"
            q = f"[out:json][timeout:25];(node{sel}{where};way{sel}{where};);out center 300;"
            js = fetch_json(OVERPASS, {"data": q}, timeout=40)
            out = []
            for e in js.get("elements", []):
                la, lo = (e.get("lat"), e.get("lon")) if "lat" in e else (e.get("center", {}).get("lat"), e.get("center", {}).get("lon"))
                if la is None:
                    continue
                tg = e.get("tags", {})
                out.append({"name": tg.get("name") or tg.get("brand") or ("Petrol pump" if kind == "fuel" else "Place to eat"), "brand": tg.get("brand", ""),
                            "kind": kind, "cuisine": tg.get("cuisine", ""), "lat": la, "lon": lo})
            self.places_cache[key] = out
        res = []
        for pl in self.places_cache[key]:
            pl = dict(pl)
            if self.route:
                best = None
                for i in range(len(self.route["coords"]) - 1):
                    t, d = project((pl["lat"], pl["lon"]), self.route["coords"][i], self.route["coords"][i + 1])
                    if best is None or d < best[1]:
                        best = (i, d, t)
                i, d, t = best
                along = self.route["cum"][i] + t * (self.route["cum"][i + 1] - self.route["cum"][i])
                ahead = along - self.prog.get("along", 0)
                if ahead < -200:
                    continue                                         # already passed
                pl.update(ahead_km=round(ahead / 1000, 1), off_m=round(d))
            else:
                pl.update(ahead_km=round(hav((self.pos["lat"], self.pos["lon"]), (pl["lat"], pl["lon"])) / 1000, 1), off_m=0)
            res.append(pl)
        return sorted(res, key=lambda x: x["ahead_km"])[:40]

    # ------------------------------------------------ for the stream
    def frame(self):
        """Small dict sent 10x/s: position, and while there is a route, the next turn and what's left."""
        with self.lock:
            out = {"pos": self.pos and {k: self.pos[k] for k in ("lat", "lon", "heading", "speed", "acc", "src")},
                   "pos_age": round(time.time() - self.pos["t"], 1) if self.pos else None,
                   "cam": self.cam_ahead, "limit": self.roam["limit"] if not self.route else None, "cams_n": len(self.cams.items)}
            if self.route:
                pr = self.prog
                nx, th = pr.get("next"), pr.get("then")
                eta = time.time() + pr.get("rem_s", self.route["dur"])
                out.update(route_id=self.route["id"], active=self.active, status=self.status, dest=self.dest and self.dest["name"],
                           next=nx and {"text": nx["text"], "icon": nx["icon"], "road": nx["road"], "dist": round(pr.get("to_turn", 0))},
                           then=th and {"icon": th["icon"], "text": th["text"]},
                           left_km=round(pr.get("left", self.route["dist"]) / 1000, 1), left_min=round(pr.get("rem_s", self.route["dur"]) / 60),
                           eta=time.strftime("%H:%M", time.localtime(eta)), pct=pr.get("pct", 0), limit=pr.get("limit"),
                           off_route=pr.get("off_route", False), arrived=pr.get("arrived", False),
                           signals={"total": len(self.signals), "ahead": sum(1 for m in self.signals if m["along"] > pr.get("along", 0) - 15)} if self.signals else None)
            if self.prompt and time.time() - self.prompt["t"] < 20:
                out["prompt"] = {"id": self.prompt["id"], "text": self.prompt["text"], "age": round(time.time() - self.prompt["t"], 1)}
            return out

    # ------------------------------------------------ Test ride simulation
    def _tick_loop(self):
        """Background tick (2x/s): in Test ride, move a simulated position along the route at the bike's speed."""
        last = time.time()
        while True:
            time.sleep(0.5)
            now = time.time()
            dt, last = now - last, now
            try:
                real = self.pos and self.pos["src"] != "sim" and now - self.pos["t"] < 15
                if self.sim_allowed and self.route and not real:
                    v = (self.speed_fn() or 0) / 3.6
                    self.sim_d = min(self.route["dist"], max(self.sim_d, self.prog.get("along", 0) if self.prog else 0) + v * dt)
                    la, lo, hd = self.point_at(self.sim_d)
                    self.fix(la, lo, acc=5, speed=v, heading=hd, src="sim")
                self._keep_active()
            except Exception:                                        # noqa: BLE001 - never let the tick thread die
                log.exception("nav tick")

    # ------------------------------------------------ survive an app restart (data/nav-active.json)
    RESUME_H = 6                            # a route older than this isn't resumed (yesterday's ride)

    def _keep_active(self):
        """While guiding, keep the route on disk (written when it changes: start, reroute, added stop); delete it when
        navigation ends. If Android closes the app mid-ride, the next start resumes guidance (_resume)."""
        if not self.resume_file:
            return
        with self.lock:
            if self.active and self.route:
                if self.route["id"] == self.saved_id:
                    return
                data = {"t": time.time(), "dest": self.dest, "via": self.via, "route": self.route}
                rid = self.route["id"]
            elif self.saved_id is not None:
                data, rid = None, None
            else:
                return
        path = self.resume_file
        try:
            if data is None:
                if os.path.exists(path):
                    os.remove(path)
            else:
                with open(path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.replace(path + ".tmp", path)
            self.saved_id = rid
        except OSError as e:
            log.warning("nav: couldn't save the active route: %s", e)

    def _resume(self):
        """Pick up a route that was being guided when the app closed (if it's from the last few hours)."""
        if not self.resume_file:
            return
        try:
            with open(self.resume_file, encoding="utf-8") as f:
                d = json.load(f)
            if time.time() - d["t"] > self.RESUME_H * 3600 or not d.get("route") or not d.get("dest"):
                os.remove(self.resume_file)
                return
            r = d["route"]
            r["coords"] = [tuple(c) for c in r["coords"]]
            self.route, self.dest, self.via, self.active = r, d["dest"], d.get("via") or [], True
            self.saved_id = r["id"]
            self.status = "Navigation resumed"
            self._say(f"Resuming navigation to {self.dest['name']}.")
            log.info("nav: resumed the route to %s", self.dest.get("name"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning("nav: couldn't resume the saved route: %s", e)

    def point_at(self, d):
        """(lat, lon, heading) at distance d metres along the route."""
        r = self.route
        cum, c = r["cum"], r["coords"]
        import bisect
        i = max(0, min(len(c) - 2, bisect.bisect_right(cum, d) - 1))
        seg = cum[i + 1] - cum[i]
        t = 0 if seg == 0 else (d - cum[i]) / seg
        return c[i][0] + t * (c[i + 1][0] - c[i][0]), c[i][1] + t * (c[i + 1][1] - c[i][1]), bearing(c[i], c[i + 1])

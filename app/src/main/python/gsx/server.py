"""
GSX25R-diag: Suzuki Gixxer SF250 diagnostics over SDS (K-line) with an ELM327.

  python app/server.py --port COM5                      real bike (Bluetooth ELM327 "Outgoing" COM port)
  python app/server.py --emulator [--scenario no-ecu]   no bike: built-in fake ECU (see emulator.py for scenarios)
  python app/server.py --replay logs/rides/ride-....csv play back a recorded ride
  python app/server.py --doctor --port COM5             just run the Connection Doctor and print the report

Dashboard: http://127.0.0.1:8250    JSON for AI tools: /api/state, /api/trips, /api/lab
"""
import argparse, glob, io, json, logging, os, sys, threading, time, webbrowser, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import base64, re                                                # noqa: E402
import assistant, decode, doctor, emulator, group, journey, logsetup, mapdl, metrics, nav, paths, ride, uistate, vision  # noqa: E402
from core import ReplayReader, Reader, State, Trip               # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("server")
STATE, READER, NAV, GROUP = None, None, None, None
SETTABLE = {"fan_on_c": float, "fan_off_c": float, "cold_start_below_c": float, "warm_ready_c": float, "oil_circulate_s": int,
            "long_rest_days": float, "anthropic_api_key": str, "vision_model": str, "fuel_price": float, "shift_rpm": int, "redline_rpm": int, "eot_warn": float,
            "rev_cold_rpm": int, "ve": float, "max_speed_dial": int,
            "reserve_l": float, "tank_l": float}


class Handler(BaseHTTPRequestHandler):
    """HTTP handler for the dashboard and its JSON API. Only listens on 127.0.0.1 (this phone/laptop)
    unless started with --lan.

    Every response is JSON unless noted. Errors come back as {"error": "plain-English message"} with
    status 400/404/500.
    """
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        """Send the standard per-request log line to the debug log instead of stderr."""
        log.debug("http " + fmt, *a)

    def _send(self, code, body, ctype="application/json", extra=None):
        """Send a response: dicts/lists become JSON, bytes are sent as-is with the given content type.
        Never cached.
        """
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        """Parse the request body as JSON ({} when empty)."""
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        """Read-only routes:

          /                     the dashboard (dashboard.html)
          /api/stream           Server-Sent Events: small live frame (State.live_frame) 10x/s, 4x/s in saver
          /api/state            full State.snapshot(); the page polls it once a second
          /assets/<dir>/<file>  bike photos, brand icon, Inter fonts (strict name check, no path
          tricks)
          /api/sim              Test ride controls state (or available: false)
          /api/trips[?id=...]   trip history / one trip
          /api/lab              Byte Lab marks + analysis
          /api/bike             bike profile (field list, byte map)
          /api/doctor/reports   saved Connection Doctor reports
          /api/bike/photo       your own bike photo (or the default)
          /api/journeys[/<id>]  journey list / one journey with its summary
          /api/logs/app         last lines of the app log
          /api/logs/bundle      zip of logs + settings for troubleshooting (the API key is
          removed)
          /assets/map/...       offline map engine, style, fonts and icons (bundled)
          /maps/<id>.pmtiles    a downloaded offline map, with Range support
          /float                the floating map page (Android overlay window)
          /api/map              installed maps + download progress
          /api/nav              current route summary + recent destinations
          /api/nav/route        route line as GeoJSON
          /api/nav/search?q=    place search (online)
          /api/nav/places?kind= fuel / food along the route or near you (online)
          /api/cams             saved speed cameras
          /api/nav/signals      traffic lights on the route (Soumit's favourite look)
          /api/ui               the page's saved choices: cluster layout, theme, MID page, map look, last tab (uistate.py)
          /api/group            group riding: riders, messages, SOS, regroup point (group.py)
          /api/group/rules      Firebase database rules to paste in the Firebase console
        """
        p = self.path.split("?")[0]
        q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
        try:
            if p in ("/", "/index.html"):
                with open(os.path.join(HERE, "dashboard.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if p == "/api/stream":
                return self.stream()
            if p == "/api/state":
                return self._send(200, STATE.snapshot())
            if p.startswith("/assets/map/"):                 # map engine, style, fonts and icons (bundled, offline)
                return self._static_map(p[len("/assets/map/"):])
            if p.startswith("/assets/"):                     # bike pictures shipped with the app
                name = p[len("/assets/"):]
                if not re.fullmatch(r"[a-z0-9_-]+/[a-z0-9_.-]+\.(png|jpg|webp|woff2)", name or ""):
                    return self._send(404, {"error": "not found"})
                fp = os.path.join(HERE, "assets", *name.split("/"))
                if not os.path.isfile(fp):
                    return self._send(404, {"error": "not found"})
                with open(fp, "rb") as f:
                    return self._send(200, f.read(), {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "woff2": "font/woff2"}[name.rsplit(".", 1)[1]])
            if p == "/float":                                # the floating map window outside the app
                with open(os.path.join(HERE, "float.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if p.startswith("/maps/"):                       # downloaded offline map files (range requests)
                return self._send_map_file(p[len("/maps/"):])
            if p == "/api/map":
                return self._send(200, mapdl.JOB.status())
            if p == "/api/nav":
                return self._send(200, {"route": NAV.summary(), "recent": NAV.recent, "frame": NAV.frame()})
            if p == "/api/ui":                              # the page's saved choices (uistate.py): loaded first on start
                return self._send(200, uistate.load())
            if p == "/api/group":                           # group riding: riders, messages, SOS, regroup (group.py)
                return self._send(200, GROUP.state())
            if p == "/api/group/rules":                     # Firebase database rules to paste in the console
                return self._send(200, group.FIREBASE_RULES)
            if p == "/api/nav/signals":                      # traffic lights on the route (Soumit's favourite look)
                return self._send(200, NAV.signals)
            if p == "/api/cams":
                return self._send(200, NAV.cams.all())
            if p == "/api/nav/route":
                return self._send(200, NAV.route_geojson())
            if p == "/api/nav/search":
                return self._send(200, NAV.search(q.get("q", [""])[0][:120]))
            if p == "/api/nav/places":
                return self._send(200, NAV.places("food" if q.get("kind", ["fuel"])[0] == "food" else "fuel"))
            if p == "/api/sim":
                return self._send(200, emulator.SIM.state() | {"available": True} if emulator.SIM else {"available": False})
            if p == "/api/trips":
                return self._send(200, Trip.history())
            if p.startswith("/api/trips/"):
                return self._send(200, Trip.get(p.rsplit("/", 1)[1]))
            if p == "/api/lab":
                return self._send(200, {"marks": [{k: m[k] for k in ("t", "label", "value")} for m in STATE.lab.marks()],
                                        "analysis": STATE.lab.analyse()})
            if p == "/api/bike":
                return self._send(200, {k: v for k, v in STATE.bike.items() if k != "fields"} |
                                  {"fields": [{k: v for k, v in f.items() if k != "_fn"} for f in STATE.bike["fields"]]})
            if p == "/api/doctor/reports":
                files = sorted(glob.glob(os.path.join(paths.logs("doctor"), "*.json")), reverse=True)[:20]
                return self._send(200, [os.path.basename(f)[:-5] for f in files])
            if p.startswith("/api/doctor/reports/"):
                name = os.path.basename(p.rsplit("/", 1)[1])
                with open(os.path.join(paths.logs("doctor"), name + ".json"), encoding="utf-8") as f:
                    return self._send(200, json.load(f))
            if p == "/api/bike/photo":
                name = STATE.st["bike_photo"]
                if not name:
                    raise FileNotFoundError("no photo")
                with open(os.path.join(paths.data(), name), "rb") as f:
                    return self._send(200, f.read(), "image/" + ("png" if name.endswith("png") else "webp" if name.endswith("webp") else "jpeg"))
            if p == "/api/journeys":
                return self._send(200, journey.Journeys.listing())
            if p.startswith("/api/journeys/"):
                parts = p.split("/")                       # /api/journeys/<id>[/photo/<name>]
                jid = parts[3]
                if not re.fullmatch(r"[0-9-]+|no-journey", jid):
                    raise FileNotFoundError(jid)
                if len(parts) == 6 and parts[4] == "photo":
                    name = os.path.basename(parts[5])
                    with open(os.path.join(paths.data("journeys", jid, "photos"), name), "rb") as f:
                        return self._send(200, f.read(), "image/jpeg")
                j = journey.Journeys.load(jid)
                return self._send(200, {k: v for k, v in j.items() if k != "gps_last"} | {"summary": journey.summary(j)})
            if p == "/api/logs/app":
                return self._send(200, tail(os.path.join(paths.logs(), "app.log"), 400).encode(), "text/plain; charset=utf-8")
            if p == "/api/logs/bundle":
                return self._send(200, bundle(), "application/zip",
                                  {"Content-Disposition": f'attachment; filename="gsx25r-diag-logs-{time.strftime("%Y%m%d-%H%M%S")}.zip"'})
        except FileNotFoundError:
            return self._send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            log.exception("GET %s failed", p)
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def stream(self):
        """Server-sent events: ~10 frames/s of live values. Drives the needles."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                self.wfile.write(b"data: " + json.dumps(STATE.live_frame() | {"nav": NAV.frame(), "group": GROUP.frame()}, default=str).encode() + b"\n\n")
                self.wfile.flush()
                time.sleep(0.25 if STATE.power_saver else 0.1)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    MAP_TYPES = {"js": "text/javascript", "css": "text/css", "json": "application/json", "pbf": "application/x-protobuf", "png": "image/png"}

    def _static_map(self, name):
        """Serve a bundled map file from assets/map/ (MapLibre, PMTiles reader, style code, fonts, icons).
        Only plain names inside that folder are allowed. These never change between versions, so they may be cached."""
        parts = unquote(name).split("/")
        if len(parts) == 3 and parts[0] == "fonts" and "," in parts[1]:   # a font fallback list: use the first one we have
            parts[1] = parts[1].split(",")[0].strip()
        name = "/".join(parts)
        if not name or any(x in ("", ".", "..") or not re.fullmatch(r"[A-Za-z0-9 _@.,-]+", x) for x in parts):
            return self._send(404, {"error": "not found"})
        fp = os.path.join(HERE, "assets", "map", *parts)
        ext = name.rsplit(".", 1)[-1]
        if not os.path.isfile(fp) or ext not in self.MAP_TYPES:
            return self._send(404, {"error": "not found"})
        with open(fp, "rb") as f:
            return self._send(200, f.read(), self.MAP_TYPES[ext])

    def _send_map_file(self, name):
        """Serve a downloaded .pmtiles map with HTTP Range support (the map viewer reads small pieces of it)."""
        if not re.fullmatch(r"[a-z0-9-]+\.pmtiles", name):
            return self._send(404, {"error": "not found"})
        fp = os.path.join(mapdl.maps_dir(), name)
        if not os.path.isfile(fp):
            return self._send(404, {"error": "map not downloaded"})
        size = os.path.getsize(fp)
        rng = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        a, b = (int(rng.group(1)), int(rng.group(2) or size - 1)) if rng else (0, size - 1)
        b = min(b, size - 1)
        if a > b:
            return self._send(416, {"error": "bad range"}, extra={"Content-Range": f"bytes */{size}"})
        with open(fp, "rb") as f:
            f.seek(a)
            data = f.read(b - a + 1)
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        if rng:
            self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        """Routes that change something (all take a JSON body):

          /api/lab/mark, /api/lab/clear            Byte Lab marks
          /api/trip/reset, /api/trip/end           Trip A/B reset, end the current trip
          /api/eco/reset                           forget the mileage coach's learning
          /api/ask                                 voice question to Claude (assistant.py)
          /api/doctor/run                          start the Connection Doctor
          /api/fuel/fill                           log a fill-up (calibrates the fuel estimate)
          /api/journey/start|end|update|gps|photo  journeys, GPS points, pump photos
          /api/journey/stop/edit|delete            edit journey stops
          /api/fan/observed                        'I heard the fan switch' button
          /api/bike/photo                          upload your own bike photo
          /api/settings                            change settings listed in SETTABLE only
          /api/sim                                 Test ride buttons (key, start, throttle,
          gears...)
          /api/power                               battery saver on/off (slower bike reads)
          /api/bike/model                          GSX25R / KTM 390 Duke / other + custom name
          /api/odo                                 enter the real odometer reading once
          /api/service/done|add|remove             service reminders
          /api/init_method/reset                   forget the remembered ECU wake-up method
          /api/gps                                 a GPS fix (phone or browser) for map, navigation, journeys
          /api/nav/plan|start|stop|via             routes: preview, start guidance, end, add a stop on the way
          /api/map/plan|start|cancel|delete        offline map: check size, download, cancel, delete
          /api/cams/report|delete                  save a speed camera here / remove one
          /api/group/config|profile|create|join|leave|send|sos|regroup|role|battery   group riding (group.py)
          /api/ui                                  save page choices at once {set: {key: value}, del: [key]} (uistate.py)

        Nothing here ever writes to the bike's ECU: the bike side is read-only (see sds.ALLOWED).
        """
        p = self.path.split("?")[0]
        st = STATE.st
        try:
            b = self._body()
            if p == "/api/lab/mark":
                m = STATE.lab.mark(str(b["label"]).strip().lower(), b["value"])
                return self._send(200, {"ok": True, "t": m["t"]})
            if p == "/api/lab/clear":
                STATE.lab.clear(b.get("label"))
                return self._send(200, {"ok": True})
            if p == "/api/trip/reset":
                which = b.get("which")
                if which not in ("a", "b"):
                    return self._send(400, {"error": "which must be a or b"})
                ride.reset_trip(st, which)
                return self._send(200, {"ok": True, "meters": ride.trip_meters(st)})
            if p == "/api/eco/reset":
                STATE.eco.reset()
                return self._send(200, {"ok": True})
            if p == "/api/ask":
                q = str(b.get("q") or "").strip()[:300]
                if not q:
                    return self._send(400, {"error": "empty question"})
                try:
                    return self._send(200, assistant.ask(st, q, b.get("context"), b.get("city")))
                except RuntimeError as e:
                    return self._send(200, {"answer": str(e), "sources": [], "error": True})
            if p == "/api/trip/end":
                STATE.trip.end("ended by rider")
                return self._send(200, {"ok": True})
            if p == "/api/doctor/run":
                READER.request_doctor()
                return self._send(200, {"ok": True})
            if p == "/api/fuel/fill":
                return self._send(200, fuel_stop(b))
            if p == "/api/journey/start":
                j = STATE.journeys.start(b.get("name", "").strip(), num(b.get("start_odo")), bool(b.get("full_at_start")))
                STATE.event(f"Journey started: {j['name']}")
                return self._send(200, {"ok": True, "id": j["id"]})
            if p == "/api/journey/end":
                j = STATE.journeys.end(num(b.get("manual_km")), num(b.get("end_odo")))
                sm = journey.summary(j)
                STATE.event(f"Journey ended: {j['name']}, {sm['km']} km" + (f", {sm['kmpl']} km/L" if sm["kmpl"] else ""))
                return self._send(200, {"ok": True, "id": j["id"], "summary": sm})
            if p == "/api/journey/update":
                j = STATE.journeys.update(b["id"], **{k: (num(v) if k in ("manual_km", "start_odo", "end_odo") else v) for k, v in b.items() if k != "id"})
                return self._send(200, {"ok": True})
            if p == "/api/ui":                               # save page choices at once (cluster, theme, tab...): uistate.py
                return self._send(200, {"ok": True, "n": uistate.update(b.get("set"), b.get("del"))})
            if p.startswith("/api/group/"):                  # group riding (group.py)
                act = p[len("/api/group/"):]
                if act == "config":
                    return self._send(200, GROUP.set_config(str(b.get("text", ""))))
                if act == "profile":
                    return self._send(200, GROUP.set_profile(b.get("name"), b.get("bike"), b.get("color"), b.get("sharing"), b.get("gap_km")))
                if act == "create":
                    return self._send(200, GROUP.create(b.get("name", "")))
                if act == "join":
                    return self._send(200, GROUP.join(b.get("code", "")))
                if act == "leave":
                    return self._send(200, GROUP.leave())
                if act == "send":
                    return self._send(200, GROUP.send(b.get("text", ""), bool(b.get("quick"))))
                if act == "sos":
                    return self._send(200, GROUP.sos(bool(b.get("on", True))))
                if act == "regroup":
                    if b.get("clear"):
                        return self._send(200, GROUP.clear_regroup())
                    return self._send(200, GROUP.set_regroup(num(b.get("lat")), num(b.get("lon")), b.get("name", "")))
                if act == "role":
                    return self._send(200, GROUP.set_role(str(b.get("uid", "")), b.get("role")))
                if act == "battery":
                    GROUP.set_battery(num(b.get("pct")))
                    return self._send(200, {"ok": True})
            if p == "/api/gps":                              # a GPS fix from the phone (RideService) or the browser
                lat, lon = float(b["lat"]), float(b["lon"])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError("bad position")
                NAV.fix(lat, lon, num(b.get("acc")), num(b.get("speed")), num(b.get("heading")), "gps")
                jr = None
                if STATE.journeys.cur:                            # a journey is running: count its km too
                    sp = STATE.live.get("speed", {})
                    jr = STATE.journeys.gps_point(lat, lon, num(b.get("acc")), num(b.get("t")), num(b.get("speed")), sp.get("value") if sp.get("plausible") else None)
                return self._send(200, {"ok": True, "journey": jr})
            if p == "/api/nav/plan":
                d = b.get("dest") or {}
                dest = {"name": str(d.get("name") or "Destination")[:80], "lat": float(d["lat"]), "lon": float(d["lon"])}
                st0 = b.get("start") or {}                        # last known place from the page, used only if there's no GPS fix
                return self._send(200, NAV.plan(dest, start=(float(st0["lat"]), float(st0["lon"])) if st0.get("lat") is not None else None))
            if p == "/api/nav/start":
                return self._send(200, NAV.start())
            if p == "/api/nav/stop":
                NAV.stop()
                return self._send(200, {"ok": True})
            if p == "/api/nav/via":
                d = b.get("place") or {}
                return self._send(200, NAV.add_stop({"name": str(d.get("name") or "Stop")[:80], "lat": float(d["lat"]), "lon": float(d["lon"])}))
            if p == "/api/cams/report":                     # "speed camera here" (button or voice)
                return self._send(200, NAV.report_camera(num(b.get("lat")), num(b.get("lon")), num(b.get("heading")),
                                                         int(b["limit"]) if str(b.get("limit") or "").isdigit() else None))
            if p == "/api/cams/delete":
                NAV.cams.remove(str(b.get("id", "")))
                return self._send(200, {"ok": True})
            if p == "/api/map/plan":
                mapdl.JOB.start_plan(str(b.get("region", "south-india")), int(b.get("maxzoom", 14)))
                return self._send(200, mapdl.JOB.status())
            if p == "/api/map/start":
                mapdl.JOB.start_download()
                return self._send(200, mapdl.JOB.status())
            if p == "/api/map/cancel":
                mapdl.JOB.cancel()
                return self._send(200, mapdl.JOB.status())
            if p == "/api/map/delete":
                mapdl.delete(str(b.get("region", "")))
                return self._send(200, mapdl.JOB.status())
            if p == "/api/journey/gps":
                sp = STATE.live.get("speed", {})
                ecu = sp.get("value") if sp.get("plausible") else None
                return self._send(200, STATE.journeys.gps_point(float(b["lat"]), float(b["lon"]), num(b.get("acc")), num(b.get("t")),
                                                                num(b.get("speed")), ecu))
            if p == "/api/fan/observed":
                e = STATE.live.get("eot", {})
                if not e.get("plausible"):
                    raise ValueError("no engine temperature right now")
                upd = STATE.fan.observe(b["state"], e["value"])
                STATE.event(f"Fan {b['state'].upper()} observed at {e['value']:.0f} °C. Thresholds now ON {STATE.st['fan_on_c']} / OFF {STATE.st['fan_off_c']} °C")
                return self._send(200, {"ok": True, **upd})
            if p == "/api/bike/photo":
                if b.get("remove"):
                    STATE.st.set(bike_photo=None, bike_photo_custom=False)
                    return self._send(200, {"ok": True})
                m = re.match(r"data:image/(jpeg|png|webp);base64,(.+)", b.get("image", ""), re.S)
                if not m:
                    raise ValueError("expected a JPEG/PNG/WebP image")
                data = base64.b64decode(m.group(2))
                if len(data) > 8_000_000:
                    raise ValueError("photo too large (max 8 MB)")
                name = f"bike-photo.{'jpg' if m.group(1) == 'jpeg' else m.group(1)}"
                with open(os.path.join(paths.data(), name), "wb") as f:
                    f.write(data)
                STATE.st.set(bike_photo=name, bike_photo_custom=True)
                return self._send(200, {"ok": True})
            if p == "/api/journey/photo":
                return self._send(200, photo(b))
            if p == "/api/journey/stop/edit":
                STATE.journeys.edit_stop(b["journey"], b["id"], **{k: v for k, v in b.items() if k not in ("journey", "id")})
                return self._send(200, {"ok": True})
            if p == "/api/journey/stop/delete":
                STATE.journeys.delete_stop(b["journey"], b["id"])
                return self._send(200, {"ok": True})
            if p == "/api/settings":
                upd = {k: SETTABLE[k](v) for k, v in b.items() if k in SETTABLE and v not in (None, "")}
                st.set(**upd)
                return self._send(200, {"ok": True, "updated": upd})
            if p == "/api/sim":
                if not emulator.SIM:
                    return self._send(400, {"error": "test ride is only in demo mode"})
                op = b.get("op")
                if op in ("low_fuel", "fill_up"):
                    sim_fuel(STATE.st, STATE.bike, low=op == "low_fuel")
                    return self._send(200, emulator.SIM.state() | {"available": True})
                return self._send(200, emulator.SIM.control(op, b.get("value")) | {"available": True})
            if p == "/api/power":
                STATE.power_saver = bool(b.get("saver"))
                STATE.event("Battery saver " + ("on" if STATE.power_saver else "off"), "info")
                return self._send(200, {"ok": True, "saver": STATE.power_saver})
            if p == "/api/bike/model":
                model = b.get("model")
                if model not in BIKE_MODELS:
                    raise ValueError("unknown bike model")
                STATE.st.set(bike_model=model, bike_model_name=str(b.get("name") or "")[:40])
                return self._send(200, {"ok": True})
            if p == "/api/odo":
                st.set(odo_base=float(b["odo"]), odo_base_app_km=st["total_km"])
                return self._send(200, {"ok": True, "odo": st.odo()})
            if p == "/api/service/done":
                rs = st["reminders"]
                odo = float(b["odo"]) if b.get("odo") not in (None, "") else st.odo()
                if odo is None:
                    raise ValueError("set the odometer first")
                for r in rs:
                    if r["id"] == b["id"]:
                        r["last_done_odo"] = odo
                        r["last_done_t"] = time.time()
                st.set(reminders=rs)
                return self._send(200, {"ok": True})
            if p == "/api/service/add":
                rs = st["reminders"]
                rid = "".join(ch for ch in b["name"].lower() if ch.isalnum())[:20] or f"r{len(rs)}"
                rs.append({"id": rid, "name": b["name"], "every_km": float(b["every_km"]), "last_done_odo": None, "nag": "ride"})
                st.set(reminders=rs)
                return self._send(200, {"ok": True})
            if p == "/api/service/remove":
                st.set(reminders=[r for r in st["reminders"] if r["id"] != b["id"]])
                return self._send(200, {"ok": True})
            if p == "/api/init_method/reset":
                st.set(init_method=None)
                return self._send(200, {"ok": True})
        except Exception as e:
            log.warning("POST %s failed: %s", p, e)
            return self._send(400, {"error": str(e)})
        self._send(404, {"error": "not found"})


def num(v):
    """Form value -> float, or None for empty input."""
    if v in (None, ""):
        return None
    return float(v)


def fuel_stop(b):
    """One fill-up, from the Mileage tab or a Journey fuel stop: calibrates the fuel estimate,
    updates the current petrol price, and (if a journey is running) adds it to the journey."""
    litres = num(b.get("litres"))
    price, amount = num(b.get("price_per_l")), num(b.get("amount"))
    if litres is None and amount and price:
        litres = round(amount / price, 3)
    if not litres:
        raise ValueError("litres (or amount + price) is required")
    full = bool(b.get("full", True))
    rec = metrics.record_fill(STATE.st, litres, full, price, b.get("place") or None)
    stop = STATE.journeys.add_stop({"place": b.get("place") or "", "price_per_l": price, "litres": litres,
                                    "amount": amount if amount is not None else (round(litres * price, 2) if price else None),
                                    "full": full, "odo": num(b.get("odo")), "note": b.get("note") or "",
                                    "photo": b.get("photo"), "extracted": b.get("extracted")})
    STATE.event(f"Fill-up: {litres} L" + (f" at ₹{price}/L" if price else "") + (f" ({b.get('place')})" if b.get("place") else "")
                + (f", real mileage {rec['kmpl']} km/L" if rec.get("kmpl") else ""))
    return rec | {"journey_stop": stop}


def photo(b):
    """Save a pump photo and, if an API key is set, read the numbers off it."""
    m = re.match(r"data:(image/(?:jpeg|png|webp));base64,(.+)", b.get("image", ""), re.S)
    if not m:
        raise ValueError("expected a JPEG/PNG/WebP image")
    data = base64.b64decode(m.group(2))
    if len(data) > 8_000_000:
        raise ValueError("photo too large (max 8 MB)")
    jid, name = STATE.journeys.save_photo(data, {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[m.group(1)])
    out = {"journey": jid, "photo": name, "ai": vision.available(STATE.st)}
    if out["ai"]:
        try:
            out["extracted"] = vision.extract(STATE.st, data, m.group(1))
        except Exception as e:
            log.warning("photo reading failed: %s", e)
            out["error"] = str(e)
    return out


def tail(path, n):
    """Last n lines of a text file, or a placeholder if it doesn't exist yet."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except FileNotFoundError:
        return "(no log yet)"


def bundle():
    """Zip of everything needed to troubleshoot: app log, traffic, doctor reports, settings, latest ride."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        pick = (glob.glob(os.path.join(paths.logs(), "app.log*"))
                + sorted(glob.glob(os.path.join(paths.logs("traffic"), "*.log")))[-2:]
                + sorted(glob.glob(os.path.join(paths.logs("doctor"), "*")))[-10:]
                + sorted(glob.glob(os.path.join(paths.logs("rides"), "*.csv")))[-1:])
        for f in pick:
            z.write(f, os.path.relpath(f, paths.ROOT) if f.startswith(paths.ROOT) else os.path.basename(f))
        z.writestr("settings.json", json.dumps(STATE.st.public(), indent=1))     # API key never included
        z.writestr("state.json", json.dumps(STATE.snapshot(), default=str, indent=1))
    return buf.getvalue()


BIKE_MODELS = ("gsx25r", "duke390", "other")          # what the dashboard shows (name + photo); the ECU profile stays the same


def sim_fuel(st, bike, low):
    """Test ride only: pretend a full tank was filled (fill_up), or that it was filled long enough ago that ~1.8 L are
    left (low_fuel), so the fuel gauge, range and reserve warning can be tried on the phone."""
    tank_l = float(st.v.get("tank_l") or bike.get("tank_l") or 12)
    burnt = 0.0 if not low else tank_l - 1.8
    fills = [f for f in (st["fills"] or []) if not f.get("demo")]
    fills.append({"t": time.time(), "litres": tank_l, "full": True, "demo": True,
                  "raw_l": st["total_fuel_raw_l"] - burnt / st["fuel_factor"], "km_total": st["total_km"] - burnt * 38})
    st.set(fills=fills)


def main():
    """Parse the command line, load the bike profile, start the reader thread (real adapter, emulator
    or replay) and serve the dashboard until Ctrl+C.

    On Android, gsx_boot.run() calls this with --emulator --manual (Test ride) or with the Bluetooth
    bridge port.
    """
    global STATE, READER, NAV, GROUP
    ap = argparse.ArgumentParser(description="Gixxer SF250 SDS diagnostics")
    ap.add_argument("--port", help="COM5, or socket://host:port")
    ap.add_argument("--emulator", action="store_true", help="use the built-in fake ECU")
    ap.add_argument("--scenario", default="ok", choices=emulator.SCENARIOS, help="emulator behaviour")
    ap.add_argument("--fault", action="store_true", help="emulator stores trouble codes")
    ap.add_argument("--cold", action="store_true", help="emulator begins with a cold start")
    ap.add_argument("--manual", action="store_true", help="with --emulator: you ride the fake bike from the Test ride buttons")
    ap.add_argument("--replay", help="play back a ride CSV from logs/rides")
    ap.add_argument("--doctor", action="store_true", help="run the Connection Doctor once and exit")
    ap.add_argument("--bike", default="gixxer_sf250_bs4", choices=decode.list_bikes())
    ap.add_argument("--http", type=int, default=8250)
    ap.add_argument("--lan", action="store_true", help="also serve on your Wi-Fi/hotspot so a phone can open the dashboard")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    logsetup.setup(a.verbose)
    if not (a.port or a.emulator or a.replay):
        ap.error("give --port COMx (real bike), --emulator, or --replay FILE")

    port = a.port
    if a.emulator:
        if a.manual:
            emulator.manual_bike()
            os.environ.setdefault("GSX_RETRY_S", "1")
        port = f"socket://127.0.0.1:{emulator.start_background(35000, scenario=a.scenario, fault=a.fault, cold=a.cold, manual=a.manual)}"
    bike = decode.load_bike(a.bike)
    log.info("GSX25R-diag starting: bike=%s adapter=%s replay=%s", a.bike, port, a.replay)

    if a.doctor:
        rep = doctor.Doctor(port, bike).run()
        print("\n" + doctor.to_text(rep))
        return

    STATE = State(bike, mode="replay" if a.replay else "emulator" if a.emulator else "live")
    # in the test ride the key starts OFF, so a failed first wake-up is normal: no automatic Connection Doctor
    READER = ReplayReader(STATE, a.replay) if a.replay else Reader(STATE, port, auto_doctor=not a.manual)
    if a.manual and not (STATE.st["fills"] or []):
        sim_fuel(STATE.st, bike, low=False)              # test ride starts with a full tank
    READER.start()

    def road_speed():
        """Bike speed (km/h) for navigation timing and the Test ride simulation."""
        sp = STATE.live.get("speed", {})
        return sp.get("value") if sp.get("plausible") else None
    NAV = nav.Nav(speed_fn=road_speed, sim_allowed=bool(a.emulator), resume_file=os.path.join(paths.data(), "nav-active.json"))
    GROUP = group.Group(pos_fn=lambda: NAV.pos)
    srv = ThreadingHTTPServer(("0.0.0.0" if a.lan else "127.0.0.1", a.http), Handler)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{a.http}"
    if a.lan:
        import socket as _s
        try:
            k = _s.socket(_s.AF_INET, _s.SOCK_DGRAM); k.connect(("8.8.8.8", 80)); ip = k.getsockname()[0]; k.close()
        except OSError:
            ip = "<this-laptop-ip>"
        print(f"Phone on the same Wi-Fi/hotspot: http://{ip}:{a.http}   (no password: use only on your own network)")
    print(f"\nGSX25R-diag  bike={a.bike}  source={a.replay or port}\nDashboard: {url}   Logs: {paths.LOGS}   (Ctrl+C to stop)\n")
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        READER.stop()
        STATE.trip.end("app closed")
        STATE.eco.save()
        STATE.st.save(force=True)
        srv.server_close()
        log.info("stopped")


if __name__ == "__main__":
    main()

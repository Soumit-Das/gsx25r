"""
group.py - group riding: live rider locations, messages, SOS, regroup point, rider-gap and stopped-rider alerts.

HOW IT TALKS TO THE INTERNET
  Your own free Firebase project (Spark plan, Rs 0). Plain HTTPS (REST), no Firebase SDK:
    sign in   -> identitytoolkit.googleapis.com  accounts:signUp (anonymous: no phone number, no email)
    refresh   -> securetoken.googleapis.com      a fresh 1-hour token, from the saved refresh token
    data      -> <project>-default-rtdb.<region>.firebasedatabase.app   (Realtime Database REST)
  Settings come from the project's google-services.json (bundled in the APK, or pasted in the Group tab), saved as
  data/firebase.json. The sign-in (refresh token) is kept in data/group.json; neither file ever leaves the phone
  except to Firebase itself, and neither goes into a log bundle.

DATA (one small tree per group; the 6-letter code is the group's key)
  groups/<code>/meta            {name, created, by, regroup: {lat, lon, name, by, t} | null, roles: {uid: "leader"|"sweep"}}
  groups/<code>/members/<uid>   {name, bike, color, joined}               - each rider writes only their own
  groups/<code>/live/<uid>      {lat, lon, spd (m/s), hd, t (ms), bat}   - every ~5 s while sharing
  groups/<code>/msgs/<pushid>   {uid, name, kind: quick|text|sos|sos_off|regroup, text, lat, lon, t}
  Security rules (FIREBASE_RULES below; paste them in the Firebase console): signed-in members only; you can only
  write your own member/live entry; messages are add-only and must carry your own uid.

COST: a group of 6 polling every 4 s moves about 1 MB per rider per hour - far inside the free 10 GB/month.

ALERTS (spoken, once each, and shown in the Group tab)
  * rider gap: the leader (or anyone, if no leader is set) hears when a rider falls more than `gap_km` behind,
    straight-line distance;
  * stopped rider: a rider who was moving has been still for 3 minutes while you are still riding;
  * SOS: a rider held the SOS button -> alarm, voice, pin on the map, distance; cleared by them or after 30 min;
  * regroup point set or moved; quick messages and texts are read out ("Rahul: fuel stop").
"""
import json, logging, math, os, random, ssl, threading, time, urllib.error, urllib.parse, urllib.request

import paths

log = logging.getLogger("gsx.group")

AUTH_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signUp?key="
TOKEN_URL = "https://securetoken.googleapis.com/v1/token?key="
CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"      # no 0/O, 1/I/L: easy to read out over the phone
COLORS = ["#ef4444", "#f59e0b", "#22c55e", "#06b6d4", "#3b82f6", "#a855f7", "#ec4899", "#84cc16"]
QUICK = ["Fuel stop", "Need a break", "Regroup", "Police ahead", "Pothole ahead", "Slow down", "All OK", "Wait for me"]
POLL_S, SHARE_S, STALE_S, SOS_KEEP_S = 4, 5, 90, 30 * 60

FIREBASE_RULES = {"rules": {"groups": {"$code": {
    ".read": "auth != null && data.child('members').child(auth.uid).exists()",
    "meta": {".write": "auth != null && (!data.exists() || root.child('groups').child($code).child('members').child(auth.uid).exists())"},
    "members": {"$uid": {".write": "auth != null && auth.uid == $uid"}},
    "live": {"$uid": {".write": "auth != null && auth.uid == $uid && root.child('groups').child($code).child('members').child(auth.uid).exists()"}},
    "msgs": {"$id": {
        ".write": "auth != null && !data.exists() && root.child('groups').child($code).child('members').child(auth.uid).exists()",
        ".validate": "newData.child('uid').val() == auth.uid && newData.child('text').isString() && newData.child('text').val().length <= 200"}}}}}}


def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:                                              # noqa: BLE001
        return ssl.create_default_context()


def hav(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371000 * math.asin(min(1, math.sqrt(h)))


def parse_google_services(text):
    """google-services.json (or our own saved firebase.json) -> {apiKey, dbUrl, projectId}. Raises ValueError."""
    try:
        j = json.loads(text)
    except ValueError as e:
        raise ValueError("that is not a JSON file") from e
    if "apiKey" in j and "dbUrl" in j:                                  # already in our format
        cfg = {k: j[k] for k in ("apiKey", "dbUrl", "projectId") if k in j}
    else:
        pi = j.get("project_info") or {}
        keys = [k.get("current_key") for c in j.get("client", []) for k in c.get("api_key", []) if k.get("current_key")]
        if not keys:
            raise ValueError("no API key in the file - is it the google-services.json from your Firebase project?")
        cfg = {"apiKey": keys[0], "dbUrl": pi.get("firebase_url") or "", "projectId": pi.get("project_id", "")}
    if not cfg.get("dbUrl"):
        raise ValueError("no Realtime Database URL in the file: create the Realtime Database first, then download "
                         "google-services.json again (or paste the database URL)")
    if not (cfg["dbUrl"].startswith("https://") or cfg["dbUrl"].startswith("http://127.0.0.1")):
        raise ValueError("the database URL must start with https://")
    cfg["dbUrl"] = cfg["dbUrl"].rstrip("/")
    if cfg["dbUrl"].startswith("http://127.0.0.1"):                    # local test server: it also does the sign-in
        cfg["emulator"] = cfg["dbUrl"]
    return cfg


class Firebase:
    """Anonymous sign-in + Realtime Database REST calls. `emulator` (tests) replaces both Google endpoints."""

    def __init__(self, cfg, state_file):
        self.cfg, self.state_file = cfg, state_file
        self.uid = self.refresh = self.token = None
        self.exp = 0
        try:
            with open(state_file) as f:
                s = json.load(f)
            if s.get("apiKey") == cfg["apiKey"]:                       # a different project means a new sign-in
                self.uid, self.refresh = s.get("uid"), s.get("refresh")
        except (OSError, ValueError):
            pass

    def _http(self, method, url, body=None, form=False, timeout=15):
        data = None
        headers = {"User-Agent": "GSX25R-app"}
        if body is not None:
            data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=None if url.startswith("http://") else _ctx()) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            msg = ""
            try:
                msg = json.loads(e.read()).get("error", "")
                msg = msg.get("message", "") if isinstance(msg, dict) else msg
            except Exception:                                        # noqa: BLE001
                pass
            if e.code in (401, 403) and "/accounts:" not in url and "token?" not in url:
                raise PermissionError(msg or "permission denied (check the database rules)") from e
            raise IOError(f"Firebase said {e.code} {msg}".strip()) from e
        except (OSError, ValueError) as e:
            raise IOError("no internet connection") from e

    def _auth_base(self):
        emu = self.cfg.get("emulator")
        return (emu + "/signUp?key=" if emu else AUTH_URL), (emu + "/token?key=" if emu else TOKEN_URL)

    def ensure_token(self):
        """A valid ID token: sign up once (anonymous), then refresh hourly."""
        if self.token and time.time() < self.exp - 120:
            return self.token
        signup, refresh = self._auth_base()
        if self.refresh:
            try:
                r = self._http("POST", refresh + self.cfg["apiKey"], {"grant_type": "refresh_token", "refresh_token": self.refresh}, form=True)
                self.token, self.refresh, self.uid = r["id_token"], r["refresh_token"], r["user_id"]
                self.exp = time.time() + int(r.get("expires_in", 3600))
                self._save()
                return self.token
            except IOError as e:
                if "no internet" in str(e):
                    raise
                log.warning("group: refresh failed (%s), signing in again", e)
        r = self._http("POST", signup + self.cfg["apiKey"], {"returnSecureToken": True})
        self.token, self.refresh, self.uid = r["idToken"], r["refreshToken"], r["localId"]
        self.exp = time.time() + int(r.get("expiresIn", 3600))
        self._save()
        return self.token

    def _save(self):
        tmp = self.state_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"apiKey": self.cfg["apiKey"], "uid": self.uid, "refresh": self.refresh}, f)
        os.replace(tmp, self.state_file)

    def db(self, method, path, body=None, query=None):
        q = {"auth": self.ensure_token()} | (query or {})
        return self._http(method, f"{self.cfg['dbUrl']}/{path}.json?" + urllib.parse.urlencode(q), body)


class Group:
    """One group at a time. Background thread: share my position, poll the group, raise alerts."""

    def __init__(self, pos_fn, data_dir=None, start_thread=True):
        self.pos_fn = pos_fn                       # -> {"lat", "lon", "speed", "heading", "t"} or None (nav.Nav.pos)
        self.dir = data_dir or paths.data()
        self.lock = threading.RLock()
        self.cfg = self.fb = None
        self.prefs = {"name": "", "bike": "", "color": "", "sharing": True, "gap_km": 2.0, "code": None}
        self.meta, self.members, self.live, self.msgs = {}, {}, {}, []
        self.last_key, self.status, self.error = None, "", ""
        self.says, self.say_n = [], 0             # recent spoken alerts [{id, text, urgent, alarm, t}] (page speaks new ids)
        self.alerted, self.moving_since, self.still_since = {}, {}, {}
        self.bat = None
        self.t_poll = self.t_share = 0
        self._load()
        if start_thread:
            threading.Thread(target=self._loop, daemon=True, name="group").start()

    # ------------------------------------------------ settings
    def _file(self, name):
        return os.path.join(self.dir, name)

    def _load(self):
        try:
            with open(self._file("firebase.json")) as f:
                self.cfg = parse_google_services(f.read())
        except (OSError, ValueError):
            self.cfg = None
        bundled = os.environ.get("GSX_FIREBASE")                    # set by gsx_boot.py when the APK has google-services.json
        if not self.cfg and bundled and os.path.exists(bundled):
            try:
                with open(bundled) as f:
                    self.cfg = parse_google_services(f.read())
            except (OSError, ValueError) as e:
                log.warning("group: bundled Firebase settings unusable: %s", e)
        try:
            with open(self._file("group_prefs.json")) as f:
                self.prefs.update(json.load(f))
        except (OSError, ValueError):
            pass
        if self.cfg:
            self.fb = Firebase(self.cfg, self._file("group.json"))

    def _save_prefs(self):
        tmp = self._file("group_prefs.json.tmp")
        with open(tmp, "w") as f:
            json.dump(self.prefs, f)
        os.replace(tmp, self._file("group_prefs.json"))

    def set_config(self, text):
        """Save Firebase settings pasted/picked in the Group tab (google-services.json content)."""
        cfg = parse_google_services(text)
        with open(self._file("firebase.json"), "w") as f:
            json.dump(cfg, f)
        with self.lock:
            self.cfg, self.fb = cfg, Firebase(cfg, self._file("group.json"))
        return {"ok": True, "project": cfg.get("projectId", "")}

    def set_profile(self, name=None, bike=None, color=None, sharing=None, gap_km=None):
        with self.lock:
            if name is not None:
                self.prefs["name"] = str(name).strip()[:24]
            if bike is not None:
                self.prefs["bike"] = str(bike).strip()[:24]
            if color in COLORS:
                self.prefs["color"] = color
            if sharing is not None:
                self.prefs["sharing"] = bool(sharing)
            if gap_km is not None:
                self.prefs["gap_km"] = max(0.5, min(20.0, float(gap_km)))
            self._save_prefs()
            code = self.prefs["code"]
        if code and self.fb and (name is not None or bike is not None or color is not None):
            self._put_member(code)
        if code and self.fb and sharing is False:
            try:
                self.fb.db("DELETE", f"groups/{code}/live/{self.fb.uid}")   # stop sharing = vanish from the others' maps
            except (IOError, PermissionError):
                pass
        return self.state()

    def set_battery(self, pct):
        self.bat = int(pct) if pct is not None and 0 <= int(pct) <= 100 else None

    # ------------------------------------------------ joining
    def _need(self):
        if not self.fb:
            raise ValueError("group riding isn't set up yet (Firebase settings missing)")
        if not self.prefs["name"]:
            raise ValueError("enter your name first")

    def _member(self):
        return {"name": self.prefs["name"], "bike": self.prefs["bike"], "color": self.prefs["color"] or random.choice(COLORS),
                "joined": int(time.time() * 1000)}

    def _put_member(self, code):
        try:
            self.fb.db("PUT", f"groups/{code}/members/{self.fb.uid}", self._member())
        except (IOError, PermissionError) as e:
            log.info("group: profile update failed: %s", e)

    def create(self, name):
        """New group with a fresh 6-letter code; you are its leader."""
        self._need()
        self.fb.ensure_token()
        for _ in range(5):
            code = "".join(random.choice(CODE_CHARS) for _ in range(6))
            self.fb.db("PUT", f"groups/{code}/members/{self.fb.uid}", self._member())
            meta = self.fb.db("GET", f"groups/{code}/meta")
            if meta:                                                  # code taken (very unlikely): try another
                self.fb.db("DELETE", f"groups/{code}/members/{self.fb.uid}")
                continue
            self.fb.db("PUT", f"groups/{code}/meta", {"name": str(name or "Ride").strip()[:40] or "Ride", "created": int(time.time() * 1000),
                                                      "by": self.fb.uid, "roles": {self.fb.uid: "leader"}})
            self._enter(code)
            return self.state()
        raise IOError("couldn't make a group code, try again")

    def join(self, code):
        """Join with a code a friend shared. Membership is written first (the rules only let members read)."""
        self._need()
        code = "".join(c for c in str(code).upper() if c.isalnum())
        if len(code) != 6:
            raise ValueError("the group code has 6 letters/numbers")
        self.fb.ensure_token()
        self.fb.db("PUT", f"groups/{code}/members/{self.fb.uid}", self._member())
        if not self.fb.db("GET", f"groups/{code}/meta"):
            self.fb.db("DELETE", f"groups/{code}/members/{self.fb.uid}")
            raise ValueError(f"no group with code {code}")
        self._enter(code)
        return self.state()

    def _enter(self, code):
        with self.lock:
            self.prefs["code"] = code
            self._save_prefs()
            self.meta, self.members, self.live, self.msgs, self.last_key = {}, {}, {}, [], None
            self.alerted, self.moving_since, self.still_since = {}, {}, {}
            self.t_poll = self.t_share = 0
        self._poll(first=True)

    def leave(self):
        with self.lock:
            code, self.prefs["code"] = self.prefs["code"], None
            self._save_prefs()
            self.meta, self.members, self.live, self.msgs = {}, {}, {}, []
        if code and self.fb:
            for p in (f"groups/{code}/live/{self.fb.uid}", f"groups/{code}/members/{self.fb.uid}"):
                try:
                    self.fb.db("DELETE", p)
                except (IOError, PermissionError):
                    pass
        return self.state()

    # ------------------------------------------------ actions
    def _post(self, kind, text, at=None):
        code = self.prefs["code"]
        if not code:
            raise ValueError("not in a group")
        p = at or self.pos_fn() or {}
        m = {"uid": self.fb.uid, "name": self.prefs["name"], "kind": kind, "text": str(text)[:200], "t": int(time.time() * 1000)}
        if p.get("lat") is not None:
            m["lat"], m["lon"] = round(p["lat"], 6), round(p["lon"], 6)
        self.fb.db("POST", f"groups/{code}/msgs", m)
        self.t_poll = 0                                               # show it right away
        return {"ok": True}

    def send(self, text, quick=False):
        text = str(text).strip()
        if not text:
            raise ValueError("empty message")
        return self._post("quick" if quick else "text", text)

    def sos(self, on=True):
        """SOS with your position (or cancel it). Everyone gets an alarm; works without a route."""
        return self._post("sos" if on else "sos_off", "SOS - need help" if on else "SOS cancelled - I'm OK")

    def set_regroup(self, lat=None, lon=None, name=""):
        """Regroup point (default: where you are now), or clear it with lat=None and clear=True."""
        code = self.prefs["code"]
        if not code:
            raise ValueError("not in a group")
        if lat is None:
            p = self.pos_fn()
            if not p:
                raise ValueError("waiting for your location (GPS)")
            lat, lon = p["lat"], p["lon"]
        rg = {"lat": round(float(lat), 6), "lon": round(float(lon), 6), "name": str(name or "Regroup point")[:60], "by": self.prefs["name"],
              "t": int(time.time() * 1000)}
        self.fb.db("PUT", f"groups/{code}/meta/regroup", rg)
        self._post("regroup", f"Regroup at {rg['name']}", at={"lat": rg["lat"], "lon": rg["lon"]})
        return self.state()

    def clear_regroup(self):
        code = self.prefs["code"]
        if code:
            self.fb.db("DELETE", f"groups/{code}/meta/regroup")
            self.t_poll = 0
        return self.state()

    def set_role(self, uid, role):
        code = self.prefs["code"]
        if role not in ("leader", "sweep", "rider"):
            raise ValueError("role must be leader, sweep or rider")
        roles = dict((self.meta or {}).get("roles") or {})
        if role in ("leader", "sweep"):                              # one leader, one sweep
            roles = {u: r for u, r in roles.items() if r != role}
            roles[uid] = role
        else:
            roles.pop(uid, None)
        self.fb.db("PUT", f"groups/{code}/meta/roles", roles)
        self.t_poll = 0
        return self.state()

    # ------------------------------------------------ background
    def _loop(self):
        while True:
            time.sleep(1)
            try:
                if not (self.fb and self.prefs["code"]):
                    continue
                now = time.time()
                if self.prefs["sharing"] and now - self.t_share >= SHARE_S:
                    self.t_share = now
                    self._share()
                if now - self.t_poll >= POLL_S:
                    self.t_poll = now
                    self._poll()
                self.error = ""
            except PermissionError as e:
                self.error = f"Firebase refused: {e}. Check the database rules (Group tab > Setup)."
            except IOError as e:
                self.error = str(e)
            except Exception as e:                                   # noqa: BLE001 - keep the loop alive
                log.exception("group loop")
                self.error = str(e)

    def _share(self):
        p = self.pos_fn()
        if not p or time.time() - p.get("t", 0) > 30:                 # no fresh fix: don't post an old place as live
            return
        live = {"lat": round(p["lat"], 6), "lon": round(p["lon"], 6), "spd": round(p.get("speed") or 0, 1),
                "hd": None if p.get("heading") is None else round(p["heading"]), "t": int(time.time() * 1000)}
        if self.bat is not None:
            live["bat"] = self.bat
        self.fb.db("PUT", f"groups/{self.prefs['code']}/live/{self.fb.uid}", live)

    def _poll(self, first=False):
        code = self.prefs["code"]
        meta = self.fb.db("GET", f"groups/{code}/meta") or {}
        members = self.fb.db("GET", f"groups/{code}/members") or {}
        live = self.fb.db("GET", f"groups/{code}/live") or {}
        q = {"orderBy": '"$key"'}
        if self.last_key:
            q["startAt"] = json.dumps(self.last_key)
        else:
            q["limitToLast"] = "40"
        new = self.fb.db("GET", f"groups/{code}/msgs", query=q) or {}
        with self.lock:
            if self.prefs["code"] != code:                             # left meanwhile
                return
            self.meta, self.members, self.live = meta, members, live
            fresh = [dict(v, id=k) for k, v in sorted(new.items()) if k != self.last_key]
            if fresh:
                self.last_key = fresh[-1]["id"]
                self.msgs = (self.msgs + fresh)[-80:]
            if not first:
                for m in fresh:
                    if m.get("uid") != self.fb.uid:
                        self._announce(m)
            self._alerts()

    def _announce(self, m):
        who, kind = m.get("name") or "A rider", m.get("kind")
        if kind == "sos":
            self._say(f"S O S from {who}. " + self._where(m), urgent=True, alarm=True)
        elif kind == "sos_off":
            self._say(f"{who} cancelled the S O S.")
        elif kind == "regroup":
            self._say(f"{who}: {m.get('text', 'regroup')}. " + self._where(m))
        else:
            self._say(f"{who}: {m.get('text', '')}")

    def _where(self, m):
        p = self.pos_fn()
        if m.get("lat") is None or not p:
            return ""
        d = hav((p["lat"], p["lon"]), (m["lat"], m["lon"]))
        return f"{d / 1000:.1f} kilometres away." if d >= 1000 else f"{int(round(d, -1))} metres away."

    def _say(self, text, urgent=False, alarm=False):
        self.say_n += 1
        self.says = (self.says + [{"id": self.say_n, "text": text, "urgent": urgent, "alarm": alarm, "t": time.time()}])[-6:]

    @property
    def say_q(self):
        """The newest spoken alert (tests)."""
        return self.says[-1] if self.says else None

    def _alerts(self):
        """Rider gap and stopped rider (caller holds the lock)."""
        me, now = self.pos_fn(), time.time()
        if not me:
            return
        uid = self.fb.uid
        roles = (self.meta.get("roles") or {})
        leader = next((u for u, r in roles.items() if r == "leader"), None)
        i_check_gap = leader is None or leader == uid
        my_speed = (me.get("speed") or 0) * 3.6
        for u, l in self.live.items():
            if u == uid or now - l.get("t", 0) / 1000 > STALE_S:
                continue
            name = (self.members.get(u) or {}).get("name") or "A rider"
            d = hav((me["lat"], me["lon"]), (l["lat"], l["lon"]))
            # gap
            if i_check_gap and d > self.prefs["gap_km"] * 1000:
                if now - self.alerted.get(("gap", u), 0) > 300:
                    self.alerted[("gap", u)] = now
                    self._say(f"{name} is {d / 1000:.1f} kilometres away from you.")
            # stopped: was moving, now still for 3 minutes, while I'm riding
            v = (l.get("spd") or 0) * 3.6
            if v > 15:
                self.still_since.pop(u, None)
                self.moving_since[u] = now
            elif v < 3 and u in self.moving_since:
                st = self.still_since.setdefault(u, now)
                if now - st > 180 and my_speed > 15 and now - self.alerted.get(("stop", u), 0) > 600:
                    self.alerted[("stop", u)] = now
                    self._say(f"{name} has stopped for 3 minutes, {d / 1000:.1f} kilometres away.")

    # ------------------------------------------------ for the page
    def state(self):
        """Everything the Group tab needs (also sent in every stream frame as f.group)."""
        with self.lock:
            me = self.pos_fn()
            uid = self.fb.uid if self.fb else None
            code = self.prefs["code"]
            now = time.time()
            roles = (self.meta or {}).get("roles") or {}
            riders = []
            for u, m in (self.members or {}).items():
                l = (self.live or {}).get(u) or {}
                age = now - l["t"] / 1000 if l.get("t") else None
                r = {"uid": u, "name": m.get("name") or "Rider", "bike": m.get("bike") or "", "color": m.get("color") or "#3b82f6",
                     "role": roles.get(u, "rider"), "me": u == uid, "age": None if age is None else round(age),
                     "stale": age is None or age > STALE_S, "bat": l.get("bat"),
                     "kmh": round((l.get("spd") or 0) * 3.6) if age is not None and age < STALE_S else None}
                if l.get("lat") is not None:
                    r["lat"], r["lon"], r["hd"] = l["lat"], l["lon"], l.get("hd")
                    if me and u != uid:
                        r["dist"] = round(hav((me["lat"], me["lon"]), (l["lat"], l["lon"])))
                riders.append(r)
            riders.sort(key=lambda r: (not r["me"], r["role"] != "leader", r["role"] != "sweep", r.get("dist", 9e9)))
            sos = {}
            for m in self.msgs:                                       # latest SOS state per rider
                if m.get("kind") == "sos" and now - m.get("t", 0) / 1000 < SOS_KEEP_S:
                    sos[m["uid"]] = m
                elif m.get("kind") == "sos_off":
                    sos.pop(m.get("uid"), None)
            sos_list = []
            for m in sos.values():
                s = {"uid": m["uid"], "name": m.get("name"), "lat": m.get("lat"), "lon": m.get("lon"), "t": m.get("t"), "me": m["uid"] == uid}
                if me and m.get("lat") is not None:
                    s["dist"] = round(hav((me["lat"], me["lon"]), (m["lat"], m["lon"])))
                sos_list.append(s)
            rg = (self.meta or {}).get("regroup")
            if rg and me:
                rg = dict(rg, dist=round(hav((me["lat"], me["lon"]), (rg["lat"], rg["lon"]))))
            return {"setup": bool(self.fb), "project": (self.cfg or {}).get("projectId", ""), "name": self.prefs["name"], "bike": self.prefs["bike"],
                    "color": self.prefs["color"], "sharing": self.prefs["sharing"], "gap_km": self.prefs["gap_km"], "colors": COLORS, "quick": QUICK,
                    "code": code, "group": (self.meta or {}).get("name"), "uid": uid, "riders": riders if code else [],
                    "msgs": [dict(m, me=m.get("uid") == uid) for m in self.msgs[-40:]] if code else [], "sos": sos_list, "regroup": rg,
                    "says": [x for x in self.says if now - x["t"] < 20], "error": self.error}

    def frame(self):
        """Small version for the live stream (map markers, banners, voice)."""
        s = self.state()
        if not s["code"]:
            return {"code": None, "setup": s["setup"]}
        return {"code": s["code"], "riders": [{k: r.get(k) for k in ("uid", "name", "color", "lat", "lon", "hd", "me", "stale", "dist", "role", "bat", "kmh")}
                                              for r in s["riders"]],
                "sos": s["sos"], "regroup": s["regroup"], "says": s["says"], "n_msgs": len(self.msgs),
                "last": s["msgs"][-1] if s["msgs"] else None, "error": s["error"]}

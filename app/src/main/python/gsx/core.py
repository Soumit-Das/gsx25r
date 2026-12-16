"""
Shared state, the polling thread that talks to the bike, replay, trips, and the Byte Lab.
Structure follows CAR-OBD-Dashboard-AI (State / CarReader / Trip / re_learn, MIT, Navyansh Kothari),
rewritten for Suzuki SDS over K-line.
"""
import csv, json, logging, math, os, threading, time
from collections import deque

import decode, doctor, logsetup, metrics, paths, ride
from journey import Journeys, summary as journey_summary
from thermal import ColdStart, Fan, Notices
from sds import SdsError, SdsSession
from transport import ElmLink, LinkError

log = logging.getLogger("reader")


class State:
    """Everything the app currently knows, shared between the reader thread and the web server.

    One instance lives for the whole run. The reader thread writes into it (update_block, event,
    add_raw) and the HTTP handlers read from it (snapshot, ride_view, journey_view). Always take
    self.lock before touching the shared dicts/deques.
    """
    def __init__(self, bike, mode="live"):
        """bike: the loaded bike profile (decode.load_bike). mode: 'live' (real adapter), 'emulator'
        (test ride) or 'replay' (CSV playback).

        Creates every helper that turns raw readings into features: settings, journeys, fan +
        cold-start notices, trip recorder, fuel/eco/brake/acceleration meters and the Byte Lab.
        """
        self.lock = threading.Lock()
        self.bike, self.mode = bike, mode
        self.power_saver = False          # battery saver: read the bike 4x a second instead of as fast as the K-line allows
        self.st = metrics.Settings(bike["id"])
        self.journeys = Journeys(self.st)
        self.notices = Notices()
        self.fan = Fan(self.st, self.notices)
        self.cold = ColdStart(self.st, self.notices)
        self.conn = {"status": "starting", "port": None, "error": None, "since": None, "reads": 0,
                     "failures": 0, "hz": 0.0, "attempts": 0, "diagnosis": None}
        self.adapter, self.ecu, self.dtcs, self.dtc_time = {}, {}, [], None
        self.live, self.block, self.block_time = {}, [], None
        self.history = {}
        self.bytes = {}
        self.raw = deque(maxlen=300)
        self.trip = Trip(self)
        self.lab = Lab(bike)
        self.fuel = metrics.FuelLive()
        self.accel = metrics.AccelTimers()
        self.charging = metrics.Charging()
        self.eco = ride.EcoCoach(bike["id"])
        self.brake = ride.BrakeTimer()
        self.alerts, self.events = [], deque(maxlen=30)
        self.doctor_report, self.doctor_running = None, False
        self._last_t = None

    def event(self, msg, level="info"):
        """Add a message to the dashboard's event list (and the app log). level: 'info', 'warn'
        or 'bad'.
        """
        log.log(logging.WARNING if level in ("warn", "bad") else logging.INFO, msg)
        with self.lock:
            self.events.append({"t": time.time(), "msg": msg, "level": level})

    def add_raw(self, tx, rx, ms):
        """Record one raw adapter exchange for the Doctor tab's traffic view and the traffic log."""
        logsetup.traffic(tx, rx, ms)
        with self.lock:
            self.raw.append({"t": time.time(), "tx": tx, "rx": rx, "ms": ms})

    def update_block(self, block, now=None):
        """Process one fresh live data block from the ECU. This is the heart of the app, called ~10x a
        second.

        Steps: decode the bytes -> estimate fuel flow -> add distance/fuel/engine time to the
        odometer totals -> feed every feature (0-60 timer, charging check, fan, cold start, trip,
        eco coach, brake test) -> rebuild alerts -> store the values, per-byte min/max (for the Byte
        Lab) and the last 240 readings of each field for the graphs. Returns the decoded values.
        """
        now = now or time.time()
        live = decode.decode(self.bike, block)
        dt = min(1.0, now - self._last_t) if self._last_t else 0.0
        self._last_t = now
        val = lambda k: live[k]["value"] if k in live and live[k]["plausible"] else None
        rpm, spd, mapk, iat, tps, bat = val("rpm"), val("speed"), val("iap"), val("iat"), val("tps"), val("battery")
        lph = metrics.fuel_lph(self.st, rpm, mapk, iat, tps)
        raw_l = lph / max(self.st["fuel_factor"], 1e-6) * dt / 3600
        self.fuel.update(lph, spd, dt, float(self.bike.get("kmpl_max") or 65))
        if dt:
            self.st.add("total_km", (spd or 0) * dt / 3600)
            self.st.add("total_fuel_raw_l", raw_l)
            if rpm and rpm > 300:
                self.st.add("total_engine_s", dt)
            self.st.save()
            self.journeys.ecu_tick((spd or 0) * dt / 3600, lph * dt / 3600)
        acc = self.accel.update(spd, now)
        if acc:
            self._best(*acc)
        self.charging.update(rpm, bat)
        self.fan.update(live, now)
        self.cold.update(live, now)
        self.trip.update(live, now, dt, lph)
        self.eco.update(spd, rpm, val("gear"), tps, lph, dt, now)
        br = self.brake.update(spd, dt, now)
        if br:
            self._best_brake(*br)
        al = metrics.alerts(self.st, live, self.dtcs, self.charging)
        with self.lock:
            self.block, self.block_time, self.live, self.alerts = list(block), now, live, al
            for i, b in enumerate(block):
                s = self.bytes.get(i)
                if s is None:
                    self.bytes[i] = {"min": b, "max": b, "last": b, "changed": 0}
                else:
                    if b != s["last"]:
                        s["changed"] = now
                    s["min"], s["max"], s["last"] = min(s["min"], b), max(s["max"], b), b
            for k, v in live.items():
                self.history.setdefault(k, deque(maxlen=240)).append((round(now, 2), v["value"]))
            self.history.setdefault("lph", deque(maxlen=240)).append((round(now, 2), round(self.fuel.lph, 3)))
        self.lab.last_block, self.lab.last_time = list(block), now
        return live

    def _best(self, name, secs):
        """Save a new personal best acceleration time (e.g. '0-60') if it beats the stored one."""
        bt = self.st["best_times"]
        prev = bt.get(name)
        if prev is None or secs < prev["s"]:
            bt[name] = {"s": secs, "t": time.time()}
            self.st.set(best_times=bt)
            self.event(f"New best {name} km/h: {secs:.2f} s")
        self.trip.note_accel(name, secs)

    def _best_brake(self, name, metres, secs):
        """Save a new personal best braking distance (e.g. '60-0') if it is shorter than the stored
        one.
        """
        bb = self.st["best_brake"]
        prev = bb.get(name)
        if prev is None or metres < prev["m"]:
            bb[name] = {"m": metres, "s": secs, "t": time.time()}
            self.st.set(best_brake=bb)
            self.event(f"New best {name} km/h braking: {metres:.1f} m in {secs:.2f} s")

    def ride_view(self, full=False):
        """Small dict for the live screen: current trip summary + eco coach numbers. full=True includes
        all eco details.
        """
        tr = self.trip.mini()
        eco = self.eco.snapshot()
        if not full:
            eco = {k: eco[k] for k in ("learned_km", "best", "now", "hint", "per_gear", "target")}
        return {"tank": ride.tank(self.st, self.bike, self.fuel.kmpl, tr.get("kmpl") if tr else None),
                "meters": ride.trip_meters(self.st), "eco": eco,
                "brake": {"last": self.brake.last, "best": self.st["best_brake"]}, "best_times": self.st["best_times"]}

    def clear_live(self):
        """Forget the live values (called on disconnect) so the dashboard shows blanks instead of stale
        numbers.
        """
        with self.lock:
            self.live, self.block, self.alerts = {}, [], []
        self.lab.last_block, self._last_t = None, None

    def live_frame(self):
        """Small, fast payload for the 10 Hz stream that drives the gauges."""
        now = time.time()
        with self.lock:
            return {"t": now, "status": self.conn["status"], "hz": self.conn["hz"],
                    "live": {k: {"value": v["value"], "plausible": v["plausible"], "verified": v["verified"]} for k, v in self.live.items()},
                    "lph": round(self.fuel.lph, 3), "kmpl": round(self.fuel.kmpl, 1) if self.fuel.kmpl else None, "fuel_cut": self.fuel.cut,
                    "alerts": self.alerts, "accel": self.accel.snapshot(now), "trip": self.trip.mini(),
                    "fan": self.fan.snapshot(now), "warmup": self.cold.snapshot(self.live, now), "notices": self.notices.recent(),
                    "gps": dict(self.journeys.gps_stats), "journey_on": self.journeys.cur is not None, "odo": self.st.odo()} | self.ride_view()

    def snapshot(self):
        """Everything the dashboard shows, as one JSON dict (GET /api/state, polled once a second):
        connection, live values, alerts, fuel, trip, odometer, notices, settings and recent events.
        The fast-changing needle values go separately through live_frame() on /api/stream.
        """
        now = time.time()
        with self.lock:
            snap = {
                "mode": self.mode,
                "bike": {k: v for k, v in self.bike.items() if k not in ("fields", "dtc_names")},
                "conn": dict(self.conn), "adapter": dict(self.adapter), "ecu": dict(self.ecu),
                "dtcs": list(self.dtcs), "dtc_time": self.dtc_time,
                "live": self.live, "block": self.block, "block_time": self.block_time,
                "bytes": {str(k): v for k, v in self.bytes.items()},
                "history": {k: list(v)[-120:] for k, v in self.history.items()},
                "raw": list(self.raw)[-80:], "events": list(self.events)[-20:], "alerts": self.alerts,
                "errors": list(logsetup.MEMORY.items)[-30:],
                "doctor": {"running": self.doctor_running, "report": self.doctor_report},
                "now": now,
            }
        snap.update(fan=self.fan.snapshot(now), warmup=self.cold.snapshot(snap["live"], now), gps=dict(self.journeys.gps_stats),
                    trip=self.trip.snapshot(), accel=self.accel.snapshot(now), charging=self.charging.verdict(),
                    fuel={"lph": round(self.fuel.lph, 3), "kmpl": self.fuel.kmpl, "factor": self.st["fuel_factor"],
                          "tank": metrics.tank_since_fill(self.st), "fills": self.st["fills"][-10:]},
                    settings=self.st.public(), odo=self.st.odo(), reminders=metrics.reminders(self.st),
                    journey=self.journey_view(), ride=self.ride_view(full=True))
        return snap

    def journey_view(self):
        """Summary of the journey in progress (multi-day trip with stops), or None when no journey is
        active.
        """
        with self.journeys.lock:
            j = self.journeys.cur
            if not j:
                return None
            v = {k: x for k, x in j.items() if k not in ("gps", "gps_last")}
            v["gps_track"] = j["gps"][-400:]
            v["gps_points"] = len(j["gps"])
            v["gps_last"] = j.get("gps_last")
        v["summary"] = journey_summary(j)
        return v


# ---------------------------------------------------------------------------------- reader
class Reader(threading.Thread):
    """Connect, init K-line, read the live block as fast as the bus allows. Reconnects by itself.
    On the first failure it runs the Connection Doctor automatically so the reason is always on record."""
    def __init__(self, state, port, auto_doctor=True):
        """state: the shared State. port: adapter address ("COM5" or "socket://127.0.0.1:35000").
        auto_doctor: run the Connection Doctor automatically after the first failed connection (off
        in test ride).
        """
        super().__init__(daemon=True, name="reader")
        self.s, self.port = state, port
        self.stop_ev, self.doctor_ev = threading.Event(), threading.Event()
        self.auto_doctor, self.auto_doctor_done = auto_doctor, False
        self.csv = None

    def request_doctor(self):
        """Ask the thread to stop reading and run the Connection Doctor at the next opportunity (button
        in the Doctor tab).
        """
        self.doctor_ev.set()

    def run(self):
        """Thread main loop: connect -> wake the ECU -> read ECU id + fault codes -> stream live data
        until something fails -> clean up -> wait and retry.

        Never exits on an error (the bike may simply be switched off); only stop() ends it. Retry
        delay is GSX_RETRY_S seconds (default 3).
        """
        while not self.stop_ev.is_set():
            if self.doctor_ev.is_set():
                self.run_doctor()
            link = None
            try:
                self._set(status="connecting", port=self.port, error=None)
                with self.s.lock:
                    self.s.conn["attempts"] += 1
                link = ElmLink(self.port, on_traffic=self.s.add_raw)
                b = self.s.bike
                sess = SdsSession(link, ecu=int(b["ecu_address"], 16), tester=int(b["tester_address"], 16),
                                  log=lambda m: self.s.event(m))
                info = sess.init(self.s.st["init_method"])
                with self.s.lock:
                    self.s.adapter = info
                ecu = sess.ecu_id()
                with self.s.lock:
                    self.s.ecu = ecu
                self.read_dtcs(sess)
                self._set(status="connected", since=time.time(), error=None, diagnosis=None)
                self.s.event(f"Connected. ECU {ecu.get('part_number') or '(no part number)'}")
                self.loop(sess, link)
            except _DoctorRequested:
                pass
            except (LinkError, SdsError) as e:
                self._fail(str(e))
            except Exception as e:                      # never let the thread die
                log.exception("reader crashed")
                self._fail(f"{type(e).__name__}: {e}")
            finally:
                self.s.clear_live()
                if link:
                    link.close()
                self.s.trip.end("disconnected")
                self.close_csv()
            if self.auto_doctor and not self.auto_doctor_done and self.s.conn["status"] == "error":
                self.auto_doctor_done = True
                self.s.event("First connection failed: running the Connection Doctor to find out why.", "warn")
                self.doctor_ev.set()
                continue
            if not self.doctor_ev.is_set():
                self.stop_ev.wait(float(os.environ.get("GSX_RETRY_S", "3")))

    def _fail(self, err):
        """Mark the connection as failed and attach a plain-English diagnosis built from the error and
        the last adapter replies.
        """
        with self.s.lock:
            rx = [l for r in list(self.s.raw)[-8:] for l in r["rx"]]
        diag = doctor.explain_failure(err, rx)
        self._set(status="error", error=err, diagnosis=diag)
        self.s.event(f"Connection failed: {diag['title']} ({err})", "bad")

    def run_doctor(self):
        """Run the step-by-step Connection Doctor (doctor.py) with live progress shown in the Doctor
        tab, then save its report.
        """
        self.doctor_ev.clear()
        with self.s.lock:
            self.s.doctor_running = True
        self._set(status="doctor")

        def progress(rep):
            """Called by the doctor after each step so the dashboard can show progress."""
            with self.s.lock:
                self.s.doctor_report = rep
        try:
            d = doctor.Doctor(self.port, self.s.bike, progress=progress)
            rep = d.run()
            if d.working_init and d.working_init.get("label"):
                self.s.st.set(init_method=d.working_init)
                self.s.event(f"Doctor found a working wake-up method: {d.working_init['label']}. Saved.", "info")
            with self.s.lock:
                self.s.doctor_report = rep
            self.s.event(f"Connection Doctor: {rep['verdict']}", "info" if rep["verdict"] == "WORKING" else "bad")
        except Exception:
            log.exception("Connection Doctor crashed")
        finally:
            with self.s.lock:
                self.s.doctor_running = False

    def loop(self, sess, link):
        """Read the live block as fast as the K-line allows (or ~4x/s in battery saver) until 3 reads
        in a row fail.

        Also re-reads fault codes every 30 s and the adapter's battery voltage (ATRV) every 10 s,
        and keeps the reads-per-second counter shown in the header.
        """
        lid = int(self.s.bike["live_block"], 16)
        fails, last_dtc, last_v, n, t_rate = 0, time.time(), 0, 0, time.time()
        while not self.stop_ev.is_set():
            if self.doctor_ev.is_set():
                raise _DoctorRequested()
            t_read = time.time()
            try:
                blk = sess.read_block(lid)
                fails = 0
            except SdsError as e:
                fails += 1
                log.warning("live read failed (%d in a row): %s", fails, e)
                with self.s.lock:
                    self.s.conn["failures"] += 1
                if fails >= 3:
                    raise SdsError(f"ECU stopped answering ({e})")
                continue
            live = self.s.update_block(blk)
            self.log_csv(blk, live)
            n += 1
            if self.s.power_saver:                       # battery saver: ~4 reads/s is plenty for speed and gear
                self.stop_ev.wait(max(0.0, 0.25 - (time.time() - t_read)))
            now = time.time()
            with self.s.lock:
                self.s.conn["reads"] += 1
                if now - t_rate >= 2:
                    self.s.conn["hz"] = round(n / (now - t_rate), 1)
                    n, t_rate = 0, now
            if now - last_dtc > 30:
                self.read_dtcs(sess)
                last_dtc = now
            if now - last_v > 10:
                v = " ".join(link.cmd("ATRV"))
                with self.s.lock:
                    self.s.adapter["voltage"] = v
                last_v = now

    def read_dtcs(self, sess):
        """Read the stored fault codes, add their names and raise an event when a new code appears.
        Errors are logged, not raised.
        """
        try:
            codes = sess.read_dtcs()
            for c in codes:
                c["name"] = decode.dtc_name(self.s.bike, c["code"])
            with self.s.lock:
                new = {c["code"] for c in codes} - {c["code"] for c in self.s.dtcs}
                self.s.dtcs, self.s.dtc_time = codes, time.time()
            for c in codes:
                if c["code"] in new:
                    self.s.event(f"Trouble code {c['code']}: {c['name']}", "bad")
        except SdsError as e:
            log.warning("trouble codes: %s", e)

    def _set(self, **kw):
        """Update connection status fields (status, error, port, since...) under the lock."""
        with self.s.lock:
            self.s.conn.update(kw)

    def log_csv(self, blk, live):
        """Append the raw block and decoded values to logs/rides/ride-<time>.csv (file opened on the
        first block).
        """
        if self.csv is None:
            fn = os.path.join(paths.logs("rides"), time.strftime("ride-%Y%m%d-%H%M%S.csv"))
            f = open(fn, "w", newline="", encoding="utf-8")
            keys = [fld["key"] for fld in self.s.bike["fields"]]
            w = csv.writer(f)
            w.writerow(["time", "block_hex"] + keys + ["fuel_lph"])
            self.csv = (f, w, keys, fn)
            log.info("logging ride to %s", fn)
        f, w, keys, _ = self.csv
        w.writerow([f"{time.time():.2f}", bytes(blk).hex()] + [live.get(k, {}).get("value", "") for k in keys]
                   + [round(self.s.fuel.lph, 3)])

    def close_csv(self):
        """Close the current ride CSV (on disconnect)."""
        if self.csv:
            self.csv[0].close()
            self.csv = None

    def stop(self):
        """Ask the thread to finish; it exits after the current read."""
        self.stop_ev.set()


class _DoctorRequested(Exception):
    """Raised inside Reader.loop to break out of streaming when the user asks for the Connection
    Doctor.
    """
    pass


class ReplayReader(threading.Thread):
    """Plays a recorded ride CSV (logs/rides/*.csv) back through the whole app at real speed, in a loop."""
    def __init__(self, state, path, speed=1.0):
        """path: a ride CSV from logs/rides. speed: playback speed (2.0 = twice as fast)."""
        super().__init__(daemon=True, name="replay")
        self.s, self.path, self.speed = state, path, speed
        self.stop_ev = threading.Event()
        self.doctor_ev = threading.Event()

    def request_doctor(self):
        """The Doctor needs real hardware, so in replay mode just explain that."""
        self.s.event("The Connection Doctor needs a real adapter; it is not available in replay mode.", "warn")

    def run(self):
        """Feed the CSV's blocks into State.update_block with the original timing, looping forever.
        """
        with open(self.path, encoding="utf-8") as f:
            rows = [(float(r["time"]), bytes.fromhex(r["block_hex"])) for r in csv.DictReader(f) if r.get("block_hex")]
        if not rows:
            self.s.event(f"{self.path} has no data", "bad")
            return
        with self.s.lock:
            self.s.conn.update(status="connected", port=f"replay: {os.path.basename(self.path)}", since=time.time())
            self.s.adapter = {"version": "recorded ride", "protocol": "replay"}
        while not self.stop_ev.is_set():
            t_start, r0 = time.time(), rows[0][0]
            for t, blk in rows:
                wait = (t - r0) / self.speed - (time.time() - t_start)
                if wait > 0 and self.stop_ev.wait(min(wait, 2)):
                    return
                self.s.update_block(list(blk))
                with self.s.lock:
                    self.s.conn["reads"] += 1
            self.s.trip.end("replay loop")

    def stop(self):
        """Stop playback."""
        self.stop_ev.set()


# ---------------------------------------------------------------------------------- trips
class Trip:
    """Starts when the engine runs, ends after 30 s with the engine off or on disconnect. Saved to data/trips/."""
    SAMPLE_KEYS = ("speed", "rpm", "tps", "eot", "gear", "iap", "battery")

    def __init__(self, state):
        """state: the shared State (used for the fuel price and settings)."""
        self.state = state
        self.lock = threading.Lock()
        self.cur, self.off_since, self.next_sample = None, None, 0

    def _new(self, now):
        """Empty trip record started at time now."""
        return {"start": now, "km": 0.0, "fuel_l": 0.0, "idle_fuel_l": 0.0, "max_speed": 0, "max_rpm": 0,
                "moving_s": 0.0, "idle_s": 0.0, "gear_s": {}, "max_eot": None, "accel": {},
                "fuel_price": self.state.st["fuel_price"], "samples": {k: [] for k in ("t", "lph") + self.SAMPLE_KEYS}}

    def update(self, live, now, dt, lph):
        """Advance the trip with one reading: start it when the engine runs, add distance/fuel/time per
        gear, keep maxima and graph samples, and end it after 30 s with the engine off.
        """
        g = lambda k: live[k]["value"] if k in live and live[k]["plausible"] else None
        rpm, spd, gear = g("rpm") or 0, g("speed") or 0, g("gear")
        with self.lock:
            if rpm > 300 and self.cur is None:
                self.cur = self._new(now)
                self.next_sample = now
            c = self.cur
            if c is None:
                return
            c["km"] += spd * dt / 3600
            c["fuel_l"] += lph * dt / 3600
            c["max_speed"] = max(c["max_speed"], spd)
            c["max_rpm"] = max(c["max_rpm"], rpm)
            if spd > 2:
                c["moving_s"] += dt
                if gear is not None:
                    k = str(int(gear))
                    c["gear_s"][k] = c["gear_s"].get(k, 0) + dt
            elif rpm > 300:
                c["idle_s"] += dt
                c["idle_fuel_l"] += lph * dt / 3600
            if g("eot") is not None:
                c["max_eot"] = max(c["max_eot"] if c["max_eot"] is not None else -99, g("eot"))
            if now >= self.next_sample:                       # 1 sample per second for the trip charts
                self.next_sample = now + 1.0
                sm = c["samples"]
                sm["t"].append(round(now - c["start"], 1))
                sm["lph"].append(round(lph, 3))
                for k in self.SAMPLE_KEYS:
                    v = g(k)
                    sm[k].append(round(v, 1) if v is not None else None)
            if rpm <= 300:
                self.off_since = self.off_since or now
                if now - self.off_since > 30:
                    self._end_locked("engine off")
            else:
                self.off_since = None

    def note_accel(self, name, secs):
        """Remember the best acceleration time of this trip (e.g. 0-60 in 4.8 s)."""
        with self.lock:
            if self.cur and (name not in self.cur["accel"] or secs < self.cur["accel"][name]):
                self.cur["accel"][name] = secs

    def end(self, why):
        """End the current trip (thread-safe). why: 'engine off', 'disconnected', ..."""
        with self.lock:
            self._end_locked(why)

    def _end_locked(self, why):
        """End and save the trip to data/trips/<id>.json. Very short trips (< 50 m and < 1 min) are
        discarded. Caller holds self.lock.
        """
        c, self.cur, self.off_since = self.cur, None, None
        if not c or (c["km"] < 0.05 and c["moving_s"] + c["idle_s"] < 60):
            return
        c.update(end=time.time(), ended=why, **self._derived(c))
        fn = os.path.join(paths.data("trips"), time.strftime("%Y%m%d-%H%M%S.json", time.localtime(c["start"])))
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(c, f)
        self.state.st.save(force=True)
        log.info("trip saved: %.2f km, %.3f L -> %s", c["km"], c["fuel_l"], fn)

    @staticmethod
    def _derived(c):
        """Numbers computed from a trip's totals: cost, idle cost, km/L and average moving speed. km/L
        is None for tiny distances so it never shows nonsense.
        """
        price = c.get("fuel_price") or 0
        return {"cost": round(c["fuel_l"] * price, 2), "idle_cost": round(c["idle_fuel_l"] * price, 2),
                "kmpl": round(c["km"] / c["fuel_l"], 1) if c["fuel_l"] > 0.01 and c["km"] > 0.2 else None,
                "avg_speed": round(c["km"] / (c["moving_s"] / 3600), 1) if c["moving_s"] > 5 else 0,
                "cost_per_km": round(c["fuel_l"] * price / c["km"], 2) if c["km"] > 0.2 else None}

    def mini(self):
        """Tiny summary of the trip in progress for the live screen (km, time, km/L, cost)."""
        with self.lock:
            c = self.cur
            if not c:
                return None
            return {"km": round(c["km"], 2), "fuel_l": round(c["fuel_l"], 3), "duration_s": round(time.time() - c["start"]),
                    "moving_s": round(c["moving_s"]), "idle_s": round(c["idle_s"]), "max_speed": round(c["max_speed"]), "max_rpm": round(c["max_rpm"]),
                    **self._derived(c)}

    def snapshot(self):
        """The trip in progress with derived numbers, without the bulky graph samples."""
        with self.lock:
            if not self.cur:
                return None
            c = {k: v for k, v in self.cur.items() if k != "samples"}
            c["samples"] = {k: v[-600:] for k, v in self.cur["samples"].items()}
        c.update(duration_s=time.time() - c["start"], **self._derived(c))
        return c

    @staticmethod
    def history(limit=100):
        """List the most recent saved trips (newest first), summaries only."""
        d = paths.data("trips")
        out = []
        for fn in sorted(os.listdir(d), reverse=True)[:limit]:
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as f:
                    t = json.load(f)
                t.pop("samples", None)
                t["id"] = fn[:-5]
                out.append(t)
            except Exception:
                log.exception("bad trip file %s", fn)
        return out

    @staticmethod
    def get(tid):
        """Load one saved trip by id, including its graph samples. The id is checked to be
        digits/dashes so it can't escape the folder.
        """
        if not tid.replace("-", "").isdigit():
            raise ValueError("bad trip id")
        with open(os.path.join(paths.data("trips"), tid + ".json"), encoding="utf-8") as f:
            t = json.load(f)
        t["id"] = tid
        return t


# ---------------------------------------------------------------------------------- byte lab
class Lab:
    """
    Byte Lab: you tell it what the bike shows ("gear = 3", "rpm = 4000" read off the cluster) and it
    stores the live block with that value. analyse() then tests every byte / byte pair as
    value = a*raw + b and ranks them by correlation. Same idea as re_learn.py in CAR-OBD-Dashboard-AI,
    but the reference values come from you instead of standard OBD (a BS4 Gixxer has none).
    """
    CANDIDATES = (("u8", 1), ("u16be", 2), ("u16le", 2), ("hi*100+lo", 2)) + tuple((f"bit{b}", 1) for b in range(8))

    def __init__(self, bike):
        """bike: the bike profile. Marks are stored in data/lab/<bike>-marks.jsonl."""
        self.bike = bike
        self.last_block, self.last_time = None, 0
        self.file = os.path.join(paths.data("lab"), f"{bike['id']}-marks.jsonl")

    def mark(self, label, value):
        """Save the latest live block together with a value you read off the bike's own display (e.g.
        label 'speed', value 42).

        Raises ValueError if the last block is older than 2 s.
        """
        if not self.last_block or time.time() - self.last_time > 2:
            raise ValueError("no fresh live data from the bike")
        m = {"t": time.time(), "label": label, "value": float(value), "block": self.last_block}
        with open(self.file, "a", encoding="utf-8") as f:
            f.write(json.dumps(m) + "\n")
        return m

    def marks(self):
        """All saved marks (empty list if none yet)."""
        try:
            with open(self.file, encoding="utf-8") as f:
                return [json.loads(l) for l in f if l.strip()]
        except FileNotFoundError:
            return []

    def clear(self, label=None):
        """Delete all marks, or only those with the given label."""
        keep = [m for m in self.marks() if label and m["label"] != label]
        with open(self.file, "w", encoding="utf-8") as f:
            for m in keep:
                f.write(json.dumps(m) + "\n")

    @staticmethod
    def _raw(block, kind, i):
        """Read one candidate value at byte offset i: a single byte, a 16-bit number (big/little
        endian), hi*100+lo, or a single bit.
        """
        a = block[i]
        b = block[i + 1] if i + 1 < len(block) else None
        if kind == "u8":
            return a
        if kind.startswith("bit"):
            return (a >> int(kind[3])) & 1
        if b is None:
            return None
        return {"u16be": a * 256 + b, "u16le": b * 256 + a, "hi*100+lo": a * 100 + b}[kind]

    def analyse(self):
        """For every label with at least 4 marks, try every byte offset and encoding and keep those
        whose straight-line fit has |r| >= 0.8.

        Returns up to 8 ranked candidates per label, each with the offset, encoding, fit and a
        ready-to-paste formula for the bike JSON.
        """
        by = {}
        for m in self.marks():
            by.setdefault(m["label"], []).append(m)
        out = {}
        for label, ms in by.items():
            ys = [m["value"] for m in ms]
            res = {"label": label, "n": len(ms), "distinct": len(set(ys)), "candidates": []}
            if len(ms) >= 4 and len(set(ys)) >= 2:
                n = min(len(m["block"]) for m in ms)
                for kind, width in self.CANDIDATES:
                    for i in range(0, n - width + 1):
                        xs = [self._raw(m["block"], kind, i) for m in ms]
                        if None in xs or len(set(xs)) < 2:
                            continue
                        r, a, b, dropped = _robust_fit(xs, ys)
                        if abs(r) >= 0.8:
                            res["candidates"].append({"offset": i, "kind": kind, "r": round(r, 4),
                                                      "a": round(a, 6), "b": round(b, 3), "ignored": dropped,
                                                      "formula": _formula(kind, a, b)})
                binary = set(ys) <= {0.0, 1.0}
                res["candidates"].sort(key=lambda c: (-abs(c["r"]), not c["kind"].startswith("bit") if binary else c["kind"] != "u8"))
                res["candidates"] = res["candidates"][:8]
            out[label] = res
        return out


def _fit(xs, ys):
    """Least-squares straight line y = a*x + b. Returns (correlation r, a, b); r = 0 when either side
    never changes.
    """
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    if sxx == 0 or syy == 0:
        return 0.0, 0.0, my
    a = sxy / sxx
    return sxy / math.sqrt(sxx * syy), a, my - a * mx


def _robust_fit(xs, ys):
    """Fit, then drop the worst point (a mark clicked mid gear-shift) up to n//6 times if that helps a lot."""
    xs, ys, dropped = list(xs), list(ys), 0
    r, a, b = _fit(xs, ys)
    while len(xs) >= 6 and dropped < len(xs) // 6 and abs(r) < 0.995:
        k = max(range(len(xs)), key=lambda j: abs(ys[j] - (a * xs[j] + b)))
        x2, y2 = xs[:k] + xs[k + 1:], ys[:k] + ys[k + 1:]
        if len(set(x2)) < 2 or len(set(y2)) < 2:
            break
        r2, a2, b2 = _fit(x2, y2)
        if abs(r2) - abs(r) < 0.02:
            break
        xs, ys, r, a, b, dropped = x2, y2, r2, a2, b2, dropped + 1
    return r, a, b, dropped


def _formula(kind, a, b):
    """Write a fit as a bike-JSON formula string, e.g. kind 'u16be', a=0.25 -> '(A*256 + B)*0.25'.
    """
    if kind.startswith("bit"):
        return f"(A >> {kind[3]}) & 1" if a > 0 else f"1 - ((A >> {kind[3]}) & 1)"
    x = {"u8": "A", "u16be": "(A*256 + B)", "u16le": "(B*256 + A)", "hi*100+lo": "(A*100 + B)"}[kind]
    return f"{x}*{a:.4g} + {b:.4g}" if abs(b) > 1e-6 else f"{x}*{a:.4g}"

"""
Fake ELM327 + Suzuki SDS engine ECU on a TCP port: develop and test without the bike.
Behaves like a BS4 Gixxer is expected to: no standard OBD, SDS on K-line.

  python emulator.py [--scenario NAME] [--fault]

Scenarios (to test the Connection Doctor's explanations):
  ok            everything works (default)
  no-ecu        adapter fine, ECU never answers the K-line wake-up (ignition off / pinout / no K-line chip)
  ignition-off  like no-ecu, with low battery voltage
  old-clone     CAN-only clone: rejects ATFI, 3-byte ATSH, ATWM with '?'
  wiring        K-line shorted: BUS ERROR
  flaky         works, but ~25% of replies are lost or corrupted
  silent        TCP connects but the adapter never answers
  slow-init     fast init fails, the slow 5-baud init (ATSP4) works

The sensor block uses the SAME byte map as bikes/gixxer_sf250_bs4.json. Idea from the ECU emulator in
aster94/Keyword-Protocol-2000.
"""
import argparse, math, os, random, socket, threading, time

SPEED = float(os.environ.get("GSX_EMU_SPEED", "1"))     # >1 = fast-forward the simulated ride (testing only)

ECU, TESTER = 0x12, 0xF1
RATIO = {1: 180, 2: 128, 3: 100, 4: 83, 5: 70, 6: 61}   # rpm per km/h (rough: ~150 km/h at 9000 in 6th)
GEAR_SECS = [2.2, 2.8, 3.5, 4.5, 6.0, 8.0]                # time spent pulling through each gear
PAYLOAD_LEN = 50
SCENARIOS = ("ok", "no-ecu", "ignition-off", "old-clone", "wiring", "flaky", "silent", "slow-init")


def frame(data, corrupt=False):
    """Build one K-line reply frame as hex text: 80 F1 12 <len> <data> <checksum>. corrupt=True breaks
    the checksum (for the 'flaky' scenario).
    """
    b = [0x80, TESTER, ECU, len(data)] + list(data)
    b.append((sum(b) + (7 if corrupt else 0)) & 0xFF)
    return " ".join(f"{x:02X}" for x in b)


class Ride:
    """Loop: (optional cold start) -> pull through the gears -> cruise -> slow down -> traffic crawl (engine heats,
    fan cycles) -> throttle blip. Engine temperature follows a simple heat model so warm-up and the fan look real."""
    FAN_ON, FAN_OFF = 94.0, 88.0             # deliberately a bit different from the app's defaults (to test learning)

    def __init__(self, cold=False):
        """cold=True starts with a cold engine (oil 24 °C) to show the warm-up guide; otherwise the
        engine is already warm (72 °C).
        """
        self.t0, self.cold = time.time(), cold
        self.eot, self.fan, self.last = (24.0 if cold else 72.0), False, None

    def _phase(self, el):
        """Scripted ride profile: for elapsed seconds el, return (speed, rpm, throttle, gear, phase
        name).
        """
        launch = 0
        if self.cold:
            if el < 8:
                return 0, 0, 0, 0, "off"                         # ignition on, engine not started yet
            if el < 8 + 95:                                       # cold start: fast idle, settling
                k = (el - 8) / 95
                return 0, 1850 - 400 * k + 30 * math.sin(el * 3), 0, 0, "cold"
            el -= 103
        t = el % 215
        if t < sum(GEAR_SECS):                                    # pull through the gears
            launch, acc = t, 0
            for gear, secs in enumerate(GEAR_SECS, 1):
                if launch < acc + secs:
                    frac = (launch - acc) / secs
                    break
                acc += secs
            top = 9000 if gear < 6 else 7000
            start = 2600 if gear == 1 else int(9000 * RATIO[gear] / RATIO[gear - 1])
            return gear, start + (top - start) * frac, 85, launch, "pull"
        if t < 85:                                                # ease off, cruise (6th, then 5th, then 4th on later loops)
            ease = min(1.0, (t - sum(GEAR_SECS)) / 6)
            g = 6 - int(el // 215) % 3
            return g, 7000 - 2100 * ease + 250 * math.sin(t / 5) * ease, 28 + 4 * math.sin(t / 2), 0, "cruise"
        if t < 105:                                               # slow down through the gears
            k = (t - 85) / 20
            return max(1, 6 - int(k * 6)), 5200 - 2600 * ((k * 6) % 1), 0, 0, "slow"
        if t < 205:                                               # traffic: crawl / stop / crawl -> heat soak
            crawl = math.sin((t - 105) / 6) > 0.2
            return (1, 2300 + 300 * math.sin(t), 12, 0, "traffic") if crawl else (0, 1500, 0, 0, "traffic")
        k = max(0, math.sin((t - 205) / 10 * math.pi))
        return 0, 1500 + 3500 * k, 40 * k, 0, "blip"

    def now(self):
        """Current simulated values (speed, rpm, gear, temperatures, battery, fan...) at this moment of
        the scripted ride.
        """
        tnow = self.t0 + (time.time() - self.t0) * SPEED
        el = tnow - self.t0
        dt = min(1.0, tnow - self.last) if self.last else 0.0
        self.last = tnow
        gear, rpm, tps, launch, mode = self._phase(el)
        speed = 0 if gear == 0 else rpm / RATIO[gear]
        if gear == 1 and 0 < launch < 1.6:                        # clutch slip at launch
            speed = min(speed, launch * 22)
        if mode == "traffic" and gear:
            speed = min(speed, 14)
        # --- heat model
        if mode == "off":
            target, tau = 30, 400
        else:
            target = {"cold": 104, "traffic": 104, "blip": 100, "pull": 97, "slow": 90}.get(mode, 84 + tps * 0.2)
            if self.fan:
                target -= 16
            tau = 120 if self.eot < 60 else 45
        self.eot += (target - self.eot) * min(1.0, dt / tau)
        if mode != "off":
            if not self.fan and self.eot >= self.FAN_ON:
                self.fan = True
            elif self.fan and self.eot <= self.FAN_OFF:
                self.fan = False
        else:
            self.fan = False
        iap = 101 if rpm == 0 else (min(98, 30 + 1.0 * tps) if (tps or gear == 0) else 24)
        return {"rpm": rpm, "speed": speed, "gear": gear, "tps": tps, "iap": iap, "eot": self.eot, "iat": 31 + 4 * min(1, el / 300),
                "battery": 12.4 if rpm == 0 else 14.1 if rpm > 2500 else 13.6, "fan": self.fan,
                "clutch": 0x04 if gear else 0x05, "counter": int(el * 10) & 0xFF}

    def block(self):
        """Encode the current values into a 50-byte SDS data block using the same byte map as
        bikes/gixxer_sf250_bs4.json.
        """
        v = self.now()
        p = [0xFF] * PAYLOAD_LEN
        rpm = int(v["rpm"])
        p[11], p[12] = rpm // 100, rpm % 100
        p[10] = min(255, int(round(v["speed"] / 2)))
        p[13] = int(55 + v["tps"] * 169 / 100)
        p[14] = int(v["iap"] / (4 * 0.136))
        p[15] = int(v["eot"] / 0.625 + 48)
        p[16] = int(v["iat"] / 0.625 + 48)
        p[18] = int(v["battery"] * 12.6)
        p[20] = v["gear"]
        p[40] = int(v["tps"] * 2.55)
        p[46] = v["clutch"]
        p[30] = v["counter"]                        # an undocumented byte that just counts
        p[33] = int(rpm / 40) & 0xFF                # an undocumented byte that follows rpm (for the Byte Lab)
        p[47] = 0x80 | (0x01 if v["fan"] else 0)    # an undocumented flag byte: bit 0 = cooling fan relay (for the Byte Lab)
        return [x & 0xFF for x in p]


# =========================================================================== manual test ride (phone demo mode)
class Manual(Ride):
    """A bike YOU ride from the app's Test ride buttons: key, start, throttle, gears, brake.
    Physics are tuned to a GSX25R (249 cc single, ~161 kg + 75 kg rider, 22.6 Nm @ 7500, ~26 PS @ 9000):
    0-60 in ~4 s at full throttle, ~135 km/h top, ~40 km/L at a steady 60 km/h, ~29 km/L at 100 km/h, idle ~0.3 L/h.
    Intake pressure is derived from the fuel the engine would burn, so the app's airflow fuel estimate reads true."""
    KPH = {1: 5.6, 2: 8.1, 3: 10.4, 4: 12.4, 5: 14.1, 6: 15.5}      # km/h per 1000 rpm in each gear
    TQ = [(0, 0), (1000, 10), (1500, 14), (2500, 16.5), (3500, 18.5), (5000, 20.5), (6500, 22), (7500, 22.6),
          (8500, 22), (9300, 21), (10000, 18.5), (10500, 16), (11000, 0)]
    LIMIT, IDLE, MASS, WHEEL_R, ETA, AMBIENT = 10500, 1500, 236.0, 0.306, 0.9, 32.0

    def __init__(self):
        """Bike parked: key off, engine off, neutral, warm oil (72 °C), battery 12.6 V."""
        self.lock = threading.Lock()
        self.key = self.engine = False
        self.gear, self.tps_cmd, self.tps, self.brake = 0, 0.0, 0.0, False
        self.rpm, self.v, self.eot, self.fan, self.bat = 0.0, 0.0, 72.0, False, 12.6
        self.cold_next, self.warp, self.crank_t, self.msg, self.start_at = False, 1.0, 0.0, "", None
        self.iat, self.lph, self.km, self.t_last = self.AMBIENT, 0.0, 0.0, None
        self.t0 = time.time()

    # ---------------------------------------------------------------- controls (from /api/sim)
    def control(self, op, value=None):
        """Apply one Test ride button press: op = 'key', 'start', 'throttle' (0-100), 'brake', 'up',
        'down', 'neutral', 'cold' or 'warp' (warm-up x10).

        START with the key off turns the key on (needle sweep) and cranks 2.6 s later; START with
        the engine running acts as the kill switch. Gear clicks work like a real box: N->2 up, N->1
        down, 1<->2 straight through; a shift that would over-rev is refused with a message.
        """
        with self.lock:
            self.msg = ""
            if op == "key":
                self.key = bool(value) if value is not None else not self.key
                if not self.key:
                    self.engine, self.crank_t, self.tps_cmd, self.start_at = False, 0.0, 0.0, None
                else:
                    self.bat = 12.6
                    if self.cold_next and self.rpm < 50:
                        self.eot = 22.0                                # parked overnight
            elif op == "start":
                if not self.key:                                       # one tap: key on, needle sweep, then crank
                    self.key, self.bat, self.start_at = True, 12.6, time.time() + 2.6
                    if self.cold_next and self.rpm < 50:
                        self.eot = 22.0
                elif self.engine:
                    self.engine = False                                # kill switch
                else:
                    if self.cold_next and self.eot > 30:
                        self.eot = 22.0
                    self.engine, self.crank_t = True, 0.9               # cranking ~0.9 s
            elif op == "throttle":
                self.tps_cmd = max(0.0, min(100.0, float(value or 0)))
            elif op == "brake":
                self.brake = bool(value)
            elif op in ("up", "down"):
                # a full click: N->2 up, N->1 down, and 1<->2 straight through (neutral needs its own button)
                g = {0: 2 if op == "up" else 1}.get(self.gear, self.gear + (1 if op == "up" else -1))
                if 1 <= g <= 6 and g != self.gear:
                    if self.v * 3.6 / self.KPH[g] * 1000 > self.LIMIT + 300:
                        self.msg = f"Too fast for gear {g}: it would over-rev the engine"
                    else:
                        self.gear = g
            elif op == "neutral":
                self.gear = 0
            elif op == "cold":
                self.cold_next = bool(value) if value is not None else not self.cold_next
                if self.cold_next and not self.engine:
                    self.eot = 22.0
            elif op == "warp":
                self.warp = 10.0 if value else 1.0
            return self.state()

    def state(self):
        """Control state for the Test ride panel: key, engine, cranking, gear, throttle, brake, speed,
        rpm and a message.
        """
        return {"key": self.key, "engine": self.engine, "cranking": self.crank_t > 0 or bool(self.start_at), "gear": self.gear,
                "throttle": round(self.tps_cmd), "brake": self.brake, "cold": self.cold_next, "warp": self.warp > 1,
                "speed": round(self.v * 3.6, 1), "rpm": round(self.rpm), "msg": self.msg}

    # ---------------------------------------------------------------- physics
    def _tmax(self, rpm):
        """Full-throttle torque (Nm) at this rpm, interpolated from the TQ curve."""
        for (r0, t0), (r1, t1) in zip(self.TQ, self.TQ[1:]):
            if rpm <= r1:
                return t0 + (t1 - t0) * (rpm - r0) / (r1 - r0)
        return 0.0

    def _ratio(self, g):                                               # engine rad/s per wheel rad/s
        return (1000 * 2 * math.pi / 60) / (self.KPH[g] / 3.6 / self.WHEEL_R)

    def _idle_target(self):
        """Idle speed the ECU aims for: 1500 rpm warm, up to ~1950 rpm when the oil is cold."""
        return self.IDLE + max(0.0, min(1.0, (55 - self.eot) / 33)) * 450   # fast idle when cold (~1950 at 22 °C)

    def _step(self, dt):
        """Advance the physics by dt seconds: throttle lag -> engine torque -> clutch/gearbox -> drag,
        rolling resistance and brakes -> speed and rpm -> fuel flow -> oil temperature, fan, battery
        and intake air.
        """
        # throttle grip has some lag (a hand twists in ~0.15 s)
        self.tps += (self.tps_cmd - self.tps) * min(1.0, dt / 0.12)
        tps = self.tps if self.engine and self.crank_t <= 0 else 0.0
        f = (tps / 100) ** 0.55 if tps > 0.5 else 0.0
        w_eng = self.rpm * 2 * math.pi / 60
        fric = 1.6 + self.rpm / 3200                                   # engine braking / pumping (Nm)
        firing = self.engine and self.crank_t <= 0
        idle_tq = 0.0
        if firing and self.rpm < self._idle_target() + 400:            # idle control valve holds the idle speed
            idle_tq = max(0.0, min(9.0, (1.6 + self._idle_target() / 3200) + (self._idle_target() - self.rpm) * 0.03))
        brake_tq = self._tmax(self.rpm) * f if firing else 0.0         # rated torque is already net of friction
        if self.rpm >= self.LIMIT:
            brake_tq = 0.0                                             # rev limiter
        t_net = brake_tq + idle_tq - (fric * (1 - f) if self.rpm > 50 else 0.0)
        t_fuel = brake_tq + 0.6 * fric + idle_tq if firing else 0.0    # what the cylinder actually has to burn for

        # vehicle forces
        m = self.MASS * 1.04
        drag = 0.5 * 1.2 * 0.42 * self.v ** 2 + (0.016 * self.MASS * 9.81 if self.v > 0.05 else 0.0)
        brake = 0.65 * 9.81 * self.MASS if self.brake and self.v > 0.05 else 0.0
        g = self.gear
        coupled = None
        if self.crank_t > 0:                                           # starter motor
            self.crank_t -= dt
            self.rpm = 280 + 40 * math.sin(time.time() * 25)
            self.bat = 10.6
            if self.crank_t <= 0:
                self.rpm = 2350 if self.eot < 40 else 2000             # catches with a flare
        elif g:
            coupled = self.v * 3.6 / self.KPH[g] * 1000
            slip_rpm = 1800 + tps * 25
            if coupled < 1700 and tps < 1:                             # auto clutch: pulled in, no stall
                coupled = None
            elif coupled < slip_rpm and self.engine:                   # clutch slipping (launch)
                self.rpm += (max(slip_rpm, coupled) - self.rpm) * min(1.0, dt / 0.25)
                ratio = self._ratio(g)
                drive = max(0.0, t_net) * ratio * self.ETA / self.WHEEL_R
                self.v = max(0.0, self.v + (drive - drag - brake) / m * dt)
            else:                                                      # clutch fully engaged
                ratio = self._ratio(g)
                m_eff = m + 0.012 * ratio ** 2 / self.WHEEL_R ** 2
                drive = t_net * ratio * self.ETA / self.WHEEL_R
                self.v = max(0.0, self.v + (drive - drag - brake) / m_eff * dt)
                self.rpm = self.v * 3.6 / self.KPH[g] * 1000
                if not self.engine and self.rpm < 600:
                    self.rpm = 0.0
        if self.crank_t <= 0 and (not g or coupled is None):           # engine free (neutral or clutch in)
            self.v = max(0.0, self.v - (drag + brake) / m * dt)
            if self.engine:
                self.rpm = max(0.0, self.rpm + t_net / 0.012 * dt * 60 / (2 * math.pi))
            else:
                self.rpm = max(0.0, self.rpm - 2500 * dt)
        self.rpm = min(self.rpm, self.LIMIT + 80)
        if not self.engine and self.crank_t <= 0 and self.rpm < 300:
            self.rpm = 0.0

        # fuel: indicated power x specific consumption; fuel cut on a closed throttle above 1900 rpm
        if self.engine and self.crank_t <= 0 and self.rpm > 300:
            if tps < 1 and self.rpm > 1900 and idle_tq == 0:
                lph = 0.0
            else:
                p_kw = t_fuel * w_eng / 1000
                bsfc = (260 + 100 * (1 - f) ** 2) * (1.12 if tps > 70 else 1.0)   # g/kWh, worse at light load
                lph = max(0.30, p_kw * bsfc / 745)
        else:
            lph = 0.0
        self.lph = lph
        self.km += self.v * dt / 1000

        # oil temperature (oil-cooled single with a fan): heads toward where a real one settles, at a realistic pace
        #   standing idle ~110 °C (fan cycles 94/88), steady 60 km/h ~80 °C, hard riding ~90 °C, flat out ~100 °C
        firing = self.engine and self.crank_t <= 0 and self.rpm > 300
        kmh = self.v * 3.6
        if not firing:
            target, tau = self.AMBIENT, 900.0
        elif kmh < 8:
            target, tau = 112.0, 600.0
        else:
            target, tau = max(80.0, min(110.0, 78 + 0.42 * tps - 0.15 * max(0.0, kmh - 30))), 240.0
        if self.fan:
            target -= 18
        hdt = dt * (self.warp if self.eot < 62 else 1.0)              # "warm-up x10" only speeds the cold phase
        self.eot += (target - self.eot) * min(1.0, hdt / tau)
        if self.engine and not self.fan and self.eot >= self.FAN_ON:
            self.fan = True
        elif self.fan and (self.eot <= self.FAN_OFF or not self.key):
            self.fan = False
        if self.crank_t <= 0:
            target = 0 if not self.key else (12.6 if self.rpm < 300 else 14.2 if self.rpm > 2500 else 13.6)
            self.bat += (target - self.bat) * min(1.0, dt / 0.6)
        soak = 6 if self.v < 2 and self.rpm > 300 else 1
        self.iat += (self.AMBIENT + soak - self.iat) * min(1.0, dt / 60)

    def _iap(self, tps):
        """Intake manifold pressure (kPa) that matches the fuel being burned, so the app's
        airflow-based fuel estimate reads correctly.
        """
        if self.rpm < 300:
            return 101.0
        if self.lph <= 0:
            return 22.0                                                # closed throttle, high vacuum
        afr = 13.0 if tps > 70 else 14.7
        air = self.lph * 745 / 3600 * afr
        kpa = air * 287.05 * (self.iat + 273.15) / (0.249 * (self.rpm / 120) * 0.9 * 1000)
        return max(28.5, min(101.0, kpa))

    def now(self):
        """Run the physics up to the present moment (in small steps) and return the values in the same
        shape as Ride.now().
        """
        with self.lock:
            t = time.time()
            if self.start_at and t >= self.start_at and self.key:
                self.start_at = None
                if not self.engine:
                    self.engine, self.crank_t = True, 0.9
            if self.t_last is None:
                self.t_last = t
            el, self.t_last = min(0.5, t - self.t_last), t
            while el > 1e-4:
                d = min(0.01, el)
                self._step(d)
                el -= d
            tps = self.tps if self.engine else 0.0
            return {"rpm": self.rpm, "speed": self.v * 3.6, "gear": self.gear, "tps": tps, "iap": self._iap(tps), "eot": self.eot,
                    "iat": self.iat, "battery": self.bat, "fan": self.fan, "clutch": 0x04 if self.gear else 0x05,
                    "counter": int((t - self.t0) * 10) & 0xFF}


SIM = None                         # the one manual bike (created when the server runs in test-ride mode)


def manual_bike():
    """The single shared Manual bike (created on first use) so the server's /api/sim and the fake ECU
    see the same bike.
    """
    global SIM
    if SIM is None:
        SIM = Manual()
    return SIM


class Elm:
    """Fake ELM327 adapter + ECU: answers AT commands like a real adapter and SDS requests like the
    Suzuki ECU, with optional failure scenarios.
    """
    def __init__(self, scenario="ok", fault=False, cold=False, manual=False):
        """scenario: one of SCENARIOS. fault: add a stored fault code. cold: cold-start ride. manual:
        use the button-driven Test ride bike.
        """
        self.sc, self.fault, self.manual = scenario, fault, manual
        self.ride = manual_bike() if manual else Ride(cold)
        self.inited, self.proto, self.header, self.last = False, "0", "", []

    def _ecu_awake_possible(self):
        """Whether the ECU can be woken in the current scenario and protocol (e.g. 'slow-init' only
        answers on protocol 3/4).
        """
        if self.sc in ("no-ecu", "ignition-off", "old-clone"):
            return False
        if self.sc == "slow-init":
            return self.proto in ("3", "4")
        return True

    def handle(self, line):
        """Answer one command line exactly as an ELM327 would (AT command or hex request), without the
        '>' prompt.
        """
        c = line.strip().upper().replace(" ", "")
        if not c:
            return ""
        if c.startswith("AT"):
            return self._at(c[2:])
        if not all(ch in "0123456789ABCDEF" for ch in c) or len(c) % 2:
            return "?"
        if self.sc == "wiring":
            return "BUS ERROR"
        if c.startswith("01") or c.startswith("09") or c == "03":
            return "UNABLE TO CONNECT" if self.proto == "0" else "NO DATA"   # BS4: no standard OBD
        if self.manual and not self.ride.key:                      # ignition off: the ECU is not powered
            was, self.inited, self.last = self.inited, False, []
            return "NO DATA" if was else "BUS INIT: ...ERROR"
        pre = ""
        if not self.inited:
            if not self._ecu_awake_possible():
                self.last = []
                return "BUS INIT: ...ERROR"
            self.inited = True
            pre = "BUS INIT: ...OK\r"
            if self.proto in ("3", "4"):
                time.sleep(0.4)                       # 5-baud init is slow
        return pre + self._ecu(bytes.fromhex(c))

    def _at(self, a):
        """Answer one AT command (without the 'AT'), including the 'old-clone' scenario that rejects
        K-line commands with '?'.
        """
        if self.sc == "old-clone" and (a == "FI" or a.startswith("WM") or (a.startswith("SH") and len(a) > 5)):
            return "?"
        if a == "Z":
            self.inited, self.proto = False, "0"
            return "\r\rELM327 v2.1" if self.sc == "old-clone" else "\r\rELM327 v1.5"
        if a == "I":
            return "ELM327 v2.1" if self.sc == "old-clone" else "ELM327 v1.5"
        if a == "@1":
            return "OBDII to RS232 Interpreter"
        if a == "RV":
            base = 11.2 if self.sc == "ignition-off" else 12.4
            return f"{base + 0.02 * math.sin(time.time()):.1f}V"
        if a == "DP":
            return {"5": "ISO 14230-4 (KWP FAST)", "4": "ISO 14230-4 (KWP 5BAUD)", "3": "ISO 9141-2"}.get(self.proto, "AUTO")
        if a.startswith("SP"):
            self.proto, self.inited = a[2:3] or "0", False
            return "OK"
        if a == "PC":
            self.inited = False
            return "OK"
        if a.startswith("SH"):
            self.header = a[2:]
        if a == "BD":
            b = self.last[:12]
            return " ".join(f"{x:02X}" for x in [len(b)] + b + [0] * (12 - len(b)))
        if a == "FI":
            if self.sc == "wiring":
                return "BUS ERROR"
            if self._ecu_awake_possible() and self.proto == "5":
                self.inited = True
                return "BUS INIT: ...OK"
            self.last = []
            return "BUS INIT: ...ERROR"
        return "OK"

    def _ecu(self, req):
        """Answer one SDS request like the ECU: wake-up, live block, ECU id and fault codes; anything
        else gets a negative response (7F .. 11 = service not supported).
        """
        time.sleep(0.04)                                       # K-line at 10400 baud is slow
        svc = req[0]
        if self.sc == "flaky" and svc == 0x21 and random.random() < 0.25:
            return random.choice(["NO DATA", "<DATA ERROR", frame([0x61, 0x08] + self.ride.block(), corrupt=True)])
        if svc == 0x81:
            r = [0xC1, 0xEA, 0x8F]
        elif svc == 0x3E:
            r = [0x7E]
        elif svc == 0x82:
            self.inited = False
            r = [0xC2]
        elif svc == 0x21 and req[1:2] == b"\x08":
            r = [0x61, 0x08] + self.ride.block()
            time.sleep(0.03)
        elif svc == 0x1A and req[1:2] == b"\x91":
            r = [0x5A, 0x91] + list(b"32920-29G0*")
        elif svc == 0x18:
            codes = [(0x01, 0x15, 0x22), (0x16, 0x51, 0x62)] if self.fault else []
            r = [0x58, len(codes)] + [x for cd in codes for x in cd]
        else:
            r = [0x7F, svc, 0x11]
        out = frame(r)
        self.last = [int(x, 16) for x in out.split()]
        return out


def bind(host="127.0.0.1", port=35000):
    """Open the TCP port the app connects to (default 127.0.0.1:35000)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind((host, port))
    except OSError:
        srv.bind((host, 0))                    # port busy (another copy running): take any free port
    srv.listen(2)
    return srv


def serve(host="127.0.0.1", port=35000, scenario="ok", fault=False, stop=None, srv=None, cold=False, manual=False):
    """Accept connections until stop is set, one thread per client. Each client gets its own fake
    adapter (sharing the Manual bike).
    """
    srv = srv or bind(host, port)
    srv.settimeout(0.5)
    while not (stop and stop.is_set()):
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        threading.Thread(target=_client, args=(conn, Elm(scenario, fault, cold, manual)), daemon=True).start()
    srv.close()


def _client(conn, elm):
    """Read commands from one TCP client, answer them and send the '>' prompt, until it disconnects.
    """
    buf = b""
    with conn:
        while True:
            try:
                d = conn.recv(256)
            except OSError:
                return
            if not d:
                return
            if elm.sc == "silent":
                continue
            buf += d
            while b"\r" in buf:
                line, buf = buf.split(b"\r", 1)
                reply = elm.handle(line.decode(errors="replace"))
                try:
                    conn.sendall((reply + "\r\r>").encode())
                except OSError:
                    return


def start_background(port=35000, scenario="ok", fault=False, cold=False, manual=False):
    """Start the fake ECU in a thread; returns the port it actually listens on."""
    srv = bind("127.0.0.1", port)
    threading.Thread(target=serve, kwargs={"scenario": scenario, "fault": fault, "srv": srv, "cold": cold, "manual": manual}, daemon=True).start()
    return srv.getsockname()[1]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=35000)
    ap.add_argument("--scenario", default="ok", choices=SCENARIOS)
    ap.add_argument("--fault", action="store_true")
    ap.add_argument("--cold", action="store_true", help="begin with a cold start")
    a = ap.parse_args()
    print(f"Fake ELM327 + Suzuki ECU on 127.0.0.1:{a.port}  scenario={a.scenario}  (Ctrl+C to stop)")
    serve(port=a.port, scenario=a.scenario, fault=a.fault, cold=a.cold)

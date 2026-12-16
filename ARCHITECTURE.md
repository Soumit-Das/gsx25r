# GSX25R app: how the code fits together

A guide for any developer picking up this project. Read this first, then open the files: every file starts with a header explaining what it does, and every class and function has a short description.

## The big picture

The app is a **web dashboard served by a small Python server that runs inside the Android app**. The Kotlin code is a thin shell around it: it starts Python, shows the page full screen and gives the page access to phone features (Bluetooth, voice, battery, vibration).

```
 ┌──────────────────────────── Android app (one Activity) ─────────────────────────────┐
 │                                                                                      │
 │  MainActivity.kt ── full-screen WebView ── loads http://127.0.0.1:8250/              │
 │        │                    │                                                        │
 │        │                    └─ window.Android.*  ──►  Bridge.kt ──► Voice.kt (speech)│
 │        │                                                (battery, brightness, BT list)│
 │        ▼                                                                             │
 │  Backend.kt ──► Python (Chaquopy) ──► gsx_boot.run() ──► gsx/server.py (HTTP :8250)  │
 │                                                          │                           │
 │                                     core.py Reader thread│ (reads the bike 10x/s)    │
 │                                                          ▼                           │
 │                      Test ride:  emulator.py (fake ECU on 127.0.0.1:35000)           │
 │                      Real bike:  BtBridge.kt (127.0.0.1:35000 ◄──► Bluetooth ELM327) │
 └──────────────────────────────────────────────────────────────────────────────────────┘
                                                              │ K-line (Suzuki SDS)
                                                              ▼
                                                         Bike ECU (read only)
```

The Python code doesn't care whether it is talking to the fake ECU or the real one: both are a TCP socket on port 35000 that behaves like an ELM327 adapter. The same Python and HTML also run on a laptop (`python server.py --emulator`), which is handy for development.

## Folder map

| Path | What it is |
|---|---|
| `app/src/main/java/com/gsx25r/app/MainActivity.kt` | The only screen. Start-up order, full screen, orientation hint, permissions asked only when needed, demo/bike mode switch |
| `…/Backend.kt` | Starts Python on a background thread and waits until the server answers |
| `…/Bridge.kt` | `window.Android.*` functions the page can call (speak, listen, battery, brightness, vibrate, paired devices, mode) |
| `…/BtBridge.kt` | Bluetooth Classic (SPP) to the ELM327, exposed as a local TCP port |
| `…/Voice.kt` | Text-to-speech alerts and push-to-talk speech recognition |
| `app/src/main/assets/splash.html` | Logo intro animation shown while Python starts |
| `app/src/main/python/gsx_boot.py` | Python entry point called by Backend.kt; picks demo or bike mode and starts the server |
| `app/src/main/python/gsx/server.py` | HTTP server: serves the dashboard and the JSON API (route list in `Handler.do_GET` / `do_POST`) |
| `…/gsx/core.py` | Shared `State`, the `Reader` thread that talks to the bike, trips, replay, Byte Lab |
| `…/gsx/sds.py` | Suzuki SDS / KWP2000 protocol. **Read-only allow-list lives here** (`ALLOWED`) |
| `…/gsx/transport.py` | Line-based link to the ELM327 (serial port or TCP socket) |
| `…/gsx/decode.py` + `bikes/*.json` | Bike profile: which bytes of the ECU data block mean what, as small formulas |
| `…/gsx/metrics.py` | Settings + odometer, fuel-flow model, live km/L, 0-100 timers, service reminders, charging check, alerts |
| `…/gsx/ride.py` | Fuel left and range, Trip A/B, self-learning mileage coach, braking timers |
| `…/gsx/thermal.py` | Cooling fan model and cold-start warm-up guide |
| `…/gsx/journey.py` | Multi-day journeys: GPS distance (Kalman filtered), fuel stops, pump photos |
| `…/gsx/doctor.py` | Connection Doctor: tests adapter → cable → ECU step by step and explains failures |
| `…/gsx/mapdl.py` | Offline map download: copies one region out of the Protomaps world map (HTTP range requests) into `maps/<region>.pmtiles` |
| `…/gsx/nav.py` | Navigation: place search (Photon), routes (OSRM, car router: expressways with no two-wheelers are avoided), turn-by-turn guidance, voice prompts, rerouting, speed limits (road lookup), speed cameras (yours + OpenStreetMap, warnings ahead), traffic lights on the route, fuel/food along the route (Overpass), Test ride simulation |
| `…/gsx/tilepts.py` | Reads the offline map file directly (tiny vector-tile reader): traffic lights near a route, which named roads are expressways |
| `…/gsx/uistate.py` | The page's saved choices in a file, written at once (the app reopens exactly as it was left) |
| `…/gsx/group.py` | Group riding over your free Firebase project (REST, anonymous sign-in): live riders, messages, SOS, regroup point, leader/sweep, gap and stopped-rider alerts; `FIREBASE_RULES` |
| `…/gsx/float.html` | The floating map window's page (map + next turn), shown over other apps |
| `…/gsx/assets/map/` | Bundled map engine (MapLibre), PMTiles reader, Protomaps style, fonts, icons, and `map.js` (our shared map component). Licences in `NOTICE.txt` |
| `…/RideService.kt` | Foreground service: phone GPS → `/api/gps` (works with the screen off) and the floating map window over other apps |
| `…/gsx/emulator.py` | Fake ELM327 + ECU. `Manual` is the Test ride bike with realistic physics |
| `…/gsx/vision.py`, `assistant.py` | Optional Claude API features (pump photo reading, general voice questions). Need the user's own API key |
| `…/gsx/logsetup.py`, `paths.py` | Logging setup and where data/log files live |
| `…/gsx/dashboard.html` | The entire user interface (CSS, HTML, JavaScript in one file). Header comment explains its data flow |
| `…/gsx/assets/` | Bike photos, app icon, Inter font files |
| `app/build.gradle.kts` | Version number, release signing, Chaquopy (Python 3.13, pyserial) |
| `signing/` | **Private** release key. Never share or commit it; keep a backup (updates must be signed with the same key) |

## How data moves

1. **Reader thread** (`core.Reader.run`): connect → wake the ECU → read ECU id and fault codes → loop reading the ~50-byte live block (`21 08`) as fast as the K-line allows (about 4 per second in battery saver). It retries forever if the bike is off.
2. Every block goes to **`State.update_block`**, which decodes it (`decode.py` + bike JSON) and feeds every feature: fuel model, odometer totals, trip, eco coach, fan, warm-up, timers, alerts.
3. The page gets data two ways:
   - `GET /api/stream`: Server-Sent Events with a small frame (`State.live_frame`) 10 times a second. Drives the needles, numbers, gear and MID (`applyFrame()` in the page).
   - `GET /api/state`: the full `State.snapshot()`, polled once a second (`refresh()` → `S`). Everything else: tabs, settings, trips, alerts.
4. Buttons call `POST /api/...` and then refresh.

## Map and navigation

- **Offline map:** Settings → Offline map (or the Map tab) downloads a region once. `mapdl.py` reads the online world map's index, picks the region's tiles and writes `maps/south-india.pmtiles`. The page draws it with MapLibre through `/maps/...` (served with HTTP Range by `server.py`). One map element is moved between the Map tab, the MID map page and the pop-out (`rmPlace` in dashboard.html).
- **Position:** `RideService.kt` sends phone GPS to `POST /api/gps`; in a browser the page posts it instead (`gpsWant`). In Test ride with a route and no GPS, `nav.py` simulates riding along the route at the test bike's speed.
- **Guidance runs on the phone, in `nav.py`:** each fix is snapped onto the route → next turn, distance, ETA, % done, speed limit, off-route → reroute. The result rides along in the live stream (`f.nav`); the main page speaks prompts (`rmFrame`), the floating window never speaks.
- **Map look** (Map look tab → `map-look` in localStorage, shared with the floating window): style (Google-like day/night by default, dark, grey, AMOLED, satellite/hybrid via Esri imagery online), 3D buildings, tilt, zoom, labels, places, route colour, cameras. All in `assets/map/map.js` (`DEFAULT_LOOK`, `flavorFor`, `style`).
- **Map styles:** Soumit's favourite (Google colours + Apple-like 3D buildings + yellow flyovers with shadow and BRIDGE / FLYOVER labels, dashed UNDERPASS, traffic lights from the offline map, fewer places), Google day/night, EV cockpit, Sunlight, Dark, Grey, AMOLED, Satellite, Hybrid. Layer order matters: ground roads → 3D buildings → bridges/flyovers → labels, so no road shows through a building.
- **Bike-safe routes:** the public router is for cars. `nav._pick_bike_route` asks for alternatives and skips any that run on a road the offline map calls a motorway (e.g. Electronic City elevated expressway); if none avoids it, the preview card warns. The public server rejects `annotations=maxspeed`, so speed limits always come from the road lookup.
- **Online only for:** search, new routes/reroutes, fuel/food lists, satellite imagery, road speed limits without a route, OpenStreetMap cameras. Free OpenStreetMap services used lightly; nothing needs an account or API key.

## Group riding

- `group.py` talks to the rider's own Firebase project over HTTPS: anonymous sign-in (identitytoolkit / securetoken), Realtime Database REST. No SDK, no Cloud Functions, Spark plan (Rs 0).
- Tree: `groups/<6-letter code>/{meta, members/<uid>, live/<uid>, msgs/<pushid>}`. Rules (`group.FIREBASE_RULES`, also in the Group tab → Copy rules): members only; you write only your own member/live entry; messages add-only with your own uid.
- A background thread shares your position every 5 s (if sharing is on and the GPS fix is fresh) and polls the group every 4 s. Alerts (gap, stopped rider, SOS with alarm, regroup, messages) go out in `f.group.says`; the page speaks them in order (`groupFrame`). SOS sounds even with voice off.
- Riders, the regroup flag and SOS pins are DOM markers on the shared map (`GSXMap.setGroup`): Map tab, MID map, Group tab and floating window.
- Settings: `data/firebase.json` (pasted google-services.json) or `gsx/google-services.json` shipped in the APK (`GSX_FIREBASE` in gsx_boot.py). Sign-in: `data/group.json`. Neither goes into log bundles.
- Tests: `tests/test_group.py` against `tests/fake_firebase.py` (same membership rules).

## Where things are saved (on the phone: app-private storage)

| Data | File |
|---|---|
| Settings, odometer, fuel calibration, fill-ups, service reminders | `data/settings-<bike>.json` |
| Mileage coach learning | `data/eco-<bike>.json` |
| Trips | `data/trips/<id>.json` |
| Journeys and pump photos | `data/journeys/<id>/` |
| Byte Lab marks | `data/lab/` |
| Offline maps (shared by Test ride and bike mode) | `maps/` |
| Recent destinations | `data/nav.json` |
| Route being guided (resumed if the app is closed mid-ride, for 6 h) | `data/nav-active.json` |
| Screen choices: cluster layout, theme, saver, MID page, map look, last tab, voice... (both modes) | `ui-state.json` |
| Speed cameras (shared by both modes) | `maps/cameras.json` |
| Group riding: Firebase settings, sign-in, your name/colour/sharing | `data/firebase.json`, `data/group.json`, `data/group_prefs.json` |
| App log, raw adapter traffic, Doctor reports, ride CSVs | `logs/` |

Real bike data lives in `files/data`; the Test ride keeps its own copy in `files/demo/data`, so testing never mixes with real km. Per-phone display choices (screen layout, theme, saver, voice settings, last tab) are in the WebView's localStorage **and** in `ui-state.json` (`uistate.py`, `/api/ui`). Android's WebView writes localStorage to disk only every few seconds, so a change made just before the app was closed could be lost; `store.set()` in dashboard.html also sends each change to the file, written at once, and on start the file is read first and wins. Use `store.get/set` for any new choice (never `localStorage` directly) so it is kept too.

## Rules that must not be broken

- **Read-only towards the bike.** `sds.SdsSession.request()` refuses any service not in `ALLOWED` (start session, tester present, read ECU id, read data, read fault codes, stop). Never add clear-codes (`14`), write (`2E`/`3B`), routine control (`31`) or similar.
- **API key** is kept only in `data/settings-*.json`. It is never logged and is removed from the troubleshooting log bundle (`Settings.public()`).
- **Every number shown must be realistic** for the real bike: e.g. instant km/L is capped by `kmpl_max` in the bike profile (65 for the GSX25R) and shows COAST on fuel cut; the Test ride physics are tuned to real GSX25R figures (see `emulator.Manual`).
- **No manufacturer logos or trademark artwork** in the app: bike names are shown in the app's own lettering.
- **Permissions are asked only when a feature needs them** (location for GPS, microphone for voice, nearby devices for Bluetooth).

## Common changes

- **New live value from the ECU:** add a field to `bikes/gixxer_sf250_bs4.json` (`key`, `bytes`, `expr`, `min`/`max`, `unit`). Use the Byte Lab tab to find the bytes. It then appears in `S.live`; show it in the page with an element like `<b data-v="key"></b>` (and add its range to `DV_RANGE`).
- **New setting:** add a default to `metrics.DEFAULTS`, allow it in `server.SETTABLE`, and add an input in the Settings tab (`renderSettings()`).
- **New voice command:** add a `[pattern, reply function]` pair to `INTENTS` in dashboard.html.
- **New MID page:** add its HTML to `MT`, its values to `MIDV` and its name to `MID_PAGES`.

## Build and release

```
gradle assembleRelease -Pgsx.buildPython=C:\Path\To\python.exe
```
Needs JDK 17+, Android SDK 35 and Python 3.13 on the build machine. Output: `app/build/outputs/apk/release/app-release.apk`, signed with the key in `signing/`. Before each release, raise `versionCode` and `versionName` in `app/build.gradle.kts`.

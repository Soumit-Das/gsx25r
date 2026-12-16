# GSX25R — Android app

One app for rides and tours: the GSX25R dashboard, bike connection over Bluetooth (ELM327), offline map with turn-by-turn navigation and map styles (incl. Soumit's favourite), group riding (live riders, messages, SOS, regroup), voice, journeys and fuel. The social tab comes next (see the master feature plan doc).

**Group riding needs a one-time free Firebase project** (Group tab → setup steps). Only one person sets it up and shares google-services.json; friends just type the 6-letter ride code.

**Developers: start with [ARCHITECTURE.md](ARCHITECTURE.md)** for how the parts fit together, where data is saved and the rules that must not be broken. Every source file has a header comment and every function a short description.

## Install on the phone
1. Copy the latest `GSX25R-<version>.apk` to the phone (WhatsApp it to yourself as a *document*, or USB).
2. Tap it. Android asks to allow installs from that app (Files / WhatsApp): allow, then **Install**. A newer version installs over the old one and keeps your data.
3. Open **GSX25R**. Nothing is asked at first: location, microphone and nearby devices are asked only when you use GPS, voice or the bike connection.
4. It starts in **Test ride** mode (a fake bike you ride from on-screen buttons). To use the real bike: pair the ELM327 in the phone's Bluetooth settings (PIN 1234 or 0000), then in the app **Settings → Phone & bike connection → Use for bike**.

## How it is built
| Part | Where |
|---|---|
| Screen | `app/src/main/python/gsx/dashboard.html` (same dashboard as the laptop app) in a full-screen WebView |
| Engine (protocol, Connection Doctor, fuel, trips, coach…) | `app/src/main/python/gsx/*.py` (same Python as the laptop app), run on the phone with Chaquopy, serving `http://127.0.0.1:8250` |
| Bluetooth | `BtBridge.kt`: Bluetooth Classic SPP to the ELM327, exposed to the engine as `socket://127.0.0.1:35000` |
| Voice | `Voice.kt`: Android text-to-speech (helmet headset) + speech recognition for push-to-talk |
| Phone hooks for the page | `Bridge.kt` (`window.Android` in JavaScript): speak, listen, battery, brightness, paired devices, mode, vibrate |
| Start-up | `MainActivity.kt` (splash, WebView) + `Backend.kt` + `gsx_boot.py` |

The app is read-only towards the bike, like the laptop app: it never writes to the ECU or clears codes.

## Build it yourself (optional)
Needs JDK 17+, Android SDK 35, Python 3.13 on the build machine (Chaquopy compiles the Python with it).
```
gradle assembleRelease -Pgsx.buildPython=C:\Path\To\python.exe
```
Output: `app/build/outputs/apk/release/app-release.apk`, signed with your key in `signing/` (keep that folder private and backed up).

When the laptop dashboard changes, copy `GSX25R-diag/app/*.py`, `dashboard.html`, `bikes/` and `assets/` into `app/src/main/python/gsx/`.

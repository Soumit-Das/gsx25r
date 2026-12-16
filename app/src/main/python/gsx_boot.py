"""
Starts the GSX25R backend (the same Python code as the laptop app) inside the Android app.

The Kotlin side calls run() on a background thread. The dashboard is then served on
http://127.0.0.1:8250 (this phone only) and shown in the app's WebView.

mode "demo": Test ride: a fake GSX25R you ride from on-screen buttons. Its km, trips and learning are kept in
             files/demo, apart from the real bike's data in files/data.
mode "bike": talks to the ELM327 through the app's Bluetooth bridge on 127.0.0.1:35000.
"""
import os
import sys

import gsx


def run(files_dir, mode, port=8250):
    """Start the backend web server and block forever (called by Backend.kt on a background thread).

    files_dir: the app's private files folder. mode: "demo" (test ride emulator) or "bike" (real
    ELM327 via BtBridge). port: local HTTP port the WebView loads.
    """
    here = os.path.dirname(gsx.__file__)          # extracted to disk (extractPackages)
    if here not in sys.path:
        sys.path.insert(0, here)
    base = os.path.join(files_dir, "demo") if mode == "demo" else files_dir
    os.environ["GSX_DATA"] = os.path.join(base, "data")
    os.environ["GSX_LOGS"] = os.path.join(base, "logs")
    os.environ["GSX_MAPS"] = os.path.join(files_dir, "maps")      # offline maps: shared by Test ride and bike mode
    os.environ["GSX_UI"] = os.path.join(files_dir, "ui-state.json")  # screen choices (uistate.py): shared by both modes
    # Group riding: a google-services.json shipped inside the app (gsx/google-services.json) is used when the rider
    # hasn't pasted one in the Group tab. Missing file = riders paste it once (group.py).
    os.environ["GSX_FIREBASE"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gsx", "google-services.json")
    os.environ["GSX_ANDROID"] = "1"
    _first_run_defaults(here, os.environ["GSX_DATA"])
    args = ["server.py", "--no-browser", "--http", str(port)]
    args += ["--emulator", "--manual"] if mode == "demo" else ["--port", "socket://127.0.0.1:35000"]
    sys.argv = args
    import server                                   # noqa: E402  (after sys.path is set)
    server.main()


def _first_run_defaults(here, data):
    """First start on a phone: use Soumit's bike photo on the My Bike screen until another is chosen."""
    import json, shutil
    os.makedirs(data, exist_ok=True)
    photo, settings = os.path.join(data, "bike-photo.png"), os.path.join(data, "settings-gixxer_sf250_bs4.json")
    src = os.path.join(here, "default-bike-photo.png")
    if not os.path.exists(settings) and os.path.exists(src):
        shutil.copyfile(src, photo)
        with open(settings, "w", encoding="utf-8") as f:
            json.dump({"bike_photo": "bike-photo.png"}, f)

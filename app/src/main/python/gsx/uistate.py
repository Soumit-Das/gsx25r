"""
uistate.py - the page's own choices (cluster layout, theme, battery saver, MID page, map look, last tab...) kept in a
file on the phone, so the app reopens exactly as it was left.

Why: the page keeps these in the WebView's localStorage, but Android's WebView writes localStorage to disk only every
few seconds. If the app is swiped away or killed right after a change, the change was lost and the app came back with
the 4-dial cluster. Every change is now also sent here and written at once (atomic replace); on start the page loads
this file first and it wins over localStorage.

File: <app files>/ui-state.json (GSX_UI), shared by Test ride and bike mode - like localStorage, these are per-phone
display choices, not bike data. Plain {key: string value}.
"""
import json, os, threading

import paths

MAX_VALUE = 1_500_000          # one value (the family photo is the biggest, a small JPEG data URL)
MAX_TOTAL = 4_000_000
_lock = threading.Lock()


def _file():
    return os.environ.get("GSX_UI") or os.path.join(paths.data(), "ui-state.json")


def load():
    """All saved choices {key: value}; {} if none yet or the file is damaged."""
    try:
        with open(_file(), encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def update(set_=None, delete=None):
    """Apply changes and write the file at once. Values must be strings (as in localStorage). Returns key count."""
    with _lock:
        d = load()
        for k, v in (set_ or {}).items():
            if not isinstance(k, str) or not k or len(k) > 80:
                raise ValueError("bad key")
            v = v if isinstance(v, str) else json.dumps(v)
            if len(v) > MAX_VALUE:
                raise ValueError(f"value for {k} too big")
            d[k] = v
        for k in delete or []:
            d.pop(k, None)
        if sum(len(k) + len(v) for k, v in d.items()) > MAX_TOTAL:
            raise ValueError("too much saved")
        path = _file()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return len(d)

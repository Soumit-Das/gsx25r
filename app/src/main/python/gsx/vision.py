"""
Read a fuel-pump display (or receipt) photo and pull out amount, litres and price per litre.

Uses Claude's vision through the Anthropic API when an API key is set (Settings tab, or the
ANTHROPIC_API_KEY environment variable). Costs a fraction of a rupee per photo with a Haiku model.
Without a key the photo is still saved and you type the numbers yourself.

Request format: Messages API with a base64 image content block
(docs: https://platform.claude.com/docs/en/build-with-claude/vision).
"""
import base64, json, logging, os, re, urllib.error, urllib.request

log = logging.getLogger("vision")
API = "https://api.anthropic.com/v1/messages"
PROMPT = """This photo shows an Indian petrol-pump dispenser display, or a fuel receipt.
Read it and reply with ONLY this JSON, no other text:
{"amount": <rupees as number or null>, "litres": <volume in litres as number or null>,
 "price_per_l": <rate in rupees per litre as number or null>, "fuel": "petrol" | "diesel" | "unknown",
 "station": <brand/station name if visible, else null>, "confidence": "high" | "medium" | "low",
 "notes": <short note about anything unclear, else "">}
Dispensers usually show three rows: Sale/Amount (Rs), Volume/Litre (L), Rate/Price (Rs/L).
Digits on 7-segment displays: read carefully, don't guess hidden digits; use null if a value is unreadable."""


def api_key(settings):
    """Return the Anthropic API key from Settings, else from the ANTHROPIC_API_KEY environment
    variable, else ''. Never logged.
    """
    return (settings["anthropic_api_key"] or "").strip() or os.environ.get("ANTHROPIC_API_KEY", "").strip()


def available(settings):
    """True when an API key is configured, i.e. pump photos can be read automatically."""
    return bool(api_key(settings))


def extract(settings, image_bytes, media_type="image/jpeg", timeout=40):
    """Send a pump/receipt photo to Claude and return {amount, litres, price_per_l, warnings}.

    Missing values are filled from the other two (amount = litres x rate) by check(). image_bytes:
    the JPEG/PNG data; media_type must match it. Raises RuntimeError when no key is set or the API
    call fails.
    """
    key = api_key(settings)
    if not key:
        raise RuntimeError("no Anthropic API key set (Settings tab), so the photo can't be read automatically")
    body = {"model": settings["vision_model"], "max_tokens": 400,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                             "data": base64.b64encode(image_bytes).decode()}},
                {"type": "text", "text": PROMPT}]}]}
    req = urllib.request.Request(API, data=json.dumps(body).encode(), method="POST", headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        log.warning("vision API HTTP %s: %s", e.code, detail)
        raise RuntimeError(f"AI photo reading failed (HTTP {e.code}). Check the API key/model in Settings. {detail}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"AI photo reading needs internet: {e.reason}")
    text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError(f"AI reply was not JSON: {text[:200]}")
    return check(json.loads(m.group(0)))


def check(d):
    """Fill the missing third value and flag numbers that don't agree (amount ≈ litres x rate)."""
    num = lambda v: float(v) if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"\d+(\.\d+)?", v)) else None
    a, l, p = num(d.get("amount")), num(d.get("litres")), num(d.get("price_per_l"))
    warn = []
    if a and l and not p:
        p = round(a / l, 2)
    elif a and p and not l:
        l = round(a / p, 3)
    elif l and p and not a:
        a = round(l * p, 2)
    if a and l and p and abs(l * p - a) > max(2.0, 0.02 * a):
        warn.append(f"numbers don't add up: {l} L x ₹{p} = ₹{l * p:.2f}, display says ₹{a}. Please check.")
    if p and not (60 <= p <= 160):
        warn.append(f"price ₹{p}/L looks unusual for India. Please check.")
    d.update(amount=a, litres=l, price_per_l=p, warnings=warn)
    return d

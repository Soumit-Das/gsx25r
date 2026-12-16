"""
"Ask anything" for voice questions the app can't answer itself (news, general questions, places...).

Sends the question to Claude through the Anthropic API (same key as the pump-photo reader), with the
basic web search tool so answers can be current. The bike's live numbers go along as context, so
"can I reach Mysore on this fuel?" works too. Replies are kept to 1-2 short spoken sentences.
Costs a few paise per question with a Haiku model. Needs internet.
"""
import json, logging, urllib.error, urllib.request

import vision

log = logging.getLogger("assistant")

SYSTEM = """You are the voice co-rider inside a motorcycle dashboard app for a Suzuki Gixxer SF250 rider in India.
The rider hears your answer through a helmet headset while riding, so:
- Answer in one or two short, plain spoken sentences (under 45 words). No lists, no markdown, no URLs.
- Use km, km/h, °C, litres and rupees.
- If the question needs current information (news, weather, scores, opening hours), search the web.
- Use the bike data given in the context when it is relevant. Never invent bike numbers.
- If you can't answer safely or reliably, say so briefly."""


def ask(settings, question, context=None, city=None, timeout=45):
    """Ask Claude a general voice question and return a short spoken answer (str).

    settings: metrics.Settings (holds the API key + model). context: dict of live bike numbers to
    include. city: optional rider city for local answers. Raises RuntimeError if no API key is set
    or the request fails.
    """
    key = vision.api_key(settings)
    if not key:
        raise RuntimeError("Set your Anthropic API key in Settings to ask general questions.")
    loc = {"type": "approximate", "country": "IN", "timezone": "Asia/Kolkata"}
    if city:
        loc["city"] = city
    content = question if not context else f"Bike and ride data right now: {json.dumps(context)}\n\nRider asks: {question}"
    body = {"model": settings["vision_model"], "max_tokens": 400, "system": SYSTEM,
            "messages": [{"role": "user", "content": content}],
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 2, "user_location": loc}]}
    req = urllib.request.Request(vision.API, data=json.dumps(body).encode(), method="POST", headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        log.warning("assistant API HTTP %s: %s", e.code, detail)
        raise RuntimeError(f"The question could not be answered (HTTP {e.code}). Check the API key and model in Settings.")
    except urllib.error.URLError as e:
        raise RuntimeError(f"No internet, so I can't answer that right now ({e.reason}).")
    text, sources = [], []
    for b in resp.get("content", []):
        if b.get("type") == "text":
            text.append(b.get("text", ""))
            for c in b.get("citations") or []:
                if c.get("url") and c["url"] not in [s["url"] for s in sources]:
                    sources.append({"url": c["url"], "title": c.get("title", "")})
    answer = " ".join(t.strip() for t in text if t.strip())
    return {"answer": answer or "Sorry, I didn't get an answer.", "sources": sources[:3]}

"""ARGES backend: signed ElevenLabs sessions + Gemini scene analysis + safety decision."""
import base64, binascii, json, logging, os, time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
EL_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
EL_AGENT_ID = os.getenv("ELEVENLABS_AGENT_ID", "")

MAX_IMAGE_B64 = 1_500_000      # ~1.1 MB image
RATE_LIMIT = 12                # requests per minute per IP
MIN_CONFIDENCE = 0.6
GEMINI_TIMEOUT = 8.0

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("arges")

PROMPT = """You help a blind pedestrian. Look at this single camera frame taken from their chest height.
Return ONLY JSON with these keys:
- "hazards": list of short strings (vehicles, open drains, holes, steps, poles, people, animals, barriers, construction)
- "priority": "low" | "medium" | "high" (high = immediate danger within a few metres)
- "confidence": number 0 to 1 (how sure you are about the path and hazards; use low values for dark, blurry or blocked images)
- "action": one of "go", "wait", "stop", "step_left", "step_right", "unsure"
- "reason": one short sentence (max 15 words) explaining the action.
Be cautious. If vehicles are visible or the view is unclear, do not choose "go"."""

ACTIONS = {"go", "wait", "stop", "step_left", "step_right", "unsure"}
SPEECH = {
    "go": "It looks clear ahead, but stay alert.",
    "wait": "Wait.",
    "stop": "Stop.",
    "step_left": "Step slightly left.",
    "step_right": "Step slightly right.",
    "unsure": "I'm not sure. Please stop and wait, and use your cane.",
}

hits: dict[str, deque] = defaultdict(deque)   # in-memory; use Redis for multiple instances
client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client
    client = httpx.AsyncClient(timeout=GEMINI_TIMEOUT)
    yield
    await client.aclose()


app = FastAPI(title="ARGES", lifespan=lifespan)


class Frame(BaseModel):
    image: str  # base64 JPEG, no data: prefix


def rate_limit(request: Request):
    fwd = request.headers.get("x-forwarded-for", "")
    ip = fwd.split(",")[0].strip() or (request.client.host if request.client else "?")
    now = time.time()
    q = hits[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        raise HTTPException(429, "Too many requests. Please wait a moment.")
    q.append(now)


def decide(scene: dict) -> dict:
    """Safety rules. Defaults to stop/unsure whenever anything is doubtful."""
    try:
        confidence = float(scene.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0.0
    priority = scene.get("priority") if scene.get("priority") in {"low", "medium", "high"} else "high"
    action = scene.get("action") if scene.get("action") in ACTIONS else "unsure"
    hazards = [str(h)[:40] for h in (scene.get("hazards") or [])][:6] if isinstance(scene.get("hazards"), list) else []
    reason = str(scene.get("reason", ""))[:140]

    if confidence < MIN_CONFIDENCE:
        action, reason = "unsure", "The view is unclear."
    elif priority == "high" and action in {"go", "step_left", "step_right"}:
        action = "stop"
    elif priority == "high" and action == "unsure":
        action = "stop"

    speech = SPEECH[action]
    if reason and action != "unsure":
        speech = f"{speech} {reason}"
    return {"action": action, "priority": priority, "confidence": round(confidence, 2),
            "hazards": hazards, "reason": reason, "speech": speech}


def fallback(reason: str) -> dict:
    return decide({"action": "unsure", "priority": "medium", "confidence": 0, "hazards": [], "reason": reason})


@app.get("/api/health")
async def health():
    return {"ok": True, "configured": bool(GEMINI_API_KEY and EL_API_KEY and EL_AGENT_ID)}


@app.get("/api/session")
async def session(request: Request):
    rate_limit(request)
    if not (EL_API_KEY and EL_AGENT_ID):
        raise HTTPException(500, "ElevenLabs is not configured on the server.")
    try:
        r = await client.get(
            "https://api.elevenlabs.io/v1/convai/conversation/get-signed-url",
            params={"agent_id": EL_AGENT_ID}, headers={"xi-api-key": EL_API_KEY})
        r.raise_for_status()
        return {"signed_url": r.json()["signed_url"]}
    except Exception as e:
        log.error("signed url failed: %s", e)
        raise HTTPException(502, "Could not start a voice session.")


@app.post("/api/look")
async def look(frame: Frame, request: Request):
    rate_limit(request)
    t0 = time.time()
    if len(frame.image) > MAX_IMAGE_B64:
        raise HTTPException(413, "Image too large.")
    try:
        base64.b64decode(frame.image, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "Invalid image data.")
    if not GEMINI_API_KEY:
        raise HTTPException(500, "Gemini is not configured on the server.")

    body = {
        "contents": [{"parts": [{"text": PROMPT},
                                {"inline_data": {"mime_type": "image/jpeg", "data": frame.image}}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    try:
        r = await client.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": GEMINI_API_KEY}, json=body)
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        scene = json.loads(text)
        if not isinstance(scene, dict):
            raise ValueError("not an object")
        result = decide(scene)
    except Exception as e:
        log.error("gemini failed: %s", e)
        result = fallback("I could not analyse the view.")

    result["latency_ms"] = int((time.time() - t0) * 1000)
    log.info("look action=%s priority=%s conf=%s latency=%sms",
             result["action"], result["priority"], result["confidence"], result["latency_ms"])
    return JSONResponse(result)


app.mount("/", StaticFiles(directory=ROOT / "frontend", html=True), name="frontend")

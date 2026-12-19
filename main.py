"""Web app entry point. Render runs: uvicorn app.main:app --host 0.0.0.0 --port $PORT"""
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from .admin import router as admin_router
from .config import config
from .conversation import process_conversation, record_inbound, record_webform, send_first_text
from .db import init_db
from .services import get_services

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jgr")
EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    stop = None
    if config.run_background_loop:
        from .background import start_background
        stop = start_background()
    log.info("JGR text agent started (test_mode=%s, jobtread_writes=%s)", config.test_mode, config.jobtread_writes)
    yield
    if stop:
        stop.set()


app = FastAPI(title="JGR Text Agent", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=Path(__file__).with_name("static")), name="static")
app.include_router(admin_router)


@app.get("/health", response_class=PlainTextResponse)
def health():
    return "ok"


@app.post("/twilio/sms")
async def twilio_sms(request: Request, background: BackgroundTasks):
    form = dict((await request.form()).items())
    url = config.public_base_url + "/twilio/sms"
    if not get_services().sms.valid_signature(url, form, request.headers.get("X-Twilio-Signature", "")):
        log.warning("rejected text webhook with a bad Twilio signature")
        raise HTTPException(403, "bad signature")
    n_media = int(form.get("NumMedia") or 0)
    media = [form[f"MediaUrl{i}"] for i in range(n_media) if form.get(f"MediaUrl{i}")]
    conv_id = record_inbound(form.get("From", ""), form.get("Body", ""), form.get("MessageSid"), media)
    if conv_id == -1:
        background.add_task(_send_reset_confirmation, form.get("From", ""))
    elif conv_id:
        background.add_task(process_conversation, conv_id, get_services())
    # Reply right away with an empty response; the real reply is sent separately once Claude has answered.
    return Response(EMPTY_TWIML, media_type="application/xml")


def _send_reset_confirmation(phone: str) -> None:
    try:
        get_services().sms.send(phone, "Test conversation reset. Text anything to start over as a new customer.")
    except Exception:
        log.exception("reset confirmation failed")


@app.post("/webform")
async def webform(request: Request, background: BackgroundTasks, x_webform_secret: str = Header(default="")):
    if not config.webform_secret or not secrets.compare_digest(x_webform_secret, config.webform_secret):
        raise HTTPException(403, "bad secret")
    if "json" in request.headers.get("content-type", ""):
        data = await request.json()
    else:
        data = dict((await request.form()).items())
    conv_id = record_webform(data)
    if not conv_id:
        raise HTTPException(400, "a valid phone number is required")
    background.add_task(send_first_text, conv_id, get_services())
    return {"ok": True}

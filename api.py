# FastAPI: routes, endpoints, contracts
## Entrada e saída da aplicação.
## Recebe requisições e devolve respostas.

from fastapi import FastAPI, Request, Response, HTTPException, Depends, Header
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
import secrets
import hmac, hashlib
import uvicorn
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from pydantic import BaseModel
import whatsapp
import sentinel_erros
import tracing
import asyncio
import os
from dotenv import load_dotenv
from openai_realtime import create_openai_realtime_session
from rag import rag_pipeline
from graph import send_message_to_ai
import json
import uuid

load_dotenv()
sentinel_erros.install()

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
security = HTTPBasic()
# The routes behind a password take their limit from default_limits, applied by the
# middleware BEFORE the auth check: a wrong password also counts, so nobody gets
# unlimited guesses. (@limiter.limit only runs after the dependencies passed.)
limiter = Limiter(key_func=get_remote_address, default_limits=["10/minute"])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
# added before ProxyHeadersMiddleware so that one runs first and the limiter sees the real IP
# not SlowAPIASGIMiddleware: it repeats the headers on every piece and kills any streamed answer
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="10.0.1.0/24")


class ChatRequest(BaseModel):
    message: str
    reply_to: str


class RealtimeQueryRequest(BaseModel):
    message: str
    session_id: str
    user_words: str = ""
    turn_id: str = ""


class RealtimeTurn(BaseModel):
    session_id: str
    turn_id: str
    user: str = ""
    assistant: str = ""
    error: str = ""


# -----Helpers-----
def verify_page_auth(credentials: HTTPBasicCredentials = Depends(security)):
    correct_password = secrets.compare_digest(
        credentials.password.encode(), os.getenv("FRONTEND_PASSWORD").encode()
    )
    if not correct_password:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )


def verify_whatsapp_chat_token(x_chat_secret: str = Header()):
    """
    Security | Checks the request to "/chat" for the X-Chat-Secret header and
    matches it against CHAT_API_SECRET, so only the caller holding that secret
    can reach the agent. Nothing here is specific to whatever sends the message.
    """

    # compare_digest takes the same time wherever the first wrong character is, so the
    # response time does not leak how much of the secret was right. Bytes, because it
    # refuses a str with non-ASCII characters.
    expected_secret = os.getenv("CHAT_API_SECRET")
    if not hmac.compare_digest(x_chat_secret.encode(), expected_secret.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")


def question_for_agent(request: str, user_words: str) -> str:
    """
    The voice model rewrites the question before asking the agent, and the rewrite drifts:
    "which projects do I have today?" became "list tasks due today, with deadlines and
    priorities". The user's own words go along, and they win.
    """
    if not user_words:
        return request
    return (
        f"The user's exact words: {user_words}\n\n"
        f"How the voice assistant passed it on: {request}\n\n"
        "Answer the user's exact words. Use the assistant's version only for what they leave "
        "implicit (who \"it\" is, a name the transcription got wrong)."
    )


async def stream_realtime_response(query: RealtimeQueryRequest):
    asked = question_for_agent(query.message, query.user_words)
    turn = {"id": query.turn_id or str(uuid.uuid4()), "name": "voice"}
    if query.user_words:
        turn["input"] = query.user_words
    async for chunk in tracing.recorded(
        send_message_to_ai(asked, query.session_id),
        asked=asked,
        session_id=query.session_id,
        trace=turn,
    ):
        yield json.dumps(chunk) + "\n"


# -----Endpoints-----


@app.get("/health")
@limiter.limit("10/minute")
async def health(request: Request):
    return {"message": "API Healthy and Working"}


@app.post("/chat", dependencies=[Depends(verify_whatsapp_chat_token)])
async def chat(request: Request, message: ChatRequest):
    async for airesponse in tracing.recorded(
        send_message_to_ai(message.message, message.reply_to),
        asked=message.message,
        session_id=message.reply_to,
        trace={"id": str(uuid.uuid4()), "name": "whatsapp", "input": message.message},
    ):
        if airesponse["type"] != "metadata":
            await whatsapp.send_to_whatsapp(
                message=airesponse["content"], number=message.reply_to
            )
    return {"message": f"AI successfully responded to {message.reply_to}"}


@app.post("/ragsync")
@limiter.limit("30/minute")
async def ragsync(request: Request):

    body = await request.body()
    key = request.headers.get("X-Hub-Signature-256")

    gh_webhook_secret = os.getenv("GITHUB_WEBHOOK_SECRET")
    expected_hash = (
        "sha256="
        + hmac.new(gh_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    )

    if key is not None and hmac.compare_digest(key, expected_hash):
        response = await asyncio.to_thread(rag_pipeline)
        return {"message": response}
    else:
        raise HTTPException(status_code=401, detail="Invalid signature")
    


@app.post("/realtime/query", dependencies=[Depends(verify_page_auth)])
async def realtime_query(request: Request, message: RealtimeQueryRequest):
    return StreamingResponse(
        stream_realtime_response(message),
        media_type="application/x-ndjson",
        headers={"X-Accel-Buffering": "no"},  # nginx: pass each piece on right away
    )


@app.post("/realtime/turn", dependencies=[Depends(verify_page_auth)], status_code=204)
async def realtime_turn(request: Request, turn: RealtimeTurn):
    """
    The spoken side of a turn only exists in the browser (it talks to OpenAI directly):
    the widget reports here what the user said and what was answered out loud.
    """
    trace = {"id": turn.turn_id, "sessionId": turn.session_id, "name": "voice"}
    if turn.user:
        trace["input"] = turn.user
    if turn.assistant or turn.error:
        trace["output"] = turn.assistant or f"ERROR: {turn.error}"
    events = [("trace-create", trace)]
    if turn.error:
        events.append(("event-create", {
            "traceId": turn.turn_id, "name": "voice error", "level": "ERROR", "statusMessage": turn.error,
        }))
    tracing.record(*events)


@app.post("/realtime/new_session", dependencies=[Depends(verify_page_auth)])
async def realtime_new_session(request: Request) -> str:
    """
    Creates OpenAI realtime api Session
    Returns a 10min session key to be used for browser to open WEBRTC connection
    """

    session = await create_openai_realtime_session()
    return session


# "no-cache" = keep it, but ask if it changed before using it. Without it the browser guesses how
# long the file is good for: on 2026-12-28 a new page ran with the script of two months before.
ALWAYS_CHECK = {"Cache-Control": "no-cache"}


@app.get("/mnemosyne/app.js", dependencies=[Depends(verify_page_auth)])
async def widget_js(request: Request):
    return FileResponse("mnemosyne/app.js", media_type="application/javascript", headers=ALWAYS_CHECK)


@app.get("/mnemosyne", dependencies=[Depends(verify_page_auth)])
async def widget_page(request: Request):
    return FileResponse("mnemosyne/index.html", headers=ALWAYS_CHECK)

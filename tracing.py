"""Records every conversation in Langfuse: what the user said, what was searched, what came back
and what was answered. One trace per turn, grouped by session.

Plain HTTP on the ingestion API, sent in the background: Langfuse being slow or down never delays
or breaks an answer. Without LANGFUSE_HOST in the environment (local runs, tests) nothing is sent.
"""

import asyncio
import logging
import os
import uuid
from datetime import datetime, timezone

import httpx

ENVIRONMENT = "personal_agent"
_sending: set[asyncio.Task] = set()  # asyncio only keeps weak references to running tasks


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _send(batch: list[dict]) -> None:
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                os.environ["LANGFUSE_HOST"] + "/api/public/ingestion",
                auth=(os.environ["LANGFUSE_PUBLIC_KEY"], os.environ["LANGFUSE_SECRET_KEY"]),
                json={"batch": batch},
            )
        response.raise_for_status()
        # 207: accepted as a request, but each event can still be refused on its own
        if errors := response.json().get("errors"):
            raise ValueError(errors)
    except Exception:
        logging.getLogger(__name__).exception("conversation not recorded in Langfuse")


def record(*events: tuple[str, dict]) -> None:
    """Send (type, body) events, e.g. ("trace-create", {...}), without waiting for them."""
    if not os.getenv("LANGFUSE_HOST"):
        return
    batch = [
        {
            "id": str(uuid.uuid4()),
            "timestamp": now(),
            "type": kind,
            "body": {"id": str(uuid.uuid4()), "environment": ENVIRONMENT, **body},
        }
        for kind, body in events
    ]
    task = asyncio.create_task(_send(batch))
    _sending.add(task)
    task.add_done_callback(_sending.discard)


async def recorded(answer_stream, *, asked: str, session_id: str, trace: dict):
    """Pass an agent answer through untouched, piece by piece, and record it when it ends.

    `trace` is the turn it belongs to; sending the same id again completes that trace.
    """
    lookup = {"id": str(uuid.uuid4()), "traceId": trace["id"], "name": "agent", "input": asked, "startTime": now()}
    calls = []  # one generation per model call: the stream closes each with a "metadata" piece
    said, answer, started = [], "", now()
    try:
        async for piece in answer_stream:
            if piece["type"] == "metadata":
                usage = piece["content"]
                calls.append(("generation-create", {
                    "traceId": trace["id"],
                    "parentObservationId": lookup["id"],
                    "name": "model",
                    "model": piece.get("model"),
                    "startTime": started,
                    "endTime": now(),
                    "output": said,
                    "usageDetails": {"input": usage.get("input_tokens", 0), "output": usage.get("output_tokens", 0)},
                }))
                said, started = [], now()
            elif piece["type"] != "thinking":
                said.append(piece["content"])
                if piece["type"] in ("final_answer", "error"):
                    answer += piece["content"]
            yield piece
    finally:
        # also runs when the agent breaks midway or the browser leaves
        ended = {"output": answer or None, "endTime": now()}
        if not answer:
            ended |= {"level": "ERROR", "statusMessage": "ended without an answer"}
        record(
            ("trace-create", {"sessionId": session_id, **trace}),
            ("span-create", {**lookup, **ended}),
            *calls,
        )

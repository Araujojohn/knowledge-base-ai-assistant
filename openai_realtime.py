import os
from dotenv import load_dotenv
from prompts import (
    openai_realtimeapi_prompt,
    openai_realtimeapi_tool_description,
    openai_realtimeapi_tool_name,
    openai_realtimeapi_tool_args_description,
)
import httpx


load_dotenv()
client = httpx.AsyncClient()
openai_api_key = os.getenv("OPENAI_API_TOKEN")


LOOK_UP_FIRST = f"""
LOOK UP FIRST
Anything about the user — their day, tasks, projects, goals, plans, people, history, what they should do — is answered from their notes. Call `{openai_realtimeapi_tool_name}` before answering, even when you could give generic advice: advice that ignores their own data is a wrong answer. Pass the question on as they asked it, without adding deadlines, dates or priorities they didn't mention.
A list they ask for is always looked up, even if it was just answered: the lookup is what puts it on their screen, formatted.
Skip the lookup only for small talk and for questions that have nothing to do with them.
"""


async def create_openai_realtime_session() -> str:
    "Calls the OpenAI Realtime API to initialize a session"

    url = "https://api.openai.com/v1/realtime/client_secrets"

    headers = {
        "Authorization": f"Bearer {openai_api_key}",
    }

    params = {
        "session": {
            "type": "realtime",
            "model": "gpt-realtime-2.1",
            "audio": {
                "output": {"voice": "marin"},
                "input": {
                    "transcription": {"model": "gpt-transcribe"},
                    "turn_detection": {
                        "type": "server_vad",
                        "silence_duration_ms": 900,
                    },
                },
            },
            "instructions": openai_realtimeapi_prompt + LOOK_UP_FIRST,
            "tools": [
                {
                    "type": "function",
                    "name": openai_realtimeapi_tool_name,
                    "description": openai_realtimeapi_tool_description,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "request": {
                                "type": "string",
                                "description": openai_realtimeapi_tool_args_description,
                            }
                        },
                        "required": ["request"],
                    },
                }
            ],
        },
        "expires_after": {"anchor": "created_at", "seconds": 600},
    }

    response = await client.post(url=url, headers=headers, json=params)

    response.raise_for_status()
    result = response.json()["value"]

    return result

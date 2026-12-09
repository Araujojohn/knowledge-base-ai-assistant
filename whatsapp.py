"""Manda a resposta do agente pro WhatsApp pelo Evolution (gateway próprio, instância "alertas").
Desde 09/12/2026; antes era a AVISA. EVOLUTION_URL é o endereço interno do CapRover."""
import os

import httpx
from dotenv import load_dotenv

client = httpx.AsyncClient(timeout=30)
load_dotenv()

INSTANCIA = "alertas"


async def send_to_whatsapp(message: str, number: str):
    response = await client.post(
        f"{os.environ['EVOLUTION_URL']}/message/sendText/{INSTANCIA}",
        headers={"apikey": os.environ["EVOLUTION_API_KEY"]},
        json={"number": str(number), "text": message.replace("**", "*")},
    )
    response.raise_for_status()
    return response

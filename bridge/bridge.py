"""Bridge between an ESP32 and Fish Audio Realtime (realtime-1-mini).

The device sends and receives raw 16 kHz PCM in binary WebSocket frames. Everything heavy lives
here instead of on the microcontroller: the Fish API key, JSON, base64, tools, turn state and
session limits. The wire protocol is in the README.

    pip install -r requirements.txt
    FISH_API_KEY=... DEVICE_TOKEN=... python bridge.py
"""

import asyncio
import base64
import hmac
import json
import logging
import os
import time

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

RATE = 16000  # Hz, 16-bit mono PCM in both directions; must match SAMPLE_RATE in the firmware
MAX_FRAME = 1280  # bytes (40 ms): the largest audio frame the device ever receives

FISH_URL = os.environ.get("FISH_URL", "wss://api.fish.audio/v1/realtime?model=realtime-1-mini")
FISH_API_KEY = os.environ.get("FISH_API_KEY", "")
DEVICE_TOKEN = os.environ.get("DEVICE_TOKEN", "")
VOICE_ID = os.environ.get("VOICE_ID", "")  # a Fish Audio voice ID; empty uses the default voice
INSTRUCTIONS = os.environ.get(
    "INSTRUCTIONS",
    "You are a voice assistant running on a small device with a speaker and one light. "
    "Keep every reply to one or two short sentences.",
)
GREET = os.environ.get("GREET", "1") == "1"  # the agent speaks first when a session opens
# A speaker next to a microphone with no echo cancellation makes the agent hear and interrupt
# itself, so by default the bridge sends Fish silence while the agent talks. Set HALF_DUPLEX=0
# on hardware with echo cancellation to let the caller talk over the agent.
HALF_DUPLEX = os.environ.get("HALF_DUPLEX", "1") == "1"
ECHO_TAIL_S = 0.5  # keep the mic muted this long after a reply, while the device's buffer plays out
IDLE_S = float(os.environ.get("IDLE_S", "60"))  # end a session with no speech for this long
MAX_SESSION_S = float(os.environ.get("MAX_SESSION_S", "600"))  # Fish bills per connected second

log = logging.getLogger("bridge")


async def set_led(device, on: bool):
    await device.send(f"Dled={int(bool(on))}")  # the firmware acts on it; nothing comes back
    return {"ok": True}


# Tools run here, not on the device. To add one: write the function, then add its schema below.
TOOLS = {"set_led": set_led}
TOOL_SCHEMAS = [
    {
        "type": "function",
        "name": "set_led",
        "description": "Turn the light on the device on or off.",
        "parameters": {
            "type": "object",
            "properties": {"on": {"type": "boolean"}},
            "required": ["on"],
        },
    }
]


def session_update():
    pcm = {"type": "audio/pcm", "rate": RATE}
    session = {
        "type": "realtime",
        "instructions": INSTRUCTIONS,
        "tools": TOOL_SCHEMAS,
        "audio": {"input": {"format": pcm}, "output": {"format": pcm}},
    }
    if VOICE_ID:
        session["audio"]["output"]["voice"] = VOICE_ID
    return {"type": "session.update", "session": session}


def check_token(connection, request):
    given = request.headers.get("Authorization", "")
    if not hmac.compare_digest(given.encode(), f"Bearer {DEVICE_TOKEN}".encode()):
        log.warning("rejected a device with a bad token from %s", connection.remote_address[0])
        return connection.respond(401, "bad device token\n")


async def handle(device):
    log.info("device connected, opening a Fish session")
    try:
        try:
            fish = await connect(FISH_URL, additional_headers={"Authorization": f"Bearer {FISH_API_KEY}"})
        except InvalidStatus as exc:  # 401 bad key, 402 no credit, 429 concurrency limit
            log.error("Fish refused the connection: HTTP %s", exc.response.status_code)
            await device.send(f"Efish_http_{exc.response.status_code}")
            return
        async with fish:
            await run_session(device, fish)
    except (ConnectionClosed, OSError) as exc:
        log.info("connection lost: %s", exc)
    finally:
        await device.close()
        log.info("session ended")


async def run_session(device, fish):
    speaking = False  # agent audio is on its way to the speaker
    quiet_until = 0.0  # mic stays muted until then (half duplex)
    last_activity = time.monotonic()

    async def to_fish(event):
        await fish.send(json.dumps(event))

    async def uplink():
        async for frame in device:
            if not isinstance(frame, bytes):
                continue
            if HALF_DUPLEX and (speaking or time.monotonic() < quiet_until):
                frame = bytes(len(frame))  # silence, so Fish still gets a continuous stream
            await to_fish({"type": "input_audio_buffer.append", "audio": base64.b64encode(frame).decode()})

    async def downlink():
        nonlocal speaking, quiet_until, last_activity
        odd = b""  # half a sample left over from the previous delta
        async for raw in fish:
            event = json.loads(raw)
            kind = event["type"]
            if kind == "response.output_audio.delta":
                if not speaking:
                    speaking = True
                    await device.send("S")
                pcm = odd + base64.b64decode(event["delta"])
                whole = len(pcm) & ~1
                odd = pcm[whole:]
                for start in range(0, whole, MAX_FRAME):
                    await device.send(pcm[start : min(start + MAX_FRAME, whole)])
            elif kind == "input_audio_buffer.speech_started":
                last_activity = time.monotonic()
                await device.send("F")  # the caller took the floor: drop buffered playback
            elif kind == "response.function_call_arguments.done":
                # shortcut: awaited inline, so a slow tool stalls the audio; run slow tools in a task
                try:
                    result = await TOOLS[event["name"]](device, **json.loads(event["arguments"] or "{}"))
                except Exception as exc:  # the model wrote the name and arguments, so expect bad ones
                    result = {"error": repr(exc)}
                log.info("tool %s(%s) -> %s", event["name"], event["arguments"], result)
                await to_fish(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "function_call_output",
                            "call_id": event["call_id"],
                            "output": json.dumps(result),
                        },
                    }
                )
            elif kind == "response.done":
                response = event["response"]
                if speaking:
                    quiet_until = time.monotonic() + ECHO_TAIL_S
                speaking = False
                last_activity = time.monotonic()
                tool_calls = any(item["type"] == "function_call" for item in response["output"])
                # After tool calls the agent continues by itself in a new response: the turn isn't over.
                if response["status"] != "completed" or not tool_calls:
                    await device.send("L")
            elif kind == "response.output_audio_transcript.delta":
                log.info("agent: %s", event["delta"])
            elif kind == "error":
                log.error("Fish error: %s", event["error"])
                await device.send(f"E{event['error'].get('code', 'error')}")

    async def idle():
        while speaking or time.monotonic() - last_activity < IDLE_S:
            await asyncio.sleep(1)
        log.info("no speech for %.0f s", IDLE_S)

    await to_fish(session_update())
    if GREET:
        await to_fish({"type": "response.create"})
    await device.send("L")
    tasks = [asyncio.create_task(job()) for job in (uplink, downlink, idle)]
    done, pending = await asyncio.wait(tasks, timeout=MAX_SESSION_S, return_when=asyncio.FIRST_COMPLETED)
    if not done:
        log.info("session reached MAX_SESSION_S (%.0f s)", MAX_SESSION_S)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    for task in done:
        task.result()  # re-raise whatever ended the session, for the log in handle()


async def main():
    if not FISH_API_KEY or not DEVICE_TOKEN:
        raise SystemExit("Set FISH_API_KEY and DEVICE_TOKEN (see the README)")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    host, port = os.environ.get("HOST", "0.0.0.0"), int(os.environ.get("PORT", "8765"))
    # max_size bounds what an untrusted device can make the bridge buffer: 100 ms of audio is 3200 bytes.
    async with serve(handle, host, port, process_request=check_token, max_size=8192):
        log.info("listening on ws://%s:%d", host, port)
        await asyncio.get_running_loop().create_future()


if __name__ == "__main__":
    asyncio.run(main())

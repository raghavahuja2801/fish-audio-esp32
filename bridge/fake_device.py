"""Stands in for the ESP32, so you can try the bridge from a laptop before flashing anything.

    DEVICE_TOKEN=... python fake_device.py question.wav

It speaks the same protocol as the firmware: waits for the agent's greeting, asks the question in
the WAV file (16 kHz, mono, 16-bit), and saves everything the agent says to reply.wav.
Without a WAV file it only records the greeting.
"""

import argparse
import asyncio
import os
import wave

from websockets.asyncio.client import connect

RATE = 16000
FRAME = 640  # bytes: 20 ms, what the firmware sends


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("wav", nargs="?", help="the caller's question: 16 kHz mono 16-bit WAV")
    parser.add_argument("--url", default="ws://127.0.0.1:8765")
    parser.add_argument("--no-greeting", action="store_true", help="the bridge runs with GREET=0")
    args = parser.parse_args()

    question = b""
    if args.wav:
        with wave.open(args.wav, "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
                raise SystemExit("Convert it first: ffmpeg -i in.wav -ar 16000 -ac 1 -c:a pcm_s16le question.wav")
            question = wav.readframes(wav.getnframes())

    asking = asyncio.Event()  # set once the greeting is over
    if args.no_greeting:
        asking.set()

    async def microphone(ws):
        loop = asyncio.get_running_loop()
        start, sent, at = loop.time(), 0, 0
        while True:  # like a real mic: never stops, sends silence when nobody talks
            frame = bytes(FRAME)
            if asking.is_set() and at < len(question):
                frame = question[at : at + FRAME].ljust(FRAME, b"\0")
                at += FRAME
            await ws.send(frame)
            sent += 1
            await asyncio.sleep(max(0.0, start + sent * 0.02 - loop.time()))

    replies_wanted = (not args.no_greeting) + bool(question)
    if not replies_wanted:
        parser.error("with --no-greeting, give a WAV file: nothing would make the agent speak")
    headers = {"Authorization": f"Bearer {os.environ['DEVICE_TOKEN']}"}
    async with connect(args.url, additional_headers=headers) as ws:
        mic = asyncio.create_task(microphone(ws))
        try:
            with wave.open("reply.wav", "wb") as reply:
                reply.setnchannels(1)
                reply.setsampwidth(2)
                reply.setframerate(RATE)
                spoke = False
                async for message in ws:
                    if isinstance(message, bytes):
                        reply.writeframes(message)
                        continue
                    print("control:", message)
                    if message == "S":
                        spoke = True
                    elif message == "L" and spoke:  # the agent finished a reply
                        spoke = False
                        asking.set()
                        replies_wanted -= 1
                        if replies_wanted == 0:
                            break
                    elif message.startswith("E"):
                        raise SystemExit(f"bridge error: {message[1:]}")
        finally:
            mic.cancel()
            await asyncio.gather(mic, return_exceptions=True)
    print("saved reply.wav")


if __name__ == "__main__":
    asyncio.run(main())

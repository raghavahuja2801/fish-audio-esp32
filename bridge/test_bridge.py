"""Runs the bridge against a scripted stand-in for Fish Realtime. No API key or network needed.

    python -m unittest test_bridge
"""

import asyncio
import base64
import json
import unittest

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus

import bridge


def b64(data):
    return base64.b64encode(data).decode()


class BridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fish_got = asyncio.Queue()  # events the bridge sent to "Fish"
        self.fish_say = asyncio.Queue()  # events "Fish" sends to the bridge

        async def fake_fish(ws):
            self.fish_auth = ws.request.headers["Authorization"]

            async def talk():
                while True:
                    await ws.send(json.dumps(await self.fish_say.get()))

            talking = asyncio.create_task(talk())
            try:
                async for raw in ws:
                    self.fish_got.put_nowait(json.loads(raw))
            finally:
                talking.cancel()

        fish = await serve(fake_fish, "127.0.0.1", 0)
        self.addAsyncCleanup(self.stop, fish)
        bridge.FISH_URL = f"ws://127.0.0.1:{fish.sockets[0].getsockname()[1]}"
        bridge.FISH_API_KEY, bridge.DEVICE_TOKEN = "fish-key", "device-token"
        bridge.GREET, bridge.HALF_DUPLEX, bridge.ECHO_TAIL_S = True, True, 0.0

        server = await serve(bridge.handle, "127.0.0.1", 0, process_request=bridge.check_token)
        self.addAsyncCleanup(self.stop, server)
        self.url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    @staticmethod
    async def stop(server):
        server.close()
        await server.wait_closed()

    def device(self, token="device-token"):
        return connect(self.url, additional_headers={"Authorization": f"Bearer {token}"})

    async def got(self):
        return await asyncio.wait_for(self.fish_got.get(), 2)

    async def test_bad_token_is_refused(self):
        with self.assertRaises(InvalidStatus) as caught:
            async with self.device("wrong"):
                pass
        self.assertEqual(caught.exception.response.status_code, 401)

    async def test_a_conversation(self):
        async with self.device() as device:
            # The session is configured before any audio, and the agent greets first.
            update = await self.got()
            self.assertEqual(self.fish_auth, "Bearer fish-key")
            self.assertEqual(update["type"], "session.update")
            audio = update["session"]["audio"]
            self.assertEqual(audio["input"]["format"], {"type": "audio/pcm", "rate": 16000})
            self.assertEqual(audio["output"]["format"], {"type": "audio/pcm", "rate": 16000})
            self.assertEqual((await self.got())["type"], "response.create")
            self.assertEqual(await device.recv(), "L")

            # Mic audio reaches Fish as base64 JSON.
            await device.send(b"\x01\x02" * 320)
            append = await self.got()
            self.assertEqual(append["type"], "input_audio_buffer.append")
            self.assertEqual(base64.b64decode(append["audio"]), b"\x01\x02" * 320)

            # Agent audio reaches the device as "S" then small binary frames, with odd byte
            # counts carried over so samples never split across frames.
            pcm = bytes(range(256)) * 12  # 3072 bytes
            self.fish_say.put_nowait({"type": "response.output_audio.delta", "delta": b64(pcm[:1501])})
            self.fish_say.put_nowait({"type": "response.output_audio.delta", "delta": b64(pcm[1501:])})
            self.assertEqual(await device.recv(), "S")
            frames = [await device.recv() for _ in range(4)]
            self.assertEqual(b"".join(frames), pcm)
            self.assertTrue(all(len(f) <= bridge.MAX_FRAME and len(f) % 2 == 0 for f in frames))

            # While the agent talks, the mic is replaced with silence (half duplex).
            await device.send(b"\x01\x02" * 320)
            self.assertEqual(base64.b64decode((await self.got())["audio"]), bytes(640))

            # A tool call runs on the bridge: the device gets a command, Fish gets the result,
            # and the turn stays open (no "L") because the agent will continue.
            self.fish_say.put_nowait(
                {
                    "type": "response.function_call_arguments.done",
                    "call_id": "call_1",
                    "name": "set_led",
                    "arguments": '{"on": true}',
                }
            )
            self.assertEqual(await device.recv(), "Dled=1")
            output = (await self.got())["item"]
            self.assertEqual(output["type"], "function_call_output")
            self.assertEqual(output["call_id"], "call_1")
            self.assertEqual(json.loads(output["output"]), {"ok": True})
            done = {"type": "response.done", "response": {"status": "completed", "output": [{"type": "function_call"}]}}
            self.fish_say.put_nowait(done)

            # A tool the model invented comes back as an error instead of ending the session.
            self.fish_say.put_nowait(
                {"type": "response.function_call_arguments.done", "call_id": "call_2", "name": "nope", "arguments": ""}
            )
            self.assertIn("error", json.loads((await self.got())["item"]["output"]))

            # The caller interrupts: flush. The reply ends: listening, and the mic is live again.
            self.fish_say.put_nowait({"type": "input_audio_buffer.speech_started"})
            self.assertEqual(await device.recv(), "F")
            done["response"]["output"] = [{"type": "message"}]
            self.fish_say.put_nowait(done)
            self.assertEqual(await device.recv(), "L")
            await device.send(b"\x03\x04" * 320)
            self.assertEqual(base64.b64decode((await self.got())["audio"]), b"\x03\x04" * 320)

    async def test_idle_session_is_closed(self):
        bridge.IDLE_S = 0.1
        self.addCleanup(setattr, bridge, "IDLE_S", 60.0)
        async with self.device() as device:
            self.assertEqual(await device.recv(), "L")
            await asyncio.wait_for(device.wait_closed(), 3)


if __name__ == "__main__":
    unittest.main()

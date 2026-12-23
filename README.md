# Fish Audio on an ESP32

A voice agent on an ESP32-S3: press a button, talk, and
[Fish Realtime](https://docs.fish.audio/api-reference/endpoint/websocket/realtime) (`realtime-1-mini`)
answers through the speaker and can call tools that act on the device.

The microcontroller does as little as possible. It streams raw microphone audio over one WebSocket
and plays whatever comes back. A small bridge on your server does the rest.

```mermaid
flowchart LR
    Device["ESP32-S3<br>I2S mic and speaker"] <-->|"raw PCM frames,<br>one-letter control messages"| Bridge["bridge.py<br>on your server"]
    Bridge <-->|"OpenAI Realtime protocol:<br>JSON, base64 audio"| Fish["Fish Realtime"]
    Bridge <--> Tools["Your tools"]
```

## Why a bridge

Fish Realtime speaks the OpenAI Realtime protocol: JSON events with base64 audio, tool schemas, and
a response lifecycle the client has to track. That is a lot to parse in a few hundred kilobytes of
RAM. With the bridge in between:

| On the device                                           | On the bridge                                        |
| ------------------------------------------------------- | ---------------------------------------------------- |
| Fixed-size binary audio frames, 1280 bytes at most      | JSON, base64, events up to 240 KiB                   |
| Five one-letter control messages                        | Turn state, tool-call continuations, error handling  |
| A device token                                          | The Fish API key                                     |
| A button (or wake word) that opens and closes a session | Idle and maximum-duration limits on the paid session |
| Nothing                                                 | Mic muting while the agent talks, tools              |

The firmware builds to about 1.15 MB of flash and uses about 50 KB of static RAM plus a 32 KB
playback buffer.

## Run the bridge

Python 3.10 or later (tested on 3.12).

```bash
cd bridge
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

export FISH_API_KEY="your_fish_api_key"
export DEVICE_TOKEN="$(openssl rand -hex 16)"; echo "$DEVICE_TOKEN"
python bridge.py
```

Then try it without any hardware. `fake_device.py` speaks the same protocol as the firmware: it waits
for the greeting, asks the question in `question.wav` ("Hey, can you turn the light on please?"),
and saves the agent's speech.

```bash
# second terminal, same DEVICE_TOKEN
python fake_device.py question.wav
```

```text
control: L
control: S        <- greeting
control: L
control: F
control: S
control: Dled=1   <- the agent called the set_led tool
control: S
control: L
saved reply.wav
```

`python -m unittest test_bridge` runs the bridge against a scripted stand-in for Fish, with no key
or network.

### Bridge settings

All are environment variables.

| Variable        | Default               | Meaning                                                                          |
| --------------- | --------------------- | -------------------------------------------------------------------------------- |
| `FISH_API_KEY`  | required              | Stays on the server. A scoped key needs `realtime:write`.                        |
| `DEVICE_TOKEN`  | required              | Shared secret the device sends as `Authorization: Bearer`.                       |
| `INSTRUCTIONS`  | a short device prompt | The agent's system prompt.                                                       |
| `VOICE_ID`      | Fish default voice    | A Fish Audio voice ID (32 hex characters), cloned voices included.               |
| `GREET`         | `1`                   | The agent speaks first when a session opens. `0`: it waits for the caller.       |
| `HALF_DUPLEX`   | `1`                   | Mute the mic while the agent talks. See [Echo and barge-in](#echo-and-barge-in). |
| `IDLE_S`        | `60`                  | Close a session after this many seconds without speech.                          |
| `MAX_SESSION_S` | `600`                 | Close any session after this long.                                               |
| `HOST`, `PORT`  | `0.0.0.0`, `8765`     | Where the bridge listens.                                                        |

Fish Realtime is billed per second while a connection is open, silence included ($1.20 per hour).
That is why a session only exists between a button press and the end of the conversation, and why
the bridge enforces the two limits above whatever the firmware does.

Tools live in `bridge.py`: add a function to `TOOLS` and its JSON schema to `TOOL_SCHEMAS`. The
example, `set_led`, sends the device a command and answers Fish straight away.

## Flash the firmware

Parts for the reference build: an ESP32-S3-DevKitC-1, an INMP441 I2S microphone, and a MAX98357A
I2S amplifier with a small speaker.

| Signal     | ESP32-S3 | INMP441     | MAX98357A |
| ---------- | -------- | ----------- | --------- |
| Bit clock  | GPIO 5   | SCK         | BCLK      |
| Word clock | GPIO 4   | WS          | LRC       |
| Mic data   | GPIO 6   | SD          |           |
| Amp data   | GPIO 7   |             | DIN       |
| Power      | 3V3      | VDD         | VIN       |
| Ground     | GND      | GND and L/R | GND       |

1. In the Arduino IDE, install the `esp32` board package by Espressif and the `WebSockets` library by
   Markus Sattler.
2. Copy `firmware/fish_voice/config.example.h` to `config.h`. Fill in your 2.4 GHz Wi-Fi, the
   address of the computer running the bridge, and the same `DEVICE_TOKEN`.
3. Select **ESP32S3 Dev Module** and upload `fish_voice.ino`.
4. Open the serial monitor at 115200 baud. When it says `Ready`, press the BOOT button and talk.
   Press it again to hang up.

With `arduino-cli`: `arduino-cli compile --fqbn esp32:esp32:esp32s3 firmware/fish_voice`.

## Wire protocol

One WebSocket per conversation. The device connects to `ws://BRIDGE_HOST:PORT/` with
`Authorization: Bearer <DEVICE_TOKEN>`; a wrong token gets HTTP 401. Opening the socket opens the
Fish session and closing it, from either side, ends it.

Audio is 16-bit little-endian PCM, mono, 16 kHz, in both directions.

| Direction        | Frame       | Meaning                                                                                                  |
| ---------------- | ----------- | -------------------------------------------------------------------------------------------------------- |
| Device to bridge | binary      | Microphone audio. Send it continuously, silence included, 20 to 100 ms per frame. The firmware sends 20. |
| Bridge to device | binary      | Audio to play: at most 1280 bytes (40 ms), always whole samples.                                         |
| Bridge to device | text `L`    | Listening: the session is ready, or the agent finished its turn.                                         |
| Bridge to device | text `S`    | The agent started speaking.                                                                              |
| Bridge to device | text `F`    | Flush: the caller took the floor, drop audio that hasn't played yet.                                     |
| Bridge to device | text `D...` | A command from a tool, such as `Dled=1`.                                                                 |
| Bridge to device | text `E...` | An error code, for the log.                                                                              |

The device never sends text frames, and the only control message it must act on is `F`.

## Porting to your board

- **Audio codec** (TLV320AIC and similar): set `I2S_MCLK_PIN`, set `MIC_GAIN` to 1, and initialise
  the codec over I2C before `setupAudio()`. The codec driver is not included. `setupAudio()` uses
  16-bit samples in 32-bit slots, which the INMP441 needs; remove that line if your codec is set up
  for 16-bit slots.
- **Sample rate**: Fish accepts and produces 8 to 48 kHz. Change `SAMPLE_RATE` in the firmware and
  `RATE` in `bridge.py` together.
- **Wake word**: call `startSession()` from your detector instead of from the button. It is not
  included.
- **TLS**: the sample uses plain `ws://`, which is only suitable for a bench network. Put the bridge
  behind a TLS reverse proxy and define `BRIDGE_ROOT_CA` in `config.h` to use `wss://`.

### Echo and barge-in

A speaker next to a microphone makes the agent hear itself and interrupt its own reply. With
`HALF_DUPLEX=1` (the default) the bridge sends Fish silence while the agent is talking, so the
caller cannot talk over it. On hardware with acoustic echo cancellation, set `HALF_DUPLEX=0`: Fish
then handles interruptions itself and the bridge sends `F` when the caller cuts in.

## Status

- The bridge has unit tests and was run against the live Fish API on 2026-12-23 through
  `fake_device.py`: greeting, a spoken question, a `set_led` tool call, and the spoken confirmation.
- The firmware compiles for ESP32-S3 with `esp32` core 4.0.0 and `WebSockets` 2.7.2, and its
  WebSocket handshake was checked against the bridge. It has not yet been run on a board, so expect
  to adjust pins, gain and the codec setup on real hardware.

For production you would also want: one token per device instead of a shared secret, certificate
checks on by default, non-blocking sends when Wi-Fi stalls (see the `shortcut:` comments in the
code), and Wi-Fi provisioning instead of compiled-in credentials.

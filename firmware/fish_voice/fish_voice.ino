// A Fish Audio voice agent on an ESP32-S3: I2S mic and speaker, one WebSocket to the bridge.
//
// Press the button to start a conversation and again to end it; the bridge also ends it after a
// silence. While it is open, the mic streams to the bridge as raw PCM and whatever comes back is
// played. No JSON, base64 or API key on the device.
//
// Board package: "esp32" by Espressif, 3.x or later. Library: "WebSockets" by Markus Sattler.
// Wiring, setup and the wire protocol: README.
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <driver/i2s_std.h>
#include <freertos/FreeRTOS.h>
#include <freertos/stream_buffer.h>

#include "config.h"  // copy config.example.h

const uint32_t SAMPLE_RATE = 16000;  // 16-bit mono both ways; must match RATE in bridge.py
const size_t MIC_FRAME = 640;        // bytes sent per WebSocket frame: 20 ms
const size_t PLAY_BUFFER = 32000;    // bytes: 1 s. The bridge sends audio about 0.1 s ahead of playback, in pieces up to 0.32 s
const uint32_t CONNECT_TIMEOUT_MS = 10000;

WebSocketsClient ws;
i2s_chan_handle_t micChannel, speakerChannel;
StreamBufferHandle_t playBuffer;
volatile bool flushPlayback = false;
bool sessionOpen = false;  // from the button press until the socket closes
bool connected = false;
uint32_t sessionStarted = 0;

void setupAudio() {
  // One I2S port in full duplex: mic and speaker share the bit clock and word select.
  i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
  channel.auto_clear = true;  // send silence, not stale samples, when there is nothing to play
  ESP_ERROR_CHECK(i2s_new_channel(&channel, &speakerChannel, &micChannel));

  i2s_std_config_t std = {
    .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE),
    .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
    .gpio_cfg = {
      .mclk = (gpio_num_t)I2S_MCLK_PIN,
      .bclk = (gpio_num_t)I2S_BCLK_PIN,
      .ws = (gpio_num_t)I2S_WS_PIN,
      .dout = (gpio_num_t)I2S_SPEAKER_PIN,
      .din = (gpio_num_t)I2S_MIC_PIN,
      .invert_flags = {},
    },
  };
  // 16-bit samples in 32-bit slots: the INMP441 needs 64 clocks per frame and puts its top bits
  // first, and the MAX98357A ignores the padding. A codec set up for 16-bit slots wants this removed.
  std.slot_cfg.slot_bit_width = I2S_SLOT_BIT_WIDTH_32BIT;
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(speakerChannel, &std));  // mono goes out on both slots
  std.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;  // an INMP441 with L/R tied to ground talks in the left slot
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(micChannel, &std));
  ESP_ERROR_CHECK(i2s_channel_enable(speakerChannel));
  ESP_ERROR_CHECK(i2s_channel_enable(micChannel));
}

// Its own task, because writing to I2S blocks while the speaker catches up, and the main loop
// must keep reading the mic meanwhile.
void playbackTask(void *) {
  static uint8_t chunk[MIC_FRAME];
  for (;;) {
    size_t length = xStreamBufferReceive(playBuffer, chunk, sizeof chunk, pdMS_TO_TICKS(20));
    if (flushPlayback) {  // the caller interrupted, or the session ended: drop what hasn't played
      while (xStreamBufferReceive(playBuffer, chunk, sizeof chunk, 0)) {}
      flushPlayback = false;
      continue;
    }
    size_t written;
    if (length) i2s_channel_write(speakerChannel, chunk, length, &written, portMAX_DELAY);
  }
}

// Text frames from the bridge: one letter, then optional text.
void onControl(const char *message) {
  switch (message[0]) {
    case 'L': Serial.println("Listening"); break;
    case 'S': Serial.println("Agent speaking"); break;
    case 'F': flushPlayback = true; break;
    case 'D':  // a command from a tool on the bridge, e.g. "Dled=1"
      if (!strncmp(message + 1, "led=", 4)) digitalWrite(LED_PIN, message[5] == '1');
      break;
    case 'E': Serial.printf("Bridge error: %s\n", message + 1); break;
  }
}

void onWebSocket(WStype_t type, uint8_t *payload, size_t length) {
  switch (type) {
    case WStype_CONNECTED:
      connected = true;
      Serial.println("Session open");
      break;
    case WStype_DISCONNECTED:
      Serial.println(connected ? "Session ended" : "The bridge refused the connection: check DEVICE_TOKEN");
      endSession();
      break;
    case WStype_BIN:
      // Whole frames only, so a full buffer drops audio instead of splitting a sample.
      if (length % 2 == 0 && xStreamBufferSpacesAvailable(playBuffer) >= length) {
        xStreamBufferSend(playBuffer, payload, length, 0);
      }
      break;
    case WStype_TEXT:
      if (length) onControl((const char *)payload);  // the library null-terminates text frames
      break;
    default: break;
  }
}

void endSession() {
  sessionOpen = false;  // the main loop stops calling ws.loop(), so the library doesn't reconnect
  connected = false;
  flushPlayback = true;
}

void startSession() {  // a wake word would call this instead of the button
#ifdef BRIDGE_ROOT_CA
  ws.beginSslWithCA(BRIDGE_HOST, BRIDGE_PORT, "/", BRIDGE_ROOT_CA, "");
#else
  // shortcut: plain ws://, so the token and audio are readable on the network; fine on a bench
  // LAN, define BRIDGE_ROOT_CA for anything else
  ws.begin(BRIDGE_HOST, BRIDGE_PORT, "/", "");
#endif
  ws.setExtraHeaders("Authorization: Bearer " DEVICE_TOKEN);
  sessionOpen = true;
  sessionStarted = millis();
  Serial.println("Connecting to the bridge");
}

bool buttonPressed() {
  static bool wasDown = false;
  static uint32_t changed = 0;
  bool isDown = digitalRead(BUTTON_PIN) == LOW;
  if (isDown == wasDown || millis() - changed < 50) return false;  // 50 ms debounce
  wasDown = isDown;
  changed = millis();
  return isDown;
}

void setup() {
  Serial.begin(115200);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  pinMode(LED_PIN, OUTPUT);

  playBuffer = xStreamBufferCreate(PLAY_BUFFER, 1);
  setupAudio();
  xTaskCreate(playbackTask, "playback", 4096, nullptr, 5, nullptr);

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_NAME, WIFI_PASSWORD);
  WiFi.setSleep(false);  // Wi-Fi power saving delays audio by up to 100 ms at a time
  Serial.print("Joining " WIFI_NAME);
  while (WiFi.status() != WL_CONNECTED) {
    delay(250);
    Serial.print('.');
  }
  ws.onEvent(onWebSocket);
  Serial.println("\nReady: press the button to talk");
}

void loop() {
  if (buttonPressed()) {
    if (!sessionOpen) startSession();
    else {
      ws.disconnect();  // fires WStype_DISCONNECTED if the socket was open
      endSession();     // and this covers a press while still connecting
    }
  }
  if (!sessionOpen) {
    delay(10);
    return;
  }

  ws.loop();
  if (!connected) {
    if (sessionOpen && millis() - sessionStarted > CONNECT_TIMEOUT_MS) {
      endSession();
      Serial.println("Could not reach the bridge: check BRIDGE_HOST and BRIDGE_PORT");
    }
    return;
  }

  // Blocks until 20 ms of audio has arrived, which paces the loop.
  static int16_t mic[MIC_FRAME / 2];
  size_t length = 0;
  i2s_channel_read(micChannel, mic, sizeof mic, &length, portMAX_DELAY);
  for (size_t i = 0; i < length / 2; i++) mic[i] = constrain(mic[i] * MIC_GAIN, INT16_MIN, INT16_MAX);
  // shortcut: sendBIN blocks for up to 5 s if Wi-Fi stalls and the TCP buffer fills; for
  // production, drop frames instead when the socket isn't writable
  ws.sendBIN((uint8_t *)mic, length);
}

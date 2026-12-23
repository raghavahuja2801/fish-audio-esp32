// Copy to config.h (git ignores it) and fill in. The ESP32 only joins 2.4 GHz networks.
#define WIFI_NAME "your-wifi"
#define WIFI_PASSWORD "your-password"

#define BRIDGE_HOST "192.168.1.10"  // the computer running bridge.py
#define BRIDGE_PORT 8765
#define DEVICE_TOKEN "change-me"  // the same value as DEVICE_TOKEN on the bridge

// For a bridge behind TLS (wss://): set BRIDGE_PORT to 443 and give the server's root CA in PEM.
// #define BRIDGE_ROOT_CA "-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----\n"

// One I2S port, shared clocks. Defaults suit an ESP32-S3-DevKitC-1.
#define I2S_BCLK_PIN 5
#define I2S_WS_PIN 4
#define I2S_MIC_PIN 6                 // data in: INMP441 SD, or the codec's DOUT
#define I2S_SPEAKER_PIN 7             // data out: MAX98357A DIN, or the codec's DIN
#define I2S_MCLK_PIN I2S_GPIO_UNUSED  // most codecs need a master clock; the INMP441 and MAX98357A don't

#define MIC_GAIN 4  // software gain: a bare MEMS mic is quiet. Use 1 for a codec with its own gain

#define BUTTON_PIN 0         // the BOOT button
#define LED_PIN LED_BUILTIN  // what the agent's set_led tool switches; any GPIO with an LED works

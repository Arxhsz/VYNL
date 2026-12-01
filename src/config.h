#pragma once
#include <Arduino.h>
#include <driver/gpio.h>

#define VYNL_VERSION "0.14.0"
#define ENC_CLK_PIN D0
#define ENC_DT_PIN D1
#define ENC_SW_PIN D2
#define BUZZER_PIN D3
#define OLED_SDA_PIN D4
#define OLED_SCL_PIN D5
// D6 / GPIO16 is deliberately unused.
constexpr gpio_num_t STATUS_LED_RED_PIN = GPIO_NUM_6;  // Underside MTCK pad, not header D6.
constexpr gpio_num_t STATUS_LED_BLUE_PIN = GPIO_NUM_7; // Underside MTDO pad, not header D7.
// The red die has a 5.1 kOhm series resistor. Do not PWM either LED channel:
// switching on this shared physical assembly has coupled into the ADC path.
constexpr bool STATUS_LED_STREAM_PURPLE = true; // Static GPIO levels only; never PWM.
constexpr gpio_num_t ADC_BCK_PIN = GPIO_NUM_18;
constexpr gpio_num_t ADC_LRC_PIN = GPIO_NUM_17;
constexpr gpio_num_t ADC_OUT_PIN = GPIO_NUM_19;
constexpr gpio_num_t ADC_SCK_PIN = GPIO_NUM_20;
constexpr uint32_t SAMPLE_RATE = 48000;
constexpr size_t AUDIO_FRAMES = 240;      // 5 ms; multiple of 3 for C6 packed DMA.
constexpr size_t AUDIO_QUEUE_BLOCKS = 12; // Hard limit: 60 ms backlog.
constexpr uint16_t STREAM_PORT = 5004;
// HELLO is sent twice per second. Ten seconds tolerates transient uplink loss
// without needlessly resetting an otherwise continuous UDP session.
constexpr uint32_t RECEIVER_TIMEOUT_MS = 10000;

// Network audio is S16LE. NORMAL defaults to 0 dB unity to avoid cumulative
// clipping with the desktop output gain. RAW remains exact 0 dB unity. These
// explicit Q15 steps replace the old destructive 96x program gain.
// Cycle order: 0 dB → +3 dB → +6 dB → −3 dB → −6 dB → (wrap)
constexpr int32_t NORMAL_GAIN_Q15 = 32768;        //  0 dB, default (unity)
constexpr int32_t NORMAL_GAIN_BOOST_Q15 = 46341;  // +3 dB
constexpr int32_t NORMAL_GAIN_MAX_Q15 = 65536;    // +6 dB
constexpr int32_t NORMAL_GAIN_UNITY_Q15 = 32768;  //  0 dB (alias for cycle wrap)
constexpr int32_t NORMAL_GAIN_STEP_Q15 = 23198;   // -3 dB
constexpr int32_t NORMAL_GAIN_MIN_Q15 = 16423;    // -6 dB


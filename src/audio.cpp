#include "audio.h"
#include "diag_math.h"
#include "pcm.h"
#include <cmath>
#include <cstring>
#include <driver/i2s_std.h>
#include <esp_timer.h>
#include <esp_task_wdt.h>

namespace {
i2s_chan_handle_t rx = nullptr;
QueueHandle_t queue = nullptr;
StaticQueue_t queueControl;
alignas(4) uint8_t queueStorage[AUDIO_QUEUE_BLOCKS * sizeof(AudioBlock)];
portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
AudioStats stats;
uint8_t dma[AUDIO_FRAMES * 6];
AudioBlock block;
TaskHandle_t captureTask = nullptr;

bool IRAM_ATTR overflow(i2s_chan_handle_t, i2s_event_data_t *, void *) {
    portENTER_CRITICAL_ISR(&mux);
    ++stats.overflows;
    portEXIT_CRITICAL_ISR(&mux);
    return false;
}
void capture(void *) {
    // Subscribed to the task watchdog: every pass is bounded by the 100 ms
    // read timeout, so a 5 s stall means the I2S driver is wedged.
    const bool watched = esp_task_wdt_add(nullptr) == ESP_OK;
    size_t filled = 0;
    uint32_t sequence = 0;
    AudioWindow window;
    int64_t start = esp_timer_get_time();
    for (;;) {
        if (watched)
            esp_task_wdt_reset();
        const int64_t blockStart = esp_timer_get_time();
        size_t n = 0;
        esp_err_t err = i2s_channel_read(rx, dma + filled, sizeof(dma) - filled, &n, 100);
        filled += n; // Preserve partial reads, even on timeout; never slip a frame.
        if (err == ESP_ERR_TIMEOUT) {
            portENTER_CRITICAL(&mux);
            ++stats.timeouts;
            portEXIT_CRITICAL(&mux);
        } else if (err != ESP_OK) {
            portENTER_CRITICAL(&mux);
            ++stats.errors;
            portEXIT_CRITICAL(&mux);
            vTaskDelay(pdMS_TO_TICKS(10));
        }
        if (filled != sizeof(dma))
            continue;
        filled = 0;
        block.sequence = sequence++;
        block.capturedMs = millis();
        uint32_t blockPeaks[2] = {};
        // Integer-only per-sample work: decode, |x|, peak, x^2, sum(x), near-FS.
        for (size_t i = 0; i < AUDIO_FRAMES * 2; ++i) {
            const int32_t value = decode24(dma + i * 3);
            block.samples[i] = value;
            const uint32_t magnitude = value < 0 ? uint32_t(-value) : uint32_t(value);
            const unsigned ch = i & 1;
            window.add(ch, value, magnitude);
            if (magnitude > blockPeaks[ch])
                blockPeaks[ch] = magnitude;
        }
        const bool dropped = xQueueSend(queue, &block, 0) != pdTRUE;
        window.frames += AUDIO_FRAMES;
        const int64_t now = esp_timer_get_time();
        const bool publish = now - start >= 1000000;
        AudioWindowResult result;
        if (publish)
            result = finishWindow(window); // sqrt/divide once per second only.
        const uint32_t stackFree = uint32_t(uxTaskGetStackHighWaterMark(nullptr));
        portENTER_CRITICAL(&mux);
        stats.frames += AUDIO_FRAMES;
        stats.queueDrops += dropped;
        const uint32_t blockUs = uint32_t(esp_timer_get_time() - blockStart);
        if (blockUs > stats.maxBlockUs)
            stats.maxBlockUs = blockUs;
        stats.stackFreeBytes = stackFree;
        for (unsigned ch = 0; ch < 2; ++ch) {
            stats.raw[ch] = raw24(dma + ch * 3);
            stats.decoded[ch] = block.samples[ch];
            // Fast attack and gentle decay give the UI motion without adding DSP
            // to the audio sent over the network.
            stats.level[ch] = max(blockPeaks[ch], stats.level[ch] * 7 / 8);
        }
        if (publish) {
            stats.fps = float(double(result.frames) * 1000000 / (now - start));
            for (unsigned ch = 0; ch < 2; ++ch) {
                stats.peak[ch] = result.peak[ch];
                stats.rms[ch] = result.rms[ch];
                stats.dc[ch] = result.dc[ch];
            }
            stats.nearFullScale1s = result.nearFullScale;
            stats.nearFullScaleTotal += result.nearFullScale;
            memcpy(stats.preview, dma, sizeof(stats.preview));
        }
        portEXIT_CRITICAL(&mux);
        if (publish) {
            start = now;
            window.reset();
        }
    }
}
} // namespace
QueueHandle_t audioQueue() { return queue; }
AudioStats audioSnapshot() {
    portENTER_CRITICAL(&mux);
    AudioStats copy = stats;
    portEXIT_CRITICAL(&mux);
    return copy;
}
bool startPCM1808() {
    queue = xQueueCreateStatic(AUDIO_QUEUE_BLOCKS, sizeof(AudioBlock), queueStorage, &queueControl);
    i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_AUTO, I2S_ROLE_MASTER);
    chan.dma_desc_num = 8; // 40 ms DMA reserve independent of network/UI.
    chan.dma_frame_num = AUDIO_FRAMES;
    esp_err_t err = i2s_new_channel(&chan, nullptr, &rx);
    bool enabled = false;
    if (err == ESP_OK) {
        i2s_std_config_t cfg = {};
        cfg.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE);
        cfg.clk_cfg.mclk_multiple = I2S_MCLK_MULTIPLE_256;
        cfg.slot_cfg =
            I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_24BIT, I2S_SLOT_MODE_STEREO);
        cfg.slot_cfg.slot_bit_width = I2S_SLOT_BIT_WIDTH_32BIT;
        cfg.slot_cfg.ws_width = 32; // The helper uses valid bits (24), not physical slot width.
        cfg.gpio_cfg.mclk = ADC_SCK_PIN;
        cfg.gpio_cfg.bclk = ADC_BCK_PIN;
        cfg.gpio_cfg.ws = ADC_LRC_PIN;
        cfg.gpio_cfg.dout = I2S_GPIO_UNUSED;
        cfg.gpio_cfg.din = ADC_OUT_PIN;
        err = i2s_channel_init_std_mode(rx, &cfg);
    }
    if (err == ESP_OK) {
        i2s_event_callbacks_t callbacks = {};
        callbacks.on_recv_q_ovf = overflow;
        err = i2s_channel_register_event_callback(rx, &callbacks, nullptr);
    }
    if (err == ESP_OK) {
        err = i2s_channel_enable(rx);
        enabled = err == ESP_OK;
    }
    if (err == ESP_OK) {
        portENTER_CRITICAL(&mux);
        stats.running = true;
        portEXIT_CRITICAL(&mux);
        if (xTaskCreate(capture, "audio_capture", 4096, nullptr, 5, &captureTask) == pdPASS)
            return true;
        err = ESP_ERR_NO_MEM;
    }
    Serial.printf("I2S initialization failed: %s\n", esp_err_to_name(err));
    if (enabled) {
        esp_err_t cleanup = i2s_channel_disable(rx);
        if (cleanup != ESP_OK)
            Serial.printf("I2S disable: %s\n", esp_err_to_name(cleanup));
    }
    if (rx) {
        esp_err_t cleanup = i2s_del_channel(rx);
        if (cleanup != ESP_OK)
            Serial.printf("I2S delete: %s\n", esp_err_to_name(cleanup));
        rx = nullptr;
    }
    portENTER_CRITICAL(&mux);
    stats.running = false;
    ++stats.errors;
    portEXIT_CRITICAL(&mux);
    return false;
}


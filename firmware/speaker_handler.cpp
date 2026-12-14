/**
 * Speaker Handler - I2S TX to the on-board MAX98357 amplifier.
 *
 * DFRobot DFR1154: BCLK GPIO 45, LRC (WS) GPIO 46, DIN GPIO 42.
 * Playback is 16 kHz mono 16-bit. The slots are written as stereo (the sample
 * duplicated) so it does not matter whether the amplifier's SD pin selects the
 * left or the right channel.
 */

#include "speaker_handler.h"
#include "config.h"

#ifdef INCLUDE_SPEAKER

#include "board_config.h"
#include <math.h>
#include <driver/i2s_std.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <freertos/task.h>
#include <esp_heap_caps.h>

namespace {

struct PlayJob {
    int16_t* samples;   // owned, freed by the task
    size_t   count;
    int32_t  gain;      // 0..256
};

QueueHandle_t g_queue = NULL;
TaskHandle_t g_task = NULL;
volatile bool g_busy = false;       // set when a job is accepted, cleared when it is finished
volatile uint32_t g_played = 0;
volatile uint32_t g_rejected = 0;
volatile uint32_t g_lastError = 0;

constexpr size_t kChunkFrames = 256;   // stereo frames written per i2s_channel_write
constexpr uint32_t kTailSilenceMs = 120;

bool openChannel(i2s_chan_handle_t* out) {
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_AUTO, I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;   // underrun plays silence, not the last DMA buffer again
    i2s_chan_handle_t tx = NULL;
    esp_err_t err = i2s_new_channel(&chan_cfg, &tx, NULL);
    if (err != ESP_OK) { g_lastError = err; return false; }

    i2s_std_config_t std_cfg = {
        .clk_cfg  = I2S_STD_CLK_DEFAULT_CONFIG(SPEAKER_SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = (gpio_num_t)SPK_I2S_BCLK,
            .ws   = (gpio_num_t)SPK_I2S_LRC,
            .dout = (gpio_num_t)SPK_I2S_DOUT,
            .din  = I2S_GPIO_UNUSED,
            .invert_flags = { .mclk_inv = false, .bclk_inv = false, .ws_inv = false },
        },
    };
    err = i2s_channel_init_std_mode(tx, &std_cfg);
    if (err == ESP_OK) err = i2s_channel_enable(tx);
    if (err != ESP_OK) {
        g_lastError = err;
        i2s_del_channel(tx);
        return false;
    }
    *out = tx;
    return true;
}

void closeChannel(i2s_chan_handle_t tx) {
    i2s_channel_disable(tx);
    i2s_del_channel(tx);
}

void playJob(const PlayJob& job) {
    i2s_chan_handle_t tx = NULL;
    if (!openChannel(&tx)) {
        Serial.printf("[speaker] I2S open failed: 0x%x\n", (unsigned)g_lastError);
        return;
    }

    int16_t frame[kChunkFrames * 2];
    size_t pos = 0;
    while (pos < job.count) {
        size_t n = job.count - pos;
        if (n > kChunkFrames) n = kChunkFrames;
        for (size_t i = 0; i < n; i++) {
            int32_t s = ((int32_t)job.samples[pos + i] * job.gain) >> 8;
            if (s > 32767) s = 32767;
            if (s < -32768) s = -32768;
            frame[2 * i] = frame[2 * i + 1] = (int16_t)s;
        }
        size_t written = 0;
        esp_err_t err = i2s_channel_write(tx, frame, n * 4, &written, 1000);
        if (err != ESP_OK) { g_lastError = err; break; }
        pos += n;
    }

    // Let the DMA drain, then a little silence so the amplifier does not click on stop.
    memset(frame, 0, sizeof(frame));
    uint32_t silenceFrames = SPEAKER_SAMPLE_RATE * kTailSilenceMs / 1000;
    while (silenceFrames > 0) {
        size_t n = silenceFrames > kChunkFrames ? kChunkFrames : silenceFrames;
        size_t written = 0;
        if (i2s_channel_write(tx, frame, n * 4, &written, 1000) != ESP_OK) break;
        silenceFrames -= n;
    }
    closeChannel(tx);
}

void speakerTask(void*) {
    PlayJob job;
    for (;;) {
        if (xQueueReceive(g_queue, &job, portMAX_DELAY) != pdTRUE) continue;
        playJob(job);
        heap_caps_free(job.samples);
        g_played++;
        g_busy = false;
    }
}

bool submit(int16_t* samples, size_t count, uint8_t volume) {
    if (!g_queue || !samples || count == 0 || count > SPEAKER_MAX_SAMPLES) {
        if (samples) heap_caps_free(samples);
        return false;
    }
    // Single-flight: one clip at a time. The flag is taken before the queue send so two
    // concurrent HTTP handlers cannot both pass.
    bool expected = false;
    if (!__atomic_compare_exchange_n(&g_busy, &expected, true, false, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)) {
        g_rejected++;
        heap_caps_free(samples);
        return false;
    }
    PlayJob job = { samples, count, speakerGainFixed(volume) };
    if (xQueueSend(g_queue, &job, 0) != pdTRUE) {
        g_busy = false;
        g_rejected++;
        heap_caps_free(samples);
        return false;
    }
    return true;
}

}  // namespace

bool speakerInit() {
    if (g_queue) return true;
    g_queue = xQueueCreate(1, sizeof(PlayJob));
    if (!g_queue) return false;
    // Stack is small: the frame buffer on it is 2 KB and I2S calls are shallow.
    if (xTaskCreate(speakerTask, "speaker", 4096, NULL, 3, &g_task) != pdPASS) {
        vQueueDelete(g_queue);
        g_queue = NULL;
        return false;
    }
    Serial.printf("[speaker] ready (BCLK=%d LRC=%d DIN=%d, %d Hz mono)\n",
                  SPK_I2S_BCLK, SPK_I2S_LRC, SPK_I2S_DOUT, SPEAKER_SAMPLE_RATE);
    return true;
}

bool speakerPlayPcm(int16_t* samples, size_t count, uint8_t volume) {
    return submit(samples, count, volume);
}

bool speakerBeep(uint16_t freqHz, uint16_t durationMs, uint8_t volume) {
    if (freqHz < 100) freqHz = 100;
    if (freqHz > 6000) freqHz = 6000;
    if (durationMs > SPEAKER_MAX_BEEP_MS) durationMs = SPEAKER_MAX_BEEP_MS;
    size_t count = (size_t)SPEAKER_SAMPLE_RATE * durationMs / 1000;
    if (count == 0) return false;
    int16_t* buf = (int16_t*)heap_caps_malloc(count * sizeof(int16_t), MALLOC_CAP_SPIRAM);
    if (!buf) { g_rejected++; return false; }
    const float step = 2.0f * (float)M_PI * freqHz / SPEAKER_SAMPLE_RATE;
    const size_t ramp = SPEAKER_SAMPLE_RATE / 100;   // 10 ms fade in/out, no click
    for (size_t i = 0; i < count; i++) {
        float env = 1.0f;
        if (i < ramp) env = (float)i / ramp;
        else if (count - i < ramp) env = (float)(count - i) / ramp;
        buf[i] = (int16_t)(sinf(step * i) * 20000.0f * env);
    }
    return submit(buf, count, volume);
}

SpeakerStatus speakerStatus() {
    SpeakerStatus s;
    s.ready = g_queue != NULL;
    s.playing = g_busy;
    s.played = g_played;
    s.rejected = g_rejected;
    s.last_error = g_lastError;
    s.stack_min_free = g_task ? uxTaskGetStackHighWaterMark(g_task) * sizeof(StackType_t) : 0;
    return s;
}

#else  // !INCLUDE_SPEAKER

bool speakerInit() { return false; }
bool speakerPlayPcm(int16_t* samples, size_t, uint8_t) { if (samples) free(samples); return false; }
bool speakerBeep(uint16_t, uint16_t, uint8_t) { return false; }
SpeakerStatus speakerStatus() { return SpeakerStatus{false, false, 0, 0, 0, 0}; }

#endif  // INCLUDE_SPEAKER

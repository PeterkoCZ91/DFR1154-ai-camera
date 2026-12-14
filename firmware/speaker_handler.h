#ifndef SPEAKER_HANDLER_H
#define SPEAKER_HANDLER_H

#include <Arduino.h>
#include "speaker_wav.h"

// I2S speaker (MAX98357 class-D amplifier on the DFR1154: BCLK 45, LRC 46, DIN 42).
//
// Playback runs on its own task, so an HTTP upload returns at once (202) and never
// holds the web server for the length of the clip. The I2S channel exists only while
// something plays: an idle channel keeps clocking the amplifier (hiss) and holds DMA
// buffers, which matters on a build that fights for contiguous heap.

#define SPEAKER_MAX_SECONDS 15
#define SPEAKER_MAX_SAMPLES (SPEAKER_SAMPLE_RATE * SPEAKER_MAX_SECONDS)
#define SPEAKER_MAX_BEEP_MS 3000
#define SPEAKER_DEFAULT_VOLUME 60

struct SpeakerStatus {
    bool     ready;        // task + queue created
    bool     playing;
    uint32_t played;       // clips finished
    uint32_t rejected;     // refused because busy / no memory
    uint32_t last_error;   // last esp_err_t from I2S, 0 = none
    uint32_t stack_min_free; // lowest free stack of the speaker task, bytes
};

bool speakerInit();

// Takes ownership of `samples` (must come from ps_malloc/heap_caps_malloc, `count`
// 16-bit mono samples) and frees it when done, or immediately when it returns false.
bool speakerPlayPcm(int16_t* samples, size_t count, uint8_t volume);

// Sine beep; false if busy or out of memory.
bool speakerBeep(uint16_t freqHz, uint16_t durationMs, uint8_t volume);

SpeakerStatus speakerStatus();

#endif  // SPEAKER_HANDLER_H

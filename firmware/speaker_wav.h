#ifndef SPEAKER_WAV_H
#define SPEAKER_WAV_H

// Pure WAV header parser for the speaker: no Arduino or ESP-IDF includes, so it
// builds (and is unit-tested) on a desktop. Accepts only what the speaker plays
// without resampling: PCM, mono, 16-bit, 16 kHz.

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define SPEAKER_SAMPLE_RATE 16000

enum SpeakerWavResult {
    SPEAKER_WAV_OK = 0,
    SPEAKER_WAV_TOO_SHORT,
    SPEAKER_WAV_NOT_RIFF,
    SPEAKER_WAV_NO_FMT,
    SPEAKER_WAV_BAD_FORMAT,   // not PCM / mono / 16-bit / 16 kHz
    SPEAKER_WAV_NO_DATA,
};

static inline uint16_t speakerRd16(const uint8_t* p) { return (uint16_t)(p[0] | (p[1] << 8)); }
static inline uint32_t speakerRd32(const uint8_t* p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

// On SPEAKER_WAV_OK, *dataOffset is where the samples start and *dataBytes how many
// whole bytes of them are present in the buffer (a truncated upload is clamped to
// what really arrived, and rounded down to whole samples).
static inline SpeakerWavResult speakerParseWav(const uint8_t* buf, size_t len,
                                               size_t* dataOffset, size_t* dataBytes) {
    if (len < 12) return SPEAKER_WAV_TOO_SHORT;
    if (memcmp(buf, "RIFF", 4) != 0 || memcmp(buf + 8, "WAVE", 4) != 0) return SPEAKER_WAV_NOT_RIFF;

    bool haveFmt = false;
    size_t pos = 12;
    while (pos + 8 <= len) {
        uint32_t chunkSize = speakerRd32(buf + pos + 4);
        const uint8_t* body = buf + pos + 8;
        size_t avail = len - (pos + 8);

        if (memcmp(buf + pos, "fmt ", 4) == 0) {
            if (chunkSize < 16 || avail < 16) return SPEAKER_WAV_NO_FMT;
            uint16_t format   = speakerRd16(body);
            uint16_t channels = speakerRd16(body + 2);
            uint32_t rate     = speakerRd32(body + 4);
            uint16_t bits     = speakerRd16(body + 14);
            if (format != 1 || channels != 1 || bits != 16 || rate != SPEAKER_SAMPLE_RATE)
                return SPEAKER_WAV_BAD_FORMAT;
            haveFmt = true;
        } else if (memcmp(buf + pos, "data", 4) == 0) {
            if (!haveFmt) return SPEAKER_WAV_NO_FMT;
            size_t n = chunkSize;
            // Streaming encoders write 0 or 0xFFFFFFFF here; trust what arrived.
            if (n == 0 || n > avail) n = avail;
            n &= ~(size_t)1;
            if (n == 0) return SPEAKER_WAV_NO_DATA;
            *dataOffset = pos + 8;
            *dataBytes = n;
            return SPEAKER_WAV_OK;
        }
        // Chunks are word aligned.
        // Compare before adding: on a 32-bit size_t, 8 + 0xFFFFFFFF would wrap.
        if (chunkSize > len - pos - 8) break;
        size_t step = 8 + (size_t)chunkSize + (chunkSize & 1);
        if (step > len - pos) break;
        pos += step;
    }
    return haveFmt ? SPEAKER_WAV_NO_DATA : SPEAKER_WAV_NO_FMT;
}

static inline const char* speakerWavResultText(SpeakerWavResult r) {
    switch (r) {
        case SPEAKER_WAV_OK:         return "ok";
        case SPEAKER_WAV_TOO_SHORT:  return "too_short";
        case SPEAKER_WAV_NOT_RIFF:   return "not_riff_wave";
        case SPEAKER_WAV_NO_FMT:     return "no_fmt_chunk";
        case SPEAKER_WAV_BAD_FORMAT: return "need_pcm_mono_16bit_16khz";
        case SPEAKER_WAV_NO_DATA:    return "no_data";
    }
    return "unknown";
}

// Software volume: 0..100 mapped to a squared curve (loudness is roughly
// logarithmic), returned as a 0..256 fixed-point multiplier.
static inline int32_t speakerGainFixed(uint8_t volume) {
    if (volume > 100) volume = 100;
    return (int32_t)((uint32_t)volume * volume * 256u / 10000u);
}

#endif  // SPEAKER_WAV_H

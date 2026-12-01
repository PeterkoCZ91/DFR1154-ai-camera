#ifndef JPEG_DC_LUMA_H
#define JPEG_DC_LUMA_H

#include <stddef.h>
#include <stdint.h>

// DC-only luma decoder for baseline JPEG: produces the 1/8-scale luma image
// (one byte per 8x8 luma block = the block mean) without dequantising AC
// coefficients, running an IDCT or converting colour.
//
// Why it exists: motion detection only needs a small grey image, but
// jpg2rgb565(JPG_SCALE_8X) runs a full tjpgd entropy decode through the ROM's
// slow bit-by-bit Huffman decoder - ~0.65 s per QXGA frame on core 1, most of the
// motion task's CPU. At 1/8 scale tjpgd already outputs DC only, so its cost is
// entirely Huffman decoding; this decoder does the same entropy pass with a 9-bit
// lookup table and skips AC values without decoding them (only their bit lengths).
//
// Pure C++ with no Arduino/ESP-IDF dependency so tools/jpeg_dc_test can build and
// fuzz it on the host. It keeps NO global state: everything lives in the caller's
// JpegDcWork, so concurrent calls with separate workspaces are safe and it does
// NOT need cameraDecodeLock() (that lock exists because tjpgd/esp_jpeg keep their
// state in globals and a static work buffer).
//
// Supported: SOF0/SOF1 with 8-bit samples, 1 or 3 components, a single interleaved
// scan (any sampling factors up to 4x4, which covers 4:4:4, 4:2:2 and 4:2:0),
// restart intervals, byte stuffing, 8- and 16-bit quantisation tables.
// Rejected as JDC_UNSUPPORTED (caller falls back to jpg2rgb565): progressive,
// lossless, arithmetic coding, 12-bit, CMYK, multi-scan, missing tables.
// Every input read and output write is bounds-checked; truncated or corrupt data
// returns JDC_CORRUPT and never reads past `len` or writes past `outCap`.

enum JpegDcResult {
    JDC_OK = 0,
    JDC_UNSUPPORTED,   // valid JPEG this decoder does not handle (use jpg2rgb565)
    JDC_CORRUPT,       // malformed, truncated, or premature marker in the scan
    JDC_TOO_BIG,       // the 1/8 image would not fit in outCap
};

// Canonical Huffman table plus a 9-bit lookahead table. 9 bits covers every code
// of the standard (Annex K) tables except the long AC ones; >95 % of symbols in a
// camera frame hit the table.
#define JDC_LUT_BITS 9
// AC tables get a second, wider table that resolves code AND magnitude bits in one
// lookup: skipping an AC value needs only "how many bits" and "how far k advances".
#define JDC_ACFAST_BITS 10
struct JpegDcHuff {
    uint16_t lut[1 << JDC_LUT_BITS];   // (code length << 8) | symbol, 0 = longer than 9 bits
    // AC only: (k advance << 8) | total bits (code + magnitude), 0 = use lut/slow path.
    // EOB advances k by 64, which ends the block.
    uint16_t acfast[1 << JDC_ACFAST_BITS];
    int32_t  maxcode[18];              // largest code of each length, -1 = none
    int32_t  valoff[17];               // index into vals of the first code of each length minus that code
    uint8_t  vals[256];
    bool     defined;
};

// Workspace: ~26 kB. Allocate once (PSRAM is fine) and reuse; one per concurrent caller.
struct JpegDcWork {
    JpegDcHuff dc[4];
    JpegDcHuff ac[4];
    uint16_t   qdc[4];      // DC quantiser of each table (the only one we need)
    bool       qdefined[4];
    // Diagnostics of the LAST failed call (reset at the start of every call, so
    // meaningful only when it did not return JDC_OK). Not used for decoding.
    uint16_t   failLine;    // line in jpeg_dc_luma.cpp of the return that rejected the frame
    uint8_t    failMarker;  // last JPEG marker byte parsed before the failure (0 = none)
    uint8_t    failNcomp;   // SOF component count (0 = SOF not parsed)
    uint16_t   failSampling[3];  // SOF (h << 4 | v) of components 0..2
    uint16_t   failDri;     // restart interval seen before the failure
};

// Decodes `data` (len bytes) into `out` as an outW x outH luma image, row-major,
// outW = ceil(width / 8), outH = ceil(height / 8) from the JPEG's own SOF header.
// *outW / *outH are set as soon as the SOF has been parsed (also on a later
// failure; 0 before that), so the caller can compare them with the dimensions it
// expected before trusting any other decoder with the frame.
// `out` is only written on the way to JDC_OK; on failure its contents are undefined.
JpegDcResult jpegDcLumaDecode(const uint8_t* data, size_t len,
                              uint8_t* out, size_t outCap,
                              int* outW, int* outH, JpegDcWork* work);

const char* jpegDcResultName(JpegDcResult r);

// Why the DC decoder could not serve frames, kept by each calling task (one writer
// per instance, 32-bit fields, read without a lock by the HTTP handlers: a torn
// read across fields is possible and acceptable for a diagnostic). Counter slots:
// 0 = decoded fine but the header size disagreed with the ring's, then the
// JpegDcResult values (1 unsupported, 2 corrupt, 3 too big).
#define JDC_STAT_SLOTS 4
struct JpegDcFallbackStats {
    uint32_t counts[JDC_STAT_SLOTS];
    uint32_t lastMs;        // millis() of the last fallback, 0 = none yet
    uint32_t lastLen;       // JPEG size in bytes
    uint16_t lastSlot;      // counter slot of the last fallback
    uint16_t lastLine;      // JpegDcWork::failLine
    uint16_t lastDw, lastDh;        // 1/8-scale size from the JPEG header (0 = SOF not parsed)
    uint16_t lastExpW, lastExpH;    // 1/8-scale size the ring reported for the frame
    uint8_t  lastMarker;
    uint8_t  lastNcomp;
    uint16_t lastSampling[3];
    uint16_t lastDri;
};

// Records one fallback. Call from the owning task only.
inline void jpegDcStatsRecord(JpegDcFallbackStats* st, JpegDcResult r, const JpegDcWork* w,
                              int dw, int dh, int expW, int expH, size_t len, uint32_t nowMs) {
    unsigned slot = (r >= 1 && r < JDC_STAT_SLOTS) ? (unsigned)r : 0u;
    st->counts[slot]++;
    st->lastMs = nowMs ? nowMs : 1;
    st->lastLen = (uint32_t)len;
    st->lastSlot = (uint16_t)slot;
    st->lastLine = (r == JDC_OK) ? 0 : w->failLine;
    st->lastDw = (uint16_t)dw; st->lastDh = (uint16_t)dh;
    st->lastExpW = (uint16_t)expW; st->lastExpH = (uint16_t)expH;
    st->lastMarker = w->failMarker;
    st->lastNcomp = w->failNcomp;
    for (int i = 0; i < 3; i++) st->lastSampling[i] = w->failSampling[i];
    st->lastDri = w->failDri;
}

#endif // JPEG_DC_LUMA_H

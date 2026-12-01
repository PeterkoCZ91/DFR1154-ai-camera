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

#endif // JPEG_DC_LUMA_H

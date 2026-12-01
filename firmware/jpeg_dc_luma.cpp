#include "jpeg_dc_luma.h"

#include <string.h>

// The firmware builds with -Os. This file is the motion task's hot loop (~400k
// Huffman symbols per QXGA frame); at -Os GCC kept the bit reader in memory and
// called refill() out of line for every symbol. O2 plus forced inlining lets the
// reader state live in registers. Costs ~1-2 kB of flash.
#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC optimize("O2")
#endif
#define JDC_INLINE inline __attribute__((always_inline))

// See include/jpeg_dc_luma.h for what this is and why. Design notes for the parts
// that are easy to "simplify" into a bug:
//
// * Bit reader. A 32-bit MSB-aligned accumulator refilled byte by byte. A refill
//   never consumes a marker (0xFF followed by anything but 0x00): it pads zero
//   bits instead and counts them in padBits. Zero bits decode as valid short codes
//   in typical tables, so a truncated scan would otherwise run on silently through
//   garbage; checking "padBits > nbits" (padding already consumed) after every MCU
//   turns that into JDC_CORRUPT. Because the marker is left in place, after a
//   restart interval the stream position is exactly at the RSTn marker.
// * AC coefficients are skipped by length only: decode the run/size symbol, drop
//   `size` bits. This is where a per-block AC energy (sharpness metric) could be
//   accumulated later - the magnitude bits are right there - but nothing is done
//   with them now.
// * Output value = block mean = DC * Q0 / 8 + 128, rounded like libjpeg's 1x1
//   reduced IDCT (DESCALE by 3) and clamped to 0..255.

// Records the source line of a rejection in the workspace (diagnostics only, see
// JpegDcWork::failLine) and returns. Not a behaviour change: same return values.
#define JDC_FAIL(res) do { w->failLine = (uint16_t)__LINE__; return (res); } while (0)

namespace {

struct BitReader {
    const uint8_t* p;
    const uint8_t* end;
    uint32_t acc;     // MSB-aligned
    int nbits;        // valid bits in acc
    int padBits;      // zero bits appended because a marker or the end was hit
    bool markerHit;

    void init(const uint8_t* start, const uint8_t* e) {
        p = start; end = e; acc = 0; nbits = 0; padBits = 0; markerHit = false;
    }

    // Leaves at least 25 valid bits (real or padding).
    JDC_INLINE void refill() {
        while (nbits <= 24) {
            uint32_t b = 0;
            if (!markerHit && p < end) {
                b = *p;
                if (b != 0xFF) {
                    p++;
                } else if (p + 1 < end && p[1] == 0x00) {
                    p += 2;                  // stuffed 0xFF data byte
                } else {
                    markerHit = true;        // real marker (or 0xFF at the very end): stop here
                    b = 0;
                    padBits += 8;
                }
            } else {
                padBits += 8;
            }
            acc |= b << (24 - nbits);
            nbits += 8;
        }
    }

    JDC_INLINE uint32_t peek(int n) const { return acc >> (32 - n); }
    JDC_INLINE void skip(int n) { acc <<= n; nbits -= n; }

    // n in 0..16, caller guarantees nbits >= n.
    JDC_INLINE uint32_t take(int n) {
        if (n == 0) return 0;
        uint32_t v = acc >> (32 - n);
        acc <<= n;
        nbits -= n;
        return v;
    }

    JDC_INLINE bool paddingConsumed() const { return padBits > nbits; }

    // Drop the buffered bits: the rest of the current byte is fill, and any whole
    // bytes refilled past it belong to the interval just finished (refill stops at
    // markers, so p is at the RSTn marker or wherever the stream broke).
    void resetForRestart() { acc = 0; nbits = 0; padBits = 0; markerHit = false; }
};

inline uint16_t rd16(const uint8_t* q) { return (uint16_t)((q[0] << 8) | q[1]); }

// Builds the canonical decoding tables (ITU T.81 Annex C/F.2.2.3) plus the
// 9-bit lookahead. Returns false on an over-subscribed (impossible) code.
bool buildHuff(JpegDcHuff* h, const uint8_t counts[16], const uint8_t* vals, int nvals) {
    memset(h->lut, 0, sizeof(h->lut));
    memset(h->vals, 0, sizeof(h->vals));
    memcpy(h->vals, vals, (size_t)nvals);
    int32_t code = 0;
    int k = 0;
    for (int l = 1; l <= 16; l++) {
        int n = counts[l - 1];
        if (n == 0) {
            h->maxcode[l] = -1;
            h->valoff[l] = 0;
        } else {
            h->valoff[l] = k - code;
            for (int i = 0; i < n; i++, k++, code++) {
                if (code >= (1 << l)) return false;   // more codes than fit in l bits
                if (l <= JDC_LUT_BITS) {
                    int shift = JDC_LUT_BITS - l;
                    int base = code << shift;
                    uint16_t e = (uint16_t)((l << 8) | h->vals[k]);
                    for (int j = 0; j < (1 << shift); j++) h->lut[base + j] = e;
                }
            }
            h->maxcode[l] = code - 1;
        }
        code <<= 1;
    }
    h->maxcode[17] = 0x7FFFFFFF;   // sentinel, unused: lengths stop at 16
    h->defined = true;
    return true;
}

// Fills acfast from the canonical codes: every code + magnitude combination that
// fits in JDC_ACFAST_BITS gets one entry carrying the total bit count and the
// coefficient-index advance (run + 1; ZRL 16; EOB 64 = end of block). Symbols
// with a magnitude size over 10 are invalid for 8-bit data and stay on the slow
// path, which rejects them.
void buildAcFast(JpegDcHuff* h, const uint8_t counts[16]) {
    memset(h->acfast, 0, sizeof(h->acfast));
    int code = 0, k = 0;
    for (int l = 1; l <= 16; l++) {
        for (int i = 0; i < counts[l - 1]; i++, k++, code++) {
            if (l > JDC_ACFAST_BITS) continue;
            int rs = h->vals[k];
            int r = rs >> 4, sz = rs & 15;
            int adv;
            if (sz == 0) adv = (r == 15) ? 16 : (r == 0 ? 64 : -1);
            else         adv = (sz <= 10) ? r + 1 : -1;
            if (adv < 0) continue;                 // invalid: leave to the slow path
            int total = l + sz;
            if (total > JDC_ACFAST_BITS) continue; // magnitude does not fit: slow path
            // All magnitude bit patterns share the entry: the value is not needed.
            int base = code << (JDC_ACFAST_BITS - l);
            int span = 1 << (JDC_ACFAST_BITS - l);
            uint16_t e = (uint16_t)((adv << 8) | total);
            for (int j = 0; j < span; j++) h->acfast[base + j] = e;
        }
        code <<= 1;
    }
}

// Returns the symbol, or -1 for a bit pattern that is no code of this table.
// Caller guarantees >= 16 valid bits in the reader.
JDC_INLINE int decodeSym(BitReader& br, const JpegDcHuff* h) {
    uint16_t e = h->lut[br.peek(JDC_LUT_BITS)];
    if (e) {
        br.skip(e >> 8);
        return e & 0xFF;
    }
    for (int l = JDC_LUT_BITS + 1; l <= 16; l++) {
        int32_t c = (int32_t)br.peek(l);
        if (c <= h->maxcode[l]) {
            int idx = h->valoff[l] + c;
            if (idx < 0 || idx > 255) return -1;
            br.skip(l);
            return h->vals[idx];
        }
    }
    return -1;
}

JDC_INLINE int extendSign(uint32_t v, int s) {
    // T.81 F.2.2.1 EXTEND: values with a leading 0 bit are negative.
    return (s == 0) ? 0 : ((v < (1u << (s - 1))) ? (int)v - (1 << s) + 1 : (int)v);
}

struct Comp {
    int id, h, v, tq, td, ta;
};

}  // namespace

const char* jpegDcResultName(JpegDcResult r) {
    switch (r) {
        case JDC_OK:          return "ok";
        case JDC_UNSUPPORTED: return "unsupported";
        case JDC_CORRUPT:     return "corrupt";
        case JDC_TOO_BIG:     return "too big";
    }
    return "?";
}

JpegDcResult jpegDcLumaDecode(const uint8_t* data, size_t len,
                              uint8_t* out, size_t outCap,
                              int* outW, int* outH, JpegDcWork* w) {
    if (outW) *outW = 0;
    if (outH) *outH = 0;
    if (!data || !out || !w || len < 4) return JDC_CORRUPT;
    w->failLine = 0; w->failMarker = 0; w->failNcomp = 0; w->failDri = 0;
    w->failSampling[0] = w->failSampling[1] = w->failSampling[2] = 0;
    if (data[0] != 0xFF || data[1] != 0xD8) JDC_FAIL(JDC_CORRUPT);

    for (int i = 0; i < 4; i++) {
        w->dc[i].defined = false;
        w->ac[i].defined = false;
        w->qdefined[i] = false;
    }

    Comp comps[3];
    int ncomp = 0;
    int width = 0, height = 0;
    int restartInterval = 0;
    bool haveSof = false;

    size_t pos = 2;
    for (;;) {
        // Find the next marker; 0xFF fill bytes before it are legal.
        if (pos >= len) JDC_FAIL(JDC_CORRUPT);
        if (data[pos] != 0xFF) JDC_FAIL(JDC_CORRUPT);
        while (pos < len && data[pos] == 0xFF) pos++;
        if (pos >= len) JDC_FAIL(JDC_CORRUPT);
        uint8_t m = data[pos++];
        w->failMarker = m;

        if (m == 0xD9) JDC_FAIL(JDC_CORRUPT);                  // EOI before any scan
        if (m == 0x01 || (m >= 0xD0 && m <= 0xD8)) continue;  // standalone markers
        if (pos + 2 > len) JDC_FAIL(JDC_CORRUPT);
        size_t segLen = rd16(data + pos);
        if (segLen < 2 || pos + segLen > len) JDC_FAIL(JDC_CORRUPT);
        const uint8_t* s = data + pos + 2;
        size_t n = segLen - 2;
        pos += segLen;

        if (m == 0xC0 || m == 0xC1) {   // baseline / extended sequential, Huffman
            if (haveSof || n < 6) JDC_FAIL(JDC_CORRUPT);
            if (s[0] != 8) JDC_FAIL(JDC_UNSUPPORTED);          // 12-bit samples
            height = rd16(s + 1);
            width = rd16(s + 3);
            ncomp = s[5];
            if (width == 0 || height == 0) JDC_FAIL(JDC_UNSUPPORTED);  // DNL not supported
            if (ncomp != 1 && ncomp != 3) JDC_FAIL(JDC_UNSUPPORTED);
            if (n < 6 + 3 * (size_t)ncomp) JDC_FAIL(JDC_CORRUPT);
            for (int c = 0; c < ncomp; c++) {
                comps[c].id = s[6 + 3 * c];
                comps[c].h  = s[7 + 3 * c] >> 4;
                comps[c].v  = s[7 + 3 * c] & 15;
                comps[c].tq = s[8 + 3 * c];
                if (comps[c].h < 1 || comps[c].h > 4 || comps[c].v < 1 || comps[c].v > 4 ||
                    comps[c].tq > 3) JDC_FAIL(JDC_CORRUPT);
            }
            haveSof = true;
            w->failNcomp = (uint8_t)ncomp;
            for (int c = 0; c < ncomp; c++) w->failSampling[c] = (uint16_t)((comps[c].h << 4) | comps[c].v);
            int ow = (width + 7) / 8, oh = (height + 7) / 8;
            if (outW) *outW = ow;
            if (outH) *outH = oh;
            if ((size_t)ow * (size_t)oh > outCap) JDC_FAIL(JDC_TOO_BIG);
        } else if ((m >= 0xC2 && m <= 0xC3) || (m >= 0xC5 && m <= 0xC7) ||
                   (m >= 0xC9 && m <= 0xCB) || (m >= 0xCD && m <= 0xCF)) {
            JDC_FAIL(JDC_UNSUPPORTED);   // progressive, lossless, hierarchical, arithmetic
        } else if (m == 0xCC) {
            JDC_FAIL(JDC_UNSUPPORTED);   // arithmetic conditioning
        } else if (m == 0xC4) {       // DHT, possibly several tables
            size_t i = 0;
            while (i < n) {
                if (i + 17 > n) JDC_FAIL(JDC_CORRUPT);
                int tc = s[i] >> 4, th = s[i] & 15;
                if (tc > 1 || th > 3) JDC_FAIL(JDC_CORRUPT);
                const uint8_t* counts = s + i + 1;
                int total = 0;
                for (int k = 0; k < 16; k++) total += counts[k];
                if (total > 256 || i + 17 + (size_t)total > n) JDC_FAIL(JDC_CORRUPT);
                JpegDcHuff* h = tc ? &w->ac[th] : &w->dc[th];
                if (!buildHuff(h, counts, s + i + 17, total)) JDC_FAIL(JDC_CORRUPT);
                if (tc) buildAcFast(h, counts);
                i += 17 + (size_t)total;
            }
        } else if (m == 0xDB) {       // DQT, possibly several tables
            size_t i = 0;
            while (i < n) {
                int pq = s[i] >> 4, tq = s[i] & 15;
                if (pq > 1 || tq > 3) JDC_FAIL(JDC_CORRUPT);
                size_t sz = pq ? 128 : 64;
                if (i + 1 + sz > n) JDC_FAIL(JDC_CORRUPT);
                // Zig-zag index 0 is the DC quantiser in either precision.
                w->qdc[tq] = pq ? rd16(s + i + 1) : s[i + 1];
                w->qdefined[tq] = true;
                i += 1 + sz;
            }
        } else if (m == 0xDD) {       // DRI
            if (n < 2) JDC_FAIL(JDC_CORRUPT);
            restartInterval = rd16(s);
            w->failDri = (uint16_t)restartInterval;
        } else if (m == 0xDA) {       // SOS: the entropy-coded data follows
            if (!haveSof) JDC_FAIL(JDC_CORRUPT);
            if (n < 1) JDC_FAIL(JDC_CORRUPT);
            int ns = s[0];
            if (n < 1 + 2 * (size_t)ns + 3) JDC_FAIL(JDC_CORRUPT);
            // A single scan carrying every component is all this decoder handles:
            // multi-scan baseline files (one component per scan) are legal but no
            // camera produces them.
            if (ns != ncomp) JDC_FAIL(JDC_UNSUPPORTED);
            for (int k = 0; k < ns; k++) {
                int cid = s[1 + 2 * k];
                if (comps[k].id != cid) JDC_FAIL(JDC_UNSUPPORTED);   // scan order != frame order
                comps[k].td = s[2 + 2 * k] >> 4;
                comps[k].ta = s[2 + 2 * k] & 15;
                if (comps[k].td > 3 || comps[k].ta > 3) JDC_FAIL(JDC_CORRUPT);
                if (!w->dc[comps[k].td].defined || !w->ac[comps[k].ta].defined)
                    JDC_FAIL(JDC_UNSUPPORTED);   // e.g. MJPEG without DHT (implied tables)
                if (!w->qdefined[comps[k].tq]) JDC_FAIL(JDC_CORRUPT);
            }
            const uint8_t* sp = s + 1 + 2 * ns;
            if (sp[0] != 0 || sp[1] != 63 || sp[2] != 0) JDC_FAIL(JDC_UNSUPPORTED);  // not sequential
            break;
        }
        // APPn, COM, DNL, anything else: skipped by length.
    }

    // ---- Entropy-coded segment ----
    const int ow = (width + 7) / 8, oh = (height + 7) / 8;
    int hmax = 1, vmax = 1;
    for (int c = 0; c < ncomp; c++) {
        if (comps[c].h > hmax) hmax = comps[c].h;
        if (comps[c].v > vmax) vmax = comps[c].v;
    }
    int mcusX, mcusY;
    int blocksPerMcu = 0;
    if (ncomp == 1) {
        // Non-interleaved scan: the MCU is one block whatever the sampling factors.
        comps[0].h = comps[0].v = 1;
        mcusX = ow;
        mcusY = oh;
        blocksPerMcu = 1;
    } else {
        // Luma must carry the maximum sampling factors, otherwise its blocks do
        // not map 1:1 onto the 1/8 output grid.
        if (comps[0].h != hmax || comps[0].v != vmax) JDC_FAIL(JDC_UNSUPPORTED);
        mcusX = (width + 8 * hmax - 1) / (8 * hmax);
        mcusY = (height + 8 * vmax - 1) / (8 * vmax);
        for (int c = 0; c < ncomp; c++) blocksPerMcu += comps[c].h * comps[c].v;
        if (blocksPerMcu > 10) JDC_FAIL(JDC_CORRUPT);   // T.81 limit
    }

    const int32_t q0 = w->qdc[comps[0].tq];
    int dcPred[3] = {0, 0, 0};
    BitReader br;
    br.init(data + pos, data + len);
    int mcusLeft = restartInterval;
    int expectRst = 0;

    for (int my = 0; my < mcusY; my++) {
        for (int mx = 0; mx < mcusX; mx++) {
            if (restartInterval) {
                if (mcusLeft == 0) {
                    // End of interval: the next bytes must be RSTn. Anything else
                    // means lost sync; resynchronising is not worth it for a motion
                    // frame (the caller falls back or skips the frame).
                    if (br.paddingConsumed()) JDC_FAIL(JDC_CORRUPT);
                    br.resetForRestart();
                    const uint8_t* q = br.p;
                    if (q >= br.end || *q != 0xFF) JDC_FAIL(JDC_CORRUPT);
                    while (q < br.end && *q == 0xFF) q++;
                    if (q >= br.end || *q != 0xD0 + expectRst) JDC_FAIL(JDC_CORRUPT);
                    br.p = q + 1;
                    expectRst = (expectRst + 1) & 7;
                    dcPred[0] = dcPred[1] = dcPred[2] = 0;
                    mcusLeft = restartInterval;
                }
                mcusLeft--;
            }

            for (int c = 0; c < ncomp; c++) {
                const Comp& cp = comps[c];
                const JpegDcHuff* dct = &w->dc[cp.td];
                const JpegDcHuff* act = &w->ac[cp.ta];
                for (int by = 0; by < cp.v; by++) {
                    for (int bx = 0; bx < cp.h; bx++) {
                        // DC difference.
                        br.refill();
                        int t = decodeSym(br, dct);
                        if (t < 0 || t > 11) JDC_FAIL(JDC_CORRUPT);
                        if (br.nbits < t) br.refill();
                        int diff = extendSign(br.take(t), t);
                        dcPred[c] += diff;

                        // AC: skip 63 coefficients by length only.
                        for (int k = 1; k < 64;) {
                            br.refill();
                            uint16_t f = act->acfast[br.peek(JDC_ACFAST_BITS)];
                            if (f) {                  // common case: one lookup per value
                                br.skip(f & 0xFF);
                                k += f >> 8;
                                continue;
                            }
                            int rs = decodeSym(br, act);
                            if (rs < 0) JDC_FAIL(JDC_CORRUPT);
                            int r = rs >> 4, sz = rs & 15;
                            if (sz == 0) {
                                if (r != 15) break;   // EOB
                                k += 16;              // ZRL
                                continue;
                            }
                            if (sz > 10) JDC_FAIL(JDC_CORRUPT);
                            if (br.nbits < sz) br.refill();
                            br.skip(sz);
                            k += r + 1;
                        }
                        // k > 64 here is a malformed block; tolerated like libjpeg
                        // does, since it cannot affect the DC value or any bounds.

                        if (c == 0) {
                            int ox = (ncomp == 1) ? mx : mx * cp.h + bx;
                            int oy = (ncomp == 1) ? my : my * cp.v + by;
                            // MCU padding blocks past the image edge are decoded
                            // (they carry bits) but not stored.
                            if (ox < ow && oy < oh) {
                                int32_t val = ((dcPred[0] * q0 + 4) >> 3) + 128;
                                if (val < 0) val = 0;
                                if (val > 255) val = 255;
                                out[(size_t)oy * (size_t)ow + (size_t)ox] = (uint8_t)val;
                            }
                        }
                    }
                }
            }
            if (br.paddingConsumed()) JDC_FAIL(JDC_CORRUPT);   // ran into a marker or the end
        }
    }
    return JDC_OK;
}

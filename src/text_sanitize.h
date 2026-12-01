#pragma once
// UTF-8 -> printable ASCII for the SSD1306 GFX font (classic CP437-ish glyphs
// above 0x7F would render as unrelated symbols). Accented Latin letters fold
// to their base letter, typographic punctuation to ASCII, combining marks
// (macOS NFD titles) are dropped, and anything else becomes '?'.
#include <stddef.h>
#include <stdint.h>

namespace text_sanitize_detail {
constexpr uint32_t INVALID = 0xFFFFFFFFu;

// Decodes one code point and advances p. Malformed input yields INVALID and
// consumes exactly one byte so decoding resynchronises on the next lead byte.
inline uint32_t next(const unsigned char *&p) {
    const unsigned char c = *p;
    if (c < 0x80) {
        ++p;
        return c;
    }
    int extra;
    uint32_t cp;
    if (c >= 0xC2 && c <= 0xDF) {
        extra = 1;
        cp = c & 0x1F;
    } else if (c >= 0xE0 && c <= 0xEF) {
        extra = 2;
        cp = c & 0x0F;
    } else if (c >= 0xF0 && c <= 0xF4) {
        extra = 3;
        cp = c & 0x07;
    } else {
        ++p;
        return INVALID;
    }
    for (int i = 1; i <= extra; ++i) {
        if ((p[i] & 0xC0) != 0x80) { // Also stops at the NUL terminator.
            ++p;
            return INVALID;
        }
        cp = (cp << 6) | (p[i] & 0x3F);
    }
    // Reject overlong forms, surrogates and out-of-range values.
    if ((extra == 2 && cp < 0x800) || (extra == 3 && (cp < 0x10000 || cp > 0x10FFFF)) ||
        (cp >= 0xD800 && cp <= 0xDFFF)) {
        ++p;
        return INVALID;
    }
    p += extra + 1;
    return cp;
}

// U+00A0..U+00FF, one ASCII character each (multi-letter cases handled below).
constexpr char LATIN1[] = " !cL?Y|S\"ca\"--R-o+23'uP.,1o\"????"
                          "AAAAAAACEEEEIIIIDNOOOOOxOUUUUYTs"
                          "aaaaaaaceeeeiiiidnooooo/ouuuuyty";
// U+0100..U+017F Latin Extended-A, base letters.
constexpr char LATIN_EXT_A[] = "AaAaAaCcCcCcCcDdDdEeEeEeEeEeGgGgGgGgHhHhIiIiIiIiIiIiJjKkk"
                               "LlLlLlLlLlNnNnNnnNnOoOoOoOoRrRrRrSsSsSsSsTtTtTtUuUuUuUuUuUu"
                               "WwYyYZzZzZzs";
static_assert(sizeof(LATIN1) == 96 + 1, "Latin-1 table covers U+00A0..U+00FF");
static_assert(sizeof(LATIN_EXT_A) == 128 + 1, "Latin Extended-A table covers U+0100..U+017F");

// Returns the ASCII replacement for cp ("" to drop it).
inline const char *replacement(uint32_t cp, char *one) {
    one[1] = '\0';
    if (cp == INVALID) {
        one[0] = '?';
        return one;
    }
    if (cp < 0x20 || cp == 0x7F || (cp >= 0x80 && cp < 0xA0)) {
        one[0] = ' ';
        return one;
    }
    if (cp < 0x7F) {
        one[0] = char(cp);
        return one;
    }
    switch (cp) {
    case 0xC6: return "AE";
    case 0xE6: return "ae";
    case 0xDE: return "Th";
    case 0xFE: return "th";
    case 0xDF: return "ss";
    case 0x152: return "OE";
    case 0x153: return "oe";
    case 0xAD: return ""; // Soft hyphen.
    case 0x2026: return "...";
    case 0x2122: return "TM";
    case 0x20AC: return "EUR";
    case 0x200B: case 0x200C: case 0x200D: case 0x2060: case 0xFEFF: return "";
    default: break;
    }
    if (cp >= 0xA0 && cp <= 0xFF) {
        one[0] = LATIN1[cp - 0xA0];
        return one;
    }
    if (cp >= 0x100 && cp <= 0x17F) {
        one[0] = LATIN_EXT_A[cp - 0x100];
        return one;
    }
    if (cp >= 0x300 && cp <= 0x36F)
        return ""; // Combining diacritics: keep the base letter only.
    if ((cp >= 0x2010 && cp <= 0x2015) || cp == 0x2212)
        one[0] = '-';
    else if ((cp >= 0x2018 && cp <= 0x201B) || cp == 0x2032)
        one[0] = '\'';
    else if ((cp >= 0x201C && cp <= 0x201F) || cp == 0x2033)
        one[0] = '"';
    else if (cp == 0x2020 || cp == 0x2021)
        one[0] = '+';
    else if (cp == 0x2022 || cp == 0x2219)
        one[0] = '*';
    else if (cp == 0x2039)
        one[0] = '<';
    else if (cp == 0x203A)
        one[0] = '>';
    else if (cp == 0x2000 || (cp >= 0x2002 && cp <= 0x200A) || cp == 0x202F || cp == 0x3000)
        one[0] = ' ';
    else
        one[0] = '?';
    return one;
}
} // namespace text_sanitize_detail

// Writes at most capacity-1 printable ASCII bytes plus NUL. Returns the length.
inline size_t sanitizeToAscii(const char *input, char *output, size_t capacity) {
    if (!output || capacity == 0)
        return 0;
    size_t length = 0;
    const unsigned char *p = reinterpret_cast<const unsigned char *>(input ? input : "");
    char one[2];
    while (*p && length + 1 < capacity) {
        const uint32_t cp = text_sanitize_detail::next(p);
        for (const char *r = text_sanitize_detail::replacement(cp, one);
             *r && length + 1 < capacity; ++r)
            output[length++] = *r;
    }
    output[length] = '\0';
    return length;
}

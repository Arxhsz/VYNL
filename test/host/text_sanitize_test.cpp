// UTF-8 -> SSD1306-safe ASCII.
#include "text_sanitize.h"

#include <cassert>
#include <cstring>

namespace {
bool is(const char *input, const char *expected, size_t capacity = 96) {
    char out[96];
    const size_t n = sanitizeToAscii(input, out, capacity);
    return n == strlen(out) && strcmp(out, expected) == 0;
}
} // namespace

int main() {
    assert(is("Plain ASCII 123", "Plain ASCII 123"));
    assert(is("Beyonc\xC3\xA9", "Beyonce"));                         // é (NFC)
    assert(is("Beyonce\xCC\x81", "Beyonce"));                        // e + U+0301 (NFD)
    assert(is("Mot\xC3\xB6rhead", "Motorhead"));                     // ö
    assert(is("Sigur R\xC3\xB3s", "Sigur Ros"));
    assert(is("Bj\xC3\xB6rk \xE2\x80\x94 J\xC3\xB3ga", "Bjork - Joga")); // em dash
    assert(is("Don\xE2\x80\x99t Stop", "Don't Stop"));                // right single quote
    assert(is("\xE2\x80\x9CHi\xE2\x80\x9D", "\"Hi\""));
    assert(is("Wait\xE2\x80\xA6", "Wait..."));
    assert(is("Stra\xC3\x9F" "e", "Strasse"));
    assert(is("\xC3\x86ther", "AEther"));
    assert(is("\xC5\x81\xC3\xB3" "d\xC5\xBA", "Lodz"));                   // Łódź
    assert(is("\xC5\xA0koda \xC5\xBD", "Skoda Z"));
    assert(is("\xC5\x92uvre", "OEuvre"));
    assert(is("Caf\xC3\xA9\xC2\xA0" "Bar", "Cafe Bar"));                 // NBSP
    assert(is("\xEF\xBB\xBFTitle", "Title"));                          // BOM dropped
    assert(is("\xE6\x9D\xB1\xE4\xBA\xAC", "??"));                      // CJK
    assert(is("\xF0\x9F\x8E\xB5 Song", "? Song"));                     // emoji (4-byte)
    assert(is("Tab\there\nnew", "Tab here new"));                      // controls -> space
    // Malformed input never consumes the terminator or emits high bytes.
    assert(is("A\xC3", "A?"));                                         // truncated
    assert(is("A\x80" "B", "A?B"));                                    // stray continuation
    assert(is("\xC0\xAF", "??"));                                      // overlong '/'
    assert(is("\xED\xA0\x80", "???"));                                 // surrogate
    assert(is("\xE2\x82", "??"));                                      // truncated 3-byte
    // Capacity: always NUL terminated, expansions truncated cleanly.
    assert(is("abcdef", "abc", 4));
    assert(is("x\xE2\x80\xA6", "x..", 4));
    char one[1] = {'Z'};
    assert(sanitizeToAscii("abc", one, 1) == 0 && one[0] == '\0');
    assert(is(nullptr, ""));
    // Every output byte is printable ASCII for every 2-byte sequence.
    for (unsigned lead = 0xC2; lead <= 0xDF; ++lead)
        for (unsigned cont = 0x80; cont <= 0xBF; ++cont) {
            const char in[3] = {char(lead), char(cont), 0};
            char out[8];
            sanitizeToAscii(in, out, sizeof(out));
            for (const char *p = out; *p; ++p)
                assert(*p >= 0x20 && *p < 0x7F);
        }
}

// Speaker list validation/sanitization, selection lifecycle, TTL and OLED rows.
#include "speakers_model.h"

#include <cassert>
#include <cstring>

int main() {
    assert(validOutputId("local") && validOutputId("system"));
    assert(validOutputId("cast:3f2a0b9c1d2e4f5a6b7c8d9e0f1a2b3c"));
    assert(validOutputId("group:abc-def_1.2"));
    assert(!validOutputId("") && !validOutputId(nullptr) && !validOutputId("Local"));
    assert(!validOutputId("cast 1") && !validOutputId("a\"b") && !validOutputId("x/y"));
    char longId[42];
    memset(longId, 'a', 40);
    longId[40] = '\0';
    assert(validOutputId(longId));
    longId[40] = 'a';
    longId[41] = '\0';
    assert(!validOutputId(longId));

    char name[OUTPUT_NAME_MAX + 1];
    sanitizeOutputText("Kitchen \xE2\x80\x94 speaker \"A\" and more text", name, OUTPUT_NAME_MAX);
    assert(strlen(name) == 24 && strcmp(name, "Kitchen ??? speaker \"A\" ") == 0);
    sanitizeOutputText("tab\there\x7f", name, OUTPUT_NAME_MAX);
    assert(strcmp(name, "tab?here?") == 0);

    OutputKind k;
    OutputState st;
    assert(parseOutputKind("cast_group", k) && k == OutputKind::CastGroup);
    assert(!parseOutputKind("airplay", k) && !parseOutputState("busy", st));
    assert(parseOutputState("connecting", st) && st == OutputState::Connecting);

    SpeakerModel m;
    assert(!m.fresh(0));
    SpeakerOutput items[3];
    strcpy(items[0].id, "local");
    strcpy(items[0].name, "MacBook Pro Speakers");
    items[0].kind = OutputKind::Local;
    items[0].state = OutputState::Connected;
    strcpy(items[1].id, "cast:abc");
    strcpy(items[1].name, "Kitchen speaker");
    items[1].kind = OutputKind::Cast;
    items[1].state = OutputState::Connecting;
    strcpy(items[2].id, "group:def");
    strcpy(items[2].name, "Downstairs");
    items[2].kind = OutputKind::CastGroup;
    m.setList(items, 3, "local", 12, 1000);
    assert(m.fresh(1000) && m.fresh(1000 + SPEAKER_LIST_TTL_MS - 1));
    uint8_t idx[MAX_OUTPUTS];
    assert(m.filter(false, idx) == 2 && idx[0] == 0 && idx[1] == 1);
    assert(m.filter(true, idx) == 1 && idx[0] == 2);

    // Selection lifecycle and ctl_seq.
    assert(m.ctlSeq == 0);
    const uint32_t first = m.select("cast:abc", 2000);
    assert(first == 1 && m.ctlSeq == 1 && m.selection.status == SelectionStatus::Pending);
    const uint32_t second = m.select("group:def", 2100); // Replaces the unfinished one.
    assert(second == 2 && m.ctlSeq == 2);
    assert(m.result(first, "connected", "", 2200) == ResultError::Stale);
    assert(m.result(second, "bogus", "", 2200) == ResultError::BadRequest);
    assert(m.result(second, "failed", "Cast device \xE2\x80\x94 offline and unreachable now", 2300) ==
           ResultError::None);
    assert(m.selection.status == SelectionStatus::Failed && m.ctlSeq == 3);
    assert(strlen(m.selection.message) == RESULT_MESSAGE_MAX);
    assert(m.result(second, "connected", "", 2400) == ResultError::Stale); // Already finished.
    assert(m.selectionVisible(2300 + SELECTION_RESULT_VISIBLE_MS - 1));
    assert(!m.selectionVisible(2300 + SELECTION_RESULT_VISIBLE_MS));
    // Timeout.
    m.select("local", 5000);
    m.tick(5000 + SELECTION_TIMEOUT_MS - 1);
    assert(m.selection.status == SelectionStatus::Pending);
    m.tick(5000 + SELECTION_TIMEOUT_MS);
    assert(m.selection.status == SelectionStatus::Timeout);
    // Stale list is dropped (MAC NOT CONNECTED).
    m.tick(1000 + SPEAKER_LIST_TTL_MS);
    assert(!m.hasList && !m.fresh(1000 + SPEAKER_LIST_TTL_MS));

    // OLED rows: '*' active, ".." connecting, "!" failed; width bounded.
    char row[24];
    speakerRowText(items[0], true, row, sizeof(row));
    assert(strcmp(row, "*MacBook Pro Speak") == 0 && strlen(row) == 18);
    speakerRowText(items[1], false, row, sizeof(row));
    assert(strcmp(row, " Kitchen speaker..") == 0);
    items[2].state = OutputState::Failed;
    speakerRowText(items[2], false, row, sizeof(row));
    assert(strcmp(row, " Downstairs!") == 0);
}

#pragma once
// Speaker list + selection model (contract §4). Pure and bounded; the device
// wraps one instance in a portMUX (speakers.cpp). Host-tested.
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

constexpr size_t MAX_OUTPUTS = 12;
constexpr size_t OUTPUT_ID_MAX = 40;
constexpr size_t OUTPUT_NAME_MAX = 24;
constexpr size_t RESULT_MESSAGE_MAX = 32;
constexpr uint32_t SELECTION_TIMEOUT_MS = 20000;
constexpr uint32_t SPEAKER_LIST_TTL_MS = 90000;
constexpr uint32_t SELECTION_RESULT_VISIBLE_MS = 10000;

enum class OutputKind : uint8_t { Local, System, Cast, CastGroup };
enum class OutputState : uint8_t { Idle, Connecting, Connected, Failed, Disconnected };
enum class SelectionStatus : uint8_t { None, Pending, Connected, Failed, Timeout };

inline const char *outputKindName(OutputKind k) {
    switch (k) {
    case OutputKind::Local: return "local";
    case OutputKind::System: return "system";
    case OutputKind::Cast: return "cast";
    case OutputKind::CastGroup: return "cast_group";
    }
    return "local";
}
inline const char *outputStateName(OutputState s) {
    switch (s) {
    case OutputState::Idle: return "idle";
    case OutputState::Connecting: return "connecting";
    case OutputState::Connected: return "connected";
    case OutputState::Failed: return "failed";
    case OutputState::Disconnected: return "disconnected";
    }
    return "idle";
}
inline const char *selectionStatusName(SelectionStatus s) {
    switch (s) {
    case SelectionStatus::None: return "none";
    case SelectionStatus::Pending: return "pending";
    case SelectionStatus::Connected: return "connected";
    case SelectionStatus::Failed: return "failed";
    case SelectionStatus::Timeout: return "timeout";
    }
    return "none";
}

inline bool parseOutputKind(const char *s, OutputKind &out) {
    if (!s)
        return false;
    if (!strcmp(s, "local")) out = OutputKind::Local;
    else if (!strcmp(s, "system")) out = OutputKind::System;
    else if (!strcmp(s, "cast")) out = OutputKind::Cast;
    else if (!strcmp(s, "cast_group")) out = OutputKind::CastGroup;
    else return false;
    return true;
}
inline bool parseOutputState(const char *s, OutputState &out) {
    if (!s)
        return false;
    if (!strcmp(s, "idle")) out = OutputState::Idle;
    else if (!strcmp(s, "connecting")) out = OutputState::Connecting;
    else if (!strcmp(s, "connected")) out = OutputState::Connected;
    else if (!strcmp(s, "failed")) out = OutputState::Failed;
    else if (!strcmp(s, "disconnected")) out = OutputState::Disconnected;
    else return false;
    return true;
}

// id: 1..40 bytes of [a-z0-9:_.-]. Safe to embed in JSON without escaping.
inline bool validOutputId(const char *id) {
    if (!id || !*id)
        return false;
    size_t n = 0;
    for (const char *p = id; *p; ++p, ++n) {
        const char c = *p;
        const bool ok = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == ':' ||
                        c == '_' || c == '.' || c == '-';
        if (!ok || n >= OUTPUT_ID_MAX)
            return false;
    }
    return true;
}

// Device re-validation (§4.2): bytes outside 0x20..0x7E -> '?', truncate.
inline void sanitizeOutputText(const char *in, char *out, size_t maxBytes) {
    size_t n = 0;
    for (const unsigned char *p = reinterpret_cast<const unsigned char *>(in ? in : "");
         *p && n < maxBytes; ++p)
        out[n++] = (*p >= 0x20 && *p <= 0x7E) ? char(*p) : '?';
    out[n] = '\0';
}

struct SpeakerOutput {
    char id[OUTPUT_ID_MAX + 1] = {};
    char name[OUTPUT_NAME_MAX + 1] = {};
    OutputKind kind = OutputKind::Local;
    OutputState state = OutputState::Idle;
};

struct SpeakerSelection {
    uint32_t requestId = 0;
    char outputId[OUTPUT_ID_MAX + 1] = {};
    SelectionStatus status = SelectionStatus::None;
    char message[RESULT_MESSAGE_MAX + 1] = {};
    uint32_t createdMs = 0;
    uint32_t finishedMs = 0;
};

enum class ResultError : uint8_t { None, BadRequest, Stale };

struct SpeakerModel {
    SpeakerOutput outputs[MAX_OUTPUTS];
    uint8_t count = 0;
    char activeId[OUTPUT_ID_MAX + 1] = {};
    uint32_t rev = 0;
    uint32_t updatedMs = 0;
    bool hasList = false;
    uint16_t ctlSeq = 0;
    uint32_t nextRequestId = 1;
    SpeakerSelection selection;

    bool fresh(uint32_t nowMs) const { return hasList && nowMs - updatedMs < SPEAKER_LIST_TTL_MS; }

    // Replaces the list. Entries must already be validated (see publish()).
    void setList(const SpeakerOutput *items, uint8_t n, const char *active, uint32_t revision,
                 uint32_t nowMs) {
        count = n > MAX_OUTPUTS ? uint8_t(MAX_OUTPUTS) : n;
        for (uint8_t i = 0; i < count; ++i)
            outputs[i] = items[i];
        strncpy(activeId, active ? active : "", OUTPUT_ID_MAX);
        activeId[OUTPUT_ID_MAX] = '\0';
        rev = revision;
        updatedMs = nowMs;
        hasList = true;
    }

    // Starts a selection; replaces any unfinished older one. Returns request id.
    uint32_t select(const char *outputId, uint32_t nowMs) {
        selection = SpeakerSelection();
        selection.requestId = nextRequestId++;
        strncpy(selection.outputId, outputId, OUTPUT_ID_MAX);
        selection.status = SelectionStatus::Pending;
        selection.createdMs = nowMs;
        ++ctlSeq;
        return selection.requestId;
    }

    ResultError result(uint32_t requestId, const char *status, const char *message,
                       uint32_t nowMs) {
        SelectionStatus s;
        if (status && !strcmp(status, "connected"))
            s = SelectionStatus::Connected;
        else if (status && !strcmp(status, "failed"))
            s = SelectionStatus::Failed;
        else
            return ResultError::BadRequest;
        if (selection.status != SelectionStatus::Pending || requestId != selection.requestId)
            return ResultError::Stale;
        selection.status = s;
        sanitizeOutputText(message, selection.message, RESULT_MESSAGE_MAX);
        selection.finishedMs = nowMs;
        ++ctlSeq;
        return ResultError::None;
    }

    void tick(uint32_t nowMs) {
        if (selection.status == SelectionStatus::Pending &&
            nowMs - selection.createdMs >= SELECTION_TIMEOUT_MS) {
            selection.status = SelectionStatus::Timeout;
            selection.finishedMs = nowMs;
        }
        if (hasList && !fresh(nowMs))
            hasList = false; // Dropped: OLED shows MAC NOT CONNECTED.
    }

    // Terminal statuses stay visible for 10 s; pending always visible.
    bool selectionVisible(uint32_t nowMs) const {
        if (selection.status == SelectionStatus::Pending)
            return true;
        if (selection.status == SelectionStatus::None)
            return false;
        return nowMs - selection.finishedMs < SELECTION_RESULT_VISIBLE_MS;
    }

    // Indices of entries for the OLED list: groups or non-groups.
    uint8_t filter(bool groups, uint8_t *indices) const {
        uint8_t n = 0;
        for (uint8_t i = 0; i < count; ++i)
            if ((outputs[i].kind == OutputKind::CastGroup) == groups)
                indices[n++] = i;
        return n;
    }
};

// OLED row text: '*' active, suffix ".." connecting / "!" failed. 21 chars max.
inline void speakerRowText(const SpeakerOutput &o, bool active, char *out, size_t capacity) {
    const char *suffix = o.state == OutputState::Connecting ? ".."
                         : o.state == OutputState::Failed   ? "!"
                                                            : "";
    // 6 px glyphs, 112 px usable after the cursor indent: 18 characters.
    const size_t budget = 18;
    const size_t fixed = 1 + strlen(suffix);
    char name[OUTPUT_NAME_MAX + 1];
    strncpy(name, o.name, sizeof(name) - 1);
    name[sizeof(name) - 1] = '\0';
    if (strlen(name) > budget - fixed)
        name[budget - fixed] = '\0';
    snprintf(out, capacity, "%c%s%s", active ? '*' : ' ', name, suffix);
}

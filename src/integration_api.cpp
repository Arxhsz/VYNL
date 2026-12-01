#include "integration_api.h"

#include "audio.h"
#include "config.h"
#include "device_state.h"
#include "diag_math.h"
#include "led_controller.h"
#include "network_audio.h"
#include "now_playing.h"
#include "pairing.h"
#include "speakers.h"

#include <Arduino.h>
#include <ESPmDNS.h>
#include <WebServer.h>
#include <WiFi.h>
#include <esp_timer.h>
#include <stdarg.h>
#include <stdlib.h>

namespace {
WebServer server(80);
bool started = false;
bool mdnsRunning = false;
uint32_t mdnsIp = 0;
uint32_t lastMdnsAttemptMs = 0;
constexpr uint32_t MDNS_RETRY_MS = 30000;
constexpr int MAX_BODY_BYTES = 4096;
int authSlot = -1; // Slot whose bearer authenticated the current request.

// Bounded JSON builder: never writes past the buffer and records truncation
// so a too-small buffer becomes a visible 500 instead of malformed JSON.
struct JsonWriter {
    char *buffer;
    size_t capacity;
    size_t length = 0;
    bool overflow = false;

    JsonWriter(char *b, size_t c) : buffer(b), capacity(c) { buffer[0] = '\0'; }
    void add(const char *format, ...) __attribute__((format(printf, 2, 3))) {
        if (overflow)
            return;
        va_list args;
        va_start(args, format);
        const int written = vsnprintf(buffer + length, capacity - length, format, args);
        va_end(args);
        if (written < 0 || size_t(written) >= capacity - length) {
            overflow = true;
            buffer[length] = '\0';
            return;
        }
        length += size_t(written);
    }
    void boolean(const char *key, bool value) { add("\"%s\":%s,", key, value ? "true" : "false"); }
    // Quoted JSON string of already-ASCII text (escapes " \ and controls).
    void string(const char *text) {
        add("\"");
        for (const char *p = text; *p && !overflow; ++p) {
            if (*p == '"' || *p == '\\')
                add("\\%c", *p);
            else if (uint8_t(*p) < 0x20)
                add("\\u%04x", unsigned(uint8_t(*p)));
            else
                add("%c", *p);
        }
        add("\"");
    }
    void hex(const uint8_t *data, size_t n) {
        char text[2 * 256 + 1];
        if (n > 256) {
            overflow = true;
            return;
        }
        toHex(data, n, text);
        add("\"%s\"", text);
    }
};

// Static response buffer: only the loop task serves HTTP. Typical status is
// ~1.8 KB; 3 KB covers worst-case escaped now-playing text and 10-digit counters.
char body[3072];

bool isGet() { return server.method() == HTTP_GET; }

void sendJson(int code, const char *json) {
    // CORS only on GET; mutating responses carry no CORS header and OPTIONS
    // preflights are not answered, so browsers cannot send a bearer cross-origin.
    if (isGet())
        server.sendHeader("Access-Control-Allow-Origin", "*");
    server.send(code, "application/json", json);
}

void sendError(int code, const char *error) {
    char json[80];
    snprintf(json, sizeof(json), "{\"ok\":false,\"error\":\"%s\"}", error);
    sendJson(code, json);
}

void sendWriter(const JsonWriter &json, int code = 200) {
    if (json.overflow) {
        Serial.println("API: response truncated; increase buffer");
        sendError(500, "response_overflow");
        return;
    }
    sendJson(code, json.buffer);
}

bool authorized() {
    if (!pairingAuthorize(server.header("Authorization").c_str(), &authSlot)) {
        server.sendHeader("WWW-Authenticate", "Bearer realm=\"VYNL\"");
        sendError(401, "unauthorized");
        return false;
    }
    return true;
}

bool argU32(const char *name, uint32_t &out) {
    if (!server.hasArg(name))
        return false;
    const String &v = server.arg(name);
    if (!v.length() || v.length() > 10)
        return false;
    char *end = nullptr;
    const unsigned long long parsed = strtoull(v.c_str(), &end, 10);
    if (*end || parsed > 0xFFFFFFFFull || v[0] == '-')
        return false;
    out = uint32_t(parsed);
    return true;
}

bool argHex(const char *name, uint8_t *out, size_t n) {
    return server.hasArg(name) && fromHex(server.arg(name).c_str(), out, n);
}

uint16_t argSeconds(const char *name) {
    uint32_t v = 0;
    argU32(name, v);
    return uint16_t(v > 65535 ? 65535 : v);
}

const char *formatToken(WireFormat f) { return f == WireFormat::S24LE ? "s24" : "s16"; }

// ---- Status (§8.3) ---------------------------------------------------------
void status() {
    const uint32_t nowMs = millis();
    const AudioStats audio = audioSnapshot();
    const NetworkStats net = networkSnapshot();
    const LedOutputState led = ledOutputSnapshot();
    const FirmwareState state = deviceState();
    const DeviceHealth health = deviceHealth();
    const NowPlayingInfo np = nowPlayingSnapshot(nowMs);
    static SpeakerModel speakers; // ~1 KB: static, off the loop stack.
    speakersSnapshot(speakers);
    const IPAddress ip = WiFi.localIP();
    const bool wifi = WiFi.status() == WL_CONNECTED;
    const uint8_t receivers = pairingCount();
    PairingSession &pairing = pairingSession();

    JsonWriter json(body, sizeof(body));
    json.add("{\"name\":\"VYNL\",\"version\":\"%s\",\"api\":2,\"state\":\"%s\",", VYNL_VERSION,
             firmwareStateName(state));
    json.boolean("wifi", wifi);
    json.add("\"rssi\":%d,\"ip\":\"%u.%u.%u.%u\",\"uptime_s\":%llu,", wifi ? int(WiFi.RSSI()) : 0,
             ip[0], ip[1], ip[2], ip[3], (unsigned long long)(esp_timer_get_time() / 1000000));
    json.boolean("i2s", audio.running);
    json.add("\"fps\":%.1f,", audio.fps);
    json.boolean("streaming", net.streaming);
    json.boolean("stream_requested", net.requested);
    json.boolean("receiver", net.receiver);
    json.add("\"mode\":\"%s\",\"gain_q15\":%ld,\"gain_db\":%d,", audioModeName(net.mode),
             (long)net.gainQ15, normalGainDb(net.gainQ15));
    json.add("\"left_peak\":%lu,\"right_peak\":%lu,\"capture_drops\":%lu,"
             "\"network_drops\":%lu,\"i2s_errors\":%lu,",
             (unsigned long)audio.peak[0], (unsigned long)audio.peak[1],
             (unsigned long)(audio.queueDrops + audio.overflows), (unsigned long)net.drops,
             (unsigned long)audio.errors);
    json.boolean("led_red", led.red);
    json.boolean("led_blue", led.blue);
    json.boolean("led_red_pin", led.redPin);
    json.boolean("led_blue_pin", led.bluePin);
    json.add("\"format\":\"%s\",", formatToken(net.format));
    json.boolean("paired", receivers > 0);
    json.add("\"device_id\":");
    json.hex(pairingDeviceId(), PAIR_ID_BYTES);
    json.add(",\"boot_id\":\"%08lx\",", (unsigned long)deviceBootId());
    json.boolean("transport_error", net.error || net.socketError);

    json.add("\"pairing\":{\"paired\":%s,\"receivers\":%u,\"max_receivers\":%u,"
             "\"window_open\":%s,\"window_remaining_s\":%lu},",
             receivers ? "true" : "false", unsigned(receivers), unsigned(MAX_PAIRED_RECEIVERS),
             pairing.windowOpen() ? "true" : "false",
             (unsigned long)pairing.remainingSeconds(nowMs));

    if (net.receiver)
        json.add("\"lease\":{\"active\":true,\"ip\":\"%u.%u.%u.%u\",\"port\":%u,"
                 "\"hello_version\":%u,\"authenticated\":%s,\"slot\":%d,\"caps\":%u,"
                 "\"audio_tag\":%s,\"hello_age_ms\":%lu,\"max_hello_gap_ms\":%lu},",
                 net.ip[0], net.ip[1], net.ip[2], net.ip[3], unsigned(net.leasePort),
                 unsigned(net.helloVersion), net.authenticated ? "true" : "false",
                 int(net.leaseSlot), unsigned(net.leaseCaps), net.audioTag ? "true" : "false",
                 (unsigned long)net.helloAgeMs, (unsigned long)net.hello.maxHelloGapMs);
    else
        json.add("\"lease\":{\"active\":false,\"ip\":null,\"port\":null,\"hello_version\":null,"
                 "\"authenticated\":null,\"slot\":null,\"caps\":null,\"audio_tag\":null,"
                 "\"hello_age_ms\":null,\"max_hello_gap_ms\":%lu},",
                 (unsigned long)net.hello.maxHelloGapMs);

    json.add("\"stream\":{\"format\":\"%s\",\"session\":\"%08lx\",\"packets\":%lu,"
             "\"pps\":%.1f,\"drops\":%lu,\"send_failures\":%lu,\"stale_drops\":%lu,"
             "\"retries\":%lu,\"recovered\":%lu,\"queue_high_water\":%u,"
             "\"max_process_us\":%lu,\"max_send_us\":%lu,\"tag_us\":%lu,\"tag_max_us\":%lu,"
             "\"output_peak\":%lu,\"session_starts\":%lu},",
             formatToken(net.format), (unsigned long)(net.streaming ? net.session : 0),
             (unsigned long)net.packets, double(health.packetsPerSecond),
             (unsigned long)net.drops, (unsigned long)net.sendFailures,
             (unsigned long)net.staleDrops, (unsigned long)net.sendRetries,
             (unsigned long)net.recoveredSends, unsigned(net.queueHighWater),
             (unsigned long)net.maxProcessUs, (unsigned long)net.maxSendUs,
             (unsigned long)net.tagLastUs, (unsigned long)net.tagMaxUs,
             (unsigned long)net.outputPeak, (unsigned long)net.sessionStarts);

    const uint32_t inputPeak = max(audio.peak[0], audio.peak[1]);
    json.add("\"audio\":{\"peak_dbfs\":[%.1f,%.1f],\"rms_dbfs\":[%.1f,%.1f],"
             "\"headroom_db\":%.1f,\"dc_offset\":[%ld,%ld],",
             dbfs24(audio.peak[0]), dbfs24(audio.peak[1]), dbfs24(audio.rms[0]),
             dbfs24(audio.rms[1]), headroomDb(inputPeak), (long)audio.dc[0], (long)audio.dc[1]);
    float balance = 0;
    if (balanceDb(audio.rms[0], audio.rms[1], &balance))
        json.add("\"balance_db\":%.1f,", balance);
    else
        json.add("\"balance_db\":null,");
    json.add("\"adc_near_fs_1s\":%lu,\"adc_near_fs_total\":%llu,\"digital_clip_total\":%lu,"
             "\"overflows\":%lu,\"queue_drops\":%lu,\"timeouts\":%lu},",
             (unsigned long)audio.nearFullScale1s, (unsigned long long)audio.nearFullScaleTotal,
             (unsigned long)net.digitalClipSamples, (unsigned long)audio.overflows,
             (unsigned long)audio.queueDrops, (unsigned long)audio.timeouts);

    json.add("\"security\":{\"hello_rejected\":%lu,\"hello_rejected_v1\":%lu,"
             "\"hello_replays\":%lu,\"challenges_sent\":%lu,\"hello_invalid\":%lu},",
             (unsigned long)net.hello.helloRejected, (unsigned long)net.hello.helloRejectedV1,
             (unsigned long)net.hello.helloReplays, (unsigned long)net.hello.challengesSent,
             (unsigned long)net.hello.helloInvalid);

    const bool listFresh = speakers.fresh(nowMs);
    json.add("\"speakers\":{\"count\":%u,\"active_id\":", listFresh ? unsigned(speakers.count) : 0u);
    json.string(listFresh ? speakers.activeId : "");
    json.add(",\"ctl_seq\":%u,\"pending\":%s,", unsigned(speakers.ctlSeq),
             speakers.selection.status == SelectionStatus::Pending ? "true" : "false");
    if (speakers.hasList)
        json.add("\"list_age_ms\":%lu},", (unsigned long)(nowMs - speakers.updatedMs));
    else
        json.add("\"list_age_ms\":null},");

    if (np.valid) {
        json.add("\"now_playing\":{\"valid\":true,\"title\":");
        json.string(np.title);
        json.add(",\"artist\":");
        json.string(np.artist);
        json.add(",\"position_ms\":%lu,\"duration_s\":%u,\"playing\":%s}}",
                 (unsigned long)nowPlayingPositionAt(np, nowMs), unsigned(np.durationSeconds),
                 np.playing ? "true" : "false");
    } else {
        json.add("\"now_playing\":{\"valid\":false}}");
    }

    // Stack/heap health stays on the Serial NET line: the contract asks for a
    // body under 2 KB and HA polls this every 5 s.
    sendWriter(json);
}

// ---- Control endpoints ------------------------------------------------------
void streamStart() {
    if (!setStreaming(true)) {
        sendError(409, "receiver_not_found");
        return;
    }
    sendJson(200, "{\"ok\":true,\"stream_requested\":true}");
}
void streamStop() {
    setStreaming(false);
    sendJson(200, "{\"ok\":true,\"stream_requested\":false}");
}
void mode(AudioMode value) {
    setAudioMode(value);
    char json[64];
    snprintf(json, sizeof(json), "{\"ok\":true,\"mode\":\"%s\"}", audioModeName(value));
    sendJson(200, json);
}
void modeNormal() { mode(AudioMode::Normal); }
void modeRaw() { mode(AudioMode::Raw); }
void modeZero() { mode(AudioMode::DigitalZero); }

void gain() {
    const String &v = server.arg("db");
    const int db = v == "-6" ? -6 : v == "-3" ? -3 : v == "0" ? 0 : v == "3" || v == "+3" ? 3
                 : v == "6" || v == "+6" ? 6 : 99;
    if (!setNormalGainDb(db)) {
        sendError(400, "bad_request");
        return;
    }
    char json[80];
    snprintf(json, sizeof(json), "{\"ok\":true,\"gain_db\":%d,\"gain_q15\":%ld}", db,
             (long)networkSnapshot().gainQ15);
    sendJson(200, json);
}

void nowPlaying() {
    if (server.arg("clear") == "1") {
        nowPlayingClear();
        sendJson(200, "{\"ok\":true}");
        return;
    }
    if (!server.hasArg("title") || !server.arg("title").length()) {
        sendError(400, "title_required");
        return;
    }
    uint32_t positionMs = 0;
    if (!argU32("position_ms", positionMs))
        positionMs = uint32_t(argSeconds("elapsed")) * 1000;
    const bool playing = server.arg("playing") != "0";
    nowPlayingSet(server.arg("title").c_str(), server.arg("artist").c_str(), positionMs,
                  argSeconds("duration"), playing, millis());
    sendJson(200, "{\"ok\":true}");
}

void ledPurple() {
    ledShowPurple();
    sendJson(200, "{\"ok\":true,\"color\":\"purple\",\"duration_ms\":5000,"
                  "\"note\":\"static GPIO drive; PWM is disabled\"}");
}

// ---- Speakers (§4) -----------------------------------------------------------
void speakersPost() {
    uint32_t rev = 0, n = 0;
    if (!argU32("rev", rev) || !argU32("n", n) || n > MAX_OUTPUTS) {
        sendError(400, "bad_request");
        return;
    }
    const String active = server.arg("active");
    if (active.length() && !validOutputId(active.c_str())) {
        sendError(400, "bad_request");
        return;
    }
    static SpeakerOutput items[MAX_OUTPUTS];
    for (uint32_t i = 0; i < n; ++i) {
        char key[8];
        snprintf(key, sizeof(key), "id%lu", (unsigned long)i);
        const String id = server.arg(key);
        snprintf(key, sizeof(key), "kind%lu", (unsigned long)i);
        const String kind = server.arg(key);
        snprintf(key, sizeof(key), "state%lu", (unsigned long)i);
        const String outState = server.arg(key);
        snprintf(key, sizeof(key), "name%lu", (unsigned long)i);
        items[i] = SpeakerOutput();
        if (!validOutputId(id.c_str()) || !parseOutputKind(kind.c_str(), items[i].kind) ||
            !parseOutputState(outState.c_str(), items[i].state)) {
            sendError(400, "bad_request");
            return;
        }
        strncpy(items[i].id, id.c_str(), OUTPUT_ID_MAX);
        sanitizeOutputText(server.arg(key).c_str(), items[i].name, OUTPUT_NAME_MAX);
    }
    speakersPublish(items, uint8_t(n), active.c_str(), rev, millis());
    char json[64];
    snprintf(json, sizeof(json), "{\"ok\":true,\"rev\":%lu,\"count\":%lu}", (unsigned long)rev,
             (unsigned long)n);
    sendJson(200, json);
}

void speakersGet() {
    const uint32_t nowMs = millis();
    static SpeakerModel m;
    speakersSnapshot(m);
    static char buffer[2560]; // 12 outputs with worst-case escaping stay below this.
    JsonWriter json(buffer, sizeof(buffer));
    json.add("{\"ok\":true,\"boot_id\":\"%08lx\",\"ctl_seq\":%u,\"rev\":%lu,",
             (unsigned long)deviceBootId(), unsigned(m.ctlSeq), (unsigned long)m.rev);
    if (m.hasList)
        json.add("\"age_ms\":%lu,", (unsigned long)(nowMs - m.updatedMs));
    else
        json.add("\"age_ms\":null,");
    json.add("\"active_id\":");
    json.string(m.activeId);
    json.add(",\"outputs\":[");
    for (uint8_t i = 0; m.hasList && i < m.count; ++i) {
        json.add("%s{\"id\":\"%s\",\"name\":", i ? "," : "", m.outputs[i].id);
        json.string(m.outputs[i].name);
        json.add(",\"kind\":\"%s\",\"state\":\"%s\"}", outputKindName(m.outputs[i].kind),
                 outputStateName(m.outputs[i].state));
    }
    json.add("],\"selection\":");
    if (m.selectionVisible(nowMs)) {
        json.add("{\"request_id\":%lu,\"output_id\":\"%s\",\"status\":\"%s\",\"age_ms\":%lu}}",
                 (unsigned long)m.selection.requestId, m.selection.outputId,
                 selectionStatusName(m.selection.status),
                 (unsigned long)(nowMs - m.selection.createdMs));
    } else {
        json.add("null}");
    }
    sendWriter(json);
}

void speakersResultPost() {
    uint32_t requestId = 0;
    if (!argU32("request_id", requestId)) {
        sendError(400, "bad_request");
        return;
    }
    switch (speakersResult(requestId, server.arg("status").c_str(), server.arg("message").c_str(),
                           millis())) {
    case ResultError::None:
        sendJson(200, "{\"ok\":true}");
        break;
    case ResultError::Stale:
        sendError(409, "stale_request");
        break;
    case ResultError::BadRequest:
        sendError(400, "bad_request");
        break;
    }
}

// ---- Pairing (§2.3, window-gated; no bearer) ------------------------------------
void sendPairError(PairError e) {
    switch (e) {
    case PairError::None: sendJson(200, "{\"ok\":true}"); break;
    case PairError::WindowClosed: sendError(409, "pairing_window_closed"); break;
    case PairError::Busy: sendError(409, "pairing_busy"); break;
    case PairError::Full: sendError(409, "pairing_full"); break;
    case PairError::BadRequest: sendError(400, "bad_request"); break;
    case PairError::UnknownPairing: sendError(404, "unknown_pairing"); break;
    case PairError::BadState: sendError(409, "bad_state"); break;
    case PairError::ConfirmFailed: sendError(403, "confirm_failed"); break;
    case PairError::Internal: sendError(500, "internal"); break;
    }
}

void pairBegin() {
    static uint8_t yr[DH_BYTES];
    static uint8_t yd[DH_BYTES];
    uint8_t receiverId[PAIR_ID_BYTES], pairingId[PAIRING_ID_BYTES], commit[32];
    if (!argHex("receiver_id", receiverId, sizeof(receiverId)) || !argHex("pub", yr, DH_BYTES) ||
        server.arg("receiver_name").length() > PAIR_NAME_BYTES) {
        sendError(400, "bad_request");
        return;
    }
    // One 2048-bit modexp (Z) in the loop task; see pairingOpenWindow().
    const int64_t start = esp_timer_get_time();
    const PairError e = pairingSession().begin(millis(), receiverId,
                                               server.arg("receiver_name").c_str(), yr,
                                               pairingId, yd, commit);
    const uint32_t us = uint32_t(esp_timer_get_time() - start);
    if (e != PairError::None) {
        if (e == PairError::Internal)
            Serial.println("PAIR fail reason=dh");
        sendPairError(e);
        return;
    }
    Serial.printf("PAIR begin dh_us=%lu\n", (unsigned long)us);
    JsonWriter json(body, sizeof(body));
    json.add("{\"ok\":true,\"pairing_id\":");
    json.hex(pairingId, PAIRING_ID_BYTES);
    json.add(",\"device_id\":");
    json.hex(pairingDeviceId(), PAIR_ID_BYTES);
    json.add(",\"pub\":");
    json.hex(yd, DH_BYTES);
    json.add(",\"commit\":");
    json.hex(commit, 32);
    json.add(",\"dh_group\":14}");
    sendWriter(json);
}

void pairNonce() {
    uint8_t pairingId[PAIRING_ID_BYTES], nr[PAIR_NONCE_BYTES], nd[PAIR_NONCE_BYTES];
    if (!argHex("pairing_id", pairingId, sizeof(pairingId)) ||
        !argHex("nonce", nr, sizeof(nr))) {
        sendError(400, "bad_request");
        return;
    }
    const PairError e = pairingSession().nonce(millis(), pairingId, nr, nd);
    if (e != PairError::None) {
        sendPairError(e);
        return;
    }
    char hex[2 * PAIR_NONCE_BYTES + 1];
    toHex(nd, sizeof(nd), hex);
    char json[80];
    snprintf(json, sizeof(json), "{\"ok\":true,\"nonce\":\"%s\"}", hex);
    sendJson(200, json);
}

void pairConfirmPost() {
    uint8_t pairingId[PAIRING_ID_BYTES], mac[32];
    if (!argHex("pairing_id", pairingId, sizeof(pairingId)) || !argHex("mac", mac, sizeof(mac))) {
        sendError(400, "bad_request");
        return;
    }
    const PairError e = pairingSession().confirm(millis(), pairingId, mac);
    if (e == PairError::ConfirmFailed)
        Serial.println("PAIR fail reason=confirm");
    if (e != PairError::None) {
        sendPairError(e);
        return;
    }
    sendJson(202, "{\"ok\":true,\"state\":\"awaiting_button\"}");
}

void pairStatus() {
    uint8_t pairingId[PAIRING_ID_BYTES];
    if (!argHex("pairing_id", pairingId, sizeof(pairingId))) {
        sendError(400, "bad_request");
        return;
    }
    PairState state;
    uint8_t confirm[32];
    bool hasConfirm = false;
    const PairingSession &session = pairingSession();
    const PairError e = session.status(pairingId, state, confirm, hasConfirm);
    if (e != PairError::None) {
        sendPairError(e);
        return;
    }
    char json[160];
    if (hasConfirm) {
        char hex[65];
        toHex(confirm, 32, hex);
        snprintf(json, sizeof(json), "{\"ok\":true,\"state\":\"paired\",\"confirm\":\"%s\",\"slot\":%d}",
                 hex, session.slot());
    } else {
        snprintf(json, sizeof(json), "{\"ok\":true,\"state\":\"%s\"}", pairStateName(state));
    }
    sendJson(200, json);
}

void pairCancel() {
    uint8_t pairingId[PAIRING_ID_BYTES];
    if (!argHex("pairing_id", pairingId, sizeof(pairingId))) {
        sendError(400, "bad_request");
        return;
    }
    const PairError e = pairingSession().cancel(millis(), pairingId);
    if (e == PairError::None)
        Serial.println("PAIR fail reason=cancelled");
    sendPairError(e);
}

void pairForget() {
    const String scope = server.hasArg("scope") ? server.arg("scope") : String("self");
    if (scope != "self" && scope != "all") {
        sendError(400, "bad_request");
        return;
    }
    uint8_t remaining = 0;
    if (pairingCount() > 0) {
        if (scope == "all")
            pairingForgetAll();
        remaining = scope == "all" ? 0 : pairingForgetSlot(authSlot);
    }
    char json[48];
    snprintf(json, sizeof(json), "{\"ok\":true,\"remaining\":%u}", unsigned(remaining));
    sendJson(200, json);
}

void rootPage() {
    server.sendHeader("Access-Control-Allow-Origin", "*");
    server.send(200, "text/html",
                "<!doctype html><meta name=viewport content='width=device-width'>"
                "<style>body{margin:0;background:#09070b;color:#f5eee4;font:16px system-ui}"
                "main{max-width:520px;margin:8vh auto;padding:28px;background:#19121f;"
                "border:1px solid #bd9860;border-radius:24px}h1{letter-spacing:.28em}"
                "button{padding:12px;margin:5px;border:0;border-radius:12px;color:white;"
                "background:#7133a9}input{width:100%;box-sizing:border-box;padding:10px;"
                "background:#0b090e;color:#f5eee4;border:1px solid #5f506a;border-radius:10px}"
                "pre{white-space:pre-wrap;color:#cdbbd8}</style>"
                "<main><h1>VYNL</h1><p>Wireless vinyl control</p>"
                "<input id=t type=password autocomplete=off placeholder='Token (paired mode)'>"
                "<button onclick=p('/api/stream/start')>Start stream</button>"
                "<button onclick=p('/api/stream/stop')>Stop stream</button>"
                "<button onclick=p('/api/mode/normal')>Normal</button><pre id=s></pre></main>"
                "<script>try{t.value=sessionStorage.getItem('vynl_token')||''}catch(e){}"
                "t.onchange=()=>{try{sessionStorage.setItem('vynl_token',t.value.trim())}catch(e){}};"
                "async function p(u){const h={},k=t.value.trim().replace(/^Bearer\\s+/i,'');"
                "if(k)h.Authorization='Bearer '+k;const r=await fetch(u,{method:'POST',headers:h});"
                "if(r.status==401)alert('Paired: enter the token from the VYNL Mac app');refresh()}"
                "async function refresh(){s.textContent=JSON.stringify(await(await fetch('/api/status')).json(),null,2)}"
                "setInterval(refresh,1000);refresh()</script>");
}

enum class Auth : uint8_t { Open, Bearer, Window };

struct Route {
    const char *path;
    HTTPMethod method;
    void (*handler)();
    Auth auth;
};

// Every HTTP route. Bearer routes require Authorization in paired mode only
// (open mode ignores it); window routes are gated by the pairing session.
const Route ROUTES[] = {
    {"/", HTTP_GET, rootPage, Auth::Open},
    {"/api/status", HTTP_GET, status, Auth::Open},
    {"/api/stream/start", HTTP_POST, streamStart, Auth::Bearer},
    {"/api/stream/stop", HTTP_POST, streamStop, Auth::Bearer},
    {"/api/mode/normal", HTTP_POST, modeNormal, Auth::Bearer},
    {"/api/mode/raw", HTTP_POST, modeRaw, Auth::Bearer},
    {"/api/mode/zero", HTTP_POST, modeZero, Auth::Bearer},
    {"/api/gain", HTTP_POST, gain, Auth::Bearer},
    {"/api/now-playing", HTTP_POST, nowPlaying, Auth::Bearer},
    {"/api/led/purple", HTTP_POST, ledPurple, Auth::Bearer},
    {"/api/speakers", HTTP_POST, speakersPost, Auth::Bearer},
    {"/api/speakers", HTTP_GET, speakersGet, Auth::Bearer},
    {"/api/speakers/result", HTTP_POST, speakersResultPost, Auth::Bearer},
    {"/api/pair/begin", HTTP_POST, pairBegin, Auth::Window},
    {"/api/pair/nonce", HTTP_POST, pairNonce, Auth::Window},
    {"/api/pair/confirm", HTTP_POST, pairConfirmPost, Auth::Window},
    {"/api/pair/status", HTTP_GET, pairStatus, Auth::Window},
    {"/api/pair/cancel", HTTP_POST, pairCancel, Auth::Window},
    {"/api/pair/forget", HTTP_POST, pairForget, Auth::Bearer},
};

void dispatch(const Route &route) {
    // WebServer has already buffered the body; this rejects oversized
    // requests before any handler parses them.
    if (server.clientContentLength() > MAX_BODY_BYTES) {
        sendError(413, "too_large");
        return;
    }
    authSlot = -1;
    if (route.auth == Auth::Bearer && !authorized())
        return;
    route.handler();
}

void registerRoutes() {
    static const char *headers[] = {"Authorization"};
    server.collectHeaders(headers, 1);
    for (const Route &route : ROUTES)
        server.on(route.path, route.method, [&route] { dispatch(route); });
    server.onNotFound([] { sendError(404, "not_found"); });
}

// ESP-IDF's mDNS responder follows STA netif events, so it survives a Wi-Fi
// reconnect on its own. It is restarted only if the DHCP address changes or a
// previous begin() failed (retried every 30 s).
void maintainMdns(uint32_t nowMs) {
    const uint32_t ip = uint32_t(WiFi.localIP());
    if (mdnsRunning && ip == mdnsIp)
        return;
    if (!mdnsRunning && mdnsIp == ip && nowMs - lastMdnsAttemptMs < MDNS_RETRY_MS)
        return;
    lastMdnsAttemptMs = nowMs;
    if (mdnsRunning) {
        MDNS.end();
        Serial.println("mDNS: address changed, restarting");
    }
    mdnsIp = ip;
    mdnsRunning = MDNS.begin("vynl");
    if (mdnsRunning)
        mdnsRunning = MDNS.addService("http", "tcp", 80);
    if (!mdnsRunning)
        Serial.println("mDNS: start failed; will retry");
}

void beginServer() {
    registerRoutes();
    server.begin();
    started = true;
    const IPAddress ip = WiFi.localIP();
    Serial.printf("Integration API: http://%u.%u.%u.%u/ (vynl.local when mDNS is available)\n",
                  ip[0], ip[1], ip[2], ip[3]);
}
} // namespace

void integrationApiUpdate(bool networkReady) {
    if (!networkReady)
        return;
    if (!started)
        beginServer();
    static uint32_t lastMdnsCheckMs = 0;
    const uint32_t nowMs = millis();
    if (nowMs - lastMdnsCheckMs >= 1000 || !lastMdnsCheckMs) {
        lastMdnsCheckMs = nowMs;
        maintainMdns(nowMs);
    }
    // Non-blocking while idle; a slow client can still hold the loop for up to
    // WebServer's fixed HTTP_MAX_* timeouts (5 s) while a request is parsed.
    server.handleClient();
}

#include "audio.h"
#include "contract_vectors.h"
#include "device_state.h"
#include "diag_math.h"
#include "encoder_logic.h"
#include "integration_api.h"
#include "led_controller.h"
#include "network_audio.h"
#include "now_playing.h"
#include "pairing.h"
#include "pcm.h"
#include "speakers.h"
#include "timing.h"
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <Arduino.h>
#include <WiFi.h>
#include <WiFiManager.h>
#include <Wire.h>
#include <driver/gpio.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <esp_wifi.h>

namespace {
Adafruit_SSD1306 display(128, 64, &Wire, -1);
WiFiManager wifiManager;
const char VYNL_PORTAL_HEAD[] PROGMEM = R"VYNLHTML(
<style>
:root{color-scheme:dark;--ink:#f4ecdf;--muted:#b9ad9d;--purple:#8f4bd8;--gold:#c9a96a;--panel:#17121d}
*{box-sizing:border-box}body{min-height:100vh;margin:0!important;padding:22px!important;color:var(--ink)!important;background:radial-gradient(circle at 50% 0,#392446 0,#17101f 34%,#08070a 78%)!important;font-family:Inter,ui-sans-serif,system-ui,-apple-system,sans-serif!important}
.wrap{max-width:440px!important;margin:18px auto!important;padding:28px!important;background:linear-gradient(145deg,rgba(30,23,37,.97),rgba(13,11,16,.98))!important;border:1px solid rgba(201,169,106,.42);border-radius:24px;box-shadow:0 24px 70px #000b,0 0 0 1px #8f4bd81a}
.wrap:before{content:'';display:block;width:84px;height:84px;margin:0 auto 20px;border-radius:50%;background:radial-gradient(circle,#c9a96a 0 5px,#2a1634 6px 16px,#09090b 17px 21px,#272229 22px 23px,#09090b 24px 31px,#262127 32px 33px,#09090b 34px 41px,#242025 42px 43px,#09090b 44px);box-shadow:0 0 0 2px #c9a96a33,0 12px 28px #0009}
h1{margin:0!important;font-family:Georgia,serif!important;font-size:2.35rem!important;letter-spacing:.28em;text-indent:.28em;color:var(--ink)!important}h3{margin:8px 0 25px!important;color:var(--gold)!important;font-size:.75rem!important;letter-spacing:.2em;text-transform:uppercase}
button{width:100%!important;padding:13px 16px!important;border:1px solid #a96ee5!important;border-radius:12px!important;color:white!important;background:linear-gradient(135deg,#7133a9,#4c2175)!important;font-weight:700!important;letter-spacing:.035em;box-shadow:0 8px 22px #0006!important}button:hover{filter:brightness(1.14)}
input,select{width:100%!important;padding:13px!important;color:var(--ink)!important;background:#0b090e!important;border:1px solid #5f506a!important;border-radius:10px!important;outline:none}input:focus,select:focus{border-color:var(--purple)!important;box-shadow:0 0 0 3px #8f4bd833}
label{display:block;text-align:left;color:var(--muted);font-size:.82rem;font-weight:700;letter-spacing:.04em}a{color:#d5a7ff!important}.msg{border-radius:12px!important;background:#24182d!important;border:1px solid #684886!important}.vynl-kicker{margin:0 0 22px;color:var(--muted);line-height:1.55}.q{filter:hue-rotate(225deg) saturate(1.2)}hr{border:0;border-top:1px solid #5b465f66}
</style>)VYNLHTML";
const char VYNL_PORTAL_MENU[] PROGMEM =
    "<p class='vynl-kicker'>Connect VYNL to your home network to begin wireless vinyl streaming.</p>";
bool oledReady = false;
enum Screen {
    Home,
    Stream,
    Input,
    Status,
    Speakers,
    SelectSpeaker,
    Groups,
    NowPlaying,
    Settings,
    Network,
    System,
    About,
    Screensavers,
    Pairing,
    SpeakerResult
};
enum class ScreensaverMode : uint8_t { Visualizer, Vinyl, Bounce, NowPlaying };
Screen screen = Home;
int selections[6] = {};
int listSelection = 0;       // Select Speaker / Groups list cursor.
bool listGroups = false;     // Which list SpeakerResult returns to.
uint32_t selectedRequestId = 0;
char selectedName[OUTPUT_NAME_MAX + 1] = {};
Deadline forgetConfirm;      // Second press within 3 s forgets all pairings.
Deadline pairingOverlayHold; // Outcome screen after a pairing ends.
Deadline pairingNotice;      // "PAIRING FULL" etc.
const char *pairingNoticeText = "";
PairState previousPairState = PairState::Closed;
uint32_t previousRejectEvents = 0;
uint32_t lastRejectNoticeMs = 0;
bool rejectNoticeShown = false;
SpeakerModel speakerView; // Refreshed once per draw/input pass.
ScreensaverMode screensaverMode = ScreensaverMode::Visualizer;
bool screensaverActive = false;
bool suppressWakePress = false;
uint32_t lastInteraction = 0;
AudioStats audio;
NetworkStats net;
FirmwareState firmwareState = FirmwareState::WifiConnecting;
uint32_t lastDraw = 0, lastLog = 0;
uint32_t lastWiFiProcess = 0;
Deadline messageTimer;
const char *message = "";
portMUX_TYPE encoderMux = portMUX_INITIALIZER_UNLOCKED;
volatile int encoderSteps = 0;
QuadratureDecoder encoder;
bool wifiEverConnected = false;
bool previousReceiver = false;
bool previousError = false;
bool previousStreaming = false;
WifiWatch wifiWatch;
volatile uint32_t wifiDisconnects = 0;
volatile uint8_t lastDisconnectReason = 0;
uint32_t loopStackFree = 0;
float packetsPerSecond = 0;
// Cached once per second so OLED redraws allocate no Strings.
char cachedSsid[33] = {};
char cachedIp[16] = "0.0.0.0";
int cachedRssi = 0;

void IRAM_ATTR encoderChanged() {
    // gpio_get_level is a register read; no peripheral-manager lookups as in
    // digitalRead(). D0/D1 are GPIO0/GPIO1 on the XIAO ESP32-C6.
    const uint8_t value = uint8_t((gpio_get_level(gpio_num_t(ENC_CLK_PIN)) << 1) |
                                  gpio_get_level(gpio_num_t(ENC_DT_PIN)));
    portENTER_CRITICAL_ISR(&encoderMux);
    encoderSteps = encoderSteps + encoder.update(value);
    portEXIT_CRITICAL_ISR(&encoderMux);
}
void showMessage(const char *text, uint32_t durationMs = 2000) {
    message = text;
    messageTimer.arm(millis(), durationMs);
}
void formatIp(char *out, size_t size, const IPAddress &ip) {
    snprintf(out, size, "%u.%u.%u.%u", ip[0], ip[1], ip[2], ip[3]);
}
void refreshNetworkCache() {
    wifi_ap_record_t ap = {};
    if (WiFi.status() == WL_CONNECTED && esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
        memcpy(cachedSsid, ap.ssid, sizeof(cachedSsid) - 1);
        cachedSsid[sizeof(cachedSsid) - 1] = '\0';
        cachedRssi = ap.rssi;
    } else {
        cachedSsid[0] = '\0';
        cachedRssi = 0;
    }
    formatIp(cachedIp, sizeof(cachedIp), WiFi.localIP());
}
// tone() drives the buzzer with LEDC PWM. While streaming, those edges sit on
// the same board as the PCM1808 analog path (the LED PWM experience showed
// such coupling is audible), so UI click beeps are suppressed while audio is
// being sent. They remain when not streaming; the boot cue runs before capture.
void beep() {
    if (net.streaming)
        return;
    tone(BUZZER_PIN, 2200, 12);
}
void bootSplash() {
    if (oledReady) {
        display.clearDisplay();
        display.setTextColor(SSD1306_WHITE);
        display.setTextWrap(false);
        display.setTextSize(2);
        display.setCursor(40, 24);
        display.print("VYNL");
        display.display();
    }
    // The startup cue finishes before I2S capture starts.
    constexpr uint16_t notes[] = {330, 247, 165};
    for (uint16_t note : notes) {
        tone(BUZZER_PIN, note, 130);
        delay(165);
    }
    noTone(BUZZER_PIN);
}
int menuIndex() {
    switch (screen) {
    case Home:
        return 0;
    case Stream:
        return 1;
    case Speakers:
        return 2;
    case Settings:
        return 3;
    case Screensavers:
        return 4;
    case Pairing:
        return 5;
    default:
        return -1;
    }
}
int menuCount(int menu) {
    static const int counts[] = {3, 5, 4, 6, 5, 3};
    return menu >= 0 && menu < 6 ? counts[menu] : 0;
}
void text(int y, const char *value) {
    display.setCursor(3, y);
    display.print(value);
}
void marqueeText(int y, const char *value, uint32_t phaseOffset = 0) {
    if (!value)
        return;
    constexpr int viewport = 122;
    constexpr int glyphWidth = 6;
    constexpr uint32_t holdMs = 1100;
    constexpr uint32_t stepMs = 70;
    constexpr int gap = 18;
    const int pixelWidth = int(strlen(value)) * glyphWidth;
    if (pixelWidth <= viewport) {
        display.setCursor(3, y);
        display.print(value);
        return;
    }
    const uint32_t travelMs = uint32_t(pixelWidth + gap) * stepMs;
    const uint32_t phase = (millis() + phaseOffset) % (holdMs + travelMs);
    const int offset = phase < holdMs ? 0 : int((phase - holdMs) / stepMs);
    display.setCursor(3 - offset, y);
    display.print(value);
    if (offset > pixelWidth - viewport) {
        display.setCursor(3 - offset + pixelWidth + gap, y);
        display.print(value);
    }
}
void header(const char *title) {
    text(3, title);
    // All icon pixels remain above the yellow/blue divider.
    if (WiFi.status() == WL_CONNECTED) {
        display.fillRect(113, 8, 2, 3, SSD1306_WHITE);
        display.fillRect(118, 5, 2, 6, SSD1306_WHITE);
        display.fillRect(123, 2, 2, 9, SSD1306_WHITE);
    } else {
        display.drawLine(117, 3, 124, 10, SSD1306_WHITE);
        display.drawLine(124, 3, 117, 10, SSD1306_WHITE);
    }
    display.drawLine(0, 14, 127, 14, SSD1306_WHITE);
}
void row(int index, const char *label, bool selected, int count) {
    int y = count == 3 ? 19 + index * 14 : count == 4 ? 18 + index * 11 : 16 + index * 10;
    if (selected)
        display.fillRoundRect(2, y - 1, 124, count == 3 ? 13 : count == 4 ? 11 : 10, 2,
                              SSD1306_WHITE);
    display.setTextColor(selected ? SSD1306_BLACK : SSD1306_WHITE);
    display.setCursor(7, y + 1);
    display.print(label);
    display.setTextColor(SSD1306_WHITE);
}
void scrollCues(int first, int count, int visible, int selected) {
    if (first > 0)
        display.fillTriangle(120, 20, 126, 20, 123, 16,
                             selected == first ? SSD1306_BLACK : SSD1306_WHITE);
    if (first + visible < count)
        display.fillTriangle(120, 58, 126, 58, 123, 62,
                             selected == first + visible - 1 ? SSD1306_BLACK : SSD1306_WHITE);
}
void meter(int y, uint32_t peak) {
    display.drawRect(14, y, 109, 7, SSD1306_WHITE);
    // Logarithmic meter from -60 dBFS to 0 dBFS, using full 24-bit peaks.
    float db = peak ? 20.0f * log10f(float(peak) / 8388608.0f) : -60.0f;
    int width = constrain(int((db + 60) * 107 / 60), 0, 107);
    display.fillRect(15, y + 1, width, 5, SSD1306_WHITE);
}
uint8_t visualLevel(uint32_t peak) {
    // The headphone source normally occupies the lower half of a 24-bit ADC
    // range. A linear shift made real music look motionless on the OLED.
    // This is display-only logarithmic scaling; captured/streamed PCM is untouched.
    if (!peak)
        return 0;
    const float db = 20.0f * log10f(float(peak) / 8388608.0f);
    return uint8_t(constrain(int((db + 62.0f) * 255.0f / 62.0f), 0, 255));
}
void drawNowPlayingBody() {
    const NowPlayingInfo track = nowPlayingSnapshot(millis());
    if (!track.valid) {
        text(27, "WAITING FOR TRACK");
        text(40, "VYNL NOW PLAYING");
        return;
    }
    marqueeText(19, track.title);
    marqueeText(30, track.artist, 420);
    display.drawRect(3, 40, 122, 7, SSD1306_WHITE);
    // Ticks locally between POSTs (§5); capped at the reported duration.
    const uint32_t elapsed = nowPlayingPositionAt(track, millis()) / 1000;
    const uint32_t duration = track.durationSeconds;
    const int width = duration ? constrain(int(elapsed * 120 / duration), 0, 120) : 0;
    display.fillRect(4, 41, width, 5, SSD1306_WHITE);
    char clock[24];
    if (duration)
        snprintf(clock, sizeof(clock), "%lu:%02lu / %lu:%02lu", (unsigned long)(elapsed / 60),
                 (unsigned long)(elapsed % 60), (unsigned long)(duration / 60),
                 (unsigned long)(duration % 60));
    else
        snprintf(clock, sizeof(clock), "%lu:%02lu", (unsigned long)(elapsed / 60),
                 (unsigned long)(elapsed % 60));
    display.setCursor(26, 53);
    display.print(clock);
}
void drawScreensaver() {
    header(net.streaming ? "NOW PLAYING" : "VYNL");
    const uint8_t left = visualLevel(audio.level[0]);
    const uint8_t right = visualLevel(audio.level[1]);
    if (screensaverMode == ScreensaverMode::Visualizer) {
        for (int i = 0; i < 10; ++i) {
            const uint8_t source = i < 5 ? left : right;
            const int shaped = source * (6 + (i * 7) % 5) / 10;
            const int height = constrain(shaped * 43 / 255, 1, 43);
            display.fillRect(4 + i * 12, 62 - height, 8, height, SSD1306_WHITE);
        }
    } else if (screensaverMode == ScreensaverMode::Vinyl) {
        const int cx = 64, cy = 39;
        display.drawCircle(cx, cy, 21, SSD1306_WHITE);
        display.drawCircle(cx, cy, 14, SSD1306_WHITE);
        display.fillCircle(cx, cy, 4, SSD1306_WHITE);
        const float angle = float(millis() % 1600) * 6.2831853f / 1600.0f;
        display.drawLine(cx + int(cosf(angle) * 7), cy + int(sinf(angle) * 7),
                         cx + int(cosf(angle) * 19), cy + int(sinf(angle) * 19),
                         SSD1306_WHITE);
        const int pulse = max(left, right) * 8 / 255;
        if (pulse > 1)
            display.drawCircle(cx, cy, 22 + pulse / 2, SSD1306_WHITE);
    } else if (screensaverMode == ScreensaverMode::Bounce) {
        static int x[2] = {25, 102}, y[2] = {29, 52};
        static int dx[2] = {2, -2}, dy[2] = {1, -1};
        const uint8_t levels[2] = {left, right};
        for (int i = 0; i < 2; ++i) {
            const int radius = 2 + levels[i] * 5 / 255;
            x[i] += dx[i];
            y[i] += dy[i];
            if (x[i] <= 3 + radius || x[i] >= 124 - radius)
                dx[i] = -dx[i];
            if (y[i] <= 18 + radius || y[i] >= 61 - radius)
                dy[i] = -dy[i];
            x[i] = constrain(x[i], 3 + radius, 124 - radius);
            y[i] = constrain(y[i], 18 + radius, 61 - radius);
            display.fillCircle(x[i], y[i], radius, SSD1306_WHITE);
        }
    } else {
        drawNowPlayingBody();
    }
}
// A full 1 KB SSD1306 frame costs ~25 ms of blocking 400 kHz I2C in the loop
// task. Rendering is cheap; transfers are skipped when nothing changed.
void flush() {
    static uint8_t lastFrame[128 * 64 / 8];
    static bool lastValid = false;
    const uint8_t *frame = display.getBuffer();
    if (lastValid && memcmp(frame, lastFrame, sizeof(lastFrame)) == 0)
        return;
    memcpy(lastFrame, frame, sizeof(lastFrame));
    lastValid = true;
    display.display();
}
// Four-row menu in the original style; longer lists scroll with edge cues.
void drawMenu(const char *const *items, int count, int selected) {
    if (count <= 4) {
        for (int i = 0; i < count; ++i)
            row(i, items[i], selected == i, count);
        return;
    }
    constexpr int visible = 4;
    const int first = constrain(selected - visible + 1, 0, count - visible);
    for (int slot = 0; slot < visible; ++slot)
        row(slot, items[first + slot], selected == first + slot, visible);
    scrollCues(first, count, visible, selected);
}
bool pairingOverlayActive() {
    return pairingSession().windowOpen() || pairingOverlayHold.active(millis());
}
void drawPairingOverlay() {
    PairingSession &session = pairingSession();
    const uint32_t now = millis();
    char line[24];
    const bool showingCode =
        session.state() == PairState::SasShown || session.state() == PairState::AwaitingButton;
    if (showingCode) {
        // Countdown moves to the header so the receiver name fits (§2.3 UI text).
        snprintf(line, sizeof(line), "PAIRING  %lus", (unsigned long)session.remainingSeconds(now));
        header(line);
    } else {
        header("PAIRING");
    }
    switch (session.state()) {
    case PairState::Open:
    case PairState::Committed:
        snprintf(line, sizeof(line), "PAIRING  %lus", (unsigned long)session.remainingSeconds(now));
        text(19, line);
        text(30, "Open VYNL on Mac");
        text(41, "Settings > Pair");
        text(55, "Press = Cancel");
        return;
    case PairState::SasShown:
    case PairState::AwaitingButton: {
        const uint32_t sas = session.sas();
        text(19, "CODE");
        snprintf(line, sizeof(line), "%03lu %03lu", (unsigned long)(sas / 1000),
                 (unsigned long)(sas % 1000));
        display.setTextSize(2);
        display.setCursor(30, 18);
        display.print(line);
        display.setTextSize(1);
        // Who is pairing: the sanitized receiver_name from /begin.
        char from[PAIR_NAME_BYTES + 8];
        const char *name = session.receiverName();
        snprintf(from, sizeof(from), "From: %s", name[0] ? name : "(no name)");
        marqueeText(41, from);
        const char *hint = session.state() == PairState::SasShown ? "Type code on Mac"
                           : session.buttonReady(now)               ? "Mac OK? Press knob"
                                                                    : "Check name + code";
        text(55, hint);
        return;
    }
    default:
        break;
    }
    switch (session.lastOutcome()) {
    case PairState::Paired:
        text(27, "PAIRED");
        break;
    case PairState::Expired:
        text(27, "PAIRING EXPIRED");
        break;
    case PairState::Cancelled:
        text(27, "PAIRING CANCELLED");
        break;
    default:
        text(27, "PAIRING FAILED");
        break;
    }
}
void drawSpeakerList(bool groups) {
    const uint32_t now = millis();
    if (!speakerView.fresh(now)) {
        text(23, "MAC NOT CONNECTED");
        text(36, "Open VYNL on Mac");
        text(55, "Press = Back");
        return;
    }
    uint8_t indices[MAX_OUTPUTS];
    const uint8_t n = speakerView.filter(groups, indices);
    if (!n) {
        text(23, groups ? "NO GROUPS" : "NO SPEAKERS");
        text(55, "Press = Back");
        return;
    }
    static char labels[MAX_OUTPUTS + 1][24];
    const char *items[MAX_OUTPUTS + 1];
    const int count = n + 1;
    const int selected = constrain(listSelection, 0, count - 1);
    for (uint8_t i = 0; i < n; ++i) {
        const SpeakerOutput &o = speakerView.outputs[indices[i]];
        char body[22];
        speakerRowText(o, !strcmp(o.id, speakerView.activeId), body, sizeof(body));
        snprintf(labels[i], sizeof(labels[i]), "%c%s", selected == i ? '>' : ' ', body);
        items[i] = labels[i];
    }
    items[n] = "Back";
    drawMenu(items, count, selected);
}
void drawSpeakerResult() {
    const SpeakerSelection &sel = speakerView.selection;
    const bool ours = sel.requestId == selectedRequestId;
    const SelectionStatus status = ours ? sel.status : SelectionStatus::Pending;
    switch (status) {
    case SelectionStatus::Connected:
        text(23, "CONNECTED");
        text(36, selectedName);
        break;
    case SelectionStatus::Failed: {
        text(23, "FAILED:");
        char line[24];
        snprintf(line, sizeof(line), "%.20s", sel.message[0] ? sel.message : "unknown");
        text(36, line);
        break;
    }
    case SelectionStatus::Timeout:
        text(23, "NO RESPONSE FROM MAC");
        text(36, selectedName);
        break;
    default:
        text(23, "SWITCHING...");
        text(36, selectedName);
        break;
    }
    text(55, "Press = Back");
}
void draw() {
    if (!oledReady)
        return;
    display.clearDisplay();
    display.setTextSize(1);
    display.setTextColor(SSD1306_WHITE);
    display.setTextWrap(false);
    speakersSnapshot(speakerView);
    if (pairingOverlayActive()) {
        drawPairingOverlay();
        flush();
        return;
    }
    if (pairingNotice.active(millis())) {
        header("PAIRING");
        text(23, pairingNoticeText);
        text(36, "Forget All first");
        flush();
        return;
    }
    if (screensaverActive) {
        drawScreensaver();
        flush();
        return;
    }
    static const char *titles[] = {"VYNL",    "STREAM",   "INPUT",       "STATUS",
                                   "SPEAKERS", "SELECT",  "GROUPS",      "NOW PLAYING",
                                   "SETTINGS", "NETWORK", "SYSTEM",      "ABOUT",
                                   "SCREENSAVER", "PAIRING", "SPEAKER"};
    header(titles[screen]);
    const int menu = menuIndex();
    if (menu >= 0) {
        const int selected = selections[menu];
        if (menu == 1) {
            char modeLine[22];
            snprintf(modeLine, sizeof(modeLine), "Mode: %s", audioModeName(net.mode));
            const char *items[5] = {net.requested ? "Stop Stream" : "Start Stream", "Input",
                                    "Status", modeLine, "Back"};
            drawMenu(items, 5, selected);
        } else if (menu == 5) {
            const uint8_t receivers = pairingCount();
            if (forgetConfirm.active(millis())) {
                char line[24];
                text(23, "Press again to");
                snprintf(line, sizeof(line), "forget %u receiver%s", unsigned(receivers),
                         receivers == 1 ? "" : "s");
                text(36, line);
            } else {
                char forget[22];
                snprintf(forget, sizeof(forget), "Forget All (%u)", unsigned(receivers));
                const char *items[3] = {"Pair Receiver", forget, "Back"};
                drawMenu(items, 3, selected);
            }
        } else {
            static const char *const items[5][6] = {
                {"Stream", "Speakers", "Settings"},
                {},
                {"Select Speaker", "Groups", "Now Playing", "Back"},
                {"Network", "System", "About", "Screensaver", "Pairing", "Back"},
                {"Visualizer", "Vinyl", "Bounce", "Now Playing", "Back"}};
            drawMenu(items[menu], menuCount(menu), selected);
        }
    } else if (screen == SelectSpeaker || screen == Groups) {
        drawSpeakerList(screen == Groups);
    } else if (screen == SpeakerResult) {
        drawSpeakerResult();
    } else {
        char line[32];
        switch (screen) {
        case Input:
            text(20, "L");
            meter(19, audio.peak[0]);
            text(32, "R");
            meter(31, audio.peak[1]);
            text(44, audio.running ? firmwareStateLabel(firmwareState) : "ERROR: I2S");
            break;
        case Status:
            // Same firmware state as the LED and /api/status "state"; a recent
            // transport error adds an ERR suffix without changing the state.
            if (messageTimer.active(millis()))
                text(19, message);
            else {
                snprintf(line, sizeof(line), "%s%s", firmwareStateLabel(firmwareState),
                         net.error || net.socketError ? " ERR" : "");
                text(19, line);
            }
            if (net.mode == AudioMode::Normal)
                snprintf(line, sizeof(line), "NORMAL %+ddB %s", normalGainDb(net.gainQ15),
                         net.format == WireFormat::S24LE ? "S24" : "S16");
            else
                snprintf(line, sizeof(line), "%s", audioModeName(net.mode));
            text(30, line);
            snprintf(line, sizeof(line), "I2S %s %.1fk D%lu E%lu", audio.running ? "OK" : "ERR",
                     audio.fps / 1000,
                     (unsigned long)(audio.queueDrops + audio.overflows + net.drops),
                     (unsigned long)audio.errors);
            text(41, line);
            break;
        case Network:
            text(19, firmwareState == FirmwareState::WifiSetup ? "AP: VYNL-Setup"
                     : WiFi.status() == WL_CONNECTED             ? "WiFi CONNECTED"
                                                                 : "WiFi DISCONNECTED");
            snprintf(line, sizeof(line), "%.20s", cachedSsid);
            text(30, line);
            text(41, cachedIp);
            break;
        case System:
            snprintf(line, sizeof(line), "Up %lus", (unsigned long)(millis() / 1000));
            text(19, line);
            snprintf(line, sizeof(line), "Heap %lu", (unsigned long)ESP.getFreeHeap());
            text(30, line);
            text(41, audio.running ? "ADC OK" : "ADC ERROR");
            break;
        case About:
            text(19, "VYNL " VYNL_VERSION);
            text(30, "XIAO ESP32-C6");
            text(41, "PCM1808 24-bit");
            break;
        case NowPlaying:
            drawNowPlayingBody();
            break;
        default:
            break;
        }
        text(55, "Press = Back");
    }
    flush();
}
void toggleStream() {
    if (!audio.running) {
        showMessage("ERROR: I2S");
        return;
    }
    if (!setStreaming(!net.requested))
        showMessage("NO RECEIVER");
}
void openPairingWindow() {
    const PairError e = pairingOpenWindow(millis());
    if (e == PairError::Full) {
        pairingNoticeText = "PAIRING FULL";
        pairingNotice.arm(millis(), 2500);
    } else if (e != PairError::None && e != PairError::Busy) {
        pairingNoticeText = "PAIRING ERROR";
        pairingNotice.arm(millis(), 2500);
    }
}
void selectSpeakerEntry() {
    const uint32_t now = millis();
    if (!speakerView.fresh(now)) {
        screen = Speakers;
        return;
    }
    uint8_t indices[MAX_OUTPUTS];
    const uint8_t n = speakerView.filter(screen == Groups, indices);
    if (listSelection >= n) {
        screen = Speakers;
        return;
    }
    const SpeakerOutput &o = speakerView.outputs[indices[listSelection]];
    strncpy(selectedName, o.name, sizeof(selectedName) - 1);
    selectedRequestId = speakersSelect(o.id, now);
    listGroups = screen == Groups;
    screen = SpeakerResult;
}
void select() {
    beep();
    switch (screen) {
    case Home:
        screen = selections[0] == 0 ? Stream : selections[0] == 1 ? Speakers : Settings;
        break;
    case Stream:
        if (selections[1] == 0) {
            toggleStream();
            screen = Status;
        } else if (selections[1] == 1) {
            screen = Input;
        } else if (selections[1] == 2) {
            screen = Status;
        } else if (selections[1] == 3) {
            cycleAudioMode();
        } else {
            screen = Home;
        }
        break;
    case Speakers:
        listSelection = 0;
        screen = selections[2] == 0   ? SelectSpeaker
                 : selections[2] == 1 ? Groups
                 : selections[2] == 2 ? NowPlaying
                                      : Home;
        break;
    case Settings:
        screen = selections[3] == 0   ? Network
                 : selections[3] == 1 ? System
                 : selections[3] == 2 ? About
                 : selections[3] == 3 ? Screensavers
                 : selections[3] == 4 ? Pairing
                                      : Home;
        break;
    case Screensavers:
        if (selections[4] < 4) {
            screensaverMode = ScreensaverMode(selections[4]);
            screensaverActive = true;
            screen = Home;
        } else {
            screen = Settings;
        }
        break;
    case Pairing:
        if (forgetConfirm.active(millis())) {
            forgetConfirm.cancel();
            pairingForgetAll(); // Back to open mode; the sender drops the lease.
            showMessage("PAIRINGS FORGOTTEN");
        } else if (selections[5] == 0) {
            openPairingWindow();
        } else if (selections[5] == 1) {
            if (pairingCount())
                forgetConfirm.arm(millis(), 3000);
        } else {
            screen = Settings;
        }
        break;
    case SelectSpeaker:
    case Groups:
        selectSpeakerEntry();
        break;
    case SpeakerResult:
        screen = listGroups ? Groups : SelectSpeaker;
        break;
    case Input:
    case Status:
        screen = Stream;
        break;
    case NowPlaying:
        screen = Speakers;
        break;
    default:
        screen = Settings;
        break;
    }
}
// Knob press while the pairing overlay is visible (§2.3): cancel before the
// code is shown, ignored while the code is being typed on the Mac, confirm
// only after the Mac sent a valid confirmation and the code + receiver name
// have been on screen for PAIR_SAS_MIN_VISIBLE_MS (earlier presses are ignored).
void pairingPress() {
    const uint32_t now = millis();
    switch (pairingSession().state()) {
    case PairState::Open:
    case PairState::Committed:
        pairingUserCancel(now);
        break;
    case PairState::AwaitingButton:
        pairingButton(now);
        break;
    case PairState::SasShown:
        break;
    default:
        pairingOverlayHold.cancel();
        break;
    }
}
void inputs() {
    portENTER_CRITICAL(&encoderMux);
    int steps = encoderSteps;
    encoderSteps = 0;
    portEXIT_CRITICAL(&encoderMux);
    const bool pressed = digitalRead(ENC_SW_PIN) == LOW;
    const bool overlay = pairingOverlayActive();
    if (screensaverActive && (steps || pressed || overlay)) {
        screensaverActive = false;
        suppressWakePress = pressed;
        lastInteraction = millis();
        return;
    }
    if (suppressWakePress) {
        if (!pressed)
            suppressWakePress = false;
        return;
    }
    const int menu = menuIndex();
    if (steps && !overlay) {
        int count = menuCount(menu);
        int *cursor = menu >= 0 ? &selections[menu] : nullptr;
        if (screen == SelectSpeaker || screen == Groups) {
            uint8_t indices[MAX_OUTPUTS];
            count = speakerView.fresh(millis())
                        ? speakerView.filter(screen == Groups, indices) + 1
                        : 0;
            cursor = &listSelection;
        }
        if (cursor && count > 0) {
            *cursor = ((*cursor + steps) % count + count) % count;
            forgetConfirm.cancel();
            beep();
        }
        lastInteraction = millis();
    }
    static bool candidate = HIGH, stable = HIGH;
    static uint32_t changed = 0;
    bool value = digitalRead(ENC_SW_PIN);
    if (value != candidate) {
        candidate = value;
        changed = millis();
    }
    if (candidate != stable && millis() - changed >= 25) {
        stable = candidate;
        if (!stable) {
            if (overlay)
                pairingPress();
            else
                select();
        }
        lastInteraction = millis();
    }
}
void diagnostics() {
    static uint32_t previousPackets = 0, previousTime = 0;
    // Static, bounded line buffer: Print::printf heap-allocates every line
    // longer than 64 bytes, which fragmented the heap once per second.
    static char line[1024]; // NET worst case (all counters at 10 digits) is ~1000 bytes.
    const uint32_t now = millis(), elapsed = now - previousTime;
    packetsPerSecond = elapsed ? float((net.packets - previousPackets) * 1000.0 / elapsed) : 0.0f;
    const uint32_t inputPeak = max(audio.peak[0], audio.peak[1]);
    float balance = 0;
    char balanceText[12];
    if (balanceDb(audio.rms[0], audio.rms[1], &balance))
        snprintf(balanceText, sizeof(balanceText), "%.1f", balance);
    else
        snprintf(balanceText, sizeof(balanceText), "n/a");
    int n = snprintf(line, sizeof(line),
                     "AUDIO fps=%.1f frames=%llu peak=%lu/%lu rms=%.0f/%.0f q=%u/%u drop=%lu "
                     "ovf=%lu timeout=%lu err=%lu blockMax=%luus stack=%lu "
                     "raw=%06lx/%06lx pcm=%ld/%ld dc=%ld/%ld bal=%s peakdB=%.1f/%.1f "
                     "nearFS1s=%lu headroom=%.1fdB\n",
                     audio.fps, (unsigned long long)audio.frames, (unsigned long)audio.peak[0],
                     (unsigned long)audio.peak[1], audio.rms[0], audio.rms[1],
                     unsigned(uxQueueMessagesWaiting(audioQueue())), unsigned(AUDIO_QUEUE_BLOCKS),
                     (unsigned long)audio.queueDrops, (unsigned long)audio.overflows,
                     (unsigned long)audio.timeouts, (unsigned long)audio.errors,
                     (unsigned long)audio.maxBlockUs, (unsigned long)audio.stackFreeBytes,
                     (unsigned long)audio.raw[0], (unsigned long)audio.raw[1],
                     (long)audio.decoded[0], (long)audio.decoded[1], (long)audio.dc[0],
                     (long)audio.dc[1], balanceText, dbfs24(audio.peak[0]), dbfs24(audio.peak[1]),
                     (unsigned long)audio.nearFullScale1s, headroomDb(inputPeak));
    if (n >= int(sizeof(line)))
        Serial.println("AUDIO line truncated");
    Serial.write(reinterpret_cast<const uint8_t *>(line), strnlen(line, sizeof(line)));
    n = snprintf(
        line, sizeof(line),
        "NET %s mode=%s gainQ15=%ld fmt=%s pps=%.1f sent=%lu drop=%lu sendFail=%lu stale=%lu "
        "backpressure=%lu retry=%lu recovered=%lu ackFail=%lu hello=%lu helloAge=%lums "
        "ver=%u auth=%u tag=%u rej=%lu chal=%lu replay=%lu tagMax=%luus "
        "helloGapMax=%lums qHi=%u processMax=%luus sendMax=%luus stack=%lu outPeak=%lu "
        "outPeak1s=%lu digitalClip=%lu clip1s=%lu adcNearFS=%llu sessions=%lu "
        "receiver=%u.%u.%u.%u WiFi=%s IP=%s errno=%d RSSI=%d reset=%d loopStack=%lu "
        "heap=%lu heapMin=%lu heapMaxBlk=%lu wifiRetry=%lu wifiDisc=%lu discReason=%u "
        "ipChange=%lu\n",
        firmwareStateName(firmwareState), audioModeName(net.mode), (long)net.gainQ15,
        net.format == WireFormat::S24LE ? "s24" : "s16", double(packetsPerSecond),
        (unsigned long)net.packets, (unsigned long)net.drops, (unsigned long)net.sendFailures,
        (unsigned long)net.staleDrops, (unsigned long)net.socketBackpressure,
        (unsigned long)net.sendRetries, (unsigned long)net.recoveredSends,
        (unsigned long)net.ackFailures, (unsigned long)net.hello.hellos,
        (unsigned long)net.helloAgeMs, unsigned(net.helloVersion), unsigned(net.authenticated),
        unsigned(net.audioTag), (unsigned long)(net.hello.helloRejected + net.hello.helloRejectedV1),
        (unsigned long)net.hello.challengesSent, (unsigned long)net.hello.helloReplays,
        (unsigned long)net.tagMaxUs, (unsigned long)net.hello.maxHelloGapMs,
        unsigned(net.queueHighWater), (unsigned long)net.maxProcessUs,
        (unsigned long)net.maxSendUs, (unsigned long)net.stackFreeBytes,
        (unsigned long)net.outputPeak, (unsigned long)net.outputPeak1s,
        (unsigned long)net.digitalClipSamples, (unsigned long)net.clip1s,
        (unsigned long long)audio.nearFullScaleTotal, (unsigned long)net.sessionStarts,
        net.ip[0], net.ip[1], net.ip[2], net.ip[3],
        WiFi.status() == WL_CONNECTED ? "OK" : "OFF", cachedIp, net.lastErrno, cachedRssi,
        int(esp_reset_reason()), (unsigned long)loopStackFree,
        (unsigned long)ESP.getFreeHeap(), (unsigned long)ESP.getMinFreeHeap(),
        (unsigned long)ESP.getMaxAllocHeap(), (unsigned long)wifiWatch.attempts,
        (unsigned long)wifiDisconnects, unsigned(lastDisconnectReason),
        (unsigned long)net.ipChanges);
    if (n >= int(sizeof(line)))
        Serial.println("NET line truncated");
    Serial.write(reinterpret_cast<const uint8_t *>(line), strnlen(line, sizeof(line)));
    previousPackets = net.packets;
    previousTime = now;
}
void serialCommands() {
    // Single-character controls permit repeatable bench tests without remote UI control.
    if (!Serial.available())
        return;
    switch (Serial.read()) {
    case 's':
        if (audio.running)
            setStreaming(true);
        break;
    case 'x':
        setStreaming(false);
        break;
    case 'i':
        screen = Input;
        break;
    case 'n':
        setAudioMode(AudioMode::Normal);
        break;
    case 'w':
        setAudioMode(AudioMode::Raw);
        break;
    case 'z':
        setAudioMode(AudioMode::DigitalZero);
        break;
    case 'g':
        Serial.printf("NORMAL gain Q15=%ld\n", (long)cycleNormalGain());
        break;
    case 'r':
        Serial.print("DMA bytes:");
        for (auto b : audio.preview)
            Serial.printf(" %02x", b);
        Serial.println();
        for (int i = 0; i < 8; ++i)
            Serial.printf("PCM[%d] %ld %ld\n", i, (long)decode24(audio.preview + i * 6),
                          (long)decode24(audio.preview + i * 6 + 3));
        break;
    case 'l':
        ledStartSelfTest();
        break;
    case 't': {
        // Contract §9 vectors on the device's own mbedTLS SHA/MPI (3 modexps).
        const int64_t start = esp_timer_get_time();
        const char *failure = runContractVectors();
        const unsigned long ms = (unsigned long)((esp_timer_get_time() - start) / 1000);
        if (failure)
            Serial.printf("VECTORS FAIL %s (%lu ms)\n", failure, ms);
        else
            Serial.printf("VECTORS OK (%lu ms)\n", ms);
        break;
    }
    }
}
// Boot recovery (§2.4): hold the encoder button through boot for 5 s to forget
// every pairing. Wi-Fi credentials are untouched. Runs before capture starts.
void bootPairingReset() {
    if (digitalRead(ENC_SW_PIN) != LOW)
        return;
    const uint32_t start = millis();
    while (digitalRead(ENC_SW_PIN) == LOW && millis() - start < 5000) {
        if (oledReady) {
            char line[24];
            display.clearDisplay();
            display.setTextSize(1);
            display.setTextColor(SSD1306_WHITE);
            display.setCursor(3, 18);
            display.print("Keep holding to");
            display.setCursor(3, 30);
            display.print("reset pairing");
            snprintf(line, sizeof(line), "%lus", (unsigned long)(5 - (millis() - start) / 1000));
            display.setCursor(3, 46);
            display.print(line);
            display.display();
        }
        delay(50);
    }
    if (millis() - start < 5000)
        return;
    pairingForgetAll();
    Serial.println("PAIRING RESET (boot hold)");
    if (oledReady) {
        display.clearDisplay();
        display.setCursor(3, 27);
        display.print("PAIRING RESET");
        display.display();
    }
    delay(1500);
    suppressWakePress = true; // The release must not act as a menu press.
}
} // namespace
void setup() {
    Serial.begin(115200);
    if (!ledBegin())
        Serial.println("Status LED initialization failed; continuing without LED");
    pinMode(ENC_CLK_PIN, INPUT_PULLUP);
    pinMode(ENC_DT_PIN, INPUT_PULLUP);
    pinMode(ENC_SW_PIN, INPUT_PULLUP);
    pinMode(BUZZER_PIN, OUTPUT);
    encoder.previous = uint8_t((digitalRead(ENC_CLK_PIN) << 1) | digitalRead(ENC_DT_PIN));
    attachInterrupt(digitalPinToInterrupt(ENC_CLK_PIN), encoderChanged, CHANGE);
    attachInterrupt(digitalPinToInterrupt(ENC_DT_PIN), encoderChanged, CHANGE);
    Wire.begin(OLED_SDA_PIN, OLED_SCL_PIN);
    Wire.setClock(400000);
    // Wire is already configured with the board pins; avoid a second begin()
    // inside Adafruit_SSD1306, which can leave the ESP32 I2C driver invalid.
    oledReady = display.begin(SSD1306_SWITCHCAPVCC, 0x3C, true, false);
    Serial.printf("VYNL %s OLED=%s resetReason=%d\n", VYNL_VERSION,
                  oledReady ? "OK" : "ERROR", int(esp_reset_reason()));
    pairingBegin();
    bootPairingReset();
    bootSplash();
    // Wi-Fi initialization can perform flash/radio calibration; do it before enabling DMA.
    WiFi.onEvent(
        [](arduino_event_id_t, arduino_event_info_t info) {
            wifiDisconnects = wifiDisconnects + 1;
            lastDisconnectReason = info.wifi_sta_disconnected.reason;
        },
        ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.setTxPower(WIFI_POWER_19_5dBm);
    WiFi.setAutoReconnect(true);
    wifiManager.setConfigPortalBlocking(false);
    wifiManager.setConnectTimeout(8);
    wifiManager.setDebugOutput(false);
    wifiManager.setTitle("VYNL");
    wifiManager.setClass("vynl");
    wifiManager.setCustomHeadElement(VYNL_PORTAL_HEAD);
    wifiManager.setCustomMenuHTML(VYNL_PORTAL_MENU);
    const char *portalMenu[] = {"wifi", "info", "exit"};
    wifiManager.setMenu(portalMenu, 3);
    wifiManager.autoConnect("VYNL-Setup");
    WiFi.setSleep(false);
    WiFi.setTxPower(WIFI_POWER_19_5dBm);
    WiFi.setAutoReconnect(true);
    startPCM1808();
    if (!startNetworkAudio())
        Serial.println("Network task failed");
    refreshNetworkCache();
    Serial.printf("WiFi=%s IP=%s\n", WiFi.status() == WL_CONNECTED ? "OK" : "OFF", cachedIp);
    Serial.printf("PCM1808 master RX: 48000 Hz stereo 24 valid / 32 slot / WS32 Philips; "
                  "MCLK=256fs\nGPIO BCLK=18 WS=17 DIN=19 MCLK=20; D6 unused; DMA=6 bytes/frame "
                  "LE24\nUDP %u; commands: s=start x=stop n=normal w=raw z=zero g=gain r=dump "
                  "i=input l=LED-test t=vectors\n",
                  STREAM_PORT);
}
void loop() {
    const uint32_t now = millis();
    audio = audioSnapshot();
    net = networkSnapshot();
    ledSetAudioLevel(max(visualLevel(audio.level[0]), visualLevel(audio.level[1])));
    const bool portalActive = wifiManager.getConfigPortalActive();
    const bool wifiConnected = WiFi.status() == WL_CONNECTED;
    wifiEverConnected |= wifiConnected;

    // One state for OLED, LED and /api/status.
    StateInputs stateInputs;
    stateInputs.audioRunning = audio.running;
    stateInputs.networkTaskRunning = net.taskRunning;
    stateInputs.portalActive = portalActive;
    stateInputs.wifiConnected = wifiConnected;
    stateInputs.wifiEverConnected = wifiEverConnected;
    stateInputs.receiver = net.receiver;
    stateInputs.requested = net.requested;
    stateInputs.streaming = net.streaming;
    firmwareState = deriveFirmwareState(stateInputs);
    DeviceHealth health;
    health.loopStackFreeBytes = loopStackFree;
    health.wifiReconnectAttempts = wifiWatch.attempts;
    health.wifiDisconnects = wifiDisconnects;
    health.lastDisconnectReason = lastDisconnectReason;
    health.packetsPerSecond = packetsPerSecond;
    deviceStatePublish(firmwareState, health);

    const bool error = firmwareState == FirmwareState::Error;
    if (net.receiver && !previousReceiver)
        ledNotifyReceiverFound();
    if (error && !previousError)
        ledNotifyError();
    if (net.streaming && !previousStreaming)
        ledNotifyStreamStarted();
    if (!net.streaming && previousStreaming)
        ledNotifyStreamStopped();
    previousReceiver = net.receiver;
    previousError = error;
    previousStreaming = net.streaming;
    ledSetState(ledStateFor(firmwareState));

    // Pairing window, speaker selection timeouts, and UI notices.
    pairingTick(now);
    const PairState pairState = pairingSession().state();
    if (pairState != previousPairState && pairStateTerminal(pairState))
        pairingOverlayHold.arm(now, 3000);
    previousPairState = pairState;
    speakersTick(now);
    if (screen == SpeakerResult) {
        const SpeakerSelection &sel = speakerView.selection;
        if (sel.requestId == selectedRequestId && sel.status != SelectionStatus::Pending &&
            sel.status != SelectionStatus::None && now - sel.finishedMs >= 3000)
            screen = listGroups ? Groups : SelectSpeaker;
    }
    if (net.rejectEvents != previousRejectEvents) {
        previousRejectEvents = net.rejectEvents;
        // "RX NOT PAIRED" for 2 s, at most once per 10 s (§1.3).
        if (!rejectNoticeShown || now - lastRejectNoticeMs >= 10000) {
            rejectNoticeShown = true;
            lastRejectNoticeMs = now;
            showMessage("RX NOT PAIRED");
        }
    }
    ledUpdate(now);
    inputs();
    serialCommands();
    if (millis() - lastWiFiProcess >= 50) {
        lastWiFiProcess = millis();
        wifiManager.process();
    }
    integrationApiUpdate(wifiConnected && !portalActive);
    // WiFiManager owns station association while its setup portal is active;
    // retrying there races its connection (ESP_ERR_INVALID_STATE). Otherwise
    // any non-connected status (DISCONNECTED, CONNECTION_LOST, NO_SSID_AVAIL,
    // CONNECT_FAILED, IDLE without DHCP) held for 10 s gets a reconnect, because
    // Arduino's auto-reconnect gives up on AUTH_FAIL/ASSOC_FAIL.
    if (wifiReconnectDue(wifiWatch, wifiConnected, portalActive, millis(), 10000)) {
        const wl_status_t status = WiFi.status();
        Serial.printf("WiFi: status=%d reason=%u, reconnect attempt %lu\n", int(status),
                      unsigned(lastDisconnectReason), (unsigned long)wifiWatch.attempts);
        if (status == WL_STOPPED || status == WL_NO_SHIELD)
            WiFi.begin(); // Restart STA with the stored credentials.
        else
            WiFi.reconnect();
    }
    if (millis() - lastDraw >= 150) {
        lastDraw = millis();
        draw();
    }
    if (!screensaverActive && screen == Home && millis() - lastInteraction >= 30000)
        screensaverActive = true;
    if (millis() - lastLog >= 1000) {
        lastLog = millis();
        loopStackFree = uint32_t(uxTaskGetStackHighWaterMark(nullptr));
        refreshNetworkCache();
        diagnostics();
    }
    delay(1);
}

#include "audio.h"
#include "led_controller.h"
#include "integration_api.h"
#include "network_audio.h"
#include "now_playing.h"
#include "pcm.h"
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <Arduino.h>
#include <WiFi.h>
#include <WiFiManager.h>
#include <Wire.h>
#include <esp_system.h>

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
    Screensavers
};
enum class ScreensaverMode : uint8_t { Visualizer, Vinyl, Bounce, NowPlaying };
Screen screen = Home;
int selections[5] = {};
ScreensaverMode screensaverMode = ScreensaverMode::Visualizer;
bool screensaverActive = false;
bool suppressWakePress = false;
uint32_t lastInteraction = 0;
AudioStats audio;
NetworkStats net;
uint32_t lastDraw = 0, lastLog = 0, messageUntil = 0;
uint32_t lastWiFiProcess = 0;
uint32_t lastWiFiReconnect = 0;
const char *message = "";
portMUX_TYPE encoderMux = portMUX_INITIALIZER_UNLOCKED;
volatile int encoderSteps = 0;
uint8_t encoderPrevious = 0;
int encoderPartial = 0;
bool wifiEverConnected = false;
bool previousReceiver = false;
bool previousNetworkError = false;
bool previousStreaming = false;

void IRAM_ATTR encoderChanged() {
    const int8_t table[16] = {0, -1, 1, 0, 1, 0, 0, -1, -1, 0, 0, 1, 0, 1, -1, 0};
    uint8_t value = (digitalRead(ENC_CLK_PIN) << 1) | digitalRead(ENC_DT_PIN);
    portENTER_CRITICAL_ISR(&encoderMux);
    encoderPartial += table[(encoderPrevious << 2) | value];
    encoderPrevious = value;
    if (encoderPartial >= 4) {
        encoderSteps = encoderSteps + 1;
        encoderPartial = 0;
    }
    if (encoderPartial <= -4) {
        encoderSteps = encoderSteps - 1;
        encoderPartial = 0;
    }
    portEXIT_CRITICAL_ISR(&encoderMux);
}
void beep() { tone(BUZZER_PIN, 2200, 12); }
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
    default:
        return -1;
    }
}
void text(int y, const char *value) {
    display.setCursor(3, y);
    display.print(value);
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
        const NowPlayingInfo track = nowPlayingSnapshot();
        if (!track.valid) {
            text(27, "WAITING FOR TRACK");
            text(40, "VYNL NOW PLAYING");
            return;
        }
        display.setCursor(3, 19);
        display.print(track.title);
        display.setCursor(3, 30);
        display.print(track.artist);
        display.drawRect(3, 40, 122, 7, SSD1306_WHITE);
        const uint16_t elapsed = track.elapsedSeconds;
        const uint16_t duration = track.durationSeconds;
        const int width = duration ? constrain(int(uint32_t(elapsed) * 120 / duration), 0, 120) : 0;
        display.fillRect(4, 41, width, 5, SSD1306_WHITE);
        char clock[20];
        if (duration)
            snprintf(clock, sizeof(clock), "%u:%02u / %u:%02u", elapsed / 60, elapsed % 60,
                     duration / 60, duration % 60);
        else
            snprintf(clock, sizeof(clock), "%u:%02u", elapsed / 60, elapsed % 60);
        display.setCursor(26, 53);
        display.print(clock);
    }
}
void draw() {
    if (!oledReady)
        return;
    display.clearDisplay();
    display.setTextSize(1);
    display.setTextColor(SSD1306_WHITE);
    display.setTextWrap(false);
    if (screensaverActive) {
        drawScreensaver();
        display.display();
        return;
    }
    static const char *titles[] = {"VYNL",     "STREAM",  "INPUT",  "STATUS",
                                   "SPEAKERS", "SELECT",  "GROUPS", "NOW PLAYING",
                                   "SETTINGS", "NETWORK", "SYSTEM", "ABOUT", "SCREENSAVER"};
    header(titles[screen]);
    int menu = menuIndex();
    if (menu >= 0) {
        const char *items[5][5] = {
            {"Stream", "Speakers", "Settings", nullptr},
            {nullptr, nullptr, nullptr, nullptr},
            {"Select Speaker", "Groups", "Now Playing", "Back"},
            {"Network", "System", "About", "Screensaver", "Back"},
            {"Visualizer", "Vinyl", "Bounce", "Now Playing", "Back"}};
        if (menu == 1) {
            char modeLine[22];
            snprintf(modeLine, sizeof(modeLine), "Mode: %s", audioModeName(net.mode));
            const char *streamItems[5] = {net.requested ? "Stop Stream" : "Start Stream", "Input",
                                          "Status", modeLine, "Back"};
            constexpr int visible = 4;
            const int first = constrain(selections[menu] - visible + 1, 0, 1);
            for (int slot = 0; slot < visible; ++slot) {
                const int item = first + slot;
                row(slot, streamItems[item], selections[menu] == item, visible);
            }
            scrollCues(first, 5, visible, selections[menu]);
        } else if (menu == 3) {
            constexpr int count = 5, visible = 4;
            const int first = constrain(selections[menu] - visible + 1, 0, 1);
            for (int slot = 0; slot < visible; ++slot) {
                const int item = first + slot;
                row(slot, items[menu][item], selections[menu] == item, visible);
            }
            scrollCues(first, count, visible, selections[menu]);
        } else {
            int count = menu == 0 ? 3 : menu == 4 ? 5 : 4;
            for (int i = 0; i < count; ++i)
                row(i, items[menu][i], selections[menu] == i, count);
        }
    } else {
        char line[32];
        switch (screen) {
        case Input:
            text(20, "L");
            meter(19, audio.peak[0]);
            text(32, "R");
            meter(31, audio.peak[1]);
            text(44, audio.running ? streamState(net) : "ERROR: I2S");
            break;
        case Status:
            snprintf(line, sizeof(line), "I2S %s %.1fk fps", audio.running ? "OK" : "ERR",
                     audio.fps / 1000);
            text(19, line);
            if (int32_t(messageUntil - millis()) > 0) {
                text(30, message);
            } else {
                snprintf(line, sizeof(line), "%s %s", streamState(net), audioModeName(net.mode));
                text(30, line);
            }
            snprintf(line, sizeof(line), "DROP %lu ERR %lu",
                     (unsigned long)(audio.queueDrops + audio.overflows + net.drops),
                     (unsigned long)audio.errors);
            text(41, line);
            break;
        case Network:
            text(19, WiFi.status() == WL_CONNECTED ? "WiFi CONNECTED" : "AP: VYNL-Setup");
            text(30, WiFi.SSID().substring(0, 20).c_str());
            text(41, WiFi.localIP().toString().c_str());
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
        default:
            text(23, "Not configured");
            text(36, "Future integration");
            break;
        }
        text(55, "Press = Back");
    }
    display.display();
}
void toggleStream() {
    if (!audio.running) {
        message = "ERROR: I2S";
        messageUntil = millis() + 2000;
        return;
    }
    if (!setStreaming(!net.requested)) {
        message = "NO RECEIVER";
        messageUntil = millis() + 2000;
    }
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
    case Input:
    case Status:
        screen = Stream;
        break;
    case SelectSpeaker:
    case Groups:
    case NowPlaying:
        screen = Speakers;
        break;
    default:
        screen = Settings;
        break;
    }
}
void inputs() {
    portENTER_CRITICAL(&encoderMux);
    int steps = encoderSteps;
    encoderSteps = 0;
    portEXIT_CRITICAL(&encoderMux);
    const bool pressed = digitalRead(ENC_SW_PIN) == LOW;
    if (screensaverActive && (steps || pressed)) {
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
    int menu = menuIndex();
    if (steps && menu >= 0) {
        int count = menu == 0 ? 3 : (menu == 1 || menu == 3 || menu == 4) ? 5 : 4;
        selections[menu] = ((selections[menu] + steps) % count + count) % count;
        lastInteraction = millis();
        beep();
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
        if (!stable)
            select();
        lastInteraction = millis();
    }
}
void diagnostics() {
    static uint32_t previousPackets = 0, previousTime = 0;
    uint32_t now = millis(), elapsed = now - previousTime;
    Serial.printf("AUDIO fps=%.1f frames=%llu peak=%lu/%lu rms=%.0f/%.0f q=%u/%u drop=%lu ovf=%lu "
                  "timeout=%lu err=%lu resync=%lu/%lu blockMax=%luus stack=%u "
                  "raw=%06lx/%06lx pcm=%ld/%ld\n",
                  audio.fps, audio.frames, (unsigned long)audio.peak[0],
                  (unsigned long)audio.peak[1], audio.rms[0], audio.rms[1],
                  unsigned(uxQueueMessagesWaiting(audioQueue())), unsigned(AUDIO_QUEUE_BLOCKS),
                  (unsigned long)audio.queueDrops, (unsigned long)audio.overflows,
                  (unsigned long)audio.timeouts, (unsigned long)audio.errors,
                  (unsigned long)audio.resyncs, (unsigned long)audio.resyncFailures,
                  (unsigned long)audio.maxBlockUs, unsigned(audio.stackHighWaterWords),
                  (unsigned long)audio.raw[0],
                  (unsigned long)audio.raw[1], (long)audio.decoded[0], (long)audio.decoded[1]);
    Serial.printf(
        "NET %s mode=%s gainQ15=%ld pps=%.1f sent=%lu drop=%lu sendFail=%lu stale=%lu "
        "backpressure=%lu retry=%lu recovered=%lu ackFail=%lu hello=%lu helloAge=%lums "
        "helloGapMax=%lums qHi=%u "
        "processMax=%luus sendMax=%luus stack=%u outPeak=%lu "
        "digitalClip=%lu adcNearFS=%lu sessions=%lu adcResetFail=%lu "
        "receiver=%u.%u.%u.%u WiFi=%s IP=%s errno=%d RSSI=%d reset=%d\n",
        streamState(net), audioModeName(net.mode), (long)net.gainQ15,
        elapsed ? (net.packets - previousPackets) * 1000.0 / elapsed : 0.0,
        (unsigned long)net.packets, (unsigned long)net.drops, (unsigned long)net.sendFailures,
        (unsigned long)net.staleDrops, (unsigned long)net.socketBackpressure,
        (unsigned long)net.sendRetries, (unsigned long)net.recoveredSends,
        (unsigned long)net.ackFailures,
        (unsigned long)net.hellos, (unsigned long)net.helloAgeMs,
        (unsigned long)net.maxHelloGapMs, unsigned(net.queueHighWater),
        (unsigned long)net.maxProcessUs, (unsigned long)net.maxSendUs,
        unsigned(net.stackHighWaterWords), (unsigned long)net.outputPeak,
        (unsigned long)net.digitalClipSamples, (unsigned long)net.nearFullScaleSamples,
        (unsigned long)net.sessionStarts, (unsigned long)net.adcResyncFailures, net.ip[0],
        net.ip[1], net.ip[2], net.ip[3], WiFi.status() == WL_CONNECTED ? "OK" : "OFF",
        WiFi.localIP().toString().c_str(), net.lastErrno, WiFi.RSSI(), int(esp_reset_reason()));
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
    }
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
    encoderPrevious = (digitalRead(ENC_CLK_PIN) << 1) | digitalRead(ENC_DT_PIN);
    attachInterrupt(digitalPinToInterrupt(ENC_CLK_PIN), encoderChanged, CHANGE);
    attachInterrupt(digitalPinToInterrupt(ENC_DT_PIN), encoderChanged, CHANGE);
    Wire.begin(OLED_SDA_PIN, OLED_SCL_PIN);
    Wire.setClock(400000);
    // Wire is already configured with the board pins; avoid a second begin()
    // inside Adafruit_SSD1306, which can leave the ESP32 I2C driver invalid.
    oledReady = display.begin(SSD1306_SWITCHCAPVCC, 0x3C, true, false);
    Serial.printf("VYNL %s OLED=%s resetReason=%d\n", VYNL_VERSION,
                  oledReady ? "OK" : "ERROR", int(esp_reset_reason()));
    bootSplash();
    // Wi-Fi initialization can perform flash/radio calibration; do it before enabling DMA.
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
    Serial.printf("WiFi=%s IP=%s\n", WiFi.status() == WL_CONNECTED ? "OK" : "OFF",
                  WiFi.localIP().toString().c_str());
    Serial.printf("PCM1808 master RX: 48000 Hz stereo 24 valid / 32 slot / WS32 Philips; "
                  "MCLK=256fs\nGPIO BCLK=18 WS=17 DIN=19 MCLK=20; D6 unused; DMA=6 bytes/frame "
                  "LE24\nUDP %u; commands: s=start x=stop n=normal w=raw z=zero g=gain r=dump "
                  "i=input l=LED-test\n",
                  STREAM_PORT);
}
void loop() {
    audio = audioSnapshot();
    net = networkSnapshot();
    ledSetAudioLevel(max(visualLevel(audio.level[0]), visualLevel(audio.level[1])));
    const bool wifiConnected = WiFi.status() == WL_CONNECTED;
    wifiEverConnected |= wifiConnected;
    if (net.receiver && !previousReceiver)
        ledNotifyReceiverFound();
    if (net.error && !previousNetworkError)
        ledNotifyError();
    if (net.streaming && !previousStreaming)
        ledNotifyStreamStarted();
    if (!net.streaming && previousStreaming)
        ledNotifyStreamStopped();
    previousReceiver = net.receiver;
    previousNetworkError = net.error;
    previousStreaming = net.streaming;
    ledSetState(!audio.running                       ? LedState::CriticalError
                : wifiManager.getConfigPortalActive() ? LedState::SetupPortal
                : !wifiConnected                    ? (wifiEverConnected
                                                           ? LedState::WifiDisconnected
                                                           : LedState::WifiConnecting)
                : net.streaming                     ? LedState::Streaming
                : net.receiver                      ? LedState::ReceiverReady
                                                    : LedState::WifiConnected);
    ledUpdate(millis());
    inputs();
    serialCommands();
    if (millis() - lastWiFiProcess >= 50) {
        lastWiFiProcess = millis();
        wifiManager.process();
    }
    integrationApiUpdate(wifiConnected && !wifiManager.getConfigPortalActive());
    if (!wifiManager.getConfigPortalActive() && WiFi.status() == WL_DISCONNECTED &&
        millis() - lastWiFiReconnect >= 10000) {
        lastWiFiReconnect = millis();
        // WiFiManager owns station association while its setup portal is active.
        // Retrying begin() there races the driver's in-progress connection and
        // produces ESP_ERR_INVALID_STATE. Auto-reconnect handles that state.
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
        diagnostics();
    }
    delay(1);
}

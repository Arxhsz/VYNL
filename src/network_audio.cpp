#include "network_audio.h"
#include "audio.h"
#include "config.h"
#include "hello_v2.h"
#include "pairing.h"
#include "speakers.h"
#include "packet.h"

#include <WiFi.h>
#include <cerrno>
#include <cstring>
#include <esp_random.h>
#include <esp_task_wdt.h>
#include <esp_timer.h>
#include <fcntl.h>
#include <lwip/sockets.h>
#include <unistd.h>

namespace {
constexpr size_t MAX_PAYLOAD_SIZE = wirePayloadBytes(WireFormat::S24LE, AUDIO_FRAMES);
constexpr size_t MAX_PACKET_SIZE = VYNL_HEADER_SIZE + MAX_PAYLOAD_SIZE + AUDIO_TAG_BYTES;
// 24 + 1440 + 8 + 8 (UDP) + 20 (IPv4) = 1500 bytes: tagged S24 exactly fits the MTU.
static_assert(MAX_PACKET_SIZE + 28 <= 1500, "packet exceeds MTU");
static_assert(HELLO_LEASE_MS == RECEIVER_TIMEOUT_MS, "lease timeout mismatch");
constexpr uint32_t TRANSPORT_ERROR_HOLD_MS = 2000;
constexpr uint32_t SOCKET_ERROR_ATTEMPTS = 3;
constexpr uint32_t IP_CHECK_INTERVAL_MS = 250;

portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
NetworkStats shared;
bool requested = false;
uint32_t requestedStartGeneration = 0;
AudioMode requestedMode = AudioMode::Normal;
int32_t requestedGainQ15 = NORMAL_GAIN_Q15;
bool allowS24 = VYNL_ALLOW_S24 != 0;
bool allowAudioTag = VYNL_ALLOW_AUDIO_TAG != 0;
uint32_t bootId = 0;

AudioBlock block;
uint8_t packet[MAX_PACKET_SIZE];
HelloProcessor hello; // Sender task only.

void publish(const NetworkStats &state) {
    portENTER_CRITICAL(&mux);
    shared = state;
    portEXIT_CRITICAL(&mux);
}

void closeSocket(int &fd, NetworkStats &state) {
    if (fd >= 0)
        close(fd);
    fd = -1;
    hello.dropLease();
    state.ready = false;
    state.receiver = false;
    state.streaming = false;
}

uint32_t currentIp() { return uint32_t(WiFi.localIP()); }

void reflectLease(NetworkStats &state) {
    const Lease &l = hello.lease;
    state.receiver = l.active;
    state.hello = hello.stats;
    if (!l.active) {
        state.helloVersion = 0;
        state.authenticated = false;
        state.audioTag = false;
        state.leaseSlot = -1;
        state.leaseCaps = 0;
        state.leasePort = 0;
        return;
    }
    memcpy(state.ip, &l.ip, sizeof(state.ip));
    state.leasePort = l.port;
    state.helloVersion = l.version;
    state.leaseCaps = l.caps;
    state.leaseSlot = l.slot;
    state.authenticated = l.authenticated;
    state.audioTag = l.audioTag;
}

void sender(void *) {
    // Each pass is bounded (5 ms queue wait + at most 11 retry ticks), so the
    // task watchdog only fires if lwIP/Wi-Fi wedges the sender for 5 s.
    const bool watched = esp_task_wdt_add(nullptr) == ESP_OK;
    int fd = -1;
    uint32_t nextSocketAttemptMs = 0;
    uint32_t nextIpCheckMs = 0;
    uint32_t boundIp = 0;
    uint32_t socketFailures = 0;
    uint32_t lastSendFailureMs = 0;
    bool sendFailureSeen = false;
    bool wasStreaming = false;
    bool forceNewSession = false;
    uint32_t observedStartGeneration = 0;
    uint32_t seenPairingGeneration = 0;
    uint32_t windowStartMs = millis();
    uint32_t windowPeak = 0, windowClip = 0;
    NetworkStats state;
    state.taskRunning = true;
    state.gainQ15 = NORMAL_GAIN_Q15;
    hello.begin(millis());

    for (;;) {
        if (watched)
            esp_task_wdt_reset();
        const uint32_t nowMs = millis();
        const bool connected = WiFi.status() == WL_CONNECTED;
        if (!connected && fd >= 0)
            closeSocket(fd, state);

        // Pair/forget: refresh credentials (only on change, never per HELLO).
        const uint32_t pairingGen = pairingGeneration();
        if (pairingGen != seenPairingGeneration) {
            seenPairingGeneration = pairingGen;
            Credential creds[MAX_PAIRED_RECEIVERS];
            pairingCredentials(creds);
            hello.setCredentials(creds, MAX_PAIRED_RECEIVERS);
            secureZero(creds, sizeof(creds));
        }

        // The socket is bound to INADDR_ANY, but a DHCP change while the drop
        // was too short to observe would leave the receiver lease pointing at
        // a stale address. Rebind and require a fresh HELLO on any IP change.
        if (connected && fd >= 0 && int32_t(nowMs - nextIpCheckMs) >= 0) {
            nextIpCheckMs = nowMs + IP_CHECK_INTERVAL_MS;
            if (currentIp() != boundIp) {
                ++state.ipChanges;
                closeSocket(fd, state);
                nextSocketAttemptMs = nowMs;
            }
        }

        if (connected && fd < 0 && int32_t(nowMs - nextSocketAttemptMs) >= 0) {
            nextSocketAttemptMs = nowMs + 1000;
            fd = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
            if (fd >= 0) {
                // Expedited Forwarding maps this low-bandwidth audio flow to
                // the voice WMM access category on networks that honor DSCP.
                const int tos = 0xB8;
                if (setsockopt(fd, IPPROTO_IP, IP_TOS, &tos, sizeof(tos)) < 0)
                    state.lastErrno = errno;
                sockaddr_in local = {};
                local.sin_family = AF_INET;
                local.sin_port = htons(STREAM_PORT);
                local.sin_addr.s_addr = htonl(INADDR_ANY);
                if (fcntl(fd, F_SETFL, O_NONBLOCK) < 0 ||
                    bind(fd, reinterpret_cast<sockaddr *>(&local), sizeof(local)) < 0) {
                    state.lastErrno = errno;
                    closeSocket(fd, state);
                }
            } else {
                state.lastErrno = errno;
            }
            if (fd >= 0) {
                boundIp = currentIp();
                nextIpCheckMs = nowMs + IP_CHECK_INTERVAL_MS;
                socketFailures = 0;
                ++state.socketOpens;
            } else {
                ++socketFailures;
            }
        }
        if (!connected)
            socketFailures = 0;
        state.ready = fd >= 0;
        state.socketError = socketFailures >= SOCKET_ERROR_ATTEMPTS;

        hello.tick(nowMs); // Challenge rotation and lease expiry.

        portENTER_CRITICAL(&mux);
        state.requested = requested;
        state.mode = requestedMode;
        state.gainQ15 = requestedGainQ15;
        DeviceContext ctx;
        ctx.allowS24 = allowS24;
        ctx.allowAudioTag = allowAudioTag;
        const uint32_t startGeneration = requestedStartGeneration;
        portEXIT_CRITICAL(&mux);
        ctx.streamRequested = state.requested;
        ctx.streaming = state.streaming;
        ctx.pairWindowOpen = pairingWindowOpen();
        ctx.ctlSeq = speakersCtlSeq();
        ctx.bootId = bootId;
        ctx.session = state.streaming ? state.session : 0;

        for (unsigned i = 0; fd >= 0 && i < 4; ++i) {
            uint8_t datagram[HELLO_MAX_SIZE];
            sockaddr_in from = {};
            socklen_t fromLength = sizeof(from);
            const int received = recvfrom(fd, datagram, sizeof(datagram), 0,
                                          reinterpret_cast<sockaddr *>(&from), &fromLength);
            if (received < 0)
                break;
            const HelloResponse r = hello.handle(datagram, size_t(received), from.sin_addr.s_addr,
                                                 ntohs(from.sin_port), millis(), ctx);
            if (r.newSession)
                forceNewSession = true;
            if (r.rejected)
                ++state.rejectEvents;
            if (r.length && sendto(fd, r.data, r.length, 0, reinterpret_cast<sockaddr *>(&from),
                                   sizeof(from)) != int(r.length)) {
                ++state.ackFailures;
                state.lastErrno = errno;
            }
        }
        reflectLease(state);
        const Lease &lease = hello.lease;
        state.helloAgeMs = lease.active ? millis() - lease.lastHelloMs : 0;

        const bool explicitStart = state.ready && state.receiver && state.requested &&
                                   startGeneration != observedStartGeneration;
        if (explicitStart) {
            // Streaming is a transport operation. Keep the continuously running
            // PCM1808 clocks and capture DMA untouched: stopping/restarting SCKI
            // here made the real module emit a transient and then hold DOUT low.
            observedStartGeneration = startGeneration;
        }
        state.streaming = state.ready && state.receiver && state.requested;
        // Format/tag are latched per lease; a lease, version or caps change
        // (forceNewSession) starts a new session before the next block.
        if (state.streaming && (!wasStreaming || explicitStart || forceNewSession)) {
            state.session = esp_random();
            if (state.session == 0)
                state.session = 1;
            ++state.sessionStarts;
            forceNewSession = false;
        }
        if (!state.streaming)
            state.consecutiveSendFailures = 0;
        state.format = lease.active ? lease.format : WireFormat::S16LE;
        wasStreaming = state.streaming;
        state.error = sendFailureSeen && millis() - lastSendFailureMs < TRANSPORT_ERROR_HOLD_MS;

        if (nowMs - windowStartMs >= 1000) {
            windowStartMs = nowMs;
            state.outputPeak1s = windowPeak;
            state.clip1s = windowClip;
            windowPeak = windowClip = 0;
        }

        const UBaseType_t queued = uxQueueMessagesWaiting(audioQueue());
        if (queued > state.queueHighWater)
            state.queueHighWater = uint8_t(queued);
        if (xQueueReceive(audioQueue(), &block, pdMS_TO_TICKS(5)) != pdTRUE) {
            publish(state);
            continue;
        }
        if (!state.streaming) {
            publish(state);
            continue;
        }
        if (millis() - block.capturedMs > 60) {
            ++state.staleDrops;
            ++state.drops;
            publish(state);
            continue;
        }

        // Audio packet version always equals the lease HELLO version, so a v1
        // receiver can never be sent a v2 packet (and v1 is always S16, no tag).
        const bool tagged = lease.version == 2 && lease.audioTag && hello.audioKey();
        writeAudioHeader(packet, lease.version, state.format, state.session, block.sequence,
                         SAMPLE_RATE, uint16_t(AUDIO_FRAMES), tagged ? PKT_FLAG_TAG : 0);
        const int64_t processStart = esp_timer_get_time();
        EncodeResult encoded;
        const size_t payload =
            encodeAudioPayload(block.samples, AUDIO_FRAMES * 2, state.format, state.mode,
                               state.gainQ15, packet + VYNL_HEADER_SIZE, encoded);
        size_t packetSize = VYNL_HEADER_SIZE + payload;
        if (tagged) {
            const int64_t tagStart = esp_timer_get_time();
            audioPacketTag(hello.audioKey(), packet, packetSize, lease.token, bootId,
                           packet + packetSize);
            packetSize += AUDIO_TAG_BYTES;
            state.tagLastUs = uint32_t(esp_timer_get_time() - tagStart);
            if (state.tagLastUs > state.tagMaxUs)
                state.tagMaxUs = state.tagLastUs;
        }
        state.outputPeak = encoded.peak;
        state.digitalClipSamples += encoded.clipped;
        windowClip += encoded.clipped;
        if (encoded.peak > windowPeak)
            windowPeak = encoded.peak;
        const uint32_t processUs = uint32_t(esp_timer_get_time() - processStart);
        if (processUs > state.maxProcessUs)
            state.maxProcessUs = processUs;

        sockaddr_in peer = {};
        peer.sin_family = AF_INET;
        peer.sin_addr.s_addr = lease.ip;
        peer.sin_port = htons(lease.port);
        const int64_t sendStart = esp_timer_get_time();
        int sent = -1;
        int sendError = 0;
        unsigned attempt = 0;
        // Weak-signal bursts can hold ESP Wi-Fi packet buffers for several
        // milliseconds. The independent capture task and bounded 60 ms queue
        // let this sender wait up to 11 ticks without disturbing I2S timing.
        for (; attempt < 12; ++attempt) {
            sent = sendto(fd, packet, packetSize, 0, reinterpret_cast<sockaddr *>(&peer),
                          sizeof(peer));
            if (sent == int(packetSize))
                break;
            sendError = errno;
            if (sendError != EAGAIN && sendError != ENOMEM)
                break;
            ++state.socketBackpressure;
            if (attempt < 11) {
                ++state.sendRetries;
                vTaskDelay(1);
            }
        }
        const uint32_t sendUs = uint32_t(esp_timer_get_time() - sendStart);
        if (sendUs > state.maxSendUs)
            state.maxSendUs = sendUs;
        if (sent != int(packetSize)) {
            ++state.sendFailures;
            ++state.drops;
            ++state.consecutiveSendFailures;
            state.lastErrno = sendError;
            sendFailureSeen = true;
            lastSendFailureMs = millis();
        } else {
            if (attempt)
                ++state.recoveredSends;
            ++state.packets;
            state.consecutiveSendFailures = 0;
            state.lastErrno = 0;
        }

        state.stackFreeBytes = uint32_t(uxTaskGetStackHighWaterMark(nullptr));
        publish(state);
        // ESP32-C6 has one application core. Without a cooperative yield here,
        // a continuously ready sender (draining a backlog) could starve the
        // priority-1 Arduino loop task (WebServer, OLED, WiFiManager). Cost: the
        // tick is 1 ms, so each packet costs <= 1 ms of sleep + ~0.3 ms of work,
        // i.e. capacity >= ~750 packets/s against the 200 packets/s produced. A
        // full 12-block backlog drains in <= ~16 ms. It is never the bottleneck.
        vTaskDelay(1);
    }
}
} // namespace

NetworkStats networkSnapshot() {
    portENTER_CRITICAL(&mux);
    NetworkStats result = shared;
    portEXIT_CRITICAL(&mux);
    return result;
}

bool setStreaming(bool enabled) {
    portENTER_CRITICAL(&mux);
    const bool allowed = !enabled || (shared.ready && shared.receiver);
    if (allowed) {
        if (enabled && !requested)
            ++requestedStartGeneration;
        requested = enabled;
    }
    shared.requested = requested;
    portEXIT_CRITICAL(&mux);
    return allowed;
}

void setAudioMode(AudioMode mode) {
    portENTER_CRITICAL(&mux);
    requestedMode = mode;
    shared.mode = mode;
    portEXIT_CRITICAL(&mux);
}

void setAllowS24(bool allow) {
    portENTER_CRITICAL(&mux);
    allowS24 = allow;
    portEXIT_CRITICAL(&mux);
}

void setAllowAudioTag(bool allow) {
    portENTER_CRITICAL(&mux);
    allowAudioTag = allow;
    portEXIT_CRITICAL(&mux);
}

bool setNormalGainDb(int db) {
    int32_t q15;
    switch (db) {
    case -6: q15 = NORMAL_GAIN_MIN_Q15; break;
    case -3: q15 = NORMAL_GAIN_STEP_Q15; break;
    case 0: q15 = NORMAL_GAIN_Q15; break;
    case 3: q15 = NORMAL_GAIN_BOOST_Q15; break;
    case 6: q15 = NORMAL_GAIN_MAX_Q15; break;
    default: return false;
    }
    portENTER_CRITICAL(&mux);
    requestedGainQ15 = q15;
    shared.gainQ15 = q15;
    portEXIT_CRITICAL(&mux);
    return true;
}

int normalGainDb(int32_t gainQ15) {
    switch (gainQ15) {
    case NORMAL_GAIN_MIN_Q15: return -6;
    case NORMAL_GAIN_STEP_Q15: return -3;
    case NORMAL_GAIN_BOOST_Q15: return 3;
    case NORMAL_GAIN_MAX_Q15: return 6;
    default: return 0;
    }
}

uint32_t deviceBootId() { return bootId; }

AudioMode cycleAudioMode() {
    portENTER_CRITICAL(&mux);
    requestedMode = requestedMode == AudioMode::Normal
                        ? AudioMode::Raw
                        : requestedMode == AudioMode::Raw ? AudioMode::DigitalZero : AudioMode::Normal;
    shared.mode = requestedMode;
    const AudioMode result = requestedMode;
    portEXIT_CRITICAL(&mux);
    return result;
}

int32_t cycleNormalGain() {
    // Cycle order: 0 dB (default) → +3 dB → +6 dB → −3 dB → −6 dB → 0 dB
    portENTER_CRITICAL(&mux);
    requestedGainQ15 = requestedGainQ15 == NORMAL_GAIN_Q15
                           ? NORMAL_GAIN_BOOST_Q15
                       : requestedGainQ15 == NORMAL_GAIN_BOOST_Q15
                           ? NORMAL_GAIN_MAX_Q15
                       : requestedGainQ15 == NORMAL_GAIN_MAX_Q15
                           ? NORMAL_GAIN_STEP_Q15
                       : requestedGainQ15 == NORMAL_GAIN_STEP_Q15 ? NORMAL_GAIN_MIN_Q15
                                                                 : NORMAL_GAIN_Q15;
    shared.gainQ15 = requestedGainQ15;
    const int32_t result = requestedGainQ15;
    portEXIT_CRITICAL(&mux);
    return result;
}

const char *audioModeName(AudioMode mode) {
    switch (mode) {
    case AudioMode::Normal:
        return "NORMAL";
    case AudioMode::Raw:
        return "RAW";
    case AudioMode::DigitalZero:
        return "DIGITAL ZERO";
    }
    return "UNKNOWN";
}

bool startNetworkAudio() {
    // boot_id: random nonzero per boot (ACK v2, audio tags, /api/status).
    do
        bootId = esp_random();
    while (bootId == 0);
    if (xTaskCreate(sender, "network_audio", 4096, nullptr, 3, nullptr) == pdPASS) {
        portENTER_CRITICAL(&mux);
        shared.taskRunning = true;
        portEXIT_CRITICAL(&mux);
        return true;
    }
    return false;
}

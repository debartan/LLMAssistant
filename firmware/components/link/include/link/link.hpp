#pragma once
// The link to the brain behind one interface. Two transports implement it:
// WsLink (Wi-Fi station plus a WebSocket client, this file) and BleLink (a
// BLE GATT peripheral, link/ble_link.hpp). Both queue outgoing messages and
// audio frames in TxQueue's PSRAM rings and drain them from their own tx
// task, so no caller ever blocks on the radio; incoming messages are handed
// to the Sink whole, on the transport's task. The session above never knows
// which transport it is on.
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>
#include "core/result.hpp"
#include "esp_transport.h"
#include "esp_websocket_client.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "link/tx_queue.hpp"

namespace brainlink {

enum class Transport : uint8_t { Ws = 0, Ble = 1 };
const char *transport_name(Transport t);

enum class WifiState : uint8_t { Off, Joining, Up, Failed };
enum class WsState : uint8_t { Off, Connecting, Up, Backoff, Held };
// Advertising: waiting for a central. Connected: a central is on but not yet
// encrypted and subscribed. Pairing: the passkey is on the screen. Up:
// encrypted and subscribed to the control characteristic (the protocol
// session can start). Stopped: the console or the sleep path stopped it.
enum class BleState : uint8_t { Off, Advertising, Connected, Pairing, Up, Stopped };
const char *wifi_state_name(WifiState s);
const char *ws_state_name(WsState s);
const char *ble_state_name(BleState s);

struct Status {
    Transport transport = Transport::Ws;
    // Wi-Fi + WebSocket
    WifiState wifi = WifiState::Off;
    WsState ws = WsState::Off;
    char ssid[33] = {};
    char ip[16] = {};
    char wifi_detail[24] = {};   // last Wi-Fi disconnect reason, readable
    uint32_t backoff_ms = 0;     // next reconnect delay (ws) or hold left (ble)
    int rssi = 0;
    // BLE
    BleState ble = BleState::Off;
    char name[24] = {};          // advertised name
    char peer[18] = {};          // connected central, aa:bb:cc:dd:ee:ff
    uint32_t passkey = 0;        // valid while Pairing
    uint16_t mtu = 0;            // 0 until the central exchanged it
    uint8_t bonds = 0;           // bonded peers in the store
    bool encrypted = false;
};

// Receives link events on the link's own tasks: copy and return quickly.
class Sink {
public:
    virtual ~Sink() = default;
    virtual void on_link_status(const Status &s) = 0;
    virtual void on_link_up() = 0;
    virtual void on_link_down() = 0;
    virtual void on_text(const char *data, std::size_t len) = 0;
    virtual void on_binary(const uint8_t *data, std::size_t len) = 0;
    virtual void on_text_too_big(std::size_t len) = 0;
    // The transport rejected a damaged message (BLE bad_frag, audio too_big):
    // the session answers the brain with an error message.
    virtual void on_link_error(const char *code, const char *msg) = 0;
};

struct Stats {
    uint32_t tx_msgs = 0;
    uint32_t tx_audio = 0;
    uint32_t tx_bytes = 0;
    uint32_t tx_drops = 0;      // ring full
    uint32_t tx_fail = 0;       // radio refused
    uint32_t tx_retries = 0;    // ws: a message send timed out on the client lock while connected; retried
    uint32_t tx_offline = 0;    // dropped because not connected
    uint32_t tx_waits = 0;      // BLE: notify backpressure waits
    uint32_t tx_frags = 0;      // BLE: fragments sent
    uint32_t rx_msgs = 0;
    uint32_t rx_audio = 0;
    uint32_t rx_bytes = 0;
    uint32_t rx_chunks = 0;     // WebSocket DATA events, or BLE fragments
    uint32_t rx_drops = 0;      // too big or malformed
    uint32_t connects = 0;      // transport up (ws connected, or BLE encrypted + subscribed)
    uint32_t disconnects = 0;
    uint32_t errors = 0;        // ws errors, or BLE pairing failures
    uint32_t wifi_joins = 0;
    uint32_t wifi_drops = 0;
    uint32_t backoff_idx = 0;
    uint32_t ring_high = 0;     // most audio bytes queued at once
    uint32_t ble_conns = 0;     // BLE: centrals connected (before encryption)
    uint32_t ble_pairings = 0;  // BLE: passkeys shown
};

class Link {
public:
    virtual ~Link() = default;

    // Any task. Copies into the ring; false when it was full.
    virtual bool send_text(std::string_view json) = 0;
    // Queued behind the audio frames already waiting, so it reaches the brain
    // after them (for the PTT stop). Falls back to the control ring when the
    // audio ring is full.
    virtual bool send_text_after_audio(std::string_view json) = 0;
    virtual bool send_audio(const uint8_t header[4], const uint8_t *payload, std::size_t len) = 0;

    virtual void reconnect() = 0;              // drop the connection now; it comes back with backoff
    virtual void hold(uint32_t ms) = 0;        // stay down for a while (bye busy / auth / proto)
    virtual void connect() = 0;                // console: start (after disconnect)
    virtual void disconnect() = 0;             // console: stop
    // Deep sleep / power off: close cleanly and stop the radio. Blocks for
    // up to about a second; the link does not come back.
    virtual void stop_for_sleep() = 0;
    virtual void set_low_latency(bool on) = 0; // audio is flowing: power save off / short intervals
    virtual void scan_log() {}                 // Wi-Fi only

    virtual Status status() = 0;
    virtual Stats stats() = 0;
    virtual bool connected() const = 0;        // transport up (not the protocol session)
    virtual Transport transport() const = 0;
};

// Wi-Fi station plus a WebSocket client. Reconnects use the protocol's
// backoff (1, 2, 4, 8, 15 s); incoming messages are reassembled from the
// client's chunks on the client's task.
class WsLink : public Link {
public:
    struct Config {
        std::string ssid;
        std::string psk;
        std::string uri;          // ws://host:port
        std::string hostname;
        Sink *sink = nullptr;
    };

    core::Result<void> start(const Config &cfg);

    bool send_text(std::string_view json) override;
    bool send_text_after_audio(std::string_view json) override;
    bool send_audio(const uint8_t header[4], const uint8_t *payload, std::size_t len) override;
    void reconnect() override;
    void hold(uint32_t ms) override;
    void connect() override;
    void disconnect() override;
    void stop_for_sleep() override;
    void set_low_latency(bool on) override;
    void scan_log() override;
    Status status() override;
    Stats stats() override;
    bool connected() const override { return ws_up_.load(); }
    Transport transport() const override { return Transport::Ws; }

private:
    enum Ctl : uint32_t { kStart = 1, kStop = 2, kRestart = 4 };

    static void tx_entry(void *arg);
    void tx_loop();
    void handle_ctl(uint32_t ctl);
    void ws_start();
    void ws_stop();
    static void ws_event(void *arg, const char *base, int32_t id, void *data);
    void on_ws_event(int32_t id, const esp_websocket_event_data_t &ev);
    void on_ws_down(const char *why);
    void on_ws_data(const esp_websocket_event_data_t &ev);
    void rx_reset();
    uint32_t next_backoff_ms();
    void publish_status();

    // Wi-Fi (static callbacks from wifi.cpp)
    static void wifi_up(void *arg, const char *ip);
    static void wifi_down(void *arg, int reason, const char *detail);
    static void wifi_joining(void *arg);

    Config cfg_;
    Sink *sink_ = nullptr;
    esp_websocket_client_handle_t client_ = nullptr;
    esp_transport_handle_t tcp_ = nullptr;   // our own transport pair, so the socket is reachable
    esp_transport_handle_t ws_ = nullptr;
    std::string ws_path_;
    TaskHandle_t tx_task_ = nullptr;
    TxQueue tx_;
    std::atomic<uint32_t> ctl_{0};
    std::atomic<bool> ws_started_{false};
    std::atomic<bool> ws_up_{false};
    std::atomic<bool> user_stopped_{false};
    std::atomic<bool> low_latency_{false};
    uint32_t backoff_idx_ = 0;
    uint32_t hold_until_ms_ = 0;

    // rx reassembly (WebSocket task only)
    uint8_t *rx_buf_ = nullptr;
    std::size_t rx_len_ = 0;
    uint8_t rx_opcode_ = 0;
    bool rx_dropping_ = false;

    Status status_;
    Stats stats_;
    mutable portMUX_TYPE mux_ = portMUX_INITIALIZER_UNLOCKED;
};

}  // namespace brainlink

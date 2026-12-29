#pragma once
// The BLE transport (docs/PROTOCOL.md section 10) on NimBLE: a GATT
// peripheral with one service (CTRL_TX notify, CTRL_RX write, AUDIO_TX
// notify, AUDIO_RX write, INFO read) plus the standard Battery and Device
// Information services. Access is encrypted and authenticated only: the
// central bonds with LE Secure Connections and types the 6-digit passkey the
// device shows. Messages are cut into one fragment per ATT payload with the
// framing in protocol/ble_framing.hpp. Outgoing items drain from TxQueue on
// the link's tx task, which paces notifications by the host's buffer
// availability; incoming writes land on the NimBLE host task and are
// reassembled before the Sink sees a whole message. The link counts as up
// once the central is encrypted and subscribed to CTRL_TX; the central
// reconnects on its own, so the device only advertises again.
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>
#include "core/result.hpp"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "link/link.hpp"
#include "link/tx_queue.hpp"
#include "protocol/ble_framing.hpp"

struct ble_gap_event;
struct ble_gatt_access_ctxt;

namespace brainlink {

class BleLink : public Link {
public:
    struct Config {
        std::string name;      // advertised name (at most 20 bytes are used)
        std::string dev;       // INFO characteristic
        std::string fw;        // INFO and Device Information
        std::string model;
        Sink *sink = nullptr;
    };

    core::Result<void> start(const Config &cfg);

    bool send_text(std::string_view json) override;
    bool send_text_after_audio(std::string_view json) override;
    bool send_audio(const uint8_t header[4], const uint8_t *payload, std::size_t len) override;
    void reconnect() override;             // drop the central; it reconnects with its own backoff
    void hold(uint32_t ms) override;       // drop the central and stop advertising for a while
    void connect() override;               // console: advertise again
    void disconnect() override;            // console: drop the central, stop advertising
    void stop_for_sleep() override;
    void set_low_latency(bool on) override;
    Status status() override;
    Stats stats() override;
    bool connected() const override { return up_.load(); }
    Transport transport() const override { return Transport::Ble; }

    // BLE only
    bool started() const { return started_.load(); }
    void set_battery(int8_t pct);                  // Battery Service level (-1 unknown: ignored)
    int bonded_peers(char (*out)[18], int max);    // addresses of the bonded centrals; returns the count
    bool forget(const char *addr_or_all);          // delete one bond ("aa:bb:cc:dd:ee:ff") or "all"
    bool advertise(bool on);

    // NimBLE callbacks land here on the host task; not for callers.
    int on_gap(ble_gap_event *ev);
    int on_access(uint16_t attr, ble_gatt_access_ctxt *ctxt);
    void on_host_sync();
    void on_host_reset(int reason);
    void on_hold_timer();

private:
    enum Ctl : uint32_t { kAdvStart = 1, kAdvStop = 2, kTerminate = 4 };
    struct Rx;

    static void tx_entry(void *arg);
    void tx_loop();
    void handle_ctl(uint32_t ctl);
    bool notify(uint16_t handle, const uint8_t *frag, std::size_t len);
    void on_write(protocol::BleChannel ch, const uint8_t *frag, std::size_t len);
    void on_connected(uint16_t conn);
    void on_disconnected(int reason);
    void evaluate_up();
    void start_advertising();
    void stop_advertising();
    void terminate();
    void request_conn_params(bool low_latency, bool before_encryption = false);
    void set_state(BleState s);
    void publish_status();
    void build_info();
    uint8_t count_bonds();

    Config cfg_;
    Sink *sink_ = nullptr;
    TxQueue tx_;
    TaskHandle_t tx_task_ = nullptr;
    esp_timer_handle_t hold_timer_ = nullptr;
    std::string info_json_;
    char name_[21] = {};

    // Connection state: written on the host task, read anywhere.
    std::atomic<uint16_t> conn_{0xFFFF};
    std::atomic<uint16_t> mtu_{23};
    std::atomic<bool> started_{false};
    std::atomic<bool> synced_{false};
    std::atomic<bool> up_{false};
    std::atomic<bool> encrypted_{false};
    std::atomic<bool> ctrl_sub_{false};
    std::atomic<bool> audio_sub_{false};
    std::atomic<bool> advertising_{false};
    std::atomic<bool> user_stopped_{false};
    std::atomic<bool> stopped_{false};
    std::atomic<bool> low_latency_{false};
    std::atomic<uint32_t> ctl_{0};
    uint8_t own_addr_type_ = 0;
    uint32_t hold_until_ms_ = 0;

    // tx task only
    uint8_t ctrl_counter_ = 0;
    uint8_t audio_counter_ = 0;
    uint8_t *frag_buf_ = nullptr;

    // host task only
    Rx *rx_ = nullptr;

    Status status_;
    Stats stats_;
    mutable portMUX_TYPE mux_ = portMUX_INITIALIZER_UNLOCKED;
};

}  // namespace brainlink

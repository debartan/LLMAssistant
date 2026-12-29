#include "link/link.hpp"

#include <algorithm>
#include <cstring>
#include "core/log.hpp"
#include "core/psram.hpp"
#include "esp_timer.h"
#include "esp_transport_tcp.h"
#include "esp_transport_ws.h"
#include "lwip/sockets.h"
#include "protocol/limits.hpp"
#include "wifi.hpp"

namespace brainlink {

namespace {

const char *TAG = "link";
// A stalled socket (the laptop hotspot shares its radio with another
// network and pauses for a second now and then) must not kill the link:
// the WebSocket client aborts the connection when a write times out. The
// same timeout bounds the wait for the client's lock, which its task holds
// while it waits for the rest of a frame from the brain.
constexpr uint32_t kSendTimeoutMs = 4000;
constexpr uint32_t kWsRxBuffer = 2048;

uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

const char *ws_event_name(int32_t id)
{
    switch (id) {
    case WEBSOCKET_EVENT_ERROR: return "error";
    case WEBSOCKET_EVENT_CONNECTED: return "connected";
    case WEBSOCKET_EVENT_DISCONNECTED: return "disconnected";
    case WEBSOCKET_EVENT_DATA: return "data";
    case WEBSOCKET_EVENT_CLOSED: return "closed";
    case WEBSOCKET_EVENT_BEFORE_CONNECT: return "before_connect";
    case WEBSOCKET_EVENT_BEGIN: return "begin";
    case WEBSOCKET_EVENT_FINISH: return "finish";
    default: return "?";
    }
}

}  // namespace

const char *transport_name(Transport t) { return t == Transport::Ble ? "ble" : "ws"; }

const char *wifi_state_name(WifiState s)
{
    switch (s) {
    case WifiState::Off: return "off";
    case WifiState::Joining: return "joining";
    case WifiState::Up: return "up";
    case WifiState::Failed: return "failed";
    }
    return "?";
}

const char *ws_state_name(WsState s)
{
    switch (s) {
    case WsState::Off: return "off";
    case WsState::Connecting: return "connecting";
    case WsState::Up: return "up";
    case WsState::Backoff: return "backoff";
    case WsState::Held: return "held";
    }
    return "?";
}

const char *ble_state_name(BleState s)
{
    switch (s) {
    case BleState::Off: return "off";
    case BleState::Advertising: return "advertising";
    case BleState::Connected: return "connected";
    case BleState::Pairing: return "pairing";
    case BleState::Up: return "up";
    case BleState::Stopped: return "stopped";
    }
    return "?";
}

// ------------------------------------------------------------------ start

core::Result<void> WsLink::start(const Config &cfg)
{
    cfg_ = cfg;
    sink_ = cfg.sink;
    status_.transport = Transport::Ws;
    std::strncpy(status_.ssid, cfg.ssid.c_str(), sizeof(status_.ssid) - 1);

    CORE_TRY(tx_.init());
    rx_buf_ = static_cast<uint8_t *>(core::psram_malloc(protocol::kMaxReassemblyBytes));
    if (!rx_buf_) {
        return ESP_ERR_NO_MEM;
    }

    // Our own tcp+ws transport pair instead of the client's internal one:
    // that is the only way to reach the socket and turn Nagle off, which
    // matters for 20 ms microphone frames and key events.
    tcp_ = esp_transport_tcp_init();
    ws_ = tcp_ ? esp_transport_ws_init(tcp_) : nullptr;
    if (!tcp_ || !ws_) {
        return ESP_ERR_NO_MEM;
    }
    esp_transport_set_default_port(tcp_, 80);
    esp_transport_set_default_port(ws_, 80);
    {
        // ws://host:port[/path]
        const std::size_t scheme_end = cfg_.uri.find("://");
        const std::size_t slash = scheme_end == std::string::npos ? std::string::npos : cfg_.uri.find('/', scheme_end + 3);
        ws_path_ = slash == std::string::npos ? "/" : cfg_.uri.substr(slash);
        esp_transport_ws_config_t wscfg = {};
        wscfg.ws_path = ws_path_.c_str();
        wscfg.user_agent = "pocket/0.2";
        CORE_CHECK(esp_transport_ws_set_config(ws_, &wscfg));
    }

    esp_websocket_client_config_t wc = {};
    wc.uri = cfg_.uri.c_str();
    wc.ext_transport = ws_;
    wc.buffer_size = kWsRxBuffer;
    wc.task_stack = 5120;
    wc.task_prio = 5;
    wc.network_timeout_ms = 5000;
    wc.reconnect_timeout_ms = static_cast<int>(protocol::kReconnectBackoffS[0] * 1000);
    wc.ping_interval_sec = 30;              // transport-level keepalive; the protocol has its own
    wc.disable_pingpong_discon = true;
    wc.enable_close_reconnect = true;       // the brain closes cleanly when it drops us
    wc.user_agent = "pocket/0.2";
    wc.user_context = this;
    client_ = esp_websocket_client_init(&wc);
    if (!client_) {
        return ESP_FAIL;
    }
    CORE_CHECK(esp_websocket_register_events(client_, WEBSOCKET_EVENT_ANY, &WsLink::ws_event, this));

    if (xTaskCreatePinnedToCore(&WsLink::tx_entry, "link_tx", 4096, this, 6, &tx_task_, 0) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    tx_.set_consumer(tx_task_);

    wifi::Callbacks cb;
    cb.on_joining = &WsLink::wifi_joining;
    cb.on_up = &WsLink::wifi_up;
    cb.on_down = &WsLink::wifi_down;
    cb.arg = this;
    CORE_CHECK(wifi::init(cfg_.ssid, cfg_.psk, cfg_.hostname, cb));
    LOG_I(TAG, "started: ssid \"%s\", brain %s", cfg_.ssid.c_str(), cfg_.uri.c_str());
    return core::Result<void>::success();
}

// ------------------------------------------------------------------ Wi-Fi

void WsLink::wifi_joining(void *arg)
{
    auto *self = static_cast<WsLink *>(arg);
    portENTER_CRITICAL(&self->mux_);
    if (self->status_.wifi != WifiState::Up) {
        self->status_.wifi = WifiState::Joining;
    }
    portEXIT_CRITICAL(&self->mux_);
    self->publish_status();
}

void WsLink::wifi_up(void *arg, const char *ip)
{
    auto *self = static_cast<WsLink *>(arg);
    portENTER_CRITICAL(&self->mux_);
    self->status_.wifi = WifiState::Up;
    std::strncpy(self->status_.ip, ip, sizeof(self->status_.ip) - 1);
    self->status_.wifi_detail[0] = 0;
    self->stats_.wifi_joins++;
    portEXIT_CRITICAL(&self->mux_);
    self->publish_status();
    if (!self->user_stopped_.load()) {
        self->ctl_.fetch_or(kStart);
    }
}

void WsLink::wifi_down(void *arg, int, const char *detail)
{
    auto *self = static_cast<WsLink *>(arg);
    portENTER_CRITICAL(&self->mux_);
    const bool was_up = self->status_.wifi == WifiState::Up;
    self->status_.wifi = WifiState::Failed;
    self->status_.ip[0] = 0;
    std::strncpy(self->status_.wifi_detail, detail, sizeof(self->status_.wifi_detail) - 1);
    if (was_up) {
        self->stats_.wifi_drops++;
    }
    portEXIT_CRITICAL(&self->mux_);
    self->ctl_.fetch_or(kStop);
    self->publish_status();
}

void WsLink::set_low_latency(bool on)
{
    if (low_latency_.exchange(on) != on) {
        wifi::set_power_save(on);
    }
}

void WsLink::scan_log() { wifi::scan_log(); }

// --------------------------------------------------------------- tx task

bool WsLink::send_text(std::string_view json)
{
    if (json.size() > protocol::kMaxJsonBytes) {
        return false;
    }
    return tx_.push(TxQueue::kText, false, reinterpret_cast<const uint8_t *>(json.data()), json.size(), nullptr, 0);
}

bool WsLink::send_text_after_audio(std::string_view json)
{
    if (json.size() > protocol::kMaxJsonBytes) {
        return false;
    }
    return tx_.push(TxQueue::kText, true, reinterpret_cast<const uint8_t *>(json.data()), json.size(), nullptr, 0);
}

bool WsLink::send_audio(const uint8_t header[4], const uint8_t *payload, std::size_t len)
{
    if (!ws_up_.load() || len + 4 > protocol::kMaxAudioBytes) {
        return false;
    }
    return tx_.push(TxQueue::kBinary, true, header, 4, payload, len);
}

void WsLink::tx_entry(void *arg) { static_cast<WsLink *>(arg)->tx_loop(); }

void WsLink::tx_loop()
{
    TxQueue::Item it;
    bool pending = false;  // a message whose send timed out on the client lock while the link stayed up
    for (;;) {
        const uint32_t ctl = ctl_.exchange(0);
        if (ctl) {
            handle_ctl(ctl);
        }
        if (!pending && !tx_.pop(it)) {
            tx_.wait(50);   // push() wakes us; ctl_ is polled at this rate
            continue;
        }
        pending = false;
        const bool text = it.kind == TxQueue::kText;
        if (ws_up_.load() && client_) {
            const int sent = text ? esp_websocket_client_send_text(client_, reinterpret_cast<const char *>(it.data),
                                                                   static_cast<int>(it.len), pdMS_TO_TICKS(kSendTimeoutMs))
                                  : esp_websocket_client_send_bin(client_, reinterpret_cast<const char *>(it.data),
                                                                  static_cast<int>(it.len), pdMS_TO_TICKS(kSendTimeoutMs));
            if (sent < 0 && text && esp_websocket_client_is_connected(client_)) {
                // The client task holds its lock while it waits for the rest
                // of a frame from the brain (a hotspot pause mid-frame): the
                // connection is still up, so a message is retried, not
                // dropped (a lost ev.ptt stop would leave the brain's capture
                // open). A real write failure aborts the connection first, so
                // is_connected() is false then and the item falls through to
                // the counters. Audio frames are stale by now and stay
                // drop-on-failure. The retry ends when the frame completes,
                // the transport errors, or the keepalive watchdog restarts
                // the link (ws_up_ false: released as offline below).
                portENTER_CRITICAL(&mux_);
                stats_.tx_retries++;
                portEXIT_CRITICAL(&mux_);
                pending = true;
                continue;
            }
            portENTER_CRITICAL(&mux_);
            if (sent < 0) {
                stats_.tx_fail++;
            } else {
                (text ? stats_.tx_msgs : stats_.tx_audio)++;
                stats_.tx_bytes += static_cast<uint32_t>(it.len);
            }
            portEXIT_CRITICAL(&mux_);
        } else {
            portENTER_CRITICAL(&mux_);
            stats_.tx_offline++;
            portEXIT_CRITICAL(&mux_);
        }
        tx_.release(it);
    }
}

void WsLink::handle_ctl(uint32_t ctl)
{
    if (ctl & kStop) {
        ws_stop();
    }
    if (ctl & kRestart) {
        ws_stop();
        if (!user_stopped_.load() && status().wifi == WifiState::Up) {
            ws_start();
        }
    }
    if ((ctl & kStart) && !user_stopped_.load()) {
        ws_start();
    }
}

void WsLink::ws_start()
{
    if (ws_started_.load() || !client_) {
        return;
    }
    rx_reset();
    backoff_idx_ = 0;
    esp_websocket_client_set_reconnect_timeout(client_, static_cast<int>(protocol::kReconnectBackoffS[0] * 1000));
    const esp_err_t err = esp_websocket_client_start(client_);
    if (err != ESP_OK) {
        LOG_W(TAG, "ws start: %s", esp_err_to_name(err));
        return;
    }
    ws_started_.store(true);
    portENTER_CRITICAL(&mux_);
    status_.ws = WsState::Connecting;
    portEXIT_CRITICAL(&mux_);
    publish_status();
}

void WsLink::ws_stop()
{
    if (!ws_started_.load() || !client_) {
        return;
    }
    on_ws_down("stopped");
    esp_websocket_client_stop(client_);
    ws_started_.store(false);
    portENTER_CRITICAL(&mux_);
    status_.ws = WsState::Off;
    status_.backoff_ms = 0;
    portEXIT_CRITICAL(&mux_);
    publish_status();
}

void WsLink::reconnect() { ctl_.fetch_or(kRestart); }

void WsLink::hold(uint32_t ms)
{
    portENTER_CRITICAL(&mux_);
    hold_until_ms_ = now_ms() + ms;
    portEXIT_CRITICAL(&mux_);
}

void WsLink::connect()
{
    user_stopped_.store(false);
    ctl_.fetch_or(kStart);
}

void WsLink::disconnect()
{
    user_stopped_.store(true);
    ctl_.fetch_or(kStop);
}

void WsLink::stop_for_sleep()
{
    user_stopped_.store(true);
    if (client_ && ws_started_.load()) {
        if (ws_up_.load()) {
            // A close frame, so the brain parks the session instead of waiting
            // three keepalive periods for a dead peer.
            const esp_err_t err = esp_websocket_client_close(client_, pdMS_TO_TICKS(1000));
            if (err != ESP_OK) {
                LOG_W(TAG, "ws close: %s", esp_err_to_name(err));
            }
        }
        // With auto-reconnect and close_reconnect on, close() returns as soon
        // as the frame is queued and the client task would finish the
        // handshake and reconnect on its own after Wi-Fi is gone. stop()
        // waits for that task to exit (at most its 1 s read poll), so the
        // frame is on the air before Wi-Fi stops and the client can be
        // started again later.
        esp_websocket_client_stop(client_);
        on_ws_down("sleep");
        ws_started_.store(false);
        portENTER_CRITICAL(&mux_);
        status_.ws = WsState::Off;
        status_.backoff_ms = 0;
        portEXIT_CRITICAL(&mux_);
    }
    wifi::stop();
    portENTER_CRITICAL(&mux_);
    status_.wifi = WifiState::Off;
    status_.ip[0] = 0;
    portEXIT_CRITICAL(&mux_);
    publish_status();
    LOG_I(TAG, "stopped for sleep");
}

// ----------------------------------------------------------- WebSocket

void WsLink::ws_event(void *arg, const char *, int32_t id, void *data)
{
    auto *self = static_cast<WsLink *>(arg);
    const auto *ev = static_cast<esp_websocket_event_data_t *>(data);
    if (ev) {
        self->on_ws_event(id, *ev);
    }
}

uint32_t WsLink::next_backoff_ms()
{
    const uint32_t idx = std::min<uint32_t>(backoff_idx_, protocol::kReconnectBackoffSteps - 1);
    uint32_t ms = protocol::kReconnectBackoffS[idx] * 1000;
    backoff_idx_ = idx + 1;
    portENTER_CRITICAL(&mux_);
    const uint32_t now = now_ms();
    const uint32_t hold_left = static_cast<int32_t>(hold_until_ms_ - now) > 0 ? hold_until_ms_ - now : 0;
    stats_.backoff_idx = backoff_idx_;
    portEXIT_CRITICAL(&mux_);
    return std::max(ms, hold_left);
}

void WsLink::on_ws_down(const char *why)
{
    if (!ws_up_.exchange(false)) {
        return;
    }
    LOG_I(TAG, "ws down (%s)", why);
    portENTER_CRITICAL(&mux_);
    stats_.disconnects++;
    portEXIT_CRITICAL(&mux_);
    rx_reset();
    if (sink_) {
        sink_->on_link_down();
    }
}

void WsLink::on_ws_event(int32_t id, const esp_websocket_event_data_t &ev)
{
    switch (id) {
    case WEBSOCKET_EVENT_BEFORE_CONNECT:
        portENTER_CRITICAL(&mux_);
        status_.ws = WsState::Connecting;
        status_.backoff_ms = 0;
        portEXIT_CRITICAL(&mux_);
        publish_status();
        break;
    case WEBSOCKET_EVENT_CONNECTED: {
        backoff_idx_ = 0;
        esp_websocket_client_set_reconnect_timeout(client_, static_cast<int>(protocol::kReconnectBackoffS[0] * 1000));
        rx_reset();
        portENTER_CRITICAL(&mux_);
        status_.ws = WsState::Up;
        status_.backoff_ms = 0;
        stats_.connects++;
        stats_.backoff_idx = 0;
        portEXIT_CRITICAL(&mux_);
        ws_up_.store(true);
        {
            const int fd = esp_transport_get_socket(ws_);
            int one = 1;
            if (fd < 0 || setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one)) != 0) {
                LOG_W(TAG, "TCP_NODELAY not set (fd %d)", fd);
            }
        }
        LOG_I(TAG, "ws connected to %s", cfg_.uri.c_str());
        publish_status();
        if (sink_) {
            sink_->on_link_up();
        }
        break;
    }
    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED: {
        on_ws_down(ws_event_name(id));
        const uint32_t ms = next_backoff_ms();
        esp_websocket_client_set_reconnect_timeout(client_, static_cast<int>(ms));
        portENTER_CRITICAL(&mux_);
        status_.ws = ms > protocol::kReconnectBackoffS[protocol::kReconnectBackoffSteps - 1] * 1000 ? WsState::Held
                                                                                                   : WsState::Backoff;
        status_.backoff_ms = ms;
        portEXIT_CRITICAL(&mux_);
        LOG_I(TAG, "ws %s (close code %d); next attempt in %lu ms", ws_event_name(id), ev.close_status_code,
              static_cast<unsigned long>(ms));
        publish_status();
        break;
    }
    case WEBSOCKET_EVENT_ERROR:
        portENTER_CRITICAL(&mux_);
        stats_.errors++;
        portEXIT_CRITICAL(&mux_);
        LOG_W(TAG, "ws error: type %d, tls err 0x%x, errno %d, http %d", static_cast<int>(ev.error_handle.error_type),
              static_cast<unsigned>(ev.error_handle.esp_tls_last_esp_err), ev.error_handle.esp_transport_sock_errno,
              ev.error_handle.esp_ws_handshake_status_code);
        break;
    case WEBSOCKET_EVENT_DATA:
        on_ws_data(ev);
        break;
    default:
        break;
    }
}

void WsLink::rx_reset()
{
    rx_len_ = 0;
    rx_opcode_ = 0;
    rx_dropping_ = false;
}

// The client delivers one WebSocket frame as several DATA events when it is
// longer than its buffer (payload_offset grows), and a message may span
// frames (fin false, continuation opcode 0). Reassemble up to the limit,
// hand the rest a too_big.
void WsLink::on_ws_data(const esp_websocket_event_data_t &ev)
{
    portENTER_CRITICAL(&mux_);
    stats_.rx_chunks++;
    portEXIT_CRITICAL(&mux_);
    const uint8_t op = ev.op_code;
    if (op == 0x8 || op == 0x9 || op == 0xA) {
        return;  // close, ping, pong: the client handles them
    }
    if (ev.payload_offset == 0) {
        if (op == 0x1 || op == 0x2) {
            // A new message starts; anything half-assembled is abandoned.
            rx_len_ = 0;
            rx_opcode_ = op;
            rx_dropping_ = false;
            if (static_cast<std::size_t>(ev.payload_len) > protocol::kMaxReassemblyBytes) {
                rx_dropping_ = true;
                portENTER_CRITICAL(&mux_);
                stats_.rx_drops++;
                portEXIT_CRITICAL(&mux_);
                if (sink_ && op == 0x1) {
                    sink_->on_text_too_big(static_cast<std::size_t>(ev.payload_len));
                }
            }
        } else if (op != 0x0 || rx_opcode_ == 0) {
            return;  // a continuation without a start
        }
    }
    if (rx_dropping_) {
        return;
    }
    if (ev.data_len > 0) {
        if (rx_len_ + static_cast<std::size_t>(ev.data_len) > protocol::kMaxReassemblyBytes) {
            rx_dropping_ = true;
            portENTER_CRITICAL(&mux_);
            stats_.rx_drops++;
            portEXIT_CRITICAL(&mux_);
            if (sink_ && rx_opcode_ == 0x1) {
                sink_->on_text_too_big(rx_len_ + static_cast<std::size_t>(ev.data_len));
            }
            return;
        }
        std::memcpy(rx_buf_ + rx_len_, ev.data_ptr, static_cast<std::size_t>(ev.data_len));
        rx_len_ += static_cast<std::size_t>(ev.data_len);
    }
    const bool frame_done = ev.payload_offset + ev.data_len >= ev.payload_len;
    if (!frame_done || !ev.fin) {
        return;
    }
    portENTER_CRITICAL(&mux_);
    (rx_opcode_ == 0x1 ? stats_.rx_msgs : stats_.rx_audio)++;
    stats_.rx_bytes += static_cast<uint32_t>(rx_len_);
    portEXIT_CRITICAL(&mux_);
    if (sink_) {
        if (rx_opcode_ == 0x1) {
            sink_->on_text(reinterpret_cast<const char *>(rx_buf_), rx_len_);
        } else {
            sink_->on_binary(rx_buf_, rx_len_);
        }
    }
    rx_len_ = 0;
    rx_opcode_ = 0;
}

// ----------------------------------------------------------------- status

void WsLink::publish_status()
{
    if (sink_) {
        sink_->on_link_status(status());
    }
}

Status WsLink::status()
{
    portENTER_CRITICAL(&mux_);
    Status s = status_;
    portEXIT_CRITICAL(&mux_);
    if (s.wifi == WifiState::Up) {
        s.rssi = wifi::rssi();
    }
    return s;
}

Stats WsLink::stats()
{
    portENTER_CRITICAL(&mux_);
    Stats s = stats_;
    portEXIT_CRITICAL(&mux_);
    s.tx_drops = tx_.drops();
    s.ring_high = tx_.ring_high();
    return s;
}

}  // namespace brainlink

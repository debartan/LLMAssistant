#include "session/session.hpp"

#include <sys/time.h>
#include <cstdio>
#include <cstring>
#include "core/log.hpp"
#include "core/psram.hpp"
#include "esp_timer.h"
#include "protocol/audio_frame.hpp"
#include "protocol/limits.hpp"

namespace session {

namespace {

const char *TAG = "session";
constexpr std::size_t kInboxBytes = 16 * 1024;

uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

static_assert(static_cast<int>(audio::Format::Pcm16) == static_cast<int>(protocol::AudioFmt::Pcm16));
static_assert(static_cast<int>(audio::Format::Adpcm) == static_cast<int>(protocol::AudioFmt::Adpcm));
static_assert(static_cast<int>(settings::InputMode::Buttons) == static_cast<int>(protocol::InputMode::Buttons));
static_assert(static_cast<int>(settings::InputMode::Touch) == static_cast<int>(protocol::InputMode::Touch));
static_assert(static_cast<int>(settings::InputMode::Both) == static_cast<int>(protocol::InputMode::Both));

LinkStatus convert(const brainlink::Status &s)
{
    LinkStatus out;
    out.transport = static_cast<Transport>(s.transport);
    out.wifi = static_cast<WifiState>(s.wifi);
    out.ws = static_cast<WsState>(s.ws);
    out.ble = static_cast<BleState>(s.ble);
    std::memcpy(out.name, s.name, sizeof(out.name));
    std::memcpy(out.peer, s.peer, sizeof(out.peer));
    out.passkey = s.passkey;
    out.mtu = s.mtu;
    out.bonds = s.bonds;
    out.encrypted = s.encrypted;
    std::memcpy(out.ssid, s.ssid, sizeof(out.ssid));
    std::memcpy(out.ip, s.ip, sizeof(out.ip));
    std::memcpy(out.wifi_detail, s.wifi_detail, sizeof(out.wifi_detail));
    out.backoff_ms = s.backoff_ms;
    return out;
}
static_assert(static_cast<int>(brainlink::WifiState::Failed) == static_cast<int>(WifiState::Failed));
static_assert(static_cast<int>(brainlink::WsState::Held) == static_cast<int>(WsState::Held));
static_assert(static_cast<int>(brainlink::BleState::Stopped) == static_cast<int>(BleState::Stopped));
static_assert(static_cast<int>(brainlink::Transport::Ble) == static_cast<int>(Transport::Ble));
static_assert(sizeof(brainlink::Status::name) == sizeof(LinkStatus::name));
static_assert(sizeof(brainlink::Status::peer) == sizeof(LinkStatus::peer));

// Brain-driven screen changes that should wake a dark screen.
bool wants_attention(const screen_model::UiCommand &cmd)
{
    if (const auto *show = std::get_if<screen_model::Show>(&cmd)) {
        return !is_local_sid(show->screen.sid);
    }
    return std::holds_alternative<screen_model::PopupShow>(cmd);
}

}  // namespace

// ------------------------------------------------------------------- Env

class Session::EnvImpl : public Env {
public:
    explicit EnvImpl(Session &s) : s_(s) {}

    uint32_t now_ms() override { return session::now_ms(); }

    void send_text(const std::string &json) override
    {
        if (s_.cfg_.link && !s_.cfg_.link->send_text(json)) {
            LOG_W(TAG, "tx ring full, dropped %.24s", json.c_str());
        }
    }

    void send_text_after_audio(const std::string &json) override
    {
        if (s_.cfg_.link && !s_.cfg_.link->send_text_after_audio(json)) {
            LOG_W(TAG, "tx rings full, dropped %.24s", json.c_str());
        }
    }

    void ui_post(screen_model::UiCommand cmd) override
    {
        if (s_.cfg_.attention && wants_attention(cmd)) {
            s_.cfg_.attention(s_.cfg_.attention_ctx);
        }
        if (s_.cfg_.ui_post) {
            s_.cfg_.ui_post(std::move(cmd));
        }
    }

    void capture_start(protocol::AudioFmt fmt, uint8_t stream, bool preroll) override
    {
        if (!s_.audio_) {
            return;
        }
        // A codec the power manager parked while the screen was off is
        // reopened by capture_start itself, under the audio component's lock.
        s_.audio_->set_capture_format(static_cast<audio::Format>(fmt));
        s_.mic_stream_.store(stream);
        s_.mic_seq_.store(0);
        s_.mic_first_ms_.store(0);
        s_.mic_preroll_frames_.store(0);
        s_.mic_active_.store(true);
        s_.audio_->capture_start(preroll);
    }

    void capture_stop() override
    {
        s_.mic_active_.store(false);
        if (s_.audio_) {
            s_.audio_->capture_stop();
        }
    }

    void playback_begin(protocol::AudioFmt fmt, uint32_t preroll_ms) override
    {
        if (s_.audio_) {
            s_.audio_->playback_begin(static_cast<audio::Format>(fmt), preroll_ms);  // reopens a parked codec itself
        }
    }
    void playback_push(const uint8_t *payload, std::size_t len) override
    {
        if (s_.audio_) {
            s_.audio_->playback_push(payload, len);
        }
    }
    void playback_end() override
    {
        if (s_.audio_) {
            s_.audio_->playback_end();
        }
    }
    void playback_flush() override
    {
        if (s_.audio_) {
            s_.audio_->playback_flush();
        }
    }
    PlaybackStatus playback_status() override
    {
        PlaybackStatus st;
        if (!s_.audio_) {
            return st;  // no codec: the stream "drains" at once
        }
        const audio::PlaybackStats a = s_.audio_->playback_stats();
        st.active = a.active;
        st.playing = a.playing;
        st.played_ms = a.played_ms;
        st.buffered_ms = a.buffered_ms + a.dma_ms;
        st.underruns = a.underruns;
        st.started_ms = a.started_ms;
        return st;
    }

    void apply_brightness(uint8_t pct) override
    {
        s_.cfg_.settings->set_brightness(pct);
        if (s_.cfg_.run_on_ui) {
            // The panel command must not race the ui task's transfers.
            if (!s_.cfg_.run_on_ui(&EnvImpl::brightness_on_ui, reinterpret_cast<void *>(static_cast<uintptr_t>(pct)))) {
                LOG_W(TAG, "brightness: ui queue full");
            }
        } else if (s_.cfg_.display) {
            (void)s_.cfg_.display->set_brightness(pct);
        }
    }
    void apply_volume(uint8_t pct) override
    {
        s_.cfg_.settings->set_volume(pct);
        if (s_.audio_) {
            s_.audio_->set_volume(pct);
        }
    }
    void apply_mic_gain(uint8_t db) override
    {
        s_.cfg_.settings->set_mic_gain_db(db);
        if (s_.audio_) {
            s_.audio_->set_mic_gain_db(db);
        }
    }
    void apply_input_mode(protocol::InputMode mode) override
    {
        const auto m = static_cast<settings::InputMode>(mode);
        s_.cfg_.settings->set_input_mode(m);
        if (s_.cfg_.input) {
            s_.cfg_.input->set_mode(m);
        }
    }
    void set_wall_clock(int64_t epoch_s, int tz_offset_min) override
    {
        timeval tv = {};
        tv.tv_sec = static_cast<time_t>(epoch_s);
        settimeofday(&tv, nullptr);
        LOG_I(TAG, "clock set: %lld (utc%+d min)", static_cast<long long>(epoch_s), tz_offset_min);
    }
    void link_reconnect() override
    {
        LOG_W(TAG, "keepalive lost: reconnecting");
        if (s_.cfg_.link) {
            s_.cfg_.link->reconnect();
        }
    }
    void link_hold(uint32_t ms) override
    {
        if (s_.cfg_.link) {
            s_.cfg_.link->hold(ms);
        }
    }
    void link_low_latency(bool on) override
    {
        if (s_.cfg_.link) {
            s_.cfg_.link->set_low_latency(on);
        }
    }

private:
    static void brightness_on_ui(void *ctx)
    {
        if (g_display) {
            (void)g_display->set_brightness(static_cast<uint8_t>(reinterpret_cast<uintptr_t>(ctx)));
        }
    }
    friend class Session;
    static display::Display *g_display;
    Session &s_;
};

display::Display *Session::EnvImpl::g_display = nullptr;

// ------------------------------------------------------------------ setup

core::Result<void> Session::start(const Config &cfg)
{
    cfg_ = cfg;
    audio_ = cfg.audio;
    EnvImpl::g_display = cfg.display;
    inbox_storage_ = static_cast<uint8_t *>(core::psram_malloc(kInboxBytes));
    if (!inbox_storage_) {
        return ESP_ERR_NO_MEM;
    }
    inbox_ = xRingbufferCreateStatic(kInboxBytes, RINGBUF_TYPE_NOSPLIT, inbox_storage_, &inbox_struct_);
    if (!inbox_) {
        return ESP_ERR_NO_MEM;
    }
    env_ = new EnvImpl(*this);

    DeviceSettings ds;
    ds.brightness = cfg.settings->brightness();
    ds.volume = cfg.settings->volume();
    ds.mic_gain_db = cfg.settings->mic_gain_db();
    ds.input_mode = static_cast<protocol::InputMode>(cfg.settings->input_mode());
    if (ds.input_mode == protocol::InputMode::Touch && !cfg.info.touch) {
        // In memory only (main runs the input task the same way): hello and
        // the local settings row report the mode the device is really in,
        // and a controller silent at one boot does not rewrite the preference.
        LOG_W(TAG, "input mode touch stored but no touch controller: running as both");
        ds.input_mode = protocol::InputMode::Both;
    }
    core_ = new SessionCore(*env_, cfg.info, ds, battery_);
    core_->start();
    publish_token();

    if (xTaskCreatePinnedToCore(&Session::task_entry, "session", 8192, this, 6, &task_, 0) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    return core::Result<void>::success();
}

// ------------------------------------------------------------------ inbox

bool Session::enqueue(Kind kind, const void *data, std::size_t len)
{
    if (!inbox_) {
        return false;
    }
    void *slot = nullptr;
    if (xRingbufferSendAcquire(inbox_, &slot, sizeof(Header) + len, pdMS_TO_TICKS(20)) != pdTRUE) {
        inbox_drops_++;
        LOG_W(TAG, "inbox full, dropped kind %d (%u bytes)", static_cast<int>(kind), static_cast<unsigned>(len));
        return false;
    }
    auto *h = static_cast<Header *>(slot);
    h->kind = kind;
    h->len = static_cast<uint32_t>(len);
    if (len) {
        std::memcpy(h + 1, data, len);
    }
    xRingbufferSendComplete(inbox_, slot);
    return true;
}

void Session::on_ui_event(const screen_model::UiEvent &ev) { enqueue(kUiEvent, &ev, sizeof(ev)); }
void Session::open_settings() { enqueue(kOpenSettings, nullptr, 0); }
void Session::refresh() { enqueue(kRefresh, nullptr, 0); }
void Session::dump() { enqueue(kDump, nullptr, 0); }
void Session::set_battery(const Battery &b) { enqueue(kBattery, &b, sizeof(b)); }

void Session::on_link_status(const brainlink::Status &s) { enqueue(kStatus, &s, sizeof(s)); }
void Session::on_link_up() { enqueue(kLinkUp, nullptr, 0); }
void Session::on_link_down() { enqueue(kLinkDown, nullptr, 0); }
void Session::on_text(const char *data, std::size_t len) { enqueue(kText, data, len); }
void Session::on_binary(const uint8_t *data, std::size_t len) { enqueue(kBinary, data, len); }
void Session::on_text_too_big(std::size_t len)
{
    const uint32_t v = static_cast<uint32_t>(len);
    enqueue(kTooBig, &v, sizeof(v));
}

void Session::on_link_error(const char *code, const char *msg)
{
    LinkError e = {};
    std::strncpy(e.code, code, sizeof(e.code) - 1);
    std::strncpy(e.msg, msg, sizeof(e.msg) - 1);
    enqueue(kLinkError, &e, sizeof(e));
}

void Session::copy_token(char *out, std::size_t n) const
{
    if (!out || n == 0) {
        return;
    }
    portENTER_CRITICAL(&mux_);
    std::strncpy(out, token_copy_, n - 1);
    portEXIT_CRITICAL(&mux_);
    out[n - 1] = '\0';
}

void Session::publish_token()
{
    const std::string &t = core_->session_token();
    // A token longer than the fixed copy is not kept at all: a truncated one
    // would make the post-wake hello carry a value the brain never issued,
    // and the resume would be refused for no visible reason.
    const bool fits = t.size() <= kSessionTokenMax;
    portENTER_CRITICAL(&mux_);
    if (fits) {
        std::strncpy(token_copy_, t.c_str(), sizeof(token_copy_) - 1);
    } else {
        token_copy_[0] = '\0';
    }
    token_copy_[sizeof(token_copy_) - 1] = '\0';
    portEXIT_CRITICAL(&mux_);
    if (!fits && t != token_warned_) {
        token_warned_ = t;
        LOG_W(TAG, "session token is %u chars, over %u: no resume after a deep sleep", static_cast<unsigned>(t.size()),
              static_cast<unsigned>(kSessionTokenMax));
    }
}

// Capture task: 20 ms frames straight to the link.
void Session::on_frame(const audio::Frame &frame)
{
    if (!mic_active_.load() || !cfg_.link) {
        return;
    }
    protocol::AudioHeader h;
    h.fmt = static_cast<protocol::AudioFmt>(frame.fmt);
    h.stream = mic_stream_.load();
    h.seq = mic_seq_.fetch_add(1);
    if (h.seq == 0) {
        mic_first_ms_.store(now_ms());
    }
    if (frame.preroll) {
        mic_preroll_frames_.fetch_add(1);
    }
    uint8_t hdr[4];
    protocol::pack_audio_header(hdr, h);
    if (cfg_.link->send_audio(hdr, frame.data, frame.len)) {
        mic_frames_++;
    } else {
        mic_drops_++;
    }
}

// ------------------------------------------------------------------- task

void Session::task_entry(void *arg) { static_cast<Session *>(arg)->loop(); }

void Session::loop()
{
    uint32_t last_tick = now_ms();
    for (;;) {
        const uint32_t tick_ms = tick_ms_.load();
        const uint32_t now = now_ms();
        const uint32_t next = last_tick + tick_ms;
        const uint32_t wait = next > now ? next - now : 0;
        std::size_t len = 0;
        void *item = xRingbufferReceive(inbox_, &len, pdMS_TO_TICKS(wait));
        if (item) {
            if (len >= sizeof(Header)) {
                const auto *h = static_cast<const Header *>(item);
                handle(*h, reinterpret_cast<const uint8_t *>(h + 1));
            }
            vRingbufferReturnItem(inbox_, item);
        }
        const uint32_t t = now_ms();
        if (t - last_tick >= tick_ms) {
            last_tick = t;
            core_->tick();
            connected_.store(core_->connected());
        }
    }
}

void Session::handle(const Header &h, const uint8_t *payload)
{
    switch (h.kind) {
    case kText:
        core_->on_text(std::string_view(reinterpret_cast<const char *>(payload), h.len));
        break;
    case kBinary:
        core_->on_audio(payload, h.len);
        break;
    case kTooBig: {
        uint32_t v = 0;
        std::memcpy(&v, payload, sizeof(v));
        core_->on_text_too_big(v);
        break;
    }
    case kStatus: {
        brainlink::Status s;
        std::memcpy(&s, payload, sizeof(s));
        core_->on_link_status(convert(s));
        break;
    }
    case kLinkUp:
        core_->on_link_up();
        break;
    case kLinkDown:
        core_->on_link_down();
        break;
    case kUiEvent: {
        screen_model::UiEvent ev;
        std::memcpy(&ev, payload, sizeof(ev));
        core_->on_ui_event(ev);
        break;
    }
    case kOpenSettings:
        core_->open_settings();
        break;
    case kRefresh:
        core_->refresh();
        break;
    case kBattery: {
        Battery b;
        std::memcpy(&b, payload, sizeof(b));
        battery_ = b;
        core_->on_battery(b);
        break;
    }
    case kLinkError: {
        LinkError e;
        std::memcpy(&e, payload, sizeof(e));
        core_->on_link_error(e.code, e.msg);
        break;
    }
    case kDump: {
        const std::string d = core_->dump();
        std::printf("%s", d.c_str());
        std::printf("mic: active %d stream %u, %lu frames sent, %lu dropped; inbox drops %lu; tick %lu ms\n",
                    mic_active_.load() ? 1 : 0, mic_stream_.load(), static_cast<unsigned long>(mic_frames_),
                    static_cast<unsigned long>(mic_drops_), static_cast<unsigned long>(inbox_drops_),
                    static_cast<unsigned long>(tick_ms_.load()));
        std::printf("mic: first frame at %lu ms, %lu pre-roll frames in this stream\n",
                    static_cast<unsigned long>(mic_first_ms_.load()), static_cast<unsigned long>(mic_preroll_frames_.load()));
        break;
    }
    }
    connected_.store(core_->connected());
    if (h.kind == kText || h.kind == kLinkUp || h.kind == kLinkDown) {
        publish_token();
    }
}

}  // namespace session

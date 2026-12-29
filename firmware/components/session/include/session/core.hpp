#pragma once
// The device half of protocol v1 (docs/PROTOCOL.md), mirroring the brain's
// reference DeviceModel: hello/welcome, screens in and events out, push-to-
// talk and brain captures, paced playback with ev.audio reports, keepalive,
// the clock, the battery, and the device-local screens (boot, provisioning,
// disconnected, settings). Pure logic: everything it needs from the device
// comes through Env, so the host tests can drive it. One task calls it.
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <vector>
#include "protocol/audio_frame.hpp"
#include "protocol/messages.hpp"
#include "screen_model/commands.hpp"
#include "screen_model/navigator.hpp"
#include "screen_model/types.hpp"

namespace session {

// Local screens live above the brain's sid range.
constexpr uint16_t kSidBoot = 0xF000;
constexpr uint16_t kSidProvision = 0xF001;
constexpr uint16_t kSidDisconnected = 0xF002;
constexpr uint16_t kSidSettings = 0xF003;
constexpr uint16_t kSidPairing = 0xF004;
inline bool is_local_sid(uint16_t sid) { return sid >= 0xF000; }

// Longest `welcome.session` token the device keeps for the resume after a
// deep sleep (PROTOCOL.md section 2); a longer one is not kept at all,
// never truncated to a value the brain did not issue.
constexpr std::size_t kSessionTokenMax = 64;

enum class Transport : uint8_t { Ws = 0, Ble = 1 };
enum class WifiState : uint8_t { Off, Joining, Up, Failed };
enum class WsState : uint8_t { Off, Connecting, Up, Backoff, Held };
enum class BleState : uint8_t { Off, Advertising, Connected, Pairing, Up, Stopped };

struct LinkStatus {
    Transport transport = Transport::Ws;
    WifiState wifi = WifiState::Off;
    WsState ws = WsState::Off;
    char ssid[33] = {};
    char ip[16] = {};
    char wifi_detail[24] = {};   // last disconnect reason, human readable
    uint32_t backoff_ms = 0;     // next reconnect delay while in Backoff (ws) or hold left (ble)
    // BLE
    BleState ble = BleState::Off;
    char name[24] = {};          // advertised name
    char peer[18] = {};          // connected central
    uint32_t passkey = 0;        // shown while Pairing
    uint16_t mtu = 0;
    uint8_t bonds = 0;
    bool encrypted = false;
};

struct DeviceInfo {
    std::string dev;             // stable id
    std::string fw;
    std::string model;
    std::string brain_uri;       // for the disconnected screen
    std::string resume_token;    // session token kept across a deep sleep, empty for none
    std::string auth;            // hello.auth shared secret, empty for none
    bool touch = true;
    bool provisioned = true;     // Wi-Fi and brain address are set (always true on BLE)
    Transport transport = Transport::Ws;
};

struct DeviceSettings {
    uint8_t brightness = 80;
    uint8_t volume = 70;
    uint8_t mic_gain_db = 30;
    protocol::InputMode input_mode = protocol::InputMode::Both;
};

struct Battery {
    int8_t pct = -1;
    bool charging = false;
    bool usb = true;
};

struct PlaybackStatus {
    bool active = false;         // between begin and the end of the drain
    bool playing = false;
    uint32_t played_ms = 0;
    uint32_t buffered_ms = 0;
    uint32_t underruns = 0;
    uint32_t started_ms = 0;     // when the codec started playing (device clock), 0 if not yet
};

// What the core needs from the device. All calls arrive on the session task.
class Env {
public:
    virtual ~Env() = default;
    virtual uint32_t now_ms() = 0;
    virtual void send_text(const std::string &json) = 0;
    // Same, but ordered behind the microphone frames already queued (the
    // brain only accepts frames for 100 ms after a PTT stop).
    virtual void send_text_after_audio(const std::string &json) { send_text(json); }
    virtual void ui_post(screen_model::UiCommand cmd) = 0;
    // Microphone frames go from the capture task straight to the link with
    // this stream id and format; the core only opens and closes the tap.
    virtual void capture_start(protocol::AudioFmt fmt, uint8_t stream, bool preroll) = 0;
    virtual void capture_stop() = 0;
    virtual void playback_begin(protocol::AudioFmt fmt, uint32_t preroll_ms) = 0;
    virtual void playback_push(const uint8_t *payload, std::size_t len) = 0;
    virtual void playback_end() = 0;
    virtual void playback_flush() = 0;
    virtual PlaybackStatus playback_status() = 0;
    virtual void apply_brightness(uint8_t pct) = 0;
    virtual void apply_volume(uint8_t pct) = 0;
    virtual void apply_mic_gain(uint8_t db) = 0;
    virtual void apply_input_mode(protocol::InputMode mode) = 0;
    virtual void set_wall_clock(int64_t epoch_s, int tz_offset_min) = 0;
    virtual void link_reconnect() = 0;          // drop the connection, reconnect with backoff
    virtual void link_hold(uint32_t ms) = 0;    // do not reconnect for a while
    virtual void link_low_latency(bool on) = 0; // audio is flowing
};

struct Stats {
    uint32_t rx_msgs = 0;
    uint32_t rx_audio = 0;
    uint32_t rx_audio_dropped = 0;
    uint32_t tx_msgs = 0;
    uint32_t errors_sent = 0;
    uint32_t stale = 0;          // updates for a non-current sid/pid
    uint32_t unknown = 0;        // unknown message types
    uint32_t bad = 0;            // malformed messages
    uint32_t pings_sent = 0;
    uint32_t keepalive_drops = 0;
    uint32_t hellos = 0;
    uint32_t welcomes = 0;
    uint32_t resumes = 0;
};

// Timestamps of the last voice turn (device clock, ms), for latency measurement.
struct Trace {
    uint32_t ptt_start_ms = 0;
    uint32_t ptt_stop_ms = 0;
    uint32_t play_cmd_ms = 0;    // audio.play received
    uint32_t first_rx_ms = 0;    // first audio frame of that stream received
    uint32_t play_start_ms = 0;  // codec started playing it
    uint32_t end_cmd_ms = 0;     // audio.end received
    uint32_t done_ms = 0;        // ev.audio done sent
    uint32_t stopped_ms = 0;     // ev.audio stopped sent
};

class SessionCore {
public:
    SessionCore(Env &env, DeviceInfo info, DeviceSettings settings, Battery battery);

    void start();                                   // shows the boot (or provisioning) screen

    // Link
    void on_link_status(const LinkStatus &s);
    void on_link_up();                              // transport connected: hello goes out
    void on_link_down();
    void on_text(std::string_view json);            // one complete text message
    void on_text_too_big(std::size_t len);          // the transport refused one
    void on_link_error(const char *code, const char *msg);  // the transport rejected a damaged message
    void on_audio(const uint8_t *data, std::size_t len);

    // Device
    void on_ui_event(const screen_model::UiEvent &ev);
    void on_battery(const Battery &b);
    void tick();                                    // about every 50 ms
    void open_settings();
    void refresh();                                 // re-post whatever should be on screen

    // Inspection
    bool link_up() const { return link_up_; }
    bool connected() const { return welcomed_; }
    const std::string &session_token() const { return token_; }
    uint16_t brain_sid() const { return brain_sid_; }
    uint16_t popup_pid() const { return pid_; }
    bool local_screen() const { return local_ != Local::None; }
    uint32_t keepalive_ms() const { return keepalive_ms_; }
    bool low_latency() const { return low_latency_; }
    const DeviceSettings &settings() const { return settings_; }
    const Stats &stats() const { return stats_; }
    const Trace &trace() const { return trace_; }
    std::string dump() const;

private:
    enum class Local : uint8_t { None, Boot, Provision, Disconnected, Settings, Pairing };
    enum class CaptureSource : uint8_t { None, Ptt, Brain };

    void send(const std::string &json);
    void send_after_audio(const std::string &json);
    void send_error(const char *code, const std::string &msg, const char *ref);
    void send_hello();
    void handle(protocol::Incoming &msg);
    void handle_screen_command(screen_model::UiCommand &cmd);
    void show_local(Local which);
    screen_model::Screen local_screen_for(Local which) const;
    void update_disconnected_text();
    void enter_settings();
    void leave_settings();
    void enter_pairing();
    void leave_pairing();
    screen_model::UiCommand link_set() const;
    void settings_select(int idx);
    void ptt_start();
    void ptt_stop();
    void stop_capture();
    void report_audio(const char *state, const PlaybackStatus &st);
    void finish_playback();
    void tick_keepalive(uint32_t now);
    void tick_audio(uint32_t now);
    void tick_clock(uint32_t now);
    void tick_battery(uint32_t now);   // ev.battery gate; also drains a reading the once-a-minute limit held back
    void touch_activity();
    void update_low_latency();
    void set_clock(int64_t epoch_s, int tz_offset_min);
    screen_model::LinkState link_state_for_ui() const;

    Env &env_;
    DeviceInfo info_;
    DeviceSettings settings_;
    Battery battery_;
    Battery battery_reported_;
    bool battery_ever_reported_ = false;
    uint32_t battery_report_ms_ = 0;

    LinkStatus link_;
    bool link_up_ = false;
    bool welcomed_ = false;
    std::string token_;
    std::string bye_note_;
    uint32_t keepalive_ms_ = 10000;
    protocol::AudioFmt mic_fmt_ = protocol::AudioFmt::Pcm16;
    uint32_t last_rx_ms_ = 0;
    uint32_t last_sent_ms_ = 0;
    uint32_t last_activity_ms_ = 0;   // brain traffic, input or audio; drives Wi-Fi power save
    bool low_latency_ = false;

    bool wall_valid_ = false;
    int64_t wall_base_s_ = 0;
    uint32_t wall_base_ms_ = 0;
    int tz_min_ = 0;
    int last_minute_ = -1;

    Local local_ = Local::None;
    Local behind_settings_ = Local::None;
    Local behind_pairing_ = Local::None;
    std::optional<screen_model::Screen> brain_screen_;   // the brain's screen as last declared + updates
    uint16_t brain_sid_ = 0;
    std::vector<std::string> ids_;                       // list item ids of the brain screen
    uint16_t pid_ = 0;                                   // current brain popup, 0 none

    struct Capture {
        CaptureSource source = CaptureSource::None;
        uint8_t stream = 0;
    } capture_;
    uint8_t next_ptt_stream_ = 1;

    struct Playback {
        bool active = false;
        uint8_t stream = 0;
        protocol::AudioFmt fmt = protocol::AudioFmt::Pcm16;
        bool ended = false;
        uint32_t last_report_ms = 0;
        uint32_t underruns = 0;
        uint32_t frames = 0;
    } play_;

    Stats stats_;
    Trace trace_;
};

}  // namespace session

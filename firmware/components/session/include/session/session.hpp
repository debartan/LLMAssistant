#pragma once
// The session task: owns a SessionCore and feeds it from one inbox ring
// (link events and messages from the link tasks, input events from the ui
// task, battery readings from the power task, console requests) so the core
// runs on exactly one task. Implements the core's Env on top of the device
// (audio, display, settings, link) and is the microphone sink: captured
// frames go straight to the link from the capture task with the stream id
// the core chose.
#include <atomic>
#include <cstddef>
#include <cstdint>
#include "audio/audio.hpp"
#include "board/board.hpp"
#include "core/result.hpp"
#include "display/display.hpp"
#include "freertos/FreeRTOS.h"
#include "freertos/ringbuf.h"
#include "freertos/task.h"
#include "input/input.hpp"
#include "link/link.hpp"
#include "screen_model/navigator.hpp"
#include "session/core.hpp"
#include "settings/settings.hpp"

namespace session {

class Session : public brainlink::Sink, public audio::FrameSink20ms {
public:
    using RunOnUi = bool (*)(void (*fn)(void *ctx), void *ctx);
    using UiPost = bool (*)(screen_model::UiCommand cmd);
    using Attention = void (*)(void *ctx);

    struct Config {
        board::Board *board = nullptr;
        display::Display *display = nullptr;
        settings::Settings *settings = nullptr;
        audio::Audio *audio = nullptr;        // may come later through set_audio
        input::Input *input = nullptr;
        brainlink::Link *link = nullptr;      // null when unprovisioned
        RunOnUi run_on_ui = nullptr;          // display commands go through the ui task
        UiPost ui_post = nullptr;             // screen commands to the ui task
        Attention attention = nullptr;        // the brain put something new on the screen (power manager wake)
        void *attention_ctx = nullptr;
        DeviceInfo info;
    };

    core::Result<void> start(const Config &cfg);
    void set_audio(audio::Audio *audio) { audio_ = audio; }

    // From the ui task.
    void on_ui_event(const screen_model::UiEvent &ev);
    // From anywhere (console, power manager).
    void open_settings();
    void refresh();
    void dump();
    void set_battery(const Battery &b);
    void set_tick_ms(uint32_t ms) { tick_ms_.store(ms < 10 ? 10 : ms); }
    bool connected() const { return connected_.load(); }
    // The current session token (for the resume after a deep sleep); any task.
    void copy_token(char *out, std::size_t n) const;

    // brainlink::Sink, on the link's tasks.
    void on_link_status(const brainlink::Status &s) override;
    void on_link_up() override;
    void on_link_down() override;
    void on_text(const char *data, std::size_t len) override;
    void on_binary(const uint8_t *data, std::size_t len) override;
    void on_text_too_big(std::size_t len) override;
    void on_link_error(const char *code, const char *msg) override;

    // audio::FrameSink20ms, on the capture task.
    void on_frame(const audio::Frame &frame) override;

private:
    enum Kind : uint8_t {
        kText,
        kBinary,
        kTooBig,
        kStatus,
        kLinkUp,
        kLinkDown,
        kUiEvent,
        kOpenSettings,
        kRefresh,
        kDump,
        kBattery,
        kLinkError
    };
    struct LinkError {
        char code[16];
        char msg[48];
    };
    struct Header {
        uint8_t kind;
        uint8_t pad[3];
        uint32_t len;
    };
    class EnvImpl;
    friend class EnvImpl;

    static void task_entry(void *arg);
    void loop();
    void handle(const Header &h, const uint8_t *payload);
    bool enqueue(Kind kind, const void *data, std::size_t len);
    void publish_token();

    Config cfg_;
    audio::Audio *audio_ = nullptr;
    EnvImpl *env_ = nullptr;
    SessionCore *core_ = nullptr;
    RingbufHandle_t inbox_ = nullptr;
    StaticRingbuffer_t inbox_struct_{};
    uint8_t *inbox_storage_ = nullptr;
    TaskHandle_t task_ = nullptr;
    std::atomic<bool> connected_{false};
    std::atomic<uint32_t> tick_ms_{50};
    uint32_t inbox_drops_ = 0;

    // Microphone tap, written by the session task, read by the capture task.
    std::atomic<bool> mic_active_{false};
    std::atomic<uint8_t> mic_stream_{0};
    std::atomic<uint16_t> mic_seq_{0};
    std::atomic<uint32_t> mic_first_ms_{0};        // first frame of the current stream handed to the link
    std::atomic<uint32_t> mic_preroll_frames_{0}; // frames of it that came from the pre-roll ring
    uint32_t mic_frames_ = 0;
    uint32_t mic_drops_ = 0;

    Battery battery_;
    char token_copy_[kSessionTokenMax + 1] = {};   // empty when the brain's token is longer (never truncated)
    std::string token_warned_;                     // the over-long token already logged (session task only)
    mutable portMUX_TYPE mux_ = portMUX_INITIALIZER_UNLOCKED;
};

}  // namespace session

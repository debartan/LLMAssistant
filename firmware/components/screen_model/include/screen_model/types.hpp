#pragma once
// The screen the device currently shows, as plain data. The brain declares
// it (docs/PROTOCOL.md section 3); the device adds the local state that
// navigation needs (cursor, scroll, popup focus, timers). IDF-free.
#include <cstdint>
#include <optional>
#include <string>
#include <variant>
#include <vector>
#include "core/psram.hpp"

namespace screen_model {

constexpr std::size_t kMaxListItems = 64;
constexpr std::size_t kMaxLabelBytes = 48;
constexpr std::size_t kMaxTitleBytes = 32;
constexpr std::size_t kMaxTextBytes = 16 * 1024;
constexpr std::size_t kMaxPopupTextBytes = 512;
constexpr std::size_t kMaxRecLines = 6;
constexpr std::size_t kMaxLineBytes = 200;

enum class LinkState : uint8_t { Off, Connecting, Connected, Error };
enum class LinkKind : uint8_t { Wifi, Ble };   // which glyph the status bar shows
enum class PttMode : uint8_t { Off, Hold, Toggle };

struct StatusBar {
    std::string text;          // app name, short
    bool busy = false;
    LinkState link = LinkState::Off;
    LinkKind link_kind = LinkKind::Wifi;
    int8_t battery_pct = -1;   // -1 unknown
    bool charging = false;
    bool usb = false;
    bool clock_valid = false;
    uint8_t hour = 0;
    uint8_t minute = 0;
};

struct ListItem {
    std::string id;
    std::string label;
    std::string value;         // trailing text, right aligned, may be empty
};

struct ListMenu {
    std::vector<ListItem> items;
    int16_t selected = 0;
    int16_t first_visible = 0;  // device-local scroll, in rows
};

struct TextPage {
    std::string footer;
    core::PsramString body;
    bool follow = true;         // stick to the tail while text streams in
    bool user_scrolled = false; // the user scrolled up; follow resumes on text.body
    int32_t scroll_px = 0;      // device-local, clamped by the renderer
    int32_t content_h = 0;      // last wrapped height, written by the renderer
    int32_t view_h = 0;         // last viewport height, written by the renderer
};

struct Meter {
    enum Mode : uint8_t { Progress, Level };
    std::string label;
    std::string text;
    uint8_t value = 0;          // 0..100
    Mode mode = Progress;
};

struct Recording {
    enum State : uint8_t { Active, Paused, Processing, Done };
    State state = Active;
    std::string hint;
    std::vector<std::string> lines;   // most recent last, at most kMaxRecLines
    uint32_t elapsed_base_ms = 0;     // elapsed as told by the brain
    uint32_t base_set_at_ms = 0;      // device clock when it was told
    bool timer_running = true;
};

struct Popup {
    enum Kind : uint8_t { Toast, Message, Confirm };
    uint16_t pid = 0;
    Kind kind = Toast;
    std::string text;
    std::string ok;             // button labels (Confirm); Message uses ok only
    std::string cancel;
    uint32_t timeout_ms = 0;    // 0 = none
    uint32_t shown_at_ms = 0;
    uint8_t focus = 0;          // 0 = ok, 1 = cancel
};

using Body = std::variant<ListMenu, TextPage, Meter, Recording>;

enum class BodyKind : uint8_t { List = 0, Text = 1, Meter = 2, Recording = 3 };

struct Screen {
    uint16_t sid = 0;
    std::string title;
    Body body;
    PttMode ptt = PttMode::Off;
    bool forward_up_down = false;    // the brain listed up/down in `keys`
    std::optional<Popup> popup;
    StatusBar status;
    // device-local
    bool ptt_active = false;
    bool ptt_hold = false;           // a hold-mode press is physically down: its Release must emit
                                     // PttStop even if the screen changed meanwhile (apply(Show) keeps it)
    uint8_t level = 0;               // microphone level 0..100
    bool local = false;              // a device-local screen (settings, boot, ...)

    BodyKind kind() const { return static_cast<BodyKind>(body.index()); }
    ListMenu *list() { return std::get_if<ListMenu>(&body); }
    const ListMenu *list() const { return std::get_if<ListMenu>(&body); }
    TextPage *text() { return std::get_if<TextPage>(&body); }
    const TextPage *text() const { return std::get_if<TextPage>(&body); }
    Meter *meter() { return std::get_if<Meter>(&body); }
    const Meter *meter() const { return std::get_if<Meter>(&body); }
    Recording *recording() { return std::get_if<Recording>(&body); }
    const Recording *recording() const { return std::get_if<Recording>(&body); }
};

// Clip a UTF-8 string to at most `max_bytes` bytes without cutting a
// multi-byte sequence.
void clip_utf8(std::string &s, std::size_t max_bytes);

}  // namespace screen_model

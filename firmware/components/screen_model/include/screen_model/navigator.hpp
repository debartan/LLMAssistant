#pragma once
// Turns raw input into local navigation or events for the brain, following
// the consumption rules of docs/PROTOCOL.md sections 3 and 4. Pure: no
// tasks, no hardware, no rendering.
#include <cstdint>
#include <optional>
#include "screen_model/layout.hpp"
#include "screen_model/types.hpp"

namespace screen_model {

// Mirror of input::Kind so this component stays IDF-free.
enum class InputKind : uint8_t {
    Up,
    Down,
    Select,        // button hold began
    Release,       // the held button or finger was let go
    Back,
    OpenSettings,
    Tap,
    LongTouch,
    SwipeUp,
    SwipeDown,
    SwipeLeft,
    SwipeRight,
};

enum class Key : uint8_t { Up, Down, Select, Back, Long };
const char *key_name(Key k);

struct UiEvent {
    enum Kind : uint8_t { Select, KeyPress, Tap, PopupChoice, PttStart, PttStop, OpenSettings };
    enum Choice : uint8_t { Ok = 0, Cancel = 1, Timeout = 2, BackOut = 3 };
    Kind kind = KeyPress;
    uint16_t sid = 0;
    uint16_t pid = 0;
    int16_t idx = -1;      // Select: list index
    int16_t x = 0, y = 0;  // Tap
    Key key = Key::Select; // KeyPress
    Choice choice = Ok;    // PopupChoice
};
const char *event_name(const UiEvent &ev);

struct NavResult {
    bool changed = false;            // the model changed; redraw
    std::optional<UiEvent> event;    // something to tell the brain (or the session)
};

class Navigator {
public:
    NavResult handle(Screen &s, const Layout &L, InputKind k, int16_t x, int16_t y, uint32_t now_ms) const;
    // Time-driven changes: toast timeouts. Call about every 20 ms.
    NavResult tick(Screen &s, uint32_t now_ms) const;

    // Row under a point, or -1. Rows are laid out by Layout; the renderer
    // uses the same numbers once its scroll animation has settled.
    static int list_row_at(const Screen &s, const Layout &L, int16_t x, int16_t y);
    // 0 = ok button, 1 = cancel button, -1 = elsewhere.
    static int popup_button_at(const Screen &s, const Layout &L, int16_t x, int16_t y);

    // Scrolls a list so the selection is on screen and no empty rows trail
    // the end. The ui task calls it after every brain command (screen.show
    // with `sel`, list.sel, list.items) since apply() has no layout; local
    // moves go through it too. Returns true if first_visible changed.
    static bool keep_selection_visible(Screen &s, const Layout &L);

private:
    NavResult handle_popup(Screen &s, const Layout &L, InputKind k, int16_t x, int16_t y) const;
    NavResult move(Screen &s, const Layout &L, int delta) const;
};

}  // namespace screen_model

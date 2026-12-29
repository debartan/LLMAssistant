#pragma once
// Everything that can change the screen model, as a variant: the brain's
// screen messages plus the device's own updates (level, clock, link,
// battery). Applied on the ui task only.
#include <cstdint>
#include <optional>
#include <string>
#include <variant>
#include <vector>
#include "screen_model/types.hpp"

namespace screen_model {

struct Show {
    Screen screen;              // sid, title, body, ptt, forward_up_down, popup (optional)
};
struct TextAppend { uint16_t sid; std::string text; };
struct TextBody { uint16_t sid; std::string body; };
struct TextTitle { uint16_t sid; std::string title; };
struct TextFooter { uint16_t sid; std::string footer; };
struct ListItems { uint16_t sid; std::vector<ListItem> items; std::optional<int16_t> sel; };
struct ListItemSet { uint16_t sid; int16_t idx; std::optional<std::string> label; std::optional<std::string> value; };
struct ListSel { uint16_t sid; int16_t idx; };
struct MeterSet { uint16_t sid; std::optional<uint8_t> value; std::optional<std::string> label; std::optional<std::string> text; };
struct RecLine { uint16_t sid; std::string text; bool replace = false; };
struct RecLines { uint16_t sid; std::vector<std::string> lines; };
struct RecState { uint16_t sid; Recording::State state; std::optional<std::string> hint; };
struct PopupShow { Popup popup; };
struct PopupHide { uint16_t pid; };
struct StatusSet { std::optional<std::string> text; std::optional<bool> busy; };
struct LocalLevel { uint8_t level; };
struct ClockSet { bool valid; uint8_t hour; uint8_t minute; };
struct LinkSet { LinkState state; LinkKind kind = LinkKind::Wifi; };
struct BatterySet { int8_t pct; bool charging; bool usb; };
struct PttActive { bool active; };

using UiCommand = std::variant<Show, TextAppend, TextBody, TextTitle, TextFooter, ListItems, ListItemSet, ListSel,
                               MeterSet, RecLine, RecLines, RecState, PopupShow, PopupHide, StatusSet,
                               LocalLevel, ClockSet, LinkSet, BatterySet, PttActive>;

enum class Applied : uint8_t { Changed, Ignored, NewScreen };

// Applies a command to the model. Commands for a non-current sid/pid are
// ignored (PROTOCOL.md section 3). `now_ms` stamps popups and timers.
Applied apply(Screen &screen, const UiCommand &cmd, uint32_t now_ms);

// Human readable name for logs.
const char *command_name(const UiCommand &cmd);

}  // namespace screen_model

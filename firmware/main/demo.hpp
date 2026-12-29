#pragma once
// Milestone 0.5 stand-in for the brain: a handful of local screens so the
// renderer, navigator and input can be exercised on the hardware before the
// link exists. Everything here goes away once the session drives the screen.
#include <cstdint>
#include "core/event_queue.hpp"
#include "input/input.hpp"
#include "screen_model/navigator.hpp"

namespace demo {

constexpr int kCount = 10;   // 0 launcher .. 9 about

void init(core::EventQueue<input::Event> *input);
// Posts the Show for demo n (any task). Returns false for a bad index.
bool show(int n);
int current();
void on_event(const screen_model::UiEvent &ev);   // ui task
void on_tick(uint32_t now_ms);                     // ui task
// A real microphone level arrived (any task): the fake meter pauses.
void note_real_level();
// Scripted workload for `seconds` on the calling task, then a report.
void stress(int seconds);

}  // namespace demo

// The core component is header-only; this file exists so the component has
// an object to link and the headers get compiled at least once.
#include "core/result.hpp"
#include "core/psram.hpp"
#include "core/event_queue.hpp"
#include "core/handle.hpp"

namespace core {
const char *err_name(esp_err_t e) { return esp_err_to_name(e); }
}  // namespace core

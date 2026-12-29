#pragma once
// Error handling without exceptions: a value or an esp_err_t.
#include <optional>
#include <utility>
#include "esp_err.h"

namespace core {

const char *err_name(esp_err_t e);

template <typename T>
class [[nodiscard]] Result {
public:
    Result(T value) : value_(std::move(value)), err_(ESP_OK) {}         // NOLINT: implicit on purpose
    Result(esp_err_t err) : err_(err == ESP_OK ? ESP_FAIL : err) {}       // NOLINT: implicit on purpose

    bool ok() const { return err_ == ESP_OK; }
    esp_err_t error() const { return err_; }
    T &value() { return *value_; }
    const T &value() const { return *value_; }
    T value_or(T fallback) const { return ok() ? *value_ : fallback; }

private:
    std::optional<T> value_;
    esp_err_t err_;
};

template <>
class [[nodiscard]] Result<void> {
public:
    Result() : err_(ESP_OK) {}
    Result(esp_err_t err) : err_(err) {}  // NOLINT: implicit on purpose

    static Result success() { return Result(); }
    bool ok() const { return err_ == ESP_OK; }
    esp_err_t error() const { return err_; }

private:
    esp_err_t err_;
};

}  // namespace core

// Return the error of an esp_err_t-returning call from a Result-returning function.
#define CORE_CHECK(call)                         \
    do {                                         \
        esp_err_t core_err_ = (call);            \
        if (core_err_ != ESP_OK) {               \
            return core_err_;                    \
        }                                        \
    } while (0)

// Return the error of a Result-returning call from a Result-returning function.
#define CORE_TRY(call)                           \
    do {                                         \
        auto core_res_ = (call);                 \
        if (!core_res_.ok()) {                   \
            return core_res_.error();            \
        }                                        \
    } while (0)

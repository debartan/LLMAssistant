#pragma once
// Thin wrappers so IDF-free code can log the same way on the host later.
#ifdef ESP_PLATFORM
#include "esp_log.h"
#define LOG_E(tag, ...) ESP_LOGE(tag, __VA_ARGS__)
#define LOG_W(tag, ...) ESP_LOGW(tag, __VA_ARGS__)
#define LOG_I(tag, ...) ESP_LOGI(tag, __VA_ARGS__)
#define LOG_D(tag, ...) ESP_LOGD(tag, __VA_ARGS__)
#else
#include <cstdio>
#define LOG_E(tag, ...) (std::fprintf(stderr, "E %s: ", tag), std::fprintf(stderr, __VA_ARGS__), std::fprintf(stderr, "\n"))
#define LOG_W(tag, ...) (std::fprintf(stderr, "W %s: ", tag), std::fprintf(stderr, __VA_ARGS__), std::fprintf(stderr, "\n"))
#define LOG_I(tag, ...) (std::fprintf(stderr, "I %s: ", tag), std::fprintf(stderr, __VA_ARGS__), std::fprintf(stderr, "\n"))
#define LOG_D(tag, ...) ((void)0)
#endif

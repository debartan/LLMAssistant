#pragma once
// Allocator that prefers PSRAM, for anything that can grow (text bodies,
// JSON scratch, rings). Falls back to the default heap when PSRAM is absent.
// On the host build there is no PSRAM: the aliases become plain std types.
#include <cstdlib>
#include <new>
#include <string>
#include <vector>

#ifdef ESP_PLATFORM
#include "esp_heap_caps.h"

namespace core {

template <typename T>
struct PsramAllocator {
    using value_type = T;

    PsramAllocator() = default;
    template <typename U>
    PsramAllocator(const PsramAllocator<U> &) noexcept {}

    T *allocate(std::size_t n)
    {
        void *p = heap_caps_malloc(n * sizeof(T), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!p) {
            p = heap_caps_malloc(n * sizeof(T), MALLOC_CAP_8BIT);
        }
        if (!p) {
            std::abort();
        }
        return static_cast<T *>(p);
    }
    void deallocate(T *p, std::size_t) noexcept { heap_caps_free(p); }

    template <typename U>
    bool operator==(const PsramAllocator<U> &) const noexcept { return true; }
    template <typename U>
    bool operator!=(const PsramAllocator<U> &) const noexcept { return false; }
};

using PsramString = std::basic_string<char, std::char_traits<char>, PsramAllocator<char>>;
template <typename T>
using PsramVector = std::vector<T, PsramAllocator<T>>;

inline void *psram_malloc(std::size_t bytes)
{
    void *p = heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    return p ? p : heap_caps_malloc(bytes, MALLOC_CAP_8BIT);
}

inline void psram_free(void *p) { heap_caps_free(p); }

inline void *dma_malloc(std::size_t bytes, std::size_t align = 64)
{
    return heap_caps_aligned_alloc(align, bytes, MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
}

}  // namespace core

#else  // host build

namespace core {

template <typename T>
using PsramAllocator = std::allocator<T>;
using PsramString = std::string;
template <typename T>
using PsramVector = std::vector<T>;

inline void *psram_malloc(std::size_t bytes) { return std::malloc(bytes); }
inline void psram_free(void *p) { std::free(p); }

}  // namespace core

#endif

#pragma once
// RAII wrapper for C handles with a free function.
#include <utility>

namespace core {

template <typename T, void (*Free)(T)>
class UniqueHandle {
public:
    UniqueHandle() = default;
    explicit UniqueHandle(T h) : h_(h) {}
    ~UniqueHandle() { reset(); }
    UniqueHandle(UniqueHandle &&o) noexcept : h_(std::exchange(o.h_, T{})) {}
    UniqueHandle &operator=(UniqueHandle &&o) noexcept
    {
        if (this != &o) {
            reset();
            h_ = std::exchange(o.h_, T{});
        }
        return *this;
    }
    UniqueHandle(const UniqueHandle &) = delete;
    UniqueHandle &operator=(const UniqueHandle &) = delete;

    T get() const { return h_; }
    T *out() { return &h_; }
    explicit operator bool() const { return h_ != T{}; }
    void reset()
    {
        if (h_ != T{}) {
            Free(h_);
            h_ = T{};
        }
    }

private:
    T h_{};
};

}  // namespace core

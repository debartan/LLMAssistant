#pragma once
// A typed FreeRTOS queue for small trivially copyable events.
#include <type_traits>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"

namespace core {

template <typename T>
class EventQueue {
    static_assert(std::is_trivially_copyable_v<T>, "queue items are copied as bytes");

public:
    explicit EventQueue(std::size_t capacity) : q_(xQueueCreate(capacity, sizeof(T))) {}
    ~EventQueue()
    {
        if (q_) {
            vQueueDelete(q_);
        }
    }
    EventQueue(const EventQueue &) = delete;
    EventQueue &operator=(const EventQueue &) = delete;

    bool valid() const { return q_ != nullptr; }
    bool push(const T &item, TickType_t wait = 0) { return xQueueSend(q_, &item, wait) == pdTRUE; }
    bool push_from_isr(const T &item, BaseType_t *higher_prio_woken)
    {
        return xQueueSendFromISR(q_, &item, higher_prio_woken) == pdTRUE;
    }
    bool pop(T &out, TickType_t wait) { return xQueueReceive(q_, &out, wait) == pdTRUE; }
    std::size_t pending() const { return uxQueueMessagesWaiting(q_); }
    std::size_t capacity() const { return uxQueueMessagesWaiting(q_) + uxQueueSpacesAvailable(q_); }
    // For queue sets (xQueueAddToSet); do not use it to bypass the typed API.
    QueueHandle_t handle() const { return q_; }

private:
    QueueHandle_t q_;
};

}  // namespace core

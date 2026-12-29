#include "link/tx_queue.hpp"

#include <cstring>
#include "core/log.hpp"
#include "core/psram.hpp"

namespace brainlink {

namespace {
const char *TAG = "link";
}

core::Result<void> TxQueue::init()
{
    ctl_ring_storage_ = static_cast<uint8_t *>(core::psram_malloc(kCtlRingBytes));
    audio_ring_storage_ = static_cast<uint8_t *>(core::psram_malloc(kAudioRingBytes));
    if (!ctl_ring_storage_ || !audio_ring_storage_) {
        return ESP_ERR_NO_MEM;
    }
    ctl_ring_ = xRingbufferCreateStatic(kCtlRingBytes, RINGBUF_TYPE_NOSPLIT, ctl_ring_storage_, &ctl_ring_struct_);
    audio_ring_ =
        xRingbufferCreateStatic(kAudioRingBytes, RINGBUF_TYPE_NOSPLIT, audio_ring_storage_, &audio_ring_struct_);
    if (!ctl_ring_ || !audio_ring_) {
        return ESP_ERR_NO_MEM;
    }
    return core::Result<void>::success();
}

bool TxQueue::push(Kind kind, bool via_audio_ring, const uint8_t *a, std::size_t alen, const uint8_t *b,
                   std::size_t blen)
{
    if (!ctl_ring_ || !audio_ring_) {
        return false;
    }
    const std::size_t total = 1 + alen + blen;
    RingbufHandle_t ring = via_audio_ring ? audio_ring_ : ctl_ring_;
    void *slot = nullptr;
    if (xRingbufferSendAcquire(ring, &slot, total, 0) != pdTRUE) {
        if (kind == kText && via_audio_ring) {
            return push(kind, false, a, alen, b, blen);
        }
        drops_.fetch_add(1);
        if (!via_audio_ring) {
            LOG_W(TAG, "control ring full, message dropped");
        }
        return false;
    }
    auto *p = static_cast<uint8_t *>(slot);
    p[0] = kind;
    if (alen) {
        std::memcpy(p + 1, a, alen);
    }
    if (blen) {
        std::memcpy(p + 1 + alen, b, blen);
    }
    xRingbufferSendComplete(ring, slot);
    if (via_audio_ring) {
        const uint32_t used = audio_queued_.fetch_add(static_cast<uint32_t>(total + kItemOverhead)) +
                              static_cast<uint32_t>(total + kItemOverhead);
        uint32_t high = ring_high_.load();
        while (used > high && !ring_high_.compare_exchange_weak(high, used)) {
        }
    }
    if (consumer_) {
        xTaskNotifyGive(consumer_);
    }
    return true;
}

bool TxQueue::pop(Item &out)
{
    std::size_t len = 0;
    out.from_audio_ring = false;
    auto *item = static_cast<uint8_t *>(xRingbufferReceive(ctl_ring_, &len, 0));
    if (!item) {
        out.from_audio_ring = true;
        item = static_cast<uint8_t *>(xRingbufferReceive(audio_ring_, &len, 0));
    }
    if (!item) {
        return false;
    }
    out.raw = item;
    out.raw_len = len;
    out.kind = len >= 1 && item[0] == kBinary ? kBinary : kText;
    out.data = item + 1;
    out.len = len >= 1 ? len - 1 : 0;
    return true;
}

void TxQueue::release(const Item &it)
{
    vRingbufferReturnItem(it.from_audio_ring ? audio_ring_ : ctl_ring_, it.raw);
    if (it.from_audio_ring) {
        audio_queued_.fetch_sub(static_cast<uint32_t>(it.raw_len + kItemOverhead));
    }
}

void TxQueue::wait(uint32_t ms) { ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(ms)); }

}  // namespace brainlink

#pragma once
// Microphone capture and speaker playback through the ES8311 codec.
//
// One full-duplex esp_codec_dev device at 16 kHz / 16-bit / mono. A capture
// task reads 20 ms frames, keeps the last 300 ms in a pre-roll ring, computes
// the level, and hands frames to a sink (the link in milestone 2, the
// loopback here). A playback task drains a 4 s PSRAM ring into the codec;
// playback starts once 100 ms are buffered (or 150 ms after the first push)
// and counts an underrun when, after the first frame of the stream, both the
// ring and the 80 ms I2S DMA queue have run dry. The amplifier (GPIO46) is
// ours, not the driver's: it stays on for 30 s after playback so turns do
// not pop.
//
// Locking: state_mutex_ serialises suspend()/resume() with the stream starts
// (playback_begin, capture_start), which reopen a parked codec themselves;
// push_mutex_ covers the playback ring (push, reset, the task's receive) and
// the amplifier switch. Order: state_mutex_ then push_mutex_. The capture and
// playback loops never take state_mutex_.
#include <atomic>
#include <cstddef>
#include <cstdint>
#include "audio/adpcm.hpp"
#include "board/board.hpp"
#include "core/result.hpp"
#include "esp_codec_dev.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"

namespace audio {

constexpr uint32_t kSampleRate = 16000;
constexpr std::size_t kFrameSamples = 320;              // 20 ms
constexpr std::size_t kFrameBytes = kFrameSamples * 2;  // pcm16
constexpr std::size_t kAdpcmFrameBytes = adpcm::encoded_size(kFrameSamples);  // 164
constexpr std::size_t kPrerollFrames = 15;              // 300 ms
constexpr std::size_t kPlaybackRingBytes = kFrameBytes * 200;  // 4 s; lets the brain run further ahead over a link that stalls
constexpr std::size_t kMaxPushBytes = 1600;             // largest audio payload (50 ms pcm16)

enum class Format : uint8_t { Pcm16 = 0x01, Adpcm = 0x02 };

// One captured 20 ms frame in the capture format. Handed to the sink on the
// capture task; the sink copies what it keeps, the slot is reused afterwards.
struct Frame {
    Format fmt;
    uint16_t len;        // payload bytes (640 pcm16, 164 adpcm)
    uint8_t level;       // 0..100 RMS of this frame
    bool preroll;        // taken from the pre-roll ring (recorded before capture_start)
    uint8_t data[kFrameBytes];
};

class FrameSink20ms {
public:
    virtual ~FrameSink20ms() = default;
    virtual void on_frame(const Frame &frame) = 0;
};

struct CaptureStats {
    uint32_t frames = 0;        // frames read from the codec
    uint32_t forwarded = 0;     // frames handed to the sink
    uint32_t preroll = 0;       // pre-roll frames flushed to the sink
    uint32_t read_errors = 0;
};

struct PlaybackStats {
    bool active = false;        // between playback_begin and the drain after playback_end
    bool playing = false;       // the task is writing to the codec
    uint32_t buffered_ms = 0;   // in the ring
    uint32_t dma_ms = 0;        // written to the codec, not yet out of the I2S DMA
    uint32_t played_ms = 0;     // since playback_begin
    uint32_t pushed_ms = 0;
    uint32_t underruns = 0;
    uint32_t write_errors = 0;  // codec refused a frame (closed by a suspend, or a driver fault)
    uint32_t dropped_bytes = 0; // pushes that found the ring full
    uint32_t streams = 0;       // playback_begin calls
    uint32_t started_ms = 0;    // esp_timer ms when the codec started playing this stream (0: not yet)
    bool pa_on = false;
};

class Audio {
public:
    core::Result<void> init(board::Board &board, uint8_t volume_pct, uint8_t mic_gain_db);
    bool ready() const { return codec_ != nullptr; }

    // Capture (any task). Frames go to the sink on the capture task.
    void set_capture_sink(FrameSink20ms *sink) { sink_ = sink; }
    void set_capture_format(Format fmt) { cap_fmt_ = fmt; }
    void capture_start(bool preroll);
    void capture_stop();
    bool capturing() const { return capturing_.load(); }
    // Level 0..100 of the latest frame; the callback runs on the capture task
    // every 100 ms while capturing, looping back, or `level_always`.
    uint8_t level() const { return level_.load(); }
    void set_level_callback(void (*cb)(uint8_t level, void *ctx), void *ctx);
    void set_level_always(bool on) { level_always_ = on; }

    // Playback (push from any one task at a time).
    void playback_begin(Format fmt, uint32_t start_ms = 100);
    std::size_t playback_push(const uint8_t *payload, std::size_t len);  // bytes of PCM accepted
    void playback_end();
    void playback_flush();
    PlaybackStats playback_stats() const;
    CaptureStats capture_stats() const;

    void set_volume(uint8_t pct);
    uint8_t volume() const { return volume_; }
    void set_mic_gain_db(uint8_t db);
    uint8_t mic_gain_db() const { return mic_gain_db_; }

    // Mic straight to the speaker, optionally through the ADPCM codec pair.
    void set_loopback(bool on, bool through_adpcm);
    bool loopback() const { return loopback_.load(); }

    // Sleep support: closes the codec (I2S channels disabled, amplifier off)
    // and reopens it. Capture resumes where it was. suspend() returns true
    // when the codec is parked (or already was); false when a stream or
    // capture is active, unless `force` (deep sleep, power off) ends them.
    // Any task; a stream start that lands during a suspend waits for it and
    // reopens the codec itself.
    bool suspend(bool force = false);
    void resume();
    bool suspended() const { return suspended_.load(); }

    // Blocking helper for the console: a sine through the playback path.
    // `ms` is capped at 10 s.
    void play_tone(uint32_t hz, uint32_t ms, uint8_t amplitude_pct = 25);

private:
    static void capture_entry(void *arg);
    static void playback_entry(void *arg);
    void capture_loop();
    void playback_loop();
    void deliver(const int16_t *pcm, uint8_t level, bool preroll);
    void loop_back(const int16_t *pcm);
    void pa(bool on);
    int open_codec();
    void resume_locked();               // state_mutex_ held
    uint32_t buffered_bytes() const;
    uint32_t queued_ms_in_dma() const;  // audio written but not yet out of the DMA

    board::Board *board_ = nullptr;
    esp_codec_dev_handle_t codec_ = nullptr;
    FrameSink20ms *sink_ = nullptr;
    Format cap_fmt_ = Format::Pcm16;
    adpcm::State cap_adpcm_;
    adpcm::State loop_adpcm_;
    Frame *slot_ = nullptr;               // pooled frame handed to the sink (PSRAM)
    int16_t *preroll_ = nullptr;          // ring of kPrerollFrames frames (PSRAM)
    std::size_t preroll_head_ = 0, preroll_count_ = 0;
    int16_t *read_buf_ = nullptr;         // one frame, internal RAM
    int16_t *decode_buf_ = nullptr;       // PSRAM scratch for playback_push
    uint8_t *play_buf_ = nullptr;         // one frame, internal RAM

    std::atomic<bool> capturing_{false};
    std::atomic<bool> flush_preroll_{false};
    std::atomic<bool> loopback_{false};
    bool loopback_adpcm_ = false;
    std::atomic<bool> suspended_{false};
    std::atomic<uint8_t> level_{0};
    bool level_always_ = false;
    void (*level_cb_)(uint8_t, void *) = nullptr;
    void *level_ctx_ = nullptr;
    uint8_t level_div_ = 0;
    CaptureStats cap_stats_;

    StreamBufferHandle_t ring_ = nullptr;
    StaticStreamBuffer_t ring_struct_{};
    uint8_t *ring_storage_ = nullptr;     // PSRAM
    SemaphoreHandle_t push_mutex_ = nullptr;
    SemaphoreHandle_t state_mutex_ = nullptr;
    TaskHandle_t cap_task_ = nullptr;
    TaskHandle_t play_task_ = nullptr;
    Format play_fmt_ = Format::Pcm16;
    std::atomic<bool> play_active_{false};
    std::atomic<bool> play_started_{false};
    std::atomic<bool> play_ending_{false};
    std::atomic<bool> playing_{false};
    bool in_underrun_ = false;
    uint32_t start_threshold_bytes_ = 0;
    uint32_t first_push_ms_ = 0;
    uint32_t last_play_ms_ = 0;
    uint32_t dma_start_ms_ = 0;           // first write of the stream (started_ms)
    uint32_t written_bytes_ = 0;          // handed to the codec since then (played_ms)
    uint32_t dma_end_ms_ = 0;             // esp_timer ms when the I2S DMA runs dry; deliberately not reset
                                          // per stream (a stream after audio.stop queues behind the old tail)
    PlaybackStats play_stats_;
    mutable portMUX_TYPE mux_ = portMUX_INITIALIZER_UNLOCKED;
    std::atomic<bool> pa_on_{false};      // written under push_mutex_ (and by resume_locked under state_mutex_)
    uint8_t volume_ = 70;
    uint8_t mic_gain_db_ = 30;
};

const char *format_name(Format f);

}  // namespace audio

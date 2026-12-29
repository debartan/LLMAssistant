#include "audio/audio.hpp"

#include <cmath>
#include <cstring>
#include "board/pins.hpp"
#include "core/log.hpp"
#include "core/psram.hpp"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "es8311_codec.h"
#include "esp_codec_dev_defaults.h"
#include "esp_log.h"
#include "esp_timer.h"

namespace audio {

namespace {

const char *TAG = "audio";
constexpr uint32_t kFrameMs = 20;
constexpr uint32_t kBytesPerMs = kSampleRate * 2 / 1000;
constexpr uint32_t kPaHoldMs = 30000;
constexpr uint32_t kStartLatestMs = 150;
constexpr uint32_t kLevelEveryFrames = 5;  // 100 ms
constexpr uint32_t kToneMaxMs = 10000;     // the ring is 4 s; 10 s still exercises back-pressure

uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

uint8_t rms_level(const int16_t *pcm, std::size_t n)
{
    uint64_t acc = 0;
    for (std::size_t i = 0; i < n; i++) {
        const int32_t s = pcm[i];
        acc += static_cast<uint64_t>(s * s);
    }
    const uint32_t rms = static_cast<uint32_t>(std::sqrt(static_cast<double>(acc / n)));
    const uint32_t level = rms / 60;  // about 6000 RMS is full scale on the meter
    return static_cast<uint8_t>(level > 100 ? 100 : level);
}

}  // namespace

const char *format_name(Format f) { return f == Format::Adpcm ? "adpcm" : "pcm16"; }

int Audio::open_codec()
{
    esp_codec_dev_sample_info_t fs = {};
    fs.bits_per_sample = 16;
    fs.channel = 1;
    fs.channel_mask = ESP_CODEC_DEV_MAKE_CHANNEL_MASK(0);
    fs.sample_rate = kSampleRate;
    // esp_codec_dev disables both I2S channels before reconfiguring them and
    // the driver logs an error for a channel that was never enabled. Expected
    // on every open, so the driver tag is silenced for the call.
    const esp_log_level_t saved = esp_log_level_get("i2s_common");
    esp_log_level_set("i2s_common", ESP_LOG_NONE);
    const int ret = esp_codec_dev_open(codec_, &fs);
    esp_log_level_set("i2s_common", saved);
    if (ret == ESP_CODEC_DEV_OK) {
        esp_codec_dev_set_in_gain(codec_, static_cast<float>(mic_gain_db_));
        esp_codec_dev_set_out_vol(codec_, volume_);
    }
    return ret;
}

core::Result<void> Audio::init(board::Board &board, uint8_t volume_pct, uint8_t mic_gain_db)
{
    board_ = &board;
    volume_ = volume_pct;
    mic_gain_db_ = mic_gain_db;

    i2s_chan_handle_t tx = nullptr, rx = nullptr;
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    chan_cfg.dma_desc_num = 4;
    chan_cfg.dma_frame_num = kFrameSamples;
    chan_cfg.auto_clear = true;
    CORE_CHECK(i2s_new_channel(&chan_cfg, &tx, &rx));

    i2s_std_config_t std_cfg = {};
    std_cfg.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(kSampleRate);
    std_cfg.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO);
    std_cfg.gpio_cfg.mclk = board::pins::I2S_MCLK;
    std_cfg.gpio_cfg.bclk = board::pins::I2S_SCLK;
    std_cfg.gpio_cfg.ws = board::pins::I2S_LRCLK;
    std_cfg.gpio_cfg.dout = board::pins::I2S_DOUT;
    std_cfg.gpio_cfg.din = board::pins::I2S_DIN;
    CORE_CHECK(i2s_channel_init_std_mode(tx, &std_cfg));
    CORE_CHECK(i2s_channel_init_std_mode(rx, &std_cfg));

    audio_codec_i2s_cfg_t i2s_cfg = {};
    i2s_cfg.port = I2S_NUM_0;
    i2s_cfg.tx_handle = tx;
    i2s_cfg.rx_handle = rx;
    const audio_codec_data_if_t *data_if = audio_codec_new_i2s_data(&i2s_cfg);

    audio_codec_i2c_cfg_t i2c_cfg = {};
    i2c_cfg.port = I2C_NUM_0;
    i2c_cfg.addr = ES8311_CODEC_DEFAULT_ADDR;
    i2c_cfg.bus_handle = board.i2c();
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);

    es8311_codec_cfg_t es_cfg = {};
    es_cfg.ctrl_if = ctrl_if;
    es_cfg.gpio_if = nullptr;
    es_cfg.codec_mode = ESP_CODEC_DEV_WORK_MODE_BOTH;
    es_cfg.pa_pin = -1;  // the amplifier is ours (GPIO46), see pa()
    es_cfg.pa_reverted = false;
    es_cfg.master_mode = false;
    es_cfg.use_mclk = true;
    es_cfg.digital_mic = false;
    es_cfg.hw_gain.pa_voltage = 5.0f;
    es_cfg.hw_gain.codec_dac_voltage = 3.3f;
    const audio_codec_if_t *codec_if = es8311_codec_new(&es_cfg);
    if (!data_if || !ctrl_if || !codec_if) {
        LOG_E(TAG, "codec interfaces failed");
        return ESP_FAIL;
    }

    esp_codec_dev_cfg_t dev_cfg = {};
    dev_cfg.dev_type = ESP_CODEC_DEV_TYPE_IN_OUT;
    dev_cfg.codec_if = codec_if;
    dev_cfg.data_if = data_if;
    codec_ = esp_codec_dev_new(&dev_cfg);
    if (!codec_) {
        LOG_E(TAG, "codec device failed");
        return ESP_FAIL;
    }

    const int ret = open_codec();
    if (ret != ESP_CODEC_DEV_OK) {
        LOG_E(TAG, "codec open failed (%d)", ret);
        esp_codec_dev_delete(codec_);
        codec_ = nullptr;
        return ESP_FAIL;
    }

    slot_ = static_cast<Frame *>(core::psram_malloc(sizeof(Frame)));
    preroll_ = static_cast<int16_t *>(core::psram_malloc(kPrerollFrames * kFrameBytes));
    decode_buf_ = static_cast<int16_t *>(core::psram_malloc(kMaxPushBytes * 2));
    ring_storage_ = static_cast<uint8_t *>(core::psram_malloc(kPlaybackRingBytes + 1));
    read_buf_ = static_cast<int16_t *>(heap_caps_malloc(kFrameBytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    play_buf_ = static_cast<uint8_t *>(heap_caps_malloc(kFrameBytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    if (!slot_ || !preroll_ || !decode_buf_ || !ring_storage_ || !read_buf_ || !play_buf_) {
        LOG_E(TAG, "buffers failed");
        return ESP_ERR_NO_MEM;
    }
    ring_ = xStreamBufferCreateStatic(kPlaybackRingBytes, 1, ring_storage_, &ring_struct_);
    push_mutex_ = xSemaphoreCreateMutex();
    state_mutex_ = xSemaphoreCreateMutex();
    if (!ring_ || !push_mutex_ || !state_mutex_) {
        LOG_E(TAG, "ring or mutexes failed");
        return ESP_ERR_NO_MEM;
    }

    xTaskCreatePinnedToCore(playback_entry, "audio_play", 4096, this, 10, &play_task_, 1);
    xTaskCreatePinnedToCore(capture_entry, "audio_cap", 6144, this, 9, &cap_task_, 1);
    LOG_I(TAG, "codec ready: %lu Hz mono, volume %u, mic gain %u dB", static_cast<unsigned long>(kSampleRate),
          volume_, mic_gain_db_);
    return core::Result<void>::success();
}

// ------------------------------------------------------------ capture

void Audio::set_level_callback(void (*cb)(uint8_t, void *), void *ctx)
{
    level_cb_ = cb;
    level_ctx_ = ctx;
}

void Audio::capture_start(bool preroll)
{
    if (!ready()) {
        return;
    }
    xSemaphoreTake(state_mutex_, portMAX_DELAY);
    if (suspended_.load()) {
        resume_locked();  // the power manager parked the codec while the screen was off
    }
    cap_adpcm_ = adpcm::State{};
    flush_preroll_.store(preroll);
    capturing_.store(true);
    xSemaphoreGive(state_mutex_);
}

void Audio::capture_stop()
{
    capturing_.store(false);
    flush_preroll_.store(false);
}

void Audio::deliver(const int16_t *pcm, uint8_t level, bool preroll)
{
    if (!sink_) {
        return;
    }
    slot_->level = level;
    slot_->preroll = preroll;
    if (cap_fmt_ == Format::Adpcm) {
        slot_->fmt = Format::Adpcm;
        slot_->len = static_cast<uint16_t>(
            adpcm::encode_block(cap_adpcm_, pcm, kFrameSamples, slot_->data, sizeof(slot_->data)));
    } else {
        slot_->fmt = Format::Pcm16;
        slot_->len = kFrameBytes;
        std::memcpy(slot_->data, pcm, kFrameBytes);
    }
    sink_->on_frame(*slot_);
    if (preroll) {
        cap_stats_.preroll++;
    } else {
        cap_stats_.forwarded++;
    }
}

void Audio::loop_back(const int16_t *pcm)
{
    if (loopback_adpcm_) {
        uint8_t enc[kAdpcmFrameBytes];
        const std::size_t n = adpcm::encode_block(loop_adpcm_, pcm, kFrameSamples, enc, sizeof(enc));
        playback_push(enc, n);
    } else {
        playback_push(reinterpret_cast<const uint8_t *>(pcm), kFrameBytes);
    }
}

void Audio::capture_entry(void *arg) { static_cast<Audio *>(arg)->capture_loop(); }

void Audio::capture_loop()
{
    for (;;) {
        if (suspended_.load()) {
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(200));
            continue;
        }
        const int ret = esp_codec_dev_read(codec_, read_buf_, kFrameBytes);
        if (ret != ESP_CODEC_DEV_OK) {
            cap_stats_.read_errors++;
            vTaskDelay(pdMS_TO_TICKS(kFrameMs));
            continue;
        }
        cap_stats_.frames++;
        const uint8_t level = rms_level(read_buf_, kFrameSamples);
        level_.store(level);

        const bool capturing = capturing_.load();
        if (capturing && flush_preroll_.exchange(false)) {
            // Oldest first, then the live frame below.
            std::size_t idx = (preroll_head_ + kPrerollFrames - preroll_count_) % kPrerollFrames;
            for (std::size_t i = 0; i < preroll_count_; i++) {
                deliver(preroll_ + idx * kFrameSamples, level, true);
                idx = (idx + 1) % kPrerollFrames;
            }
            preroll_count_ = 0;
        }
        if (capturing) {
            deliver(read_buf_, level, false);
        } else {
            std::memcpy(preroll_ + preroll_head_ * kFrameSamples, read_buf_, kFrameBytes);
            preroll_head_ = (preroll_head_ + 1) % kPrerollFrames;
            if (preroll_count_ < kPrerollFrames) {
                preroll_count_++;
            }
        }
        if (loopback_.load()) {
            loop_back(read_buf_);
        }
        if (level_cb_ && (capturing || loopback_.load() || level_always_)) {
            if (++level_div_ >= kLevelEveryFrames) {
                level_div_ = 0;
                level_cb_(level, level_ctx_);
            }
        }
    }
}

CaptureStats Audio::capture_stats() const { return cap_stats_; }

// ----------------------------------------------------------- playback

// Callers hold push_mutex_ (or state_mutex_ in resume_locked): the switch is
// GPIO plus a blocking I2C write, and two tasks deciding at once (the
// playback task's 30 s timeout against a playback_begin) could otherwise
// leave a new stream muted with the amplifier off.
void Audio::pa(bool on)
{
    if (pa_on_.load() == on) {
        return;
    }
    pa_on_.store(on);
    gpio_set_level(board::pins::PA_ENABLE, on ? 1 : 0);
    if (codec_) {
        esp_codec_dev_set_out_mute(codec_, !on);
    }
}

uint32_t Audio::buffered_bytes() const { return ring_ ? static_cast<uint32_t>(xStreamBufferBytesAvailable(ring_)) : 0; }

void Audio::playback_begin(Format fmt, uint32_t start_ms)
{
    if (!ready()) {
        return;
    }
    // Under state_mutex_ so a suspend() in progress finishes first and the
    // codec is reopened here, and a suspend() that comes later sees the
    // stream and backs off.
    xSemaphoreTake(state_mutex_, portMAX_DELAY);
    if (suspended_.load()) {
        resume_locked();
    }
    xSemaphoreTake(push_mutex_, portMAX_DELAY);
    play_active_.store(false);
    playing_.store(false);
    xStreamBufferReset(ring_);
    play_fmt_ = fmt;
    start_threshold_bytes_ = start_ms * kBytesPerMs;
    first_push_ms_ = 0;
    in_underrun_ = false;
    portENTER_CRITICAL(&mux_);
    play_stats_.played_ms = 0;
    play_stats_.pushed_ms = 0;
    play_stats_.underruns = 0;
    play_stats_.dropped_bytes = 0;
    play_stats_.streams++;
    portEXIT_CRITICAL(&mux_);
    play_started_.store(false);
    play_ending_.store(false);
    play_active_.store(true);
    pa(true);
    xSemaphoreGive(push_mutex_);
    xSemaphoreGive(state_mutex_);
    xTaskNotifyGive(play_task_);
}

std::size_t Audio::playback_push(const uint8_t *payload, std::size_t len)
{
    if (!ready() || !play_active_.load() || len == 0) {
        return 0;
    }
    xSemaphoreTake(push_mutex_, portMAX_DELAY);
    const uint8_t *pcm = payload;
    std::size_t bytes = len;
    if (play_fmt_ == Format::Adpcm) {
        const std::size_t n = adpcm::decode_block(payload, len, decode_buf_, kMaxPushBytes);
        pcm = reinterpret_cast<const uint8_t *>(decode_buf_);
        bytes = n * 2;
    } else {
        bytes &= ~static_cast<std::size_t>(1);
    }
    std::size_t sent = 0;
    if (bytes) {
        sent = xStreamBufferSend(ring_, pcm, bytes, 0);
        if (first_push_ms_ == 0) {
            first_push_ms_ = now_ms();
        }
        portENTER_CRITICAL(&mux_);
        play_stats_.pushed_ms += static_cast<uint32_t>(sent) / kBytesPerMs;
        play_stats_.dropped_bytes += static_cast<uint32_t>(bytes - sent);
        portEXIT_CRITICAL(&mux_);
    }
    xSemaphoreGive(push_mutex_);
    xTaskNotifyGive(play_task_);
    return sent;
}

void Audio::playback_end() { play_ending_.store(true); xTaskNotifyGive(play_task_); }

void Audio::playback_flush()
{
    if (!ready()) {
        return;
    }
    xSemaphoreTake(push_mutex_, portMAX_DELAY);
    play_active_.store(false);
    play_ending_.store(false);
    playing_.store(false);
    xStreamBufferReset(ring_);
    xSemaphoreGive(push_mutex_);
}

void Audio::playback_entry(void *arg) { static_cast<Audio *>(arg)->playback_loop(); }

void Audio::playback_loop()
{
    for (;;) {
        if (!play_active_.load()) {
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
            // Cheap pre-check without the lock; the decision itself is taken
            // under push_mutex_ so it cannot interleave with playback_begin(),
            // which flips play_active_ and calls pa(true) under the same mutex.
            if (pa_on_.load() && !play_active_.load() && !loopback_.load() && now_ms() - last_play_ms_ > kPaHoldMs) {
                xSemaphoreTake(push_mutex_, portMAX_DELAY);
                if (!play_active_.load() && !loopback_.load() && now_ms() - last_play_ms_ > kPaHoldMs) {
                    pa(false);
                }
                xSemaphoreGive(push_mutex_);
            }
            continue;
        }
        if (suspended_.load()) {
            vTaskDelay(pdMS_TO_TICKS(kFrameMs));
            continue;
        }
        if (!play_started_.load()) {
            const uint32_t buffered = buffered_bytes();
            const bool enough = buffered >= start_threshold_bytes_;
            const bool late = first_push_ms_ && now_ms() - first_push_ms_ >= kStartLatestMs;
            if (!(enough || (late && buffered)) && !play_ending_.load()) {
                ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(5));
                continue;
            }
            play_started_.store(true);
            dma_start_ms_ = now_ms();
            written_bytes_ = 0;  // dma_end_ms_ is kept on purpose, see the header
        }
        // The ring has one reader (this task) and head/tail mutators on other
        // tasks (playback_push, playback_begin, playback_flush). FreeRTOS
        // stream buffers do not protect a reader that is mid-copy against
        // xStreamBufferReset, so the receive goes under push_mutex_ with a
        // zero timeout; the wait happens on the task notification that
        // playback_push / playback_end / playback_begin give. The DMA queue
        // holds up to 80 ms and auto_clear plays silence once it is empty, so
        // an empty ring is only an underrun after that has drained: wait that
        // long for the next push instead of writing zeros.
        xSemaphoreTake(push_mutex_, portMAX_DELAY);
        const std::size_t n = xStreamBufferReceive(ring_, play_buf_, kFrameBytes, 0);
        xSemaphoreGive(push_mutex_);
        if (n == 0) {
            if (play_ending_.load() && buffered_bytes() == 0) {
                vTaskDelay(pdMS_TO_TICKS(queued_ms_in_dma() + 1));  // let the tail out
                playing_.store(false);
                play_active_.store(false);
                last_play_ms_ = now_ms();
                continue;
            }
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(queued_ms_in_dma() + 1));
            // Only an underrun once this stream has played something (the
            // reference model requires frames > 0; preroll_ms 0 starts the
            // clock before the first frame arrives) and the DMA has drained.
            if (!in_underrun_ && written_bytes_ > 0 && queued_ms_in_dma() == 0) {
                in_underrun_ = true;
                portENTER_CRITICAL(&mux_);
                play_stats_.underruns++;
                portEXIT_CRITICAL(&mux_);
            }
            continue;
        }
        in_underrun_ = false;
        playing_.store(true);
        const int wr = esp_codec_dev_write(codec_, play_buf_, static_cast<int>(n));
        const uint32_t t = now_ms();
        if (wr == ESP_CODEC_DEV_OK) {
            // Taken after the write returns: the frame is in the DMA now. If
            // the DMA had run dry (a stall, preroll 0, the start of a stream)
            // the clamp re-anchors the estimate to now instead of carrying
            // the gap for the rest of the stream.
            const uint32_t n_ms = static_cast<uint32_t>(n) / kBytesPerMs;
            dma_end_ms_ = (static_cast<int32_t>(dma_end_ms_ - t) > 0 ? dma_end_ms_ : t) + n_ms;
            written_bytes_ += static_cast<uint32_t>(n);
        } else {
            // A closed codec or a driver fault: count it so it is visible,
            // keep played_ms honest (nobody heard this frame) and do not drain
            // the ring at full speed.
            portENTER_CRITICAL(&mux_);
            play_stats_.write_errors++;
            portEXIT_CRITICAL(&mux_);
            vTaskDelay(pdMS_TO_TICKS(kFrameMs));
        }
        last_play_ms_ = t;
        portENTER_CRITICAL(&mux_);
        play_stats_.played_ms = written_bytes_ / kBytesPerMs;
        portEXIT_CRITICAL(&mux_);
    }
}

uint32_t Audio::queued_ms_in_dma() const
{
    const int32_t left = static_cast<int32_t>(dma_end_ms_ - now_ms());  // wrap-safe
    return left > 0 ? static_cast<uint32_t>(left) : 0;
}

PlaybackStats Audio::playback_stats() const
{
    portENTER_CRITICAL(&mux_);
    PlaybackStats s = play_stats_;
    portEXIT_CRITICAL(&mux_);
    s.active = play_active_.load();
    s.playing = playing_.load();
    s.buffered_ms = buffered_bytes() / kBytesPerMs;
    s.dma_ms = s.active ? queued_ms_in_dma() : 0;
    s.started_ms = (s.active && play_started_.load()) ? dma_start_ms_ : 0;
    s.pa_on = pa_on_.load();
    return s;
}

// ----------------------------------------------------------- controls

void Audio::set_volume(uint8_t pct)
{
    volume_ = pct > 100 ? 100 : pct;
    if (codec_) {
        esp_codec_dev_set_out_vol(codec_, volume_);
    }
}

void Audio::set_mic_gain_db(uint8_t db)
{
    mic_gain_db_ = db > 42 ? 42 : db;
    if (codec_) {
        esp_codec_dev_set_in_gain(codec_, static_cast<float>(mic_gain_db_));
    }
}

void Audio::set_loopback(bool on, bool through_adpcm)
{
    if (!ready()) {
        return;
    }
    if (on) {
        loopback_adpcm_ = through_adpcm;
        loop_adpcm_ = adpcm::State{};
        playback_begin(through_adpcm ? Format::Adpcm : Format::Pcm16, 40);
        loopback_.store(true);
    } else {
        loopback_.store(false);
        playback_end();
    }
}

bool Audio::suspend(bool force)
{
    if (!ready()) {
        return false;
    }
    xSemaphoreTake(state_mutex_, portMAX_DELAY);
    if (suspended_.load()) {
        xSemaphoreGive(state_mutex_);
        return true;
    }
    if (play_active_.load() || capturing_.load() || loopback_.load()) {
        if (!force) {
            xSemaphoreGive(state_mutex_);
            return false;  // a stream started since the caller looked
        }
        loopback_.store(false);
        capture_stop();
        playback_flush();  // push_mutex_ inside: state -> push order
    }
    // suspended_ changes only under state_mutex_: set before the close and
    // cleared only after a successful open, so no task can see the codec
    // closed with suspended_ false. The mutex stays held across the delay on
    // purpose: a stream start that lands now blocks on it and then reopens
    // the codec itself instead of racing the close.
    suspended_.store(true);
    vTaskDelay(pdMS_TO_TICKS(kFrameMs * 2));  // let the tasks leave the codec calls
    xSemaphoreTake(push_mutex_, portMAX_DELAY);
    pa(false);
    xSemaphoreGive(push_mutex_);
    esp_codec_dev_close(codec_);
    xSemaphoreGive(state_mutex_);
    LOG_I(TAG, "suspended");
    return true;
}

void Audio::resume()
{
    if (!ready()) {
        return;
    }
    xSemaphoreTake(state_mutex_, portMAX_DELAY);
    resume_locked();
    xSemaphoreGive(state_mutex_);
}

void Audio::resume_locked()
{
    if (!suspended_.load()) {
        return;
    }
    const int ret = open_codec();
    if (ret != ESP_CODEC_DEV_OK) {
        LOG_E(TAG, "resume: codec open failed (%d)", ret);
        return;
    }
    if ((play_active_.load() || loopback_.load()) && !pa_on_.load()) {
        pa(true);  // a stream is running (forced suspend, or started meanwhile): amplifier on
    } else {
        esp_codec_dev_set_out_mute(codec_, !pa_on_.load());  // open_codec leaves the DAC unmuted
    }
    suspended_.store(false);
    xTaskNotifyGive(cap_task_);
    LOG_I(TAG, "resumed");
}

void Audio::play_tone(uint32_t hz, uint32_t ms, uint8_t amplitude_pct)
{
    if (!ready() || hz == 0) {
        return;
    }
    if (ms > kToneMaxMs) {
        ms = kToneMaxMs;  // also keeps the frame count from wrapping for ms near UINT32_MAX
    }
    const uint32_t frames = (ms + kFrameMs - 1) / kFrameMs;
    const double amp = 32767.0 * (amplitude_pct > 100 ? 100 : amplitude_pct) / 100.0;
    int16_t buf[kFrameSamples];
    double phase = 0.0;
    const double step = 2.0 * M_PI * hz / kSampleRate;
    playback_begin(Format::Pcm16, 40);
    for (uint32_t f = 0; f < frames; f++) {
        for (std::size_t i = 0; i < kFrameSamples; i++) {
            buf[i] = static_cast<int16_t>(amp * std::sin(phase));
            phase += step;
            if (phase > 2.0 * M_PI) phase -= 2.0 * M_PI;
        }
        std::size_t sent = 0;
        for (int tries = 0; sent < kFrameBytes && tries < 200; tries++) {
            sent += playback_push(reinterpret_cast<const uint8_t *>(buf) + sent, kFrameBytes - sent);
            if (sent < kFrameBytes) {
                vTaskDelay(pdMS_TO_TICKS(10));
            }
        }
    }
    playback_end();
    for (int i = 0; i < 300 && play_active_.load(); i++) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}

}  // namespace audio

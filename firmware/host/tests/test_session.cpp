// The device half of the protocol, driven the way device_check.py drives
// the firmware, with a fake Env that records what the core asked for.
#include <cstring>
#include <string>
#include <vector>
#include "cJSON.h"
#include "doctest.h"
#include "protocol/limits.hpp"
#include "session/core.hpp"
#include "session/local_screens.hpp"

using namespace session;
using screen_model::UiCommand;
using screen_model::UiEvent;

namespace {

struct FakeEnv : Env {
    uint32_t now = 1000;
    std::vector<std::string> sent;
    std::vector<std::string> after_audio;   // the subset sent through the audio-ordered path
    std::vector<UiCommand> posted;
    std::vector<std::string> calls;
    PlaybackStatus status;
    int pushed_bytes = 0;
    bool low_latency = false;

    uint32_t now_ms() override { return now; }
    void send_text(const std::string &json) override
    {
        sent.push_back(json);
        calls.push_back("send " + json);  // so tests can order sends against device calls
    }
    void send_text_after_audio(const std::string &json) override
    {
        sent.push_back(json);
        after_audio.push_back(json);
    }
    void ui_post(UiCommand cmd) override { posted.push_back(std::move(cmd)); }
    void capture_start(protocol::AudioFmt fmt, uint8_t stream, bool preroll) override
    {
        calls.push_back("capture_start fmt=" + std::string(protocol::audio_fmt_name(fmt)) + " stream=" +
                        std::to_string(stream) + (preroll ? " preroll" : ""));
    }
    void capture_stop() override { calls.push_back("capture_stop"); }
    void playback_begin(protocol::AudioFmt fmt, uint32_t preroll_ms) override
    {
        calls.push_back("playback_begin fmt=" + std::string(protocol::audio_fmt_name(fmt)) + " preroll=" +
                        std::to_string(preroll_ms));
        status = PlaybackStatus{};
        status.active = true;
    }
    void playback_push(const uint8_t *, std::size_t len) override { pushed_bytes += static_cast<int>(len); }
    void playback_end() override { calls.push_back("playback_end"); }
    void playback_flush() override
    {
        calls.push_back("playback_flush");
        status.active = false;
        status.playing = false;
    }
    PlaybackStatus playback_status() override { return status; }
    void apply_brightness(uint8_t pct) override { calls.push_back("brightness " + std::to_string(pct)); }
    void apply_volume(uint8_t pct) override { calls.push_back("volume " + std::to_string(pct)); }
    void apply_mic_gain(uint8_t db) override { calls.push_back("gain " + std::to_string(db)); }
    void apply_input_mode(protocol::InputMode m) override
    {
        calls.push_back("input " + std::string(protocol::input_mode_name(m)));
    }
    void set_wall_clock(int64_t s, int tz) override
    {
        calls.push_back("clock " + std::to_string(s) + " " + std::to_string(tz));
    }
    void link_reconnect() override { calls.push_back("reconnect"); }
    void link_hold(uint32_t ms) override { calls.push_back("hold " + std::to_string(ms)); }
    void link_low_latency(bool on) override { low_latency = on; }

    void clear()
    {
        sent.clear();
        after_audio.clear();
        posted.clear();
        calls.clear();
    }
    bool called(const char *what) const
    {
        for (const auto &c : calls) {
            if (c == what) {
                return true;
            }
        }
        return false;
    }
    int count_sent(const char *type) const
    {
        int n = 0;
        const std::string needle = std::string("\"t\":\"") + type + "\"";
        for (const auto &s : sent) {
            if (s.find(needle) != std::string::npos) {
                n++;
            }
        }
        return n;
    }
    std::string last_sent(const char *type) const
    {
        const std::string needle = std::string("\"t\":\"") + type + "\"";
        for (auto it = sent.rbegin(); it != sent.rend(); ++it) {
            if (it->find(needle) != std::string::npos) {
                return *it;
            }
        }
        return "";
    }
    template <typename T>
    const T *last_posted() const
    {
        for (auto it = posted.rbegin(); it != posted.rend(); ++it) {
            if (const T *p = std::get_if<T>(&*it)) {
                return p;
            }
        }
        return nullptr;
    }
    template <typename T>
    int count_posted() const
    {
        int n = 0;
        for (const auto &c : posted) {
            if (std::holds_alternative<T>(c)) {
                n++;
            }
        }
        return n;
    }
};

std::string field(const std::string &json, const char *key)
{
    cJSON *root = cJSON_Parse(json.c_str());
    REQUIRE(root != nullptr);
    const cJSON *it = cJSON_GetObjectItemCaseSensitive(root, key);
    std::string out = "<missing>";
    if (it && cJSON_IsString(it)) {
        out = it->valuestring;
    } else if (it && cJSON_IsNumber(it)) {
        out = std::to_string(static_cast<long long>(it->valuedouble));
    } else if (it && cJSON_IsBool(it)) {
        out = cJSON_IsTrue(it) ? "true" : "false";
    } else if (it && cJSON_IsNull(it)) {
        out = "null";
    }
    cJSON_Delete(root);
    return out;
}

DeviceInfo info()
{
    DeviceInfo i;
    i.dev = "esp32s3-test";
    i.fw = "test";
    i.model = "ws-amoled-1.8";
    i.brain_uri = "ws://brain:8765";
    return i;
}

struct Rig {
    FakeEnv env;
    SessionCore core{env, info(), DeviceSettings{}, Battery{}};

    Rig() { core.start(); }

    void connect(const char *session = "s-1", bool resumed = false, int keepalive_s = 3)
    {
        core.on_link_up();
        std::string w = std::string(R"({"t":"welcome","proto":1,"brain":"test","session":")") + session +
                        R"(","resumed":)" + (resumed ? "true" : "false") +
                        R"(,"time":1798000000,"tz_offset_min":480,"audio":{"mic":"adpcm","spk":"pcm16"},"keepalive_s":)" +
                        std::to_string(keepalive_s) + "}";
        core.on_text(w);
    }
    void show_list(uint16_t sid)
    {
        core.on_text(R"({"t":"screen.show","sid":)" + std::to_string(sid) +
                     R"(,"type":"list","title":"Check list","sel":0,"items":[{"id":"first","label":"First row"},)"
                     R"({"id":"second","label":"Second row","value":"ok"},{"id":"third","label":"Third row"}]})");
    }
    void show_text(uint16_t sid, const char *extra = "")
    {
        core.on_text(R"({"t":"screen.show","sid":)" + std::to_string(sid) + R"(,"type":"text","title":"T","body":"")" +
                     extra + "}");
    }
    UiEvent key(uint16_t sid, screen_model::Key k)
    {
        UiEvent ev;
        ev.kind = UiEvent::KeyPress;
        ev.sid = sid;
        ev.key = k;
        return ev;
    }
    UiEvent select(uint16_t sid, int idx)
    {
        UiEvent ev;
        ev.kind = UiEvent::Select;
        ev.sid = sid;
        ev.idx = static_cast<int16_t>(idx);
        return ev;
    }
    UiEvent popup(uint16_t pid, UiEvent::Choice c)
    {
        UiEvent ev;
        ev.kind = UiEvent::PopupChoice;
        ev.pid = pid;
        ev.choice = c;
        return ev;
    }
    UiEvent ptt(uint16_t sid, bool start)
    {
        UiEvent ev;
        ev.kind = start ? UiEvent::PttStart : UiEvent::PttStop;
        ev.sid = sid;
        return ev;
    }
    void advance(uint32_t ms)
    {
        for (uint32_t t = 0; t < ms; t += 50) {
            env.now += 50;
            core.tick();
        }
    }
};

}  // namespace

TEST_CASE("boot shows the boot screen, provisioning when nothing is set")
{
    Rig r;
    const auto *show = r.env.last_posted<screen_model::Show>();
    REQUIRE(show != nullptr);
    CHECK(show->screen.sid == kSidBoot);
    CHECK(show->screen.local);

    FakeEnv env2;
    DeviceInfo i = info();
    i.provisioned = false;
    SessionCore core2{env2, i, DeviceSettings{}, Battery{}};
    core2.start();
    CHECK(env2.last_posted<screen_model::Show>()->screen.sid == kSidProvision);
}

TEST_CASE("hello goes out on link up and welcome connects")
{
    Rig r;
    r.core.on_link_up();
    REQUIRE(r.env.sent.size() == 1);
    const std::string hello = r.env.sent[0];
    CHECK(field(hello, "t") == "hello");
    CHECK(field(hello, "proto") == "1");
    CHECK(field(hello, "dev") == "esp32s3-test");
    CHECK(field(hello, "session") == "<missing>");
    CHECK(r.core.link_up());
    CHECK_FALSE(r.core.connected());
    CHECK(r.env.last_posted<screen_model::Show>()->screen.sid == kSidDisconnected);

    r.core.on_text(R"({"t":"welcome","proto":1,"brain":"b","session":"s-9","time":1798000000,"tz_offset_min":480,"keepalive_s":3})");
    CHECK(r.core.connected());
    CHECK(r.core.session_token() == "s-9");
    CHECK(r.core.keepalive_ms() == 3000);
    CHECK(r.env.called("clock 1798000000 480"));
    const auto *link = r.env.last_posted<screen_model::LinkSet>();
    REQUIRE(link != nullptr);
    CHECK(link->state == screen_model::LinkState::Connected);
    const auto *clock = r.env.last_posted<screen_model::ClockSet>();
    REQUIRE(clock != nullptr);
    CHECK(clock->valid);
    // 1798000000 is 2026-12-27 04:26:40 UTC; +480 min = 12:26 local.
    CHECK(clock->hour == 12);
    CHECK(clock->minute == 26);
}

TEST_CASE("wrong proto in welcome is refused")
{
    Rig r;
    r.core.on_link_up();
    r.core.on_text(R"({"t":"welcome","proto":2,"brain":"b","session":"s"})");
    CHECK_FALSE(r.core.connected());
    CHECK(field(r.env.last_sent("error"), "code") == "proto");
    CHECK(r.env.called("hold 60000"));
}

TEST_CASE("ping is answered with the same ts, with or without one")
{
    Rig r;
    r.connect();
    r.env.clear();
    r.core.on_text(R"({"t":"ping","ts":4242})");
    CHECK(r.env.last_sent("pong") == R"({"t":"pong","ts":4242})");
    r.core.on_text(R"({"t":"ping"})");
    CHECK(r.env.last_sent("pong") == R"({"t":"pong"})");
}

TEST_CASE("keepalive: ping after keepalive_s of silence, drop after three periods")
{
    Rig r;
    r.connect("s-1", false, 3);
    r.env.clear();
    r.advance(2900);
    CHECK(r.env.count_sent("ping") == 0);
    r.advance(200);
    CHECK(r.env.count_sent("ping") == 1);
    CHECK(field(r.env.last_sent("ping"), "ts") != "<missing>");
    // A pong resets nothing about sending: the next ping comes 3 s later.
    r.core.on_text(R"({"t":"pong","ts":1})");
    r.advance(3100);
    CHECK(r.env.count_sent("ping") == 2);
    CHECK_FALSE(r.env.called("reconnect"));
    // Silence from the brain for three periods (9 s since the pong) drops the link.
    r.advance(5800);
    CHECK_FALSE(r.env.called("reconnect"));
    r.advance(300);
    CHECK(r.env.called("reconnect"));
    CHECK(r.core.stats().keepalive_drops == 1);
}

TEST_CASE("list screen: select reports the item id, stale sids are dropped silently")
{
    Rig r;
    r.connect();
    r.env.clear();
    r.show_list(1);
    REQUIRE(r.env.count_posted<screen_model::Show>() == 1);
    CHECK(r.core.brain_sid() == 1);
    CHECK_FALSE(r.core.local_screen());

    r.core.on_ui_event(r.select(1, 1));
    CHECK(r.env.last_sent("ev.select") == R"({"t":"ev.select","sid":1,"idx":1,"id":"second"})");

    r.core.on_text(R"({"t":"list.item","sid":1,"idx":2,"label":"Third row *","value":"new"})");
    r.core.on_text(R"({"t":"list.sel","sid":1,"idx":2})");
    CHECK(r.env.count_posted<screen_model::ListItemSet>() == 1);
    CHECK(r.env.count_posted<screen_model::ListSel>() == 1);

    r.env.clear();
    r.core.on_text(R"({"t":"text.append","sid":9999,"text":"stale"})");
    r.core.on_text(R"({"t":"future.thing","payload":1})");
    CHECK(r.env.sent.empty());
    CHECK(r.env.posted.empty());
    CHECK(r.core.stats().stale == 1);
    CHECK(r.core.stats().unknown == 1);

    // list.items replaces the ids the device reports.
    r.core.on_text(R"({"t":"list.items","sid":1,"items":[{"id":"only","label":"Only"}]})");
    r.core.on_ui_event(r.select(1, 0));
    CHECK(field(r.env.last_sent("ev.select"), "id") == "only");

    r.core.on_ui_event(r.key(1, screen_model::Key::Back));
    CHECK(r.env.last_sent("ev.key") == R"({"t":"ev.key","sid":1,"key":"back"})");
}

TEST_CASE("malformed messages are answered with errors, the brain's screen keeps the updates")
{
    Rig r;
    r.connect();
    r.show_text(2, R"(,"follow":true)");
    r.env.clear();
    r.core.on_text_too_big(protocol::kMaxJsonBytes + 400);
    CHECK(field(r.env.last_sent("error"), "code") == "too_big");
    CHECK(field(r.env.last_sent("error"), "msg") == "2448 > 2048");
    r.core.on_text("{broken");
    CHECK(field(r.env.last_sent("error"), "code") == "bad_json");
    r.core.on_text(R"({"t":"text.append","sid":2})");
    CHECK(field(r.env.last_sent("error"), "code") == "bad_field");
    CHECK(field(r.env.last_sent("error"), "ref") == "text.append");
    CHECK(r.env.count_sent("error") == 3);

    r.env.clear();
    for (int n = 0; n < 5; n++) {
        r.core.on_text(R"({"t":"text.append","sid":2,"text":"Line\n"})");
    }
    CHECK(r.env.count_posted<screen_model::TextAppend>() == 5);
    CHECK(r.env.sent.empty());
    // Leaving the local settings screen restores the brain screen with the appended text.
    r.core.open_settings();
    CHECK(r.env.last_posted<screen_model::Show>()->screen.sid == kSidSettings);
    CHECK(field(r.env.last_sent("ev.local"), "screen") == "settings");
    r.core.on_ui_event(r.key(kSidSettings, screen_model::Key::Back));
    const auto *restored = r.env.last_posted<screen_model::Show>();
    REQUIRE(restored != nullptr);
    CHECK(restored->screen.sid == 2);
    REQUIRE(restored->screen.text() != nullptr);
    CHECK(restored->screen.text()->body.size() == 25);
    CHECK(field(r.env.last_sent("ev.local"), "screen") == "null");
}

TEST_CASE("popups: choice hides the popup and is reported; local toasts are not")
{
    Rig r;
    r.connect();
    r.show_text(3);
    r.env.clear();
    r.core.on_text(R"({"t":"popup.show","pid":7,"text":"Confirm","kind":"confirm","ok":"OK","cancel":"Cancel"})");
    CHECK(r.core.popup_pid() == 7);
    r.core.on_ui_event(r.popup(7, UiEvent::Cancel));
    CHECK(r.env.count_posted<screen_model::PopupHide>() == 1);
    CHECK(r.env.last_sent("ev.popup") == R"({"t":"ev.popup","pid":7,"result":"cancel"})");
    CHECK(r.core.popup_pid() == 0);

    r.env.clear();
    r.core.on_text(R"({"t":"error","code":"app","msg":"boom","show":true})");
    const auto *toast = r.env.last_posted<screen_model::PopupShow>();
    REQUIRE(toast != nullptr);
    CHECK(toast->popup.pid == 0);
    CHECK(toast->popup.timeout_ms == 1500);
    r.core.on_ui_event(r.popup(0, UiEvent::Timeout));
    CHECK(r.env.count_sent("ev.popup") == 0);

    // A choice for a popup the brain already hid is not reported.
    r.core.on_text(R"({"t":"popup.show","pid":8,"text":"Hidden by the brain","kind":"confirm"})");
    r.core.on_text(R"({"t":"popup.hide","pid":8})");
    r.core.on_ui_event(r.popup(8, UiEvent::Ok));
    CHECK(r.env.count_sent("ev.popup") == 0);
}

TEST_CASE("push-to-talk opens a pre-rolled capture with device stream ids")
{
    Rig r;
    r.connect();
    r.show_text(4, R"(,"ptt":"hold")");
    r.env.clear();
    r.core.on_ui_event(r.ptt(4, true));
    CHECK(r.env.called("capture_start fmt=adpcm stream=1 preroll"));
    CHECK(r.env.last_sent("ev.ptt") == R"({"t":"ev.ptt","sid":4,"state":"start","stream":1})");
    CHECK(r.env.after_audio.empty());  // the start goes ahead of the frames
    // The start is queued before the capture is armed, so no frame of the
    // stream can reach the link ahead of it (the brain drops frames for a
    // stream it does not know yet).
    int start_at = -1, capture_at = -1;
    for (int i = 0; i < static_cast<int>(r.env.calls.size()); i++) {
        if (start_at < 0 && r.env.calls[i].rfind(R"(send {"t":"ev.ptt")", 0) == 0) {
            start_at = i;
        }
        if (capture_at < 0 && r.env.calls[i].rfind("capture_start", 0) == 0) {
            capture_at = i;
        }
    }
    CHECK(start_at >= 0);
    CHECK(start_at < capture_at);
    CHECK(r.env.low_latency);
    r.core.on_ui_event(r.ptt(4, false));
    CHECK(r.env.called("capture_stop"));
    CHECK(r.env.last_sent("ev.ptt") == R"({"t":"ev.ptt","sid":4,"state":"stop","stream":1})");
    // The stop travels behind the microphone frames still queued for the link.
    REQUIRE(r.env.after_audio.size() == 1);
    CHECK(r.env.after_audio[0] == r.env.last_sent("ev.ptt"));
    CHECK(r.env.low_latency);  // stays responsive for a while after activity
    r.core.on_ui_event(r.ptt(4, true));
    CHECK(field(r.env.last_sent("ev.ptt"), "stream") == "2");
    // A second start while capturing is ignored.
    r.env.clear();
    r.core.on_ui_event(r.ptt(4, true));
    CHECK(r.env.sent.empty());
}

TEST_CASE("brain captures: mic.start and mic.stop")
{
    Rig r;
    r.connect();
    r.show_text(5);
    r.env.clear();
    r.core.on_text(R"({"t":"mic.start","stream":130,"fmt":"adpcm"})");
    CHECK(r.env.called("capture_start fmt=adpcm stream=130"));
    r.core.on_text(R"({"t":"mic.stop","stream":131})");
    CHECK_FALSE(r.env.called("capture_stop"));
    r.core.on_text(R"({"t":"mic.stop","stream":130})");
    CHECK(r.env.called("capture_stop"));
}

TEST_CASE("playback: frames for the current stream, reports every 250 ms, done after the drain")
{
    Rig r;
    r.connect();
    r.show_text(6);
    r.env.clear();
    r.core.on_text(R"({"t":"audio.play","stream":200,"fmt":"pcm16","rate":16000,"preroll_ms":200})");
    CHECK(r.env.called("playback_begin fmt=pcm16 preroll=200"));
    uint8_t frame[4 + 640] = {1, 200, 0, 0};
    r.core.on_audio(frame, sizeof(frame));
    CHECK(r.env.pushed_bytes == 640);
    uint8_t other[4 + 640] = {1, 201, 0, 0};
    r.core.on_audio(other, sizeof(other));
    CHECK(r.env.pushed_bytes == 640);
    CHECK(r.core.stats().rx_audio_dropped == 1);
    uint8_t wrong_fmt[4 + 164] = {2, 200, 0, 0};
    r.core.on_audio(wrong_fmt, sizeof(wrong_fmt));
    CHECK(r.env.pushed_bytes == 640);

    r.env.status.playing = true;
    r.env.status.played_ms = 100;
    r.env.status.buffered_ms = 900;
    r.advance(1000);
    CHECK(r.env.count_sent("ev.audio") == 4);
    CHECK(field(r.env.last_sent("ev.audio"), "state") == "playing");
    CHECK(field(r.env.last_sent("ev.audio"), "stream") == "200");

    r.env.status.underruns = 1;
    r.advance(50);
    CHECK(field(r.env.last_sent("ev.audio"), "state") == "underrun");

    r.core.on_text(R"({"t":"audio.end","stream":200})");
    CHECK(r.env.called("playback_end"));
    r.env.status.active = false;
    r.env.status.playing = false;
    r.env.status.played_ms = 2000;
    r.advance(50);
    const std::string done = r.env.last_sent("ev.audio");
    CHECK(field(done, "state") == "done");
    CHECK(field(done, "played_ms") == "2000");
    // Nothing more after done.
    r.env.clear();
    r.advance(500);
    CHECK(r.env.count_sent("ev.audio") == 0);
}

TEST_CASE("playback: audio.stop flushes and reports stopped")
{
    Rig r;
    r.connect();
    r.show_text(6);
    r.core.on_text(R"({"t":"audio.play","stream":201,"fmt":"pcm16"})");
    r.env.status.playing = true;
    r.env.status.played_ms = 700;
    r.env.clear();
    r.core.on_text(R"({"t":"audio.stop","stream":201})");
    CHECK(r.env.called("playback_flush"));
    const std::string stopped = r.env.last_sent("ev.audio");
    CHECK(field(stopped, "state") == "stopped");
    CHECK(field(stopped, "played_ms") == "700");
    r.env.clear();
    r.advance(500);
    CHECK(r.env.count_sent("ev.audio") == 0);
}

TEST_CASE("settings.set applies and echoes only what changed")
{
    Rig r;
    r.connect();
    r.env.clear();
    r.core.on_text(R"({"t":"settings.set","brightness":55,"volume":70})");
    CHECK(r.env.called("brightness 55"));
    CHECK_FALSE(r.env.called("volume 70"));
    CHECK(r.env.last_sent("ev.settings") == R"({"t":"ev.settings","brightness":55})");
    CHECK(r.core.settings().brightness == 55);
    r.env.clear();
    r.core.on_text(R"({"t":"settings.set","brightness":55})");
    CHECK(r.env.count_sent("ev.settings") == 0);
}

TEST_CASE("the local settings screen cycles values and reports them")
{
    Rig r;
    r.connect();
    r.show_list(1);
    r.env.clear();
    UiEvent open;
    open.kind = UiEvent::OpenSettings;
    r.core.on_ui_event(open);
    const auto *show = r.env.last_posted<screen_model::Show>();
    REQUIRE(show != nullptr);
    CHECK(show->screen.sid == kSidSettings);
    REQUIRE(show->screen.list() != nullptr);
    CHECK(show->screen.list()->items.size() == kSettingsCount);
    CHECK(show->screen.list()->items[kSettingsInput].value == "both");

    r.core.on_ui_event(r.select(kSidSettings, kSettingsInput));
    CHECK(r.env.called("input buttons"));
    CHECK(r.env.last_sent("ev.settings") == R"({"t":"ev.settings","input_mode":"buttons"})");
    const auto *item = r.env.last_posted<screen_model::ListItemSet>();
    REQUIRE(item != nullptr);
    CHECK(item->value.value() == "buttons");

    r.core.on_ui_event(r.select(kSidSettings, kSettingsBrightness));
    CHECK(r.env.called("brightness 90"));
    r.core.on_ui_event(r.select(kSidSettings, kSettingsMicGain));
    CHECK(r.env.called("gain 36"));
    CHECK(r.env.count_sent("ev.settings") == 2);  // gain is not a protocol setting

    r.env.clear();
    r.core.on_ui_event(r.select(kSidSettings, kSettingsBack));
    CHECK(r.env.last_posted<screen_model::Show>()->screen.sid == 1);
    CHECK(field(r.env.last_sent("ev.local"), "screen") == "null");
    // Selecting on the restored list goes to the brain again.
    r.core.on_ui_event(r.select(1, 2));
    CHECK(field(r.env.last_sent("ev.select"), "id") == "third");
}

TEST_CASE("link down discards the brain screen and shows the disconnected screen; reconnect resumes")
{
    Rig r;
    r.connect("s-1");
    r.show_text(7, R"(,"ptt":"hold")");
    r.core.on_ui_event(r.ptt(7, true));
    r.core.on_text(R"({"t":"audio.play","stream":200})");
    r.env.clear();
    LinkStatus st;
    st.wifi = WifiState::Up;
    st.ws = WsState::Backoff;
    st.backoff_ms = 1000;
    std::strcpy(st.ip, "192.168.1.5");
    r.core.on_link_down();
    r.core.on_link_status(st);
    CHECK(r.env.called("capture_stop"));
    CHECK(r.env.called("playback_flush"));
    CHECK_FALSE(r.core.connected());
    CHECK(r.core.brain_sid() == 0);
    const auto *show = r.env.last_posted<screen_model::Show>();
    REQUIRE(show != nullptr);
    CHECK(show->screen.sid == kSidDisconnected);
    const auto *body = r.env.last_posted<screen_model::TextBody>();
    REQUIRE(body != nullptr);
    CHECK(body->body.find("retry in 1 s") != std::string::npos);
    CHECK(body->body.find("192.168.1.5") != std::string::npos);
    CHECK(r.env.sent.empty());  // nothing goes out while down
    r.core.on_ui_event(r.key(7, screen_model::Key::Back));
    CHECK(r.env.sent.empty());

    r.env.clear();
    r.core.on_link_up();
    CHECK(field(r.env.sent[0], "session") == "s-1");
    r.core.on_text(R"({"t":"welcome","proto":1,"brain":"b","session":"s-1","resumed":true})");
    CHECK(r.core.connected());
    CHECK(r.core.stats().resumes == 1);
    // The old screen is gone until the brain re-shows it.
    r.core.on_text(R"({"t":"text.append","sid":7,"text":"late"})");
    CHECK(r.core.stats().stale == 1);
    // Push-to-talk stream ids continue where they left off.
    r.show_text(8, R"(,"ptt":"hold")");
    r.core.on_ui_event(r.ptt(8, true));
    CHECK(field(r.env.last_sent("ev.ptt"), "stream") == "2");
}

TEST_CASE("bye holds the link and explains itself on the disconnected screen")
{
    Rig r;
    r.connect();
    r.show_text(9);
    r.env.clear();
    r.core.on_text(R"({"t":"bye","reason":"busy"})");
    CHECK(r.env.called("hold 5000"));  // busy clears by itself: retry soon
    CHECK_FALSE(r.core.connected());
    const auto *show = r.env.last_posted<screen_model::Show>();
    REQUIRE(show != nullptr);
    CHECK(show->screen.sid == kSidDisconnected);
    CHECK(std::string(show->screen.text()->body.data(), show->screen.text()->body.size()).find("brain said: busy") !=
          std::string::npos);
}

TEST_CASE("bye auth holds the link for a minute: nothing changes by itself")
{
    Rig r;
    r.core.on_link_up();
    r.env.clear();
    r.core.on_text(R"({"t":"bye","reason":"auth"})");
    CHECK(r.env.called("hold 60000"));
    CHECK_FALSE(r.core.connected());
}

TEST_CASE("a resume token and the auth secret ride in the first hello")
{
    FakeEnv env;
    DeviceInfo i = info();
    i.resume_token = "s-rtc";  // kept in RTC memory across a deep sleep
    i.auth = "shared-secret";
    SessionCore core{env, i, DeviceSettings{}, Battery{}};
    core.start();
    CHECK(core.session_token() == "s-rtc");
    core.on_link_up();
    REQUIRE(env.sent.size() == 1);
    CHECK(field(env.sent[0], "session") == "s-rtc");
    CHECK(field(env.sent[0], "auth") == "shared-secret");
    // The brain resumes: the token stays, the session counts as resumed.
    core.on_text(R"({"t":"welcome","proto":1,"brain":"b","session":"s-rtc","resumed":true,"keepalive_s":10})");
    CHECK(core.connected());
    CHECK(core.stats().resumes == 1);
    // Without a token nothing is sent for it.
    FakeEnv env2;
    SessionCore core2{env2, info(), DeviceSettings{}, Battery{}};
    core2.start();
    core2.on_link_up();
    CHECK(field(env2.sent[0], "session") == "<missing>");
    CHECK(field(env2.sent[0], "auth") == "<missing>");
}

TEST_CASE("battery changes reach the ui always and the brain when they matter")
{
    Rig r;
    r.connect();
    r.env.clear();
    r.core.on_battery(Battery{80, false, true});
    CHECK(r.env.count_posted<screen_model::BatterySet>() == 1);
    CHECK(r.env.last_sent("ev.battery") == R"({"t":"ev.battery","pct":80,"charging":false,"usb":true})");
    r.core.on_battery(Battery{78, false, true});
    CHECK(r.env.count_sent("ev.battery") == 1);  // under 5 %
    r.env.now += 61000;
    r.core.on_battery(Battery{70, false, true});
    CHECK(r.env.count_sent("ev.battery") == 2);
    r.core.on_battery(Battery{70, true, true});
    CHECK(r.env.count_sent("ev.battery") == 2);  // at most once a minute
    // Held back, not lost: the plug goes out once the minute is up, then silence.
    r.advance(60000);
    CHECK(r.env.count_sent("ev.battery") == 3);
    CHECK(r.env.last_sent("ev.battery") == R"({"t":"ev.battery","pct":70,"charging":true,"usb":true})");
    r.advance(60000);
    CHECK(r.env.count_sent("ev.battery") == 3);
}

TEST_CASE("a brain screen.show keeps the pending popup and the choice is still reported")
{
    Rig r;
    r.connect();
    r.show_text(3);
    r.core.on_text(R"({"t":"popup.show","pid":7,"text":"Stop and save?","kind":"confirm","ok":"Save","cancel":"Keep"})");
    r.env.clear();
    r.show_list(4);
    CHECK(r.core.popup_pid() == 7);
    const auto *show = r.env.last_posted<screen_model::Show>();
    REQUIRE(show != nullptr);
    CHECK(show->screen.sid == 4);
    REQUIRE(show->screen.popup);
    CHECK(show->screen.popup->pid == 7);
    r.core.on_ui_event(r.popup(7, UiEvent::Ok));
    CHECK(r.env.last_sent("ev.popup") == R"({"t":"ev.popup","pid":7,"result":"ok"})");
    CHECK(r.core.popup_pid() == 0);
    // Once answered it is gone from the mirror: the next screen.show carries nothing.
    r.env.clear();
    r.show_text(5);
    REQUIRE(r.env.last_posted<screen_model::Show>() != nullptr);
    CHECK_FALSE(r.env.last_posted<screen_model::Show>()->screen.popup);
}

TEST_CASE("a pending popup survives the local settings round trip")
{
    Rig r;
    r.connect();
    r.show_list(1);
    r.core.on_text(R"({"t":"popup.show","pid":7,"text":"Delete?","kind":"confirm"})");
    r.core.open_settings();
    r.core.on_ui_event(r.key(kSidSettings, screen_model::Key::Back));
    // The brain answers ev.local null with a fresh screen.show.
    r.env.clear();
    r.show_list(2);
    const auto *show = r.env.last_posted<screen_model::Show>();
    REQUIRE(show != nullptr);
    REQUIRE(show->screen.popup);
    CHECK(show->screen.popup->pid == 7);
    r.core.on_ui_event(r.popup(7, UiEvent::Cancel));
    CHECK(r.env.last_sent("ev.popup") == R"({"t":"ev.popup","pid":7,"result":"cancel"})");
}

TEST_CASE("a brain error toast never covers a pending brain popup")
{
    Rig r;
    r.connect();
    r.show_text(3);
    r.core.on_text(R"({"t":"popup.show","pid":7,"text":"Confirm","kind":"confirm","ok":"OK","cancel":"Cancel"})");
    r.env.clear();
    r.core.on_text(R"({"t":"error","code":"app","msg":"boom","show":true})");
    CHECK(r.env.count_posted<screen_model::PopupShow>() == 0);  // the question stays on screen
    CHECK(r.core.popup_pid() == 7);
    r.core.on_ui_event(r.popup(7, UiEvent::Ok));
    CHECK(r.env.last_sent("ev.popup") == R"({"t":"ev.popup","pid":7,"result":"ok"})");
    // With nothing pending the toast shows as before.
    r.env.clear();
    r.core.on_text(R"({"t":"error","code":"app","msg":"boom","show":true})");
    CHECK(r.env.count_posted<screen_model::PopupShow>() == 1);
}

TEST_CASE("a brain screen.show while settings is up waits behind it")
{
    Rig r;
    r.connect();
    r.show_list(1);
    r.core.open_settings();
    r.env.clear();
    r.core.on_text(R"({"t":"screen.show","sid":2,"type":"text","title":"Note","body":"hi"})");
    CHECK(r.env.count_posted<screen_model::Show>() == 0);  // settings stays up
    CHECK(r.env.count_sent("ev.local") == 0);
    CHECK(r.core.brain_sid() == 2);
    CHECK(r.core.local_screen());
    // Updates for the waiting screen land in the mirror (the ui ignores them).
    r.core.on_text(R"({"t":"text.append","sid":2,"text":" there"})");
    r.core.on_ui_event(r.key(kSidSettings, screen_model::Key::Back));
    const auto *restored = r.env.last_posted<screen_model::Show>();
    REQUIRE(restored != nullptr);
    CHECK(restored->screen.sid == 2);
    REQUIRE(restored->screen.text() != nullptr);
    CHECK(std::string(restored->screen.text()->body.data(), restored->screen.text()->body.size()) == "hi there");
    CHECK(field(r.env.last_sent("ev.local"), "screen") == "null");
    CHECK_FALSE(r.core.local_screen());
}

TEST_CASE("without a touch controller the input mode never becomes touch-only")
{
    FakeEnv env;
    DeviceInfo i = info();
    i.touch = false;
    SessionCore core{env, i, DeviceSettings{}, Battery{}};
    core.start();
    core.on_link_up();
    core.on_text(R"({"t":"welcome","proto":1,"brain":"b","session":"s-1","resumed":false,"keepalive_s":10})");
    UiEvent open;
    open.kind = UiEvent::OpenSettings;
    core.on_ui_event(open);
    UiEvent sel;
    sel.kind = UiEvent::Select;
    sel.sid = kSidSettings;
    sel.idx = kSettingsInput;
    core.on_ui_event(sel);  // both -> buttons
    CHECK(core.settings().input_mode == protocol::InputMode::Buttons);
    core.on_ui_event(sel);  // buttons -> both: touch is skipped
    CHECK(core.settings().input_mode == protocol::InputMode::Both);
    CHECK(env.last_sent("ev.settings") == R"({"t":"ev.settings","input_mode":"both"})");
    CHECK_FALSE(env.called("input touch"));
    // A brain request for touch is clamped to both and the effective value echoed.
    env.clear();
    core.on_text(R"({"t":"settings.set","input_mode":"touch"})");
    CHECK(core.settings().input_mode == protocol::InputMode::Both);
    CHECK_FALSE(env.called("input touch"));
    CHECK(env.last_sent("ev.settings") == R"({"t":"ev.settings","input_mode":"both"})");
}

TEST_CASE("the disconnected screen text follows the link status")
{
    LinkStatus st;
    st.wifi = WifiState::Joining;
    std::strcpy(st.ssid, "Flexo");
    std::string b = disconnected_body(st, "ws://192.168.78.181:8765", "");
    CHECK(b == "Wi-Fi: joining Flexo\nBrain: ws://192.168.78.181:8765\n  waiting for Wi-Fi");
    st.wifi = WifiState::Failed;
    std::strcpy(st.wifi_detail, "no AP found (201)");
    CHECK(disconnected_body(st, "", "").find("no AP found (201)") != std::string::npos);
    CHECK(disconnected_body(st, "", "").find("Brain: not set") != std::string::npos);
    st.wifi = WifiState::Up;
    std::strcpy(st.ip, "10.0.0.2");
    st.ws = WsState::Connecting;
    CHECK(disconnected_body(st, "ws://x", "note") == "Wi-Fi: 10.0.0.2\nBrain: ws://x\n  connecting...\nnote");
}

TEST_CASE("refresh re-posts the current screen for the console")
{
    Rig r;
    r.connect();
    r.show_list(1);
    r.env.clear();
    r.core.refresh();
    CHECK(r.env.last_posted<screen_model::Show>()->screen.sid == 1);
    CHECK(r.env.count_posted<screen_model::LinkSet>() == 1);
}

TEST_CASE("Wi-Fi power save returns after 20 s without brain traffic, input or audio")
{
    Rig r;
    CHECK_FALSE(r.env.low_latency);
    r.connect();
    CHECK(r.env.low_latency);
    r.advance(19000);
    CHECK(r.env.low_latency);
    r.advance(1500);
    CHECK_FALSE(r.env.low_latency);
    // Keepalive and clock traffic does not count as activity; a real message does.
    r.core.on_text(R"({"t":"pong","ts":1})");
    CHECK_FALSE(r.env.low_latency);
    r.core.on_text(R"({"t":"ping","ts":2})");
    CHECK_FALSE(r.env.low_latency);
    r.core.on_text(R"({"t":"time","time":1798000000,"tz_offset_min":0})");
    CHECK_FALSE(r.env.low_latency);
    r.core.on_text(R"({"t":"status.set","text":"X"})");
    CHECK(r.env.low_latency);
    r.advance(21000);
    CHECK_FALSE(r.env.low_latency);
    UiEvent open;
    open.kind = UiEvent::OpenSettings;
    r.core.on_ui_event(open);
    CHECK(r.env.low_latency);
    r.core.on_link_down();
    CHECK_FALSE(r.env.low_latency);
}

// ------------------------------------------------------------------- BLE

namespace {

DeviceInfo ble_info()
{
    DeviceInfo i = info();
    i.brain_uri = "";
    i.transport = Transport::Ble;
    return i;
}

LinkStatus ble_status(BleState state)
{
    LinkStatus st;
    st.transport = Transport::Ble;
    st.ble = state;
    std::strcpy(st.name, "pocket");
    return st;
}

std::string body_of(const screen_model::Show *show)
{
    REQUIRE(show != nullptr);
    REQUIRE(show->screen.text() != nullptr);
    return std::string(show->screen.text()->body.data(), show->screen.text()->body.size());
}

}  // namespace

TEST_CASE("BLE: the disconnected screen text follows the Bluetooth link status")
{
    LinkStatus st = ble_status(BleState::Advertising);
    std::string b = disconnected_body(st, "", "");
    CHECK(b == "Bluetooth: advertising\n  as \"pocket\"\n  pair from the phone or laptop\nBrain: not connected");
    st.bonds = 2;
    CHECK(disconnected_body(st, "", "").find("2 bonded") != std::string::npos);

    st = ble_status(BleState::Connected);
    std::strcpy(st.peer, "aa:bb:cc:dd:ee:ff");
    CHECK(disconnected_body(st, "", "") == "Bluetooth: aa:bb:cc:dd:ee:ff\n  connected, not secure yet\nBrain: waiting for the brain");
    st.encrypted = true;
    CHECK(disconnected_body(st, "", "").find("secure link") != std::string::npos);

    st = ble_status(BleState::Pairing);
    st.passkey = 42017;
    CHECK(disconnected_body(st, "", "").find("code 042 017") != std::string::npos);

    st = ble_status(BleState::Up);
    std::strcpy(st.peer, "aa:bb:cc:dd:ee:ff");
    st.mtu = 517;
    CHECK(disconnected_body(st, "", "waiting for welcome") ==
          "Bluetooth: aa:bb:cc:dd:ee:ff\n  secure, mtu 517\nBrain: connected\nwaiting for welcome");

    st = ble_status(BleState::Off);
    st.backoff_ms = 4200;
    CHECK(disconnected_body(st, "", "brain said: busy") == "Bluetooth: paused\n  retry in 5 s\nBrain: not connected\nbrain said: busy");
    st = ble_status(BleState::Stopped);
    CHECK(disconnected_body(st, "", "").find("stopped") != std::string::npos);
}

TEST_CASE("BLE: the status glyph is the Bluetooth rune and blinks until the brain is there")
{
    FakeEnv env;
    SessionCore core{env, ble_info(), DeviceSettings{}, Battery{}};
    core.start();
    const auto *ls = env.last_posted<screen_model::LinkSet>();
    REQUIRE(ls != nullptr);
    CHECK(ls->kind == screen_model::LinkKind::Ble);
    CHECK(ls->state == screen_model::LinkState::Off);
    core.on_link_status(ble_status(BleState::Advertising));
    CHECK(env.last_posted<screen_model::LinkSet>()->state == screen_model::LinkState::Connecting);
    core.on_link_status(ble_status(BleState::Up));
    CHECK(env.last_posted<screen_model::LinkSet>()->state == screen_model::LinkState::Connecting);
    core.on_link_up();
    core.on_text(R"({"t":"welcome","proto":1,"brain":"b","session":"s-9"})");
    CHECK(env.last_posted<screen_model::LinkSet>()->state == screen_model::LinkState::Connected);
    CHECK(env.last_posted<screen_model::LinkSet>()->kind == screen_model::LinkKind::Ble);
    // A Wi-Fi device keeps the Wi-Fi glyph.
    Rig wifi;
    CHECK(wifi.env.last_posted<screen_model::LinkSet>()->kind == screen_model::LinkKind::Wifi);
}

TEST_CASE("BLE: pairing puts the passkey on the screen and leaves by itself")
{
    FakeEnv env;
    SessionCore core{env, ble_info(), DeviceSettings{}, Battery{}};
    core.start();
    CHECK(env.last_posted<screen_model::Show>()->screen.sid == kSidBoot);  // BLE needs no provisioning
    env.clear();
    core.on_link_status(ble_status(BleState::Advertising));
    CHECK(env.count_posted<screen_model::Show>() == 0);  // the boot screen stays
    LinkStatus pairing = ble_status(BleState::Pairing);
    pairing.passkey = 123456;
    std::strcpy(pairing.peer, "11:22:33:44:55:66");
    core.on_link_status(pairing);
    const auto *show = env.last_posted<screen_model::Show>();
    REQUIRE(show != nullptr);
    CHECK(show->screen.sid == kSidPairing);
    CHECK(show->screen.local);
    CHECK(show->screen.title == "Pairing");
    CHECK(body_of(show).find("123 456") != std::string::npos);
    CHECK(body_of(show).find("11:22:33:44:55:66") != std::string::npos);
    CHECK(core.local_screen());
    // A new passkey (second attempt) refreshes the screen.
    pairing.passkey = 7;
    env.clear();
    core.on_link_status(pairing);
    CHECK(body_of(env.last_posted<screen_model::Show>()).find("000 007") != std::string::npos);
    // Encryption came up: back to what was there (the boot screen), then the link.
    env.clear();
    LinkStatus secure = ble_status(BleState::Connected);
    secure.encrypted = true;
    core.on_link_status(secure);
    CHECK(env.last_posted<screen_model::Show>()->screen.sid == kSidBoot);
    core.on_link_status(ble_status(BleState::Up));
    core.on_link_up();
    CHECK(env.last_posted<screen_model::Show>()->screen.sid == kSidDisconnected);
    core.on_text(R"({"t":"welcome","proto":1,"brain":"b","session":"s-1"})");
    core.on_text(R"({"t":"screen.show","sid":3,"type":"text","title":"T","body":"hi"})");
    CHECK(core.brain_sid() == 3);

    // Pairing over a brain screen (a re-pair) comes back to that screen.
    env.clear();
    core.on_link_status(pairing);
    CHECK(env.last_posted<screen_model::Show>()->screen.sid == kSidPairing);
    core.on_link_status(ble_status(BleState::Up));
    CHECK(env.last_posted<screen_model::Show>()->screen.sid == 3);
    CHECK_FALSE(core.local_screen());
}

TEST_CASE("BLE: a link lost while pairing lands on the disconnected screen")
{
    FakeEnv env;
    SessionCore core{env, ble_info(), DeviceSettings{}, Battery{}};
    core.start();
    core.on_link_status(ble_status(BleState::Up));
    core.on_link_up();
    core.on_text(R"({"t":"welcome","proto":1,"brain":"b","session":"s-1"})");
    core.on_text(R"({"t":"screen.show","sid":3,"type":"text","title":"T","body":"hi"})");
    LinkStatus pairing = ble_status(BleState::Pairing);
    pairing.passkey = 1;
    core.on_link_status(pairing);
    env.clear();
    core.on_link_down();
    core.on_link_status(ble_status(BleState::Advertising));
    CHECK(env.last_posted<screen_model::Show>()->screen.sid == kSidDisconnected);
    CHECK(body_of(env.last_posted<screen_model::Show>()).find("advertising") != std::string::npos);
}

TEST_CASE("BLE: damaged fragments reported by the transport become error messages")
{
    FakeEnv env;
    SessionCore core{env, ble_info(), DeviceSettings{}, Battery{}};
    core.start();
    core.on_link_error("bad_frag", "fragment without a start");
    CHECK(env.sent.empty());  // nothing while the link is down
    core.on_link_up();
    env.clear();
    core.on_link_error("bad_frag", "counter gap before 5");
    REQUIRE(env.count_sent("error") == 1);
    CHECK(field(env.last_sent("error"), "code") == "bad_frag");
    CHECK(field(env.last_sent("error"), "msg") == "counter gap before 5");
    core.on_link_error("too_big", "1700 > 1604");
    CHECK(field(env.last_sent("error"), "code") == "too_big");
    CHECK(core.stats().bad == 3);
    CHECK(core.stats().errors_sent == 2);
}

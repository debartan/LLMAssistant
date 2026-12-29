#include <cstring>
#include <string>
#include "cJSON.h"
#include "doctest.h"
#include "protocol/audio_frame.hpp"
#include "protocol/encode.hpp"
#include "protocol/limits.hpp"
#include "protocol/messages.hpp"

using namespace protocol;

namespace {

struct Json {
    cJSON *root;
    explicit Json(const std::string &s) : root(cJSON_Parse(s.c_str())) {}
    ~Json() { cJSON_Delete(root); }
    const cJSON *get(const char *key) const { return cJSON_GetObjectItemCaseSensitive(root, key); }
    std::string str(const char *key) const
    {
        const cJSON *it = get(key);
        return (it && cJSON_IsString(it)) ? it->valuestring : "<missing>";
    }
    double num(const char *key) const
    {
        const cJSON *it = get(key);
        return (it && cJSON_IsNumber(it)) ? it->valuedouble : -12345;
    }
};

const screen_model::UiCommand &cmd_of(const Decoded &d)
{
    REQUIRE(d.status == Decoded::Ok);
    REQUIRE(std::holds_alternative<ScreenCommand>(d.msg));
    return std::get<ScreenCommand>(d.msg).cmd;
}

}  // namespace

TEST_CASE("audio header packs and unpacks")
{
    uint8_t hdr[4];
    pack_audio_header(hdr, AudioHeader{AudioFmt::Adpcm, 130, 0x1234});
    CHECK(hdr[0] == 2);
    CHECK(hdr[1] == 130);
    CHECK(hdr[2] == 0x34);
    CHECK(hdr[3] == 0x12);

    uint8_t msg[8] = {1, 5, 0xFF, 0xFF, 9, 9, 9, 9};
    AudioHeader h;
    const uint8_t *payload = nullptr;
    std::size_t len = 0;
    REQUIRE(unpack_audio(msg, sizeof(msg), h, payload, len));
    CHECK(h.fmt == AudioFmt::Pcm16);
    CHECK(h.stream == 5);
    CHECK(h.seq == 0xFFFF);
    CHECK(len == 4);
    CHECK(payload == msg + 4);

    CHECK_FALSE(unpack_audio(msg, 3, h, payload, len));
    uint8_t bad[8] = {7, 0, 0, 0, 0, 0, 0, 0};
    CHECK_FALSE(unpack_audio(bad, sizeof(bad), h, payload, len));
    std::string big(kMaxAudioBytes + 1, 'x');
    big[0] = 1;
    CHECK_FALSE(unpack_audio(reinterpret_cast<const uint8_t *>(big.data()), big.size(), h, payload, len));
}

TEST_CASE("audio format names round trip")
{
    AudioFmt f;
    CHECK(audio_fmt_from_name("adpcm", f));
    CHECK(f == AudioFmt::Adpcm);
    CHECK(std::strcmp(audio_fmt_name(AudioFmt::Pcm16), "pcm16") == 0);
    CHECK_FALSE(audio_fmt_from_name("mp3", f));
}

TEST_CASE("decode welcome")
{
    Decoded d = decode(R"({"t":"welcome","proto":1,"brain":"pocket-brain 0.1","session":"s-9f1c","resumed":true,)"
                       R"("time":1798000000,"tz_offset_min":480,"audio":{"mic":"adpcm","spk":"pcm16","rate":16000,)"
                       R"("chunk_ms":40,"preroll_ms":200,"ahead_ms":1500},"keepalive_s":3,"features":[]})");
    REQUIRE(d.status == Decoded::Ok);
    REQUIRE(std::holds_alternative<Welcome>(d.msg));
    const auto &w = std::get<Welcome>(d.msg);
    CHECK(w.proto == 1);
    CHECK(w.session == "s-9f1c");
    CHECK(w.resumed);
    CHECK(w.has_time);
    CHECK(w.time == 1798000000);
    CHECK(w.tz_offset_min == 480);
    CHECK(w.mic == AudioFmt::Adpcm);
    CHECK(w.spk == AudioFmt::Pcm16);
    CHECK(w.keepalive_s == 3);

    Decoded minimal = decode(R"({"t":"welcome","proto":1,"brain":"x","session":"y"})");
    REQUIRE(minimal.status == Decoded::Ok);
    const auto &m = std::get<Welcome>(minimal.msg);
    CHECK_FALSE(m.has_time);
    CHECK(m.keepalive_s == 10);
    CHECK_FALSE(m.resumed);

    Decoded missing = decode(R"({"t":"welcome","proto":1,"brain":"x"})");
    CHECK(missing.status == Decoded::BadField);
    CHECK(missing.type == "welcome");
    CHECK(missing.detail == "session missing");
}

TEST_CASE("decode ping pong time error bye")
{
    Decoded p = decode(R"({"t":"ping","ts":4242})");
    REQUIRE(std::holds_alternative<Ping>(p.msg));
    CHECK(std::get<Ping>(p.msg).has_ts);
    CHECK(std::get<Ping>(p.msg).ts == 4242);
    Decoded p2 = decode(R"({"t":"ping"})");
    CHECK_FALSE(std::get<Ping>(p2.msg).has_ts);
    Decoded p3 = decode(R"({"t":"ping","ts":"late"})");
    CHECK(p3.status == Decoded::BadField);

    Decoded t = decode(R"({"t":"time","time":1700000000,"tz_offset_min":-60})");
    REQUIRE(std::holds_alternative<TimeMsg>(t.msg));
    CHECK(std::get<TimeMsg>(t.msg).tz_offset_min == -60);

    Decoded e = decode(R"({"t":"error","code":"app","msg":"boom","show":true})");
    REQUIRE(std::holds_alternative<ErrorMsg>(e.msg));
    CHECK(std::get<ErrorMsg>(e.msg).show);
    CHECK(std::get<ErrorMsg>(e.msg).msg == "boom");

    Decoded b = decode(R"({"t":"bye","reason":"proto","supported":[1]})");
    REQUIRE(std::holds_alternative<Bye>(b.msg));
    CHECK(std::get<Bye>(b.msg).reason == "proto");
}

TEST_CASE("decode rejects too big, bad json, non-objects and missing types")
{
    std::string big = R"({"t":"text.append","sid":1,"text":")" + std::string(kMaxJsonBytes, 'x') + "\"}";
    CHECK(decode(big).status == Decoded::TooBig);
    CHECK(decode("{not json").status == Decoded::BadJson);
    CHECK(decode("[1,2]").status == Decoded::BadField);
    CHECK(decode(R"({"sid":1})").status == Decoded::BadField);
    CHECK(decode(R"({"t":5})").status == Decoded::BadField);
}

TEST_CASE("unknown types and extra fields are tolerated")
{
    Decoded u = decode(R"({"t":"future.thing","payload":1})");
    REQUIRE(u.status == Decoded::Ok);
    REQUIRE(std::holds_alternative<Unknown>(u.msg));
    CHECK(std::get<Unknown>(u.msg).type == "future.thing");

    Decoded x = decode(R"({"t":"text.append","sid":3,"text":"still here","extra_field":true})");
    REQUIRE(x.status == Decoded::Ok);
    const auto &c = cmd_of(x);
    REQUIRE(std::holds_alternative<screen_model::TextAppend>(c));
    CHECK(std::get<screen_model::TextAppend>(c).text == "still here");
}

TEST_CASE("decode screen.show list")
{
    Decoded d = decode(R"({"t":"screen.show","sid":4,"type":"list","title":"Check list","sel":1,)"
                       R"("items":[{"id":"first","label":"First row"},{"id":"second","label":"Second row","value":"ok"}]})");
    const auto &c = cmd_of(d);
    REQUIRE(std::holds_alternative<screen_model::Show>(c));
    const auto &s = std::get<screen_model::Show>(c).screen;
    CHECK(s.sid == 4);
    CHECK(s.title == "Check list");
    CHECK_FALSE(s.local);
    CHECK(s.ptt == screen_model::PttMode::Off);
    REQUIRE(s.list() != nullptr);
    REQUIRE(s.list()->items.size() == 2);
    CHECK(s.list()->items[1].id == "second");
    CHECK(s.list()->items[1].value == "ok");
    CHECK(s.list()->selected == 1);

    CHECK(decode(R"({"t":"screen.show","sid":4,"type":"list"})").status == Decoded::BadField);
    CHECK(decode(R"({"t":"screen.show","sid":0,"type":"list","items":[]})").status == Decoded::BadField);
    CHECK(decode(R"({"t":"screen.show","sid":4,"type":"gauge"})").status == Decoded::BadField);
    CHECK(decode(R"({"t":"screen.show","sid":4,"type":"list","items":[{"label":"no id"}]})").status ==
          Decoded::BadField);
}

TEST_CASE("decode screen.show text with ptt and forced keys")
{
    Decoded d = decode(R"({"t":"screen.show","sid":5,"type":"text","title":"Chat","body":"Line 1\n",)"
                       R"("footer":"Hold to talk","follow":true,"ptt":"hold","keys":["up","down"]})");
    const auto &s = std::get<screen_model::Show>(cmd_of(d)).screen;
    REQUIRE(s.text() != nullptr);
    CHECK(std::string(s.text()->body.data(), s.text()->body.size()) == "Line 1\n");
    CHECK(s.text()->footer == "Hold to talk");
    CHECK(s.text()->follow);
    CHECK(s.ptt == screen_model::PttMode::Hold);
    CHECK(s.forward_up_down);

    Decoded plain = decode(R"({"t":"screen.show","sid":6,"type":"text","keys":["select"]})");
    const auto &p = std::get<screen_model::Show>(cmd_of(plain)).screen;
    CHECK_FALSE(p.forward_up_down);
    CHECK(p.text()->body.empty());
    CHECK(decode(R"({"t":"screen.show","sid":6,"type":"text","ptt":"maybe"})").status == Decoded::BadField);
}

TEST_CASE("decode screen.show meter and recording")
{
    Decoded m = decode(R"({"t":"screen.show","sid":6,"type":"meter","title":"Pomodoro","label":"Focus",)"
                       R"("value":62,"mode":"level","text":"15:12"})");
    const auto &ms = std::get<screen_model::Show>(cmd_of(m)).screen;
    REQUIRE(ms.meter() != nullptr);
    CHECK(ms.meter()->value == 62);
    CHECK(ms.meter()->mode == screen_model::Meter::Level);
    CHECK(ms.meter()->text == "15:12");
    CHECK(decode(R"({"t":"screen.show","sid":6,"type":"meter","value":101})").status == Decoded::BadField);

    Decoded r = decode(R"({"t":"screen.show","sid":9,"type":"recording","title":"Rec","state":"processing",)"
                       R"("elapsed_ms":12000,"lines":["a","b"],"hint":"press BACK"})");
    const auto &rs = std::get<screen_model::Show>(cmd_of(r)).screen;
    REQUIRE(rs.recording() != nullptr);
    CHECK(rs.recording()->state == screen_model::Recording::Processing);
    CHECK(rs.recording()->elapsed_base_ms == 12000);
    CHECK(rs.recording()->lines.size() == 2);
    CHECK(rs.recording()->hint == "press BACK");
}

TEST_CASE("decode screen updates")
{
    auto li = cmd_of(decode(R"({"t":"list.items","sid":4,"items":[{"id":"a","label":"A"}],"sel":0})"));
    REQUIRE(std::holds_alternative<screen_model::ListItems>(li));
    CHECK(std::get<screen_model::ListItems>(li).sel.value() == 0);

    auto item = cmd_of(decode(R"({"t":"list.item","sid":4,"idx":2,"label":"Third row *","value":"new"})"));
    REQUIRE(std::holds_alternative<screen_model::ListItemSet>(item));
    CHECK(std::get<screen_model::ListItemSet>(item).idx == 2);
    CHECK(std::get<screen_model::ListItemSet>(item).label.value() == "Third row *");

    auto sel = cmd_of(decode(R"({"t":"list.sel","sid":4,"idx":2})"));
    CHECK(std::get<screen_model::ListSel>(sel).idx == 2);

    auto body = cmd_of(decode(R"({"t":"text.body","sid":5,"body":"Body replaced."})"));
    CHECK(std::get<screen_model::TextBody>(body).body == "Body replaced.");
    auto title = cmd_of(decode(R"({"t":"text.title","sid":5,"title":"Check long"})"));
    CHECK(std::get<screen_model::TextTitle>(title).title == "Check long");
    auto footer = cmd_of(decode(R"({"t":"text.footer","sid":5,"footer":"press SELECT"})"));
    CHECK(std::get<screen_model::TextFooter>(footer).footer == "press SELECT");

    auto meter = cmd_of(decode(R"({"t":"meter.set","sid":6,"label":"Level","text":"done"})"));
    CHECK_FALSE(std::get<screen_model::MeterSet>(meter).value.has_value());
    CHECK(std::get<screen_model::MeterSet>(meter).label.value() == "Level");

    auto line = cmd_of(decode(R"({"t":"rec.line","sid":9,"text":"line 8 replaced","replace":true})"));
    CHECK(std::get<screen_model::RecLine>(line).replace);
    auto lines = cmd_of(decode(R"({"t":"rec.lines","sid":9,"lines":["x","y","z"]})"));
    CHECK(std::get<screen_model::RecLines>(lines).lines.size() == 3);
    auto state = cmd_of(decode(R"({"t":"rec.state","sid":9,"state":"done","hint":"saved"})"));
    CHECK(std::get<screen_model::RecState>(state).state == screen_model::Recording::Done);
    CHECK(decode(R"({"t":"rec.state","sid":9,"state":"sleeping"})").status == Decoded::BadField);

    auto status = cmd_of(decode(R"({"t":"status.set","text":"CHECK","busy":false})"));
    CHECK(std::get<screen_model::StatusSet>(status).text.value() == "CHECK");
    CHECK_FALSE(std::get<screen_model::StatusSet>(status).busy.value());

    CHECK(command_sid(li).value() == 4);
    CHECK(command_sid(line).value() == 9);
    CHECK_FALSE(command_sid(status).has_value());
}

TEST_CASE("decode popups")
{
    auto confirm = cmd_of(decode(R"({"t":"popup.show","pid":7,"text":"Stop?","kind":"confirm","ok":"Save","cancel":"Keep"})"));
    REQUIRE(std::holds_alternative<screen_model::PopupShow>(confirm));
    const auto &p = std::get<screen_model::PopupShow>(confirm).popup;
    CHECK(p.pid == 7);
    CHECK(p.kind == screen_model::Popup::Confirm);
    CHECK(p.ok == "Save");
    CHECK(p.cancel == "Keep");
    CHECK(command_sid(confirm).value() == 7);

    auto toast = cmd_of(decode(R"({"t":"popup.show","pid":8,"text":"Saved","kind":"toast","timeout_ms":1500})"));
    const auto &t = std::get<screen_model::PopupShow>(toast).popup;
    CHECK(t.kind == screen_model::Popup::Toast);
    CHECK(t.timeout_ms == 1500);

    auto message = cmd_of(decode(R"({"t":"popup.show","pid":9,"text":"Read me"})"));
    CHECK(std::get<screen_model::PopupShow>(message).popup.kind == screen_model::Popup::Message);
    CHECK(std::get<screen_model::PopupShow>(message).popup.ok == "OK");

    auto hide = cmd_of(decode(R"({"t":"popup.hide","pid":7})"));
    CHECK(std::get<screen_model::PopupHide>(hide).pid == 7);
    CHECK(decode(R"({"t":"popup.show","pid":7,"text":"x","kind":"modal"})").status == Decoded::BadField);
}

TEST_CASE("decode audio control and settings")
{
    Decoded ms = decode(R"({"t":"mic.start","stream":130,"fmt":"adpcm"})");
    REQUIRE(std::holds_alternative<MicStart>(ms.msg));
    CHECK(std::get<MicStart>(ms.msg).stream == 130);
    CHECK(std::get<MicStart>(ms.msg).fmt == AudioFmt::Adpcm);
    CHECK(decode(R"({"t":"mic.start","stream":5})").status == Decoded::BadField);  // device range
    CHECK(decode(R"({"t":"mic.start","stream":130,"fmt":"mp3"})").status == Decoded::BadField);

    Decoded ap = decode(R"({"t":"audio.play","stream":200,"fmt":"pcm16","rate":16000,"preroll_ms":200})");
    REQUIRE(std::holds_alternative<AudioPlay>(ap.msg));
    CHECK(std::get<AudioPlay>(ap.msg).preroll_ms == 200);
    Decoded ae = decode(R"({"t":"audio.end","stream":200})");
    CHECK(std::get<AudioEnd>(ae.msg).stream == 200);
    Decoded as = decode(R"({"t":"audio.stop"})");
    CHECK_FALSE(std::get<AudioStop>(as.msg).has_stream);
    Decoded as2 = decode(R"({"t":"audio.stop","stream":200})");
    CHECK(std::get<AudioStop>(as2.msg).stream == 200);

    Decoded ss = decode(R"({"t":"settings.set","brightness":55,"input_mode":"touch"})");
    REQUIRE(std::holds_alternative<SettingsSet>(ss.msg));
    CHECK(std::get<SettingsSet>(ss.msg).brightness.value() == 55);
    CHECK_FALSE(std::get<SettingsSet>(ss.msg).volume.has_value());
    CHECK(std::get<SettingsSet>(ss.msg).input_mode.value() == InputMode::Touch);
    CHECK(decode(R"({"t":"settings.set","brightness":101})").status == Decoded::BadField);
    CHECK(decode(R"({"t":"settings.set","input_mode":"voice"})").status == Decoded::BadField);
}

TEST_CASE("encode hello carries what the brain validates")
{
    HelloInfo h;
    h.dev = "esp32s3-a1b2c3";
    h.fw = "0.2.0";
    h.model = "ws-amoled-1.8";
    h.session = "s-1";
    h.battery_pct = -1;
    Json j(encode_hello(h));
    REQUIRE(j.root != nullptr);
    CHECK(j.str("t") == "hello");
    CHECK(j.num("proto") == 1);
    CHECK(j.str("dev") == "esp32s3-a1b2c3");
    CHECK(j.str("session") == "s-1");
    CHECK(j.get("auth") == nullptr);
    const cJSON *caps = j.get("caps");
    REQUIRE(caps != nullptr);
    CHECK(cJSON_GetArraySize(cJSON_GetObjectItemCaseSensitive(caps, "mic")) == 2);
    CHECK(cJSON_GetArraySize(cJSON_GetObjectItemCaseSensitive(caps, "screens")) == 5);
    CHECK(cJSON_GetObjectItemCaseSensitive(caps, "max_msg")->valuedouble == 2048);
    const cJSON *screen = j.get("screen");
    CHECK(cJSON_GetObjectItemCaseSensitive(screen, "w")->valuedouble == 184);
    const cJSON *settings = j.get("settings");
    CHECK(std::string(cJSON_GetObjectItemCaseSensitive(settings, "input_mode")->valuestring) == "both");
    const cJSON *battery = j.get("battery");
    CHECK(cJSON_GetObjectItemCaseSensitive(battery, "pct")->valuedouble == -1);
    CHECK(cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(battery, "usb")));
    CHECK(encode_hello(h).size() < 600);
}

TEST_CASE("encode events and replies")
{
    CHECK(encode_pong(true, 4242) == R"({"t":"pong","ts":4242})");
    CHECK(encode_pong(false, 0) == R"({"t":"pong"})");
    CHECK(encode_ping(true, 17) == R"({"t":"ping","ts":17})");
    CHECK(encode_ev_select(4, 1, "second") == R"({"t":"ev.select","sid":4,"idx":1,"id":"second"})");
    CHECK(encode_ev_key(5, "back") == R"({"t":"ev.key","sid":5,"key":"back"})");
    CHECK(encode_ev_tap(5, 10, 20) == R"({"t":"ev.tap","sid":5,"x":10,"y":20})");
    CHECK(encode_ev_ptt(5, true, 1) == R"({"t":"ev.ptt","sid":5,"state":"start","stream":1})");
    CHECK(encode_ev_popup(7, "cancel") == R"({"t":"ev.popup","pid":7,"result":"cancel"})");
    CHECK(encode_ev_audio(200, "playing", 500, 1200) ==
          R"({"t":"ev.audio","stream":200,"state":"playing","played_ms":500,"buffered_ms":1200})");
    SettingsSet changed;
    changed.brightness = 55;
    CHECK(encode_ev_settings(changed) == R"({"t":"ev.settings","brightness":55})");
    CHECK(encode_ev_battery(87, true, true) == R"({"t":"ev.battery","pct":87,"charging":true,"usb":true})");
    CHECK(encode_ev_local("settings") == R"({"t":"ev.local","screen":"settings"})");
    CHECK(encode_ev_local(nullptr) == R"({"t":"ev.local","screen":null})");
    CHECK(encode_error("too_big", "2448 > 2048", nullptr) == R"({"t":"error","code":"too_big","msg":"2448 > 2048","show":false})");
    CHECK(encode_error("bad_field", "sid missing", "text.append") ==
          R"({"t":"error","code":"bad_field","msg":"sid missing","ref":"text.append","show":false})");
    // Strings are escaped.
    CHECK(encode_ev_select(1, 0, "a\"b") == R"({"t":"ev.select","sid":1,"idx":0,"id":"a\"b"})");
}

TEST_CASE("decode bounds nesting before cJSON recurses")
{
    // cJSON recurses once per level and the session task has 8 KiB of stack:
    // the scanner refuses deep messages first, and the build's cJSON limit
    // (CJSON_NESTING_LIMIT=16) backs it up.
    CHECK(decode(std::string(300, '[')).status == Decoded::BadJson);
    CHECK(decode(std::string(600, '[') + std::string(600, ']')).status == Decoded::BadJson);
    const std::string over =
        R"({"t":"ping","x":)" + std::string(kMaxJsonDepth, '[') + std::string(kMaxJsonDepth, ']') + "}";
    CHECK(decode(over).status == Decoded::BadJson);  // depth kMaxJsonDepth + 1
    const std::string within =
        R"({"t":"ping","x":)" + std::string(kMaxJsonDepth - 1, '[') + std::string(kMaxJsonDepth - 1, ']') + "}";
    CHECK(decode(within).status == Decoded::Ok);
    // Brackets inside strings do not count, escaped quotes included.
    CHECK(decode(R"({"t":"text.append","sid":1,"text":"[[[[{{{{\"[[[["})").status == Decoded::Ok);
}

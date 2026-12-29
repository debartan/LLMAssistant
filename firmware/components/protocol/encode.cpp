#include "protocol/encode.hpp"

#include <cstdlib>
#include "cJSON.h"

namespace protocol {

namespace {

// Builds a message object and prints it compactly. Prints "{}" on
// allocation failure rather than crashing.
class Builder {
public:
    explicit Builder(const char *type) : obj_(cJSON_CreateObject())
    {
        if (obj_) {
            cJSON_AddStringToObject(obj_, "t", type);
        }
    }
    ~Builder() { cJSON_Delete(obj_); }
    Builder(const Builder &) = delete;
    Builder &operator=(const Builder &) = delete;

    cJSON *obj() { return obj_; }

    void str(const char *key, const std::string &value) { str(obj_, key, value.c_str()); }
    void str(const char *key, const char *value) { str(obj_, key, value); }
    void num(const char *key, double value) { num(obj_, key, value); }
    void boolean(const char *key, bool value) { boolean(obj_, key, value); }
    void null(const char *key)
    {
        if (obj_) {
            cJSON_AddNullToObject(obj_, key);
        }
    }

    static void str(cJSON *o, const char *key, const char *value)
    {
        if (o && value) {
            cJSON_AddStringToObject(o, key, value);
        }
    }
    static void num(cJSON *o, const char *key, double value)
    {
        if (o) {
            cJSON_AddNumberToObject(o, key, value);
        }
    }
    static void boolean(cJSON *o, const char *key, bool value)
    {
        if (o) {
            cJSON_AddBoolToObject(o, key, value);
        }
    }

    std::string print()
    {
        if (!obj_) {
            return "{}";
        }
        char *s = cJSON_PrintUnformatted(obj_);
        if (!s) {
            return "{}";
        }
        std::string out(s);
        cJSON_free(s);
        return out;
    }

private:
    cJSON *obj_;
};

cJSON *fmt_array(const std::vector<AudioFmt> &fmts)
{
    cJSON *arr = cJSON_CreateArray();
    if (!arr) {
        return nullptr;
    }
    for (AudioFmt f : fmts) {
        cJSON_AddItemToArray(arr, cJSON_CreateString(audio_fmt_name(f)));
    }
    return arr;
}

cJSON *str_array(std::initializer_list<const char *> values)
{
    cJSON *arr = cJSON_CreateArray();
    if (!arr) {
        return nullptr;
    }
    for (const char *v : values) {
        cJSON_AddItemToArray(arr, cJSON_CreateString(v));
    }
    return arr;
}

}  // namespace

std::string encode_hello(const HelloInfo &h)
{
    Builder b("hello");
    cJSON *o = b.obj();
    if (!o) {
        return "{}";
    }
    b.num("proto", 1);
    b.str("dev", h.dev);
    b.str("fw", h.fw);
    b.str("model", h.model);

    cJSON *screen = cJSON_AddObjectToObject(o, "screen");
    Builder::num(screen, "w", h.screen_w);
    Builder::num(screen, "h", h.screen_h);
    Builder::num(screen, "cols", h.cols);
    Builder::num(screen, "rows", h.rows);

    cJSON *caps = cJSON_AddObjectToObject(o, "caps");
    if (caps) {
        cJSON_AddItemToObject(caps, "mic", fmt_array(h.mic_fmts));
        cJSON_AddItemToObject(caps, "spk", fmt_array(h.spk_fmts));
        Builder::num(caps, "rate", h.rate);
        Builder::num(caps, "play_buf_ms", h.play_buf_ms);
        Builder::num(caps, "max_msg", h.max_msg);
        Builder::num(caps, "text_cap", h.text_cap);
        Builder::num(caps, "rec_lines", h.rec_lines);
        Builder::num(caps, "list_max", h.list_max);
        cJSON_AddItemToObject(caps, "input",
                              h.touch ? str_array({"buttons", "touch", "ptt"}) : str_array({"buttons", "ptt"}));
        cJSON_AddItemToObject(caps, "routes", str_array({"device"}));
        cJSON_AddItemToObject(caps, "screens", str_array({"list", "text", "popup", "meter", "recording"}));
    }

    cJSON *settings = cJSON_AddObjectToObject(o, "settings");
    Builder::num(settings, "brightness", h.brightness);
    Builder::num(settings, "volume", h.volume);
    Builder::str(settings, "input_mode", input_mode_name(h.input_mode));

    cJSON *battery = cJSON_AddObjectToObject(o, "battery");
    Builder::num(battery, "pct", h.battery_pct);
    Builder::boolean(battery, "charging", h.charging);
    Builder::boolean(battery, "usb", h.usb);

    if (!h.session.empty()) {
        b.str("session", h.session);
    }
    if (!h.auth.empty()) {
        b.str("auth", h.auth);
    }
    return b.print();
}

std::string encode_ping(bool has_ts, int64_t ts)
{
    Builder b("ping");
    if (has_ts) {
        b.num("ts", static_cast<double>(ts));
    }
    return b.print();
}

std::string encode_pong(bool has_ts, int64_t ts)
{
    Builder b("pong");
    if (has_ts) {
        b.num("ts", static_cast<double>(ts));
    }
    return b.print();
}

std::string encode_error(const char *code, const std::string &msg, const char *ref)
{
    Builder b("error");
    b.str("code", code);
    b.str("msg", msg);
    if (ref && *ref) {
        b.str("ref", ref);
    }
    b.boolean("show", false);
    return b.print();
}

std::string encode_ev_select(uint16_t sid, int16_t idx, const std::string &id)
{
    Builder b("ev.select");
    b.num("sid", sid);
    b.num("idx", idx);
    b.str("id", id);
    return b.print();
}

std::string encode_ev_key(uint16_t sid, const char *key)
{
    Builder b("ev.key");
    b.num("sid", sid);
    b.str("key", key);
    return b.print();
}

std::string encode_ev_tap(uint16_t sid, int16_t x, int16_t y)
{
    Builder b("ev.tap");
    b.num("sid", sid);
    b.num("x", x);
    b.num("y", y);
    return b.print();
}

std::string encode_ev_ptt(uint16_t sid, bool start, uint8_t stream)
{
    Builder b("ev.ptt");
    b.num("sid", sid);
    b.str("state", start ? "start" : "stop");
    b.num("stream", stream);
    return b.print();
}

std::string encode_ev_popup(uint16_t pid, const char *result)
{
    Builder b("ev.popup");
    b.num("pid", pid);
    b.str("result", result);
    return b.print();
}

std::string encode_ev_audio(uint8_t stream, const char *state, uint32_t played_ms, uint32_t buffered_ms)
{
    Builder b("ev.audio");
    b.num("stream", stream);
    b.str("state", state);
    b.num("played_ms", played_ms);
    b.num("buffered_ms", buffered_ms);
    return b.print();
}

std::string encode_ev_settings(const SettingsSet &changed)
{
    Builder b("ev.settings");
    if (changed.brightness) {
        b.num("brightness", *changed.brightness);
    }
    if (changed.volume) {
        b.num("volume", *changed.volume);
    }
    if (changed.input_mode) {
        b.str("input_mode", input_mode_name(*changed.input_mode));
    }
    return b.print();
}

std::string encode_ev_battery(int8_t pct, bool charging, bool usb)
{
    Builder b("ev.battery");
    b.num("pct", pct);
    b.boolean("charging", charging);
    b.boolean("usb", usb);
    return b.print();
}

std::string encode_ev_local(const char *screen)
{
    Builder b("ev.local");
    if (screen) {
        b.str("screen", screen);
    } else {
        b.null("screen");
    }
    return b.print();
}

}  // namespace protocol

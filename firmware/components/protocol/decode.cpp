#include "protocol/messages.hpp"

#include <cmath>
#include <cstring>
#include "cJSON.h"
#include "protocol/limits.hpp"

namespace protocol {

namespace {

// Field access with the type rules of the brain's messages.py: a missing or
// null field is "absent"; a present field of the wrong type is an error.
struct Reader {
    const cJSON *obj;
    std::string &detail;
    bool failed = false;

    const cJSON *item(const char *key) const
    {
        const cJSON *it = cJSON_GetObjectItemCaseSensitive(obj, key);
        return (it && !cJSON_IsNull(it)) ? it : nullptr;
    }

    void fail(const char *key, const char *what)
    {
        if (!failed) {
            failed = true;
            detail = std::string(key) + " " + what;
        }
    }

    // Optional string; false when absent.
    bool str(const char *key, std::string &out)
    {
        const cJSON *it = item(key);
        if (!it) {
            return false;
        }
        if (!cJSON_IsString(it) || !it->valuestring) {
            fail(key, "must be a string");
            return false;
        }
        out = it->valuestring;
        return true;
    }

    bool req_str(const char *key, std::string &out)
    {
        if (!str(key, out)) {
            if (!failed) {
                fail(key, "missing");
            }
            return false;
        }
        return true;
    }

    bool num(const char *key, double &out)
    {
        const cJSON *it = item(key);
        if (!it) {
            return false;
        }
        if (!cJSON_IsNumber(it)) {
            fail(key, "must be a number");
            return false;
        }
        out = it->valuedouble;
        return true;
    }

    // Optional integer within [lo, hi]; false when absent.
    bool integer(const char *key, int64_t lo, int64_t hi, int64_t &out)
    {
        double d = 0;
        if (!num(key, d)) {
            return false;
        }
        if (std::floor(d) != d) {
            fail(key, "must be an integer");
            return false;
        }
        if (d < static_cast<double>(lo) || d > static_cast<double>(hi)) {
            fail(key, "out of range");
            return false;
        }
        out = static_cast<int64_t>(d);
        return true;
    }

    bool req_int(const char *key, int64_t lo, int64_t hi, int64_t &out)
    {
        if (!integer(key, lo, hi, out)) {
            if (!failed) {
                fail(key, "missing");
            }
            return false;
        }
        return true;
    }

    bool boolean(const char *key, bool &out)
    {
        const cJSON *it = item(key);
        if (!it) {
            return false;
        }
        if (!cJSON_IsBool(it)) {
            fail(key, "must be a boolean");
            return false;
        }
        out = cJSON_IsTrue(it);
        return true;
    }

    const cJSON *array(const char *key, bool required)
    {
        const cJSON *it = item(key);
        if (!it) {
            if (required) {
                fail(key, "missing");
            }
            return nullptr;
        }
        if (!cJSON_IsArray(it)) {
            fail(key, "must be an array");
            return nullptr;
        }
        return it;
    }

    const cJSON *object(const char *key)
    {
        const cJSON *it = item(key);
        if (!it) {
            return nullptr;
        }
        if (!cJSON_IsObject(it)) {
            fail(key, "must be an object");
            return nullptr;
        }
        return it;
    }
};

bool read_sid(Reader &r, const char *key, uint16_t &out)
{
    int64_t v = 0;
    if (!r.req_int(key, 1, 65535, v)) {
        return false;
    }
    out = static_cast<uint16_t>(v);
    return true;
}

bool read_stream(Reader &r, bool required, uint8_t &out)
{
    int64_t v = 0;
    if (required ? !r.req_int("stream", kBrainStreamMin, kBrainStreamMax, v)
                 : !r.integer("stream", kBrainStreamMin, kBrainStreamMax, v)) {
        return false;
    }
    out = static_cast<uint8_t>(v);
    return true;
}

bool read_fmt(Reader &r, AudioFmt &out)
{
    std::string name;
    if (!r.str("fmt", name)) {
        return !r.failed;  // absent: keep the default
    }
    if (!audio_fmt_from_name(name.c_str(), out)) {
        r.fail("fmt", "unknown format");
        return false;
    }
    return true;
}

bool read_items(Reader &r, bool required, std::vector<screen_model::ListItem> &items)
{
    const cJSON *arr = r.array("items", required);
    if (!arr) {
        return !r.failed;
    }
    const cJSON *el = nullptr;
    cJSON_ArrayForEach(el, arr)
    {
        if (!cJSON_IsObject(el)) {
            r.fail("items", "must contain objects");
            return false;
        }
        Reader ir{el, r.detail};
        screen_model::ListItem item;
        if (!ir.req_str("id", item.id) || !ir.req_str("label", item.label)) {
            r.failed = true;
            return false;
        }
        ir.str("value", item.value);
        if (ir.failed) {
            r.failed = true;
            return false;
        }
        if (items.size() < kListMax) {
            items.push_back(std::move(item));
        }
    }
    return true;
}

bool read_lines(Reader &r, bool required, std::vector<std::string> &lines)
{
    const cJSON *arr = r.array("lines", required);
    if (!arr) {
        return !r.failed;
    }
    const cJSON *el = nullptr;
    cJSON_ArrayForEach(el, arr)
    {
        if (!cJSON_IsString(el) || !el->valuestring) {
            r.fail("lines", "must contain strings");
            return false;
        }
        lines.emplace_back(el->valuestring);
    }
    return true;
}

bool decode_screen_show(Reader &r, screen_model::Screen &s)
{
    using namespace screen_model;
    if (!read_sid(r, "sid", s.sid)) {
        return false;
    }
    std::string type;
    if (!r.req_str("type", type)) {
        return false;
    }
    r.str("title", s.title);
    std::string ptt;
    if (r.str("ptt", ptt)) {
        if (ptt == "hold") {
            s.ptt = PttMode::Hold;
        } else if (ptt == "toggle") {
            s.ptt = PttMode::Toggle;
        } else if (ptt == "off") {
            s.ptt = PttMode::Off;
        } else {
            r.fail("ptt", "must be hold, toggle or off");
            return false;
        }
    }
    if (const cJSON *keys = r.array("keys", false)) {
        const cJSON *el = nullptr;
        cJSON_ArrayForEach(el, keys)
        {
            if (!cJSON_IsString(el) || !el->valuestring) {
                r.fail("keys", "must contain strings");
                return false;
            }
            if (std::strcmp(el->valuestring, "up") == 0 || std::strcmp(el->valuestring, "down") == 0) {
                s.forward_up_down = true;
            }
        }
    }
    if (r.failed) {
        return false;
    }

    if (type == "list") {
        ListMenu l;
        if (!read_items(r, true, l.items)) {
            return false;
        }
        int64_t sel = 0;
        if (r.integer("sel", 0, 65535, sel)) {
            l.selected = static_cast<int16_t>(sel < static_cast<int64_t>(l.items.size()) ? sel : 0);
        }
        s.body = std::move(l);
    } else if (type == "text") {
        TextPage t;
        std::string body;
        if (r.str("body", body)) {
            t.body.assign(body.data(), body.size());
        }
        r.str("footer", t.footer);
        bool follow = true;
        if (r.boolean("follow", follow)) {
            t.follow = follow;
        }
        s.body = std::move(t);
    } else if (type == "meter") {
        Meter m;
        r.str("label", m.label);
        r.str("text", m.text);
        int64_t value = 0;
        if (r.integer("value", 0, 100, value)) {
            m.value = static_cast<uint8_t>(value);
        }
        std::string mode;
        if (r.str("mode", mode)) {
            if (mode == "progress") {
                m.mode = Meter::Progress;
            } else if (mode == "level") {
                m.mode = Meter::Level;
            } else {
                r.fail("mode", "must be progress or level");
                return false;
            }
        }
        s.body = std::move(m);
    } else if (type == "recording") {
        Recording rec;
        std::string state;
        if (r.str("state", state)) {
            if (state == "recording") {
                rec.state = Recording::Active;
            } else if (state == "paused") {
                rec.state = Recording::Paused;
            } else if (state == "processing") {
                rec.state = Recording::Processing;
            } else if (state == "done") {
                rec.state = Recording::Done;
            } else {
                r.fail("state", "unknown recording state");
                return false;
            }
        }
        int64_t elapsed = 0;
        if (r.integer("elapsed_ms", 0, INT32_MAX, elapsed)) {
            rec.elapsed_base_ms = static_cast<uint32_t>(elapsed);
        }
        if (!read_lines(r, false, rec.lines)) {
            return false;
        }
        r.str("hint", rec.hint);
        s.body = std::move(rec);
    } else {
        r.fail("type", "unknown screen type");
        return false;
    }
    return !r.failed;
}

bool decode_rec_state(const std::string &state, screen_model::Recording::State &out)
{
    using screen_model::Recording;
    if (state == "recording") {
        out = Recording::Active;
    } else if (state == "paused") {
        out = Recording::Paused;
    } else if (state == "processing") {
        out = Recording::Processing;
    } else if (state == "done") {
        out = Recording::Done;
    } else {
        return false;
    }
    return true;
}

bool decode_popup_show(Reader &r, screen_model::Popup &p)
{
    using screen_model::Popup;
    if (!read_sid(r, "pid", p.pid) || !r.req_str("text", p.text)) {
        return false;
    }
    std::string kind = "toast";
    r.str("kind", kind);
    r.str("ok", p.ok);
    r.str("cancel", p.cancel);
    int64_t timeout = 0;
    if (r.integer("timeout_ms", 0, 600000, timeout)) {
        p.timeout_ms = static_cast<uint32_t>(timeout);
    }
    if (r.failed) {
        return false;
    }
    if (kind == "confirm") {
        p.kind = Popup::Confirm;
        if (p.ok.empty()) {
            p.ok = "OK";
        }
        if (p.cancel.empty()) {
            p.cancel = "Cancel";
        }
    } else if (kind == "toast") {
        // A toast without a timeout waits for a key: show it as a message.
        p.kind = p.timeout_ms > 0 ? Popup::Toast : Popup::Message;
        if (p.kind == Popup::Message && p.ok.empty()) {
            p.ok = "OK";
        }
    } else {
        r.fail("kind", "must be toast or confirm");
        return false;
    }
    return true;
}

// Every message type with its decoder. Returns false on a field error
// (r.detail says which).
bool decode_known(const std::string &type, Reader &r, Incoming &out, bool &known)
{
    using namespace screen_model;
    known = true;
    if (type == "welcome") {
        Welcome w;
        int64_t v = 0;
        if (!r.req_int("proto", 0, 1000, v)) return false;
        w.proto = static_cast<int>(v);
        if (!r.req_str("brain", w.brain) || !r.req_str("session", w.session)) return false;
        r.boolean("resumed", w.resumed);
        if (r.integer("time", 0, INT64_MAX / 2, v)) {
            w.has_time = true;
            w.time = v;
        }
        if (r.integer("tz_offset_min", -1440, 1440, v)) w.tz_offset_min = static_cast<int>(v);
        if (r.integer("keepalive_s", 1, 3600, v)) w.keepalive_s = static_cast<uint32_t>(v);
        if (const cJSON *audio = r.object("audio")) {
            Reader ar{audio, r.detail};
            std::string name;
            if (ar.str("mic", name) && !audio_fmt_from_name(name.c_str(), w.mic)) ar.fail("audio.mic", "unknown format");
            if (ar.str("spk", name) && !audio_fmt_from_name(name.c_str(), w.spk)) ar.fail("audio.spk", "unknown format");
            if (ar.integer("rate", 8000, 48000, v)) w.rate = static_cast<uint32_t>(v);
            if (ar.integer("chunk_ms", 10, 1000, v)) w.chunk_ms = static_cast<uint32_t>(v);
            if (ar.integer("preroll_ms", 0, 5000, v)) w.preroll_ms = static_cast<uint32_t>(v);
            if (ar.integer("ahead_ms", 0, 10000, v)) w.ahead_ms = static_cast<uint32_t>(v);
            if (ar.failed) {
                r.failed = true;
            }
        }
        if (r.failed) return false;
        out = std::move(w);
    } else if (type == "bye") {
        Bye b;
        if (!r.req_str("reason", b.reason)) return false;
        out = std::move(b);
    } else if (type == "ping" || type == "pong") {
        int64_t ts = 0;
        const bool has = r.integer("ts", INT64_MIN / 2, INT64_MAX / 2, ts);
        if (r.failed) return false;
        if (type == "ping") {
            out = Ping{has, ts};
        } else {
            out = Pong{has, ts};
        }
    } else if (type == "time") {
        TimeMsg t;
        int64_t v = 0;
        if (!r.req_int("time", 0, INT64_MAX / 2, v)) return false;
        t.time = v;
        if (r.integer("tz_offset_min", -1440, 1440, v)) t.tz_offset_min = static_cast<int>(v);
        if (r.failed) return false;
        out = t;
    } else if (type == "error") {
        ErrorMsg e;
        if (!r.req_str("code", e.code)) return false;
        r.str("msg", e.msg);
        r.str("ref", e.ref);
        r.boolean("show", e.show);
        if (r.failed) return false;
        out = std::move(e);
    } else if (type == "mic.start") {
        MicStart m;
        if (!read_stream(r, true, m.stream) || !read_fmt(r, m.fmt)) return false;
        out = m;
    } else if (type == "mic.stop") {
        MicStop m;
        if (!read_stream(r, true, m.stream)) return false;
        out = m;
    } else if (type == "audio.play") {
        AudioPlay a;
        if (!read_stream(r, true, a.stream) || !read_fmt(r, a.fmt)) return false;
        int64_t v = 0;
        if (r.integer("rate", 8000, 48000, v)) a.rate = static_cast<uint32_t>(v);
        if (r.integer("preroll_ms", 0, 5000, v)) a.preroll_ms = static_cast<uint32_t>(v);
        if (r.failed) return false;
        out = a;
    } else if (type == "audio.end") {
        AudioEnd a;
        if (!read_stream(r, true, a.stream)) return false;
        out = a;
    } else if (type == "audio.stop") {
        AudioStop a;
        a.has_stream = read_stream(r, false, a.stream);
        if (r.failed) return false;
        out = a;
    } else if (type == "settings.set") {
        SettingsSet s;
        int64_t v = 0;
        if (r.integer("brightness", 0, 100, v)) s.brightness = static_cast<uint8_t>(v);
        if (r.integer("volume", 0, 100, v)) s.volume = static_cast<uint8_t>(v);
        std::string mode;
        if (r.str("input_mode", mode)) {
            InputMode m;
            if (!input_mode_from_name(mode.c_str(), m)) {
                r.fail("input_mode", "must be buttons, touch or both");
                return false;
            }
            s.input_mode = m;
        }
        if (r.failed) return false;
        out = s;
    } else if (type == "screen.show") {
        Show show;
        if (!decode_screen_show(r, show.screen)) return false;
        out = ScreenCommand{UiCommand{std::move(show)}};
    } else if (type == "list.items") {
        ListItems c;
        if (!read_sid(r, "sid", c.sid) || !read_items(r, true, c.items)) return false;
        int64_t sel = 0;
        if (r.integer("sel", 0, 65535, sel)) c.sel = static_cast<int16_t>(sel);
        if (r.failed) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "list.item") {
        ListItemSet c;
        int64_t idx = 0;
        if (!read_sid(r, "sid", c.sid) || !r.req_int("idx", 0, 65535, idx)) return false;
        c.idx = static_cast<int16_t>(idx);
        std::string s;
        if (r.str("label", s)) c.label = s;
        if (r.str("value", s)) c.value = s;
        if (r.failed) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "list.sel") {
        ListSel c;
        int64_t idx = 0;
        if (!read_sid(r, "sid", c.sid) || !r.req_int("idx", 0, 65535, idx)) return false;
        c.idx = static_cast<int16_t>(idx);
        out = ScreenCommand{UiCommand{c}};
    } else if (type == "text.append") {
        TextAppend c;
        if (!read_sid(r, "sid", c.sid) || !r.req_str("text", c.text)) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "text.body") {
        TextBody c;
        if (!read_sid(r, "sid", c.sid) || !r.req_str("body", c.body)) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "text.title") {
        TextTitle c;
        if (!read_sid(r, "sid", c.sid) || !r.req_str("title", c.title)) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "text.footer") {
        TextFooter c;
        if (!read_sid(r, "sid", c.sid) || !r.req_str("footer", c.footer)) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "meter.set") {
        MeterSet c;
        if (!read_sid(r, "sid", c.sid)) return false;
        int64_t v = 0;
        if (r.integer("value", 0, 100, v)) c.value = static_cast<uint8_t>(v);
        std::string s;
        if (r.str("label", s)) c.label = s;
        if (r.str("text", s)) c.text = s;
        if (r.failed) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "rec.line") {
        RecLine c;
        if (!read_sid(r, "sid", c.sid) || !r.req_str("text", c.text)) return false;
        r.boolean("replace", c.replace);
        if (r.failed) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "rec.lines") {
        RecLines c;
        if (!read_sid(r, "sid", c.sid) || !read_lines(r, true, c.lines)) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "rec.state") {
        RecState c;
        std::string state;
        if (!read_sid(r, "sid", c.sid) || !r.req_str("state", state)) return false;
        if (!decode_rec_state(state, c.state)) {
            r.fail("state", "unknown recording state");
            return false;
        }
        std::string hint;
        if (r.str("hint", hint)) c.hint = hint;
        if (r.failed) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "popup.show") {
        PopupShow c;
        if (!decode_popup_show(r, c.popup)) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else if (type == "popup.hide") {
        PopupHide c;
        if (!read_sid(r, "pid", c.pid)) return false;
        out = ScreenCommand{UiCommand{c}};
    } else if (type == "status.set") {
        StatusSet c;
        std::string text;
        if (r.str("text", text)) c.text = text;
        bool busy = false;
        if (r.boolean("busy", busy)) c.busy = busy;
        if (r.failed) return false;
        out = ScreenCommand{UiCommand{std::move(c)}};
    } else {
        known = false;
    }
    return true;
}

// cJSON recurses once per nested array or object and only stops at its
// compiled-in limit (16 in this build, 1000 by default), while the session
// task has 8 KiB of stack. Bound the depth before parsing so a hostile or
// damaged message is answered with bad_json instead of a stack overflow;
// brackets inside strings do not count.
bool nesting_ok(std::string_view text, int limit)
{
    int depth = 0;
    bool in_string = false;
    bool escaped = false;
    for (const char c : text) {
        if (in_string) {
            if (escaped) {
                escaped = false;
            } else if (c == '\\') {
                escaped = true;
            } else if (c == '"') {
                in_string = false;
            }
            continue;
        }
        switch (c) {
        case '"':
            in_string = true;
            break;
        case '[':
        case '{':
            if (++depth > limit) {
                return false;
            }
            break;
        case ']':
        case '}':
            if (depth > 0) {
                --depth;
            }
            break;
        default:
            break;
        }
    }
    return true;
}

}  // namespace

const char *input_mode_name(InputMode mode)
{
    switch (mode) {
    case InputMode::Buttons: return "buttons";
    case InputMode::Touch: return "touch";
    case InputMode::Both: return "both";
    }
    return "both";
}

bool input_mode_from_name(const char *name, InputMode &out)
{
    if (!name) {
        return false;
    }
    if (std::strcmp(name, "buttons") == 0) {
        out = InputMode::Buttons;
    } else if (std::strcmp(name, "touch") == 0) {
        out = InputMode::Touch;
    } else if (std::strcmp(name, "both") == 0) {
        out = InputMode::Both;
    } else {
        return false;
    }
    return true;
}

Decoded decode(std::string_view text)
{
    Decoded d;
    if (text.size() > kMaxJsonBytes) {
        d.status = Decoded::TooBig;
        d.detail = std::to_string(text.size()) + " > " + std::to_string(kMaxJsonBytes);
        return d;
    }
    if (!nesting_ok(text, kMaxJsonDepth)) {
        d.status = Decoded::BadJson;
        d.detail = "nesting > " + std::to_string(kMaxJsonDepth);
        return d;
    }
    cJSON *root = cJSON_ParseWithLength(text.data(), text.size());
    if (!root) {
        d.status = Decoded::BadJson;
        d.detail = "parse error";
        return d;
    }
    Reader r{root, d.detail};
    if (!cJSON_IsObject(root)) {
        d.status = Decoded::BadField;
        d.detail = "message must be an object";
    } else if (!r.req_str("t", d.type)) {
        d.status = Decoded::BadField;
    } else {
        bool known = true;
        if (!decode_known(d.type, r, d.msg, known)) {
            d.status = Decoded::BadField;
        } else if (!known) {
            d.msg = Unknown{d.type};
        }
    }
    cJSON_Delete(root);
    return d;
}

std::optional<uint16_t> command_sid(const screen_model::UiCommand &cmd)
{
    using namespace screen_model;
    return std::visit(
        [](const auto &c) -> std::optional<uint16_t> {
            using T = std::decay_t<decltype(c)>;
            if constexpr (std::is_same_v<T, Show>) {
                return c.screen.sid;
            } else if constexpr (std::is_same_v<T, PopupShow>) {
                return c.popup.pid;
            } else if constexpr (std::is_same_v<T, PopupHide>) {
                return c.pid;
            } else if constexpr (std::is_same_v<T, TextAppend> || std::is_same_v<T, TextBody> ||
                                 std::is_same_v<T, TextTitle> || std::is_same_v<T, TextFooter> ||
                                 std::is_same_v<T, ListItems> || std::is_same_v<T, ListItemSet> ||
                                 std::is_same_v<T, ListSel> || std::is_same_v<T, MeterSet> ||
                                 std::is_same_v<T, RecLine> || std::is_same_v<T, RecLines> ||
                                 std::is_same_v<T, RecState>) {
                return c.sid;
            } else {
                return std::nullopt;
            }
        },
        cmd);
}

}  // namespace protocol

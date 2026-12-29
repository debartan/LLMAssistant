#include "session/core.hpp"

#include <cstdio>
#include <cstring>
#include "protocol/encode.hpp"
#include "protocol/limits.hpp"
#include "session/local_screens.hpp"

namespace session {

using namespace screen_model;
using protocol::AudioFmt;

namespace {

// Wi-Fi power save adds up to a DTIM period (100-300 ms) to every message
// from the brain. It stays off while the session is busy and comes back
// after this much quiet.
constexpr uint32_t kActiveWindowMs = 20000;

template <class... Ts>
struct Overload : Ts... {
    using Ts::operator()...;
};
template <class... Ts>
Overload(Ts...) -> Overload<Ts...>;

const char *choice_name(UiEvent::Choice c)
{
    switch (c) {
    case UiEvent::Ok: return "ok";
    case UiEvent::Cancel: return "cancel";
    case UiEvent::Timeout: return "timeout";
    case UiEvent::BackOut: return "back";
    }
    return "ok";
}

const char *wifi_name(WifiState s)
{
    switch (s) {
    case WifiState::Off: return "off";
    case WifiState::Joining: return "joining";
    case WifiState::Up: return "up";
    case WifiState::Failed: return "failed";
    }
    return "?";
}

const char *ws_name(WsState s)
{
    switch (s) {
    case WsState::Off: return "off";
    case WsState::Connecting: return "connecting";
    case WsState::Up: return "up";
    case WsState::Backoff: return "backoff";
    case WsState::Held: return "held";
    }
    return "?";
}

const char *ble_name(BleState s)
{
    switch (s) {
    case BleState::Off: return "off";
    case BleState::Advertising: return "advertising";
    case BleState::Connected: return "connected";
    case BleState::Pairing: return "pairing";
    case BleState::Up: return "up";
    case BleState::Stopped: return "stopped";
    }
    return "?";
}

}  // namespace

SessionCore::SessionCore(Env &env, DeviceInfo info, DeviceSettings settings, Battery battery)
    : env_(env), info_(std::move(info)), settings_(settings), battery_(battery), token_(info_.resume_token)
{
    link_.transport = info_.transport;
}

// ------------------------------------------------------------------ sending

void SessionCore::send(const std::string &json)
{
    last_sent_ms_ = env_.now_ms();
    stats_.tx_msgs++;
    env_.send_text(json);
}

void SessionCore::send_after_audio(const std::string &json)
{
    last_sent_ms_ = env_.now_ms();
    stats_.tx_msgs++;
    env_.send_text_after_audio(json);
}

void SessionCore::send_error(const char *code, const std::string &msg, const char *ref)
{
    stats_.errors_sent++;
    send(protocol::encode_error(code, msg, ref));
}

void SessionCore::send_hello()
{
    protocol::HelloInfo h;
    h.dev = info_.dev;
    h.fw = info_.fw;
    h.model = info_.model;
    h.screen_w = protocol::kScreenW;
    h.screen_h = protocol::kScreenH;
    h.cols = protocol::kScreenCols;
    h.rows = protocol::kScreenRows;
    h.play_buf_ms = protocol::kPlayBufMs;
    h.max_msg = protocol::kMaxJsonBytes;
    h.text_cap = protocol::kTextCapBytes;
    h.rec_lines = protocol::kRecLines;
    h.list_max = protocol::kListMax;
    h.touch = info_.touch;
    h.brightness = settings_.brightness;
    h.volume = settings_.volume;
    h.input_mode = settings_.input_mode;
    h.battery_pct = battery_.pct;
    h.charging = battery_.charging;
    h.usb = battery_.usb;
    h.session = token_;
    h.auth = info_.auth;
    stats_.hellos++;
    send(protocol::encode_hello(h));
}

// --------------------------------------------------------------- lifecycle

void SessionCore::start()
{
    show_local(info_.provisioned ? Local::Boot : Local::Provision);
    env_.ui_post(UiCommand{BatterySet{battery_.pct, battery_.charging, battery_.usb}});
    env_.ui_post(link_set());
}

UiCommand SessionCore::link_set() const
{
    return UiCommand{LinkSet{link_state_for_ui(), link_.transport == Transport::Ble ? LinkKind::Ble : LinkKind::Wifi}};
}

LinkState SessionCore::link_state_for_ui() const
{
    if (welcomed_) {
        return LinkState::Connected;
    }
    if (link_.transport == Transport::Ble) {
        // Advertising, connected and pairing all blink: the brain is not here yet.
        return link_.ble == BleState::Off || link_.ble == BleState::Stopped ? LinkState::Off : LinkState::Connecting;
    }
    if (link_.wifi == WifiState::Failed) {
        return LinkState::Error;
    }
    if (link_.wifi == WifiState::Off) {
        return LinkState::Off;
    }
    return LinkState::Connecting;
}

void SessionCore::on_link_status(const LinkStatus &s)
{
    link_ = s;
    env_.ui_post(link_set());
    // The passkey screen follows the transport's pairing state, over
    // whatever was showing, and goes away by itself.
    const bool pairing = s.transport == Transport::Ble && s.ble == BleState::Pairing;
    if (pairing && local_ != Local::Pairing && local_ != Local::Settings) {
        enter_pairing();
    } else if (pairing && local_ == Local::Pairing) {
        show_local(Local::Pairing);  // the passkey may have changed
    } else if (!pairing && local_ == Local::Pairing) {
        leave_pairing();
    }
    if (local_ == Local::Disconnected) {
        update_disconnected_text();
    }
}

void SessionCore::on_link_error(const char *code, const char *msg)
{
    stats_.bad++;
    if (link_up_) {
        send_error(code, msg, nullptr);
    }
}

void SessionCore::on_link_up()
{
    link_up_ = true;
    welcomed_ = false;
    bye_note_.clear();
    last_rx_ms_ = last_sent_ms_ = last_activity_ms_ = env_.now_ms();
    keepalive_ms_ = protocol::kDefaultKeepaliveS * 1000;
    send_hello();
    if (local_ == Local::Boot) {
        show_local(Local::Disconnected);
    } else if (local_ == Local::Disconnected) {
        update_disconnected_text();
    }
}

void SessionCore::on_link_down()
{
    const bool was_up = link_up_;
    link_up_ = false;
    welcomed_ = false;
    stop_capture();
    if (play_.active) {
        play_.active = false;
        env_.playback_flush();
    }
    update_low_latency();
    brain_screen_.reset();
    brain_sid_ = 0;
    ids_.clear();
    pid_ = 0;
    env_.ui_post(link_set());
    if (local_ == Local::Settings) {
        behind_settings_ = Local::Disconnected;
    } else if (local_ == Local::Pairing) {
        behind_pairing_ = Local::Disconnected;
    } else if (was_up || local_ == Local::None) {
        show_local(Local::Disconnected);
    }
}

// --------------------------------------------------------------- incoming

void SessionCore::on_text(std::string_view json)
{
    last_rx_ms_ = env_.now_ms();
    stats_.rx_msgs++;
    protocol::Decoded d = protocol::decode(json);
    switch (d.status) {
    case protocol::Decoded::TooBig:
        stats_.bad++;
        send_error("too_big", d.detail, nullptr);
        return;
    case protocol::Decoded::BadJson:
        stats_.bad++;
        send_error("bad_json", d.detail, nullptr);
        return;
    case protocol::Decoded::BadField:
        stats_.bad++;
        send_error("bad_field", d.detail, d.type.empty() ? nullptr : d.type.c_str());
        return;
    case protocol::Decoded::Ok:
        break;
    }
    // Keepalive and clock traffic is not activity: it must not keep Wi-Fi
    // power save off.
    if (!std::holds_alternative<protocol::Pong>(d.msg) && !std::holds_alternative<protocol::Ping>(d.msg) &&
        !std::holds_alternative<protocol::TimeMsg>(d.msg)) {
        touch_activity();
    }
    handle(d.msg);
}

void SessionCore::on_text_too_big(std::size_t len)
{
    last_rx_ms_ = env_.now_ms();
    stats_.rx_msgs++;
    stats_.bad++;
    send_error("too_big", std::to_string(len) + " > " + std::to_string(protocol::kMaxJsonBytes), nullptr);
}

void SessionCore::on_audio(const uint8_t *data, std::size_t len)
{
    last_rx_ms_ = env_.now_ms();
    stats_.rx_audio++;
    protocol::AudioHeader h;
    const uint8_t *payload = nullptr;
    std::size_t payload_len = 0;
    if (!protocol::unpack_audio(data, len, h, payload, payload_len)) {
        stats_.bad++;
        send_error("bad_audio", "bad frame of " + std::to_string(len) + " bytes", nullptr);
        return;
    }
    if (!play_.active || h.stream != play_.stream || h.fmt != play_.fmt || payload_len == 0) {
        stats_.rx_audio_dropped++;
        return;
    }
    play_.frames++;
    if (trace_.first_rx_ms == 0) {
        trace_.first_rx_ms = last_rx_ms_;
    }
    last_activity_ms_ = last_rx_ms_;
    env_.playback_push(payload, payload_len);
}

void SessionCore::handle(protocol::Incoming &msg)
{
    using namespace protocol;
    std::visit(
        Overload{
            [&](Welcome &w) {
                if (w.proto != kProtoVersion) {
                    send_error("proto", "unsupported proto " + std::to_string(w.proto), "welcome");
                    env_.link_hold(60000);
                    return;
                }
                const bool resumed = w.resumed && !token_.empty() && w.session == token_;
                welcomed_ = true;
                token_ = w.session;
                keepalive_ms_ = w.keepalive_s * 1000;
                mic_fmt_ = w.mic;
                stats_.welcomes++;
                if (resumed) {
                    stats_.resumes++;
                }
                if (w.has_time) {
                    set_clock(w.time, w.tz_offset_min);
                }
                env_.ui_post(link_set());
                update_low_latency();
                if (local_ == Local::Disconnected) {
                    update_disconnected_text();
                }
            },
            [&](Bye &b) {
                welcomed_ = false;
                update_low_latency();
                bye_note_ = "brain said: " + b.reason;
                // busy: another connection holds the brain (or a probe is
                // running); try again soon. auth/proto: nothing changes by itself.
                env_.link_hold(b.reason == "busy" ? 5000 : 60000);
                if (local_ != Local::Settings) {
                    show_local(Local::Disconnected);
                }
            },
            [&](Ping &p) { send(encode_pong(p.has_ts, p.ts)); },
            [&](Pong &) {},
            [&](TimeMsg &t) { set_clock(t.time, t.tz_offset_min); },
            [&](ErrorMsg &e) {
                // Section 7: a brain error with show:true is toasted locally
                // (pid 0). Never cover a pending brain popup: the toast would
                // replace it in the ui's screen and its timeout would hide it,
                // leaving the brain waiting on a pid the user can no longer
                // answer. The brain applies the same rule to its own toasts.
                if (e.show && pid_ == 0) {
                    Popup p;
                    p.pid = 0;
                    p.kind = Popup::Toast;
                    p.text = e.msg.empty() ? "Error" : e.msg;
                    p.timeout_ms = 1500;
                    p.shown_at_ms = env_.now_ms();
                    env_.ui_post(UiCommand{PopupShow{std::move(p)}});
                }
            },
            [&](MicStart &m) {
                stop_capture();
                capture_.source = CaptureSource::Brain;
                capture_.stream = m.stream;
                env_.capture_start(m.fmt, m.stream, false);
                update_low_latency();
            },
            [&](MicStop &m) {
                if (capture_.source == CaptureSource::Brain && capture_.stream == m.stream) {
                    stop_capture();
                }
            },
            [&](AudioPlay &a) {
                if (play_.active) {
                    env_.playback_flush();
                }
                play_ = Playback{};
                play_.active = true;
                play_.stream = a.stream;
                play_.fmt = a.fmt;
                play_.last_report_ms = env_.now_ms();
                trace_.play_cmd_ms = play_.last_report_ms;
                trace_.first_rx_ms = trace_.play_start_ms = trace_.end_cmd_ms = trace_.done_ms = trace_.stopped_ms = 0;
                env_.playback_begin(a.fmt, a.preroll_ms);
                update_low_latency();
            },
            [&](AudioEnd &a) {
                if (play_.active && a.stream == play_.stream) {
                    play_.ended = true;
                    trace_.end_cmd_ms = env_.now_ms();
                    env_.playback_end();
                }
            },
            [&](AudioStop &a) {
                if (!play_.active || (a.has_stream && a.stream != play_.stream)) {
                    return;
                }
                const PlaybackStatus st = env_.playback_status();
                env_.playback_flush();
                trace_.stopped_ms = env_.now_ms();
                report_audio("stopped", st);
                finish_playback();
            },
            [&](SettingsSet &s) {
                SettingsSet changed;
                if (s.brightness && *s.brightness != settings_.brightness) {
                    settings_.brightness = *s.brightness;
                    env_.apply_brightness(settings_.brightness);
                    changed.brightness = settings_.brightness;
                }
                if (s.volume && *s.volume != settings_.volume) {
                    settings_.volume = *s.volume;
                    env_.apply_volume(settings_.volume);
                    changed.volume = settings_.volume;
                }
                if (s.input_mode) {
                    // Touch-only on a unit without a touch controller would
                    // leave it deaf: clamp to both and tell the brain what was
                    // applied, even when the stored value did not move.
                    const protocol::InputMode want =
                        (*s.input_mode == protocol::InputMode::Touch && !info_.touch) ? protocol::InputMode::Both
                                                                                       : *s.input_mode;
                    const bool differs = want != settings_.input_mode;
                    if (differs) {
                        settings_.input_mode = want;
                        env_.apply_input_mode(settings_.input_mode);
                    }
                    if (differs || want != *s.input_mode) {
                        changed.input_mode = settings_.input_mode;
                    }
                }
                if (!changed.empty()) {
                    send(encode_ev_settings(changed));
                    if (local_ == Local::Settings) {
                        show_local(Local::Settings);
                    }
                }
            },
            [&](ScreenCommand &c) { handle_screen_command(c.cmd); },
            [&](Unknown &) { stats_.unknown++; },
        },
        msg);
}

void SessionCore::handle_screen_command(UiCommand &cmd)
{
    const uint32_t now = env_.now_ms();
    if (auto *show = std::get_if<Show>(&cmd)) {
        brain_sid_ = show->screen.sid;
        ids_.clear();
        if (const auto *l = show->screen.list()) {
            for (const auto &it : l->items) {
                ids_.push_back(it.id);
            }
        }
        // Section 3: the popup is an overlay, not part of the page. A new
        // screen keeps it (the reference DeviceModel does the same); only
        // popup.hide, a choice, a timeout or the link going down remove it,
        // so pid_ stays answerable and the ui re-installs the same dialog.
        if (brain_screen_ && brain_screen_->popup && !show->screen.popup) {
            show->screen.popup = brain_screen_->popup;
        }
        brain_screen_ = show->screen;
        if (local_ == Local::Settings || local_ == Local::Pairing) {
            // Section 4: the local screen stays up. The brain's screen waits
            // behind it (its updates keep landing in brain_screen_);
            // leave_settings / leave_pairing show it, leave_settings with the
            // ev.local null that makes the brain resync.
            return;
        }
        local_ = Local::None;
        env_.ui_post(std::move(cmd));
        return;
    }
    if (auto *p = std::get_if<PopupShow>(&cmd)) {
        p->popup.shown_at_ms = now;
        pid_ = p->popup.pid;
        if (brain_screen_) {
            apply(*brain_screen_, cmd, now);
        }
        env_.ui_post(std::move(cmd));
        return;
    }
    if (auto *h = std::get_if<PopupHide>(&cmd)) {
        if (h->pid == pid_) {
            pid_ = 0;
        } else {
            stats_.stale++;
        }
        if (brain_screen_) {
            apply(*brain_screen_, cmd, now);
        }
        env_.ui_post(std::move(cmd));
        return;
    }
    if (std::holds_alternative<StatusSet>(cmd)) {
        env_.ui_post(std::move(cmd));
        return;
    }
    const auto sid = protocol::command_sid(cmd);
    if (!sid || *sid != brain_sid_ || !brain_screen_) {
        stats_.stale++;  // section 3: silently ignored, the brain resyncs
        return;
    }
    if (const auto *items = std::get_if<ListItems>(&cmd)) {
        ids_.clear();
        for (const auto &it : items->items) {
            ids_.push_back(it.id);
        }
    }
    apply(*brain_screen_, cmd, now);
    env_.ui_post(std::move(cmd));
}

// ----------------------------------------------------------- local screens

Screen SessionCore::local_screen_for(Local which) const
{
    switch (which) {
    case Local::Boot: return boot_screen();
    case Local::Provision: return provisioning_screen();
    case Local::Disconnected: return disconnected_screen(link_, info_.brain_uri, bye_note_);
    case Local::Settings: return settings_screen(settings_);
    case Local::Pairing: return pairing_screen(link_);
    case Local::None: break;
    }
    return boot_screen();
}

void SessionCore::show_local(Local which)
{
    if (which == Local::None) {
        return;
    }
    local_ = which;
    env_.ui_post(UiCommand{Show{local_screen_for(which)}});
}

void SessionCore::update_disconnected_text()
{
    std::string note = bye_note_;
    if (link_up_ && !welcomed_ && note.empty()) {
        note = "waiting for welcome";
    }
    env_.ui_post(UiCommand{TextBody{kSidDisconnected, disconnected_body(link_, info_.brain_uri, note)}});
}

void SessionCore::open_settings()
{
    if (local_ != Local::Settings) {
        enter_settings();
    }
}

void SessionCore::enter_settings()
{
    behind_settings_ = local_;
    show_local(Local::Settings);
    if (welcomed_) {
        send(protocol::encode_ev_local("settings"));
    }
}

void SessionCore::leave_settings()
{
    local_ = Local::None;
    if (welcomed_ && brain_screen_) {
        env_.ui_post(UiCommand{Show{*brain_screen_}});
        send(protocol::encode_ev_local(nullptr));
    } else if (!info_.provisioned) {
        show_local(Local::Provision);
    } else if (behind_settings_ != Local::None && behind_settings_ != Local::Settings) {
        show_local(behind_settings_);
    } else {
        show_local(Local::Disconnected);
    }
    behind_settings_ = Local::None;
}

void SessionCore::enter_pairing()
{
    behind_pairing_ = local_;
    show_local(Local::Pairing);
}

void SessionCore::leave_pairing()
{
    local_ = Local::None;
    if (welcomed_ && brain_screen_) {
        env_.ui_post(UiCommand{Show{*brain_screen_}});
    } else if (behind_pairing_ != Local::None && behind_pairing_ != Local::Pairing) {
        show_local(behind_pairing_);
    } else {
        show_local(Local::Disconnected);
    }
    behind_pairing_ = Local::None;
}

void SessionCore::settings_select(int idx)
{
    protocol::SettingsSet changed;
    switch (idx) {
    case kSettingsInput: {
        int next = (static_cast<int>(settings_.input_mode) + 1) % 3;
        if (next == static_cast<int>(protocol::InputMode::Touch) && !info_.touch) {
            next = static_cast<int>(protocol::InputMode::Both);  // no controller: touch-only would leave the device deaf
        }
        settings_.input_mode = static_cast<protocol::InputMode>(next);
        env_.apply_input_mode(settings_.input_mode);
        changed.input_mode = settings_.input_mode;
        break;
    }
    case kSettingsBrightness:
        settings_.brightness = static_cast<uint8_t>(settings_.brightness >= 100 ? 10 : settings_.brightness + 10);
        env_.apply_brightness(settings_.brightness);
        changed.brightness = settings_.brightness;
        break;
    case kSettingsVolume:
        settings_.volume = static_cast<uint8_t>(settings_.volume >= 100 ? 0 : settings_.volume + 10);
        env_.apply_volume(settings_.volume);
        changed.volume = settings_.volume;
        break;
    case kSettingsMicGain:
        settings_.mic_gain_db = static_cast<uint8_t>(settings_.mic_gain_db >= 42 ? 0 : settings_.mic_gain_db + 6);
        env_.apply_mic_gain(settings_.mic_gain_db);
        break;
    case kSettingsBack:
        leave_settings();
        return;
    default:
        return;
    }
    env_.ui_post(UiCommand{ListItemSet{kSidSettings, static_cast<int16_t>(idx), std::nullopt, settings_value(settings_, idx)}});
    if (welcomed_ && !changed.empty()) {
        send(protocol::encode_ev_settings(changed));
    }
}

void SessionCore::refresh()
{
    if (local_ != Local::None) {
        show_local(local_);
    } else if (brain_screen_) {
        env_.ui_post(UiCommand{Show{*brain_screen_}});
    } else {
        show_local(Local::Disconnected);
    }
    env_.ui_post(link_set());
    env_.ui_post(UiCommand{BatterySet{battery_.pct, battery_.charging, battery_.usb}});
    last_minute_ = -1;
}

// ------------------------------------------------------------------ input

void SessionCore::on_ui_event(const UiEvent &ev)
{
    touch_activity();
    switch (ev.kind) {
    case UiEvent::OpenSettings:
        if (local_ != Local::Settings) {
            enter_settings();
        }
        return;
    case UiEvent::Select:
        if (ev.sid == kSidSettings) {
            settings_select(ev.idx);
        } else if (welcomed_ && ev.sid == brain_sid_ && brain_sid_ != 0) {
            const std::string id = (ev.idx >= 0 && static_cast<std::size_t>(ev.idx) < ids_.size()) ? ids_[ev.idx] : "";
            send(protocol::encode_ev_select(ev.sid, ev.idx, id));
        }
        return;
    case UiEvent::KeyPress:
        if (ev.sid == kSidSettings) {
            if (ev.key == Key::Back) {
                leave_settings();
            }
        } else if (!is_local_sid(ev.sid) && welcomed_ && ev.sid == brain_sid_) {
            send(protocol::encode_ev_key(ev.sid, key_name(ev.key)));
        }
        return;
    case UiEvent::Tap:
        if (!is_local_sid(ev.sid) && welcomed_ && ev.sid == brain_sid_) {
            send(protocol::encode_ev_tap(ev.sid, ev.x, ev.y));
        }
        return;
    case UiEvent::PopupChoice: {
        UiCommand hide{PopupHide{ev.pid}};
        if (brain_screen_) {
            apply(*brain_screen_, hide, env_.now_ms());
        }
        env_.ui_post(std::move(hide));
        if (ev.pid != 0 && ev.pid == pid_) {
            pid_ = 0;
            if (welcomed_) {
                send(protocol::encode_ev_popup(ev.pid, choice_name(ev.choice)));
            }
        }
        return;
    }
    case UiEvent::PttStart:
        if (welcomed_ && ev.sid == brain_sid_ && !is_local_sid(ev.sid)) {
            ptt_start();
        }
        return;
    case UiEvent::PttStop:
        ptt_stop();
        return;
    }
}

void SessionCore::ptt_start()
{
    if (capture_.source != CaptureSource::None) {
        return;
    }
    const uint8_t stream = next_ptt_stream_;
    next_ptt_stream_ = stream >= protocol::kDeviceStreamMax ? protocol::kDeviceStreamMin : static_cast<uint8_t>(stream + 1);
    capture_.source = CaptureSource::Ptt;
    capture_.stream = stream;
    trace_ = Trace{};
    trace_.ptt_start_ms = env_.now_ms();
    // The start goes into the control ring before the capture task can push
    // a single frame of this stream into the audio ring; the link drains
    // control first, so the brain always sees ev.ptt start ahead of the
    // pre-roll (it drops frames for a stream it does not know yet).
    send(protocol::encode_ev_ptt(brain_sid_, true, stream));
    env_.capture_start(mic_fmt_, stream, true);
    update_low_latency();
}

void SessionCore::ptt_stop()
{
    if (capture_.source != CaptureSource::Ptt) {
        return;
    }
    const uint8_t stream = capture_.stream;
    trace_.ptt_stop_ms = env_.now_ms();
    stop_capture();
    if (welcomed_ && brain_sid_ != 0) {
        // Behind the frames of this stream that are still queued for the link.
        send_after_audio(protocol::encode_ev_ptt(brain_sid_, false, stream));
    }
}

void SessionCore::stop_capture()
{
    if (capture_.source == CaptureSource::None) {
        return;
    }
    capture_ = Capture{};
    env_.capture_stop();
    update_low_latency();
}

// ------------------------------------------------------------------ audio

void SessionCore::report_audio(const char *state, const PlaybackStatus &st)
{
    send(protocol::encode_ev_audio(play_.stream, state, st.played_ms, st.buffered_ms));
}

void SessionCore::finish_playback()
{
    play_.active = false;
    update_low_latency();
}

void SessionCore::touch_activity()
{
    last_activity_ms_ = env_.now_ms();
    update_low_latency();
}

void SessionCore::update_low_latency()
{
    const bool busy = capture_.source != CaptureSource::None || play_.active ||
                      env_.now_ms() - last_activity_ms_ < kActiveWindowMs;
    const bool want = welcomed_ && busy;
    if (want != low_latency_) {
        low_latency_ = want;
        env_.link_low_latency(want);
    }
}

void SessionCore::tick_audio(uint32_t now)
{
    if (!play_.active) {
        return;
    }
    const PlaybackStatus st = env_.playback_status();
    if (trace_.play_start_ms == 0 && st.started_ms != 0) {
        trace_.play_start_ms = st.started_ms;
    }
    if (st.underruns > play_.underruns) {
        play_.underruns = st.underruns;
        report_audio("underrun", st);
        play_.last_report_ms = now;
    }
    if (play_.ended && !st.active) {
        trace_.done_ms = now;
        report_audio("done", st);
        finish_playback();
        return;
    }
    if (st.playing && now - play_.last_report_ms >= protocol::kAudioReportMs) {
        play_.last_report_ms = now;
        report_audio("playing", st);
    }
}

// --------------------------------------------------------------- keepalive

void SessionCore::tick_keepalive(uint32_t now)
{
    if (!link_up_) {
        return;
    }
    if (now - last_rx_ms_ >= keepalive_ms_ * protocol::kKeepaliveMisses) {
        stats_.keepalive_drops++;
        last_rx_ms_ = now;
        env_.link_reconnect();
        return;
    }
    if (now - last_sent_ms_ >= keepalive_ms_) {
        stats_.pings_sent++;
        send(protocol::encode_ping(true, now));
    }
}

// ------------------------------------------------------------------ clock

void SessionCore::set_clock(int64_t epoch_s, int tz_offset_min)
{
    wall_valid_ = true;
    wall_base_s_ = epoch_s;
    wall_base_ms_ = env_.now_ms();
    tz_min_ = tz_offset_min;
    last_minute_ = -1;
    env_.set_wall_clock(epoch_s, tz_offset_min);
    tick_clock(wall_base_ms_);
}

void SessionCore::tick_clock(uint32_t now)
{
    if (!wall_valid_) {
        return;
    }
    const int64_t epoch = wall_base_s_ + static_cast<int64_t>((now - wall_base_ms_) / 1000);
    const int64_t local = epoch + static_cast<int64_t>(tz_min_) * 60;
    const int minute = static_cast<int>((local / 60) % 1440);
    if (minute != last_minute_) {
        last_minute_ = minute;
        env_.ui_post(UiCommand{ClockSet{true, static_cast<uint8_t>(minute / 60), static_cast<uint8_t>(minute % 60)}});
    }
}

// ---------------------------------------------------------------- battery

void SessionCore::on_battery(const Battery &b)
{
    battery_ = b;
    env_.ui_post(UiCommand{BatterySet{b.pct, b.charging, b.usb}});
    if (welcomed_) {
        tick_battery(env_.now_ms());
    }
}

// ev.battery goes out on a 5 % step or a plug/unplug, at most once a minute
// (section 4). A change that lands inside the minute is not dropped:
// battery_ holds the latest reading and tick() sends it when the minute is
// up. (The power task only posts when the PMU reading moves, which on a
// resting cell can be minutes apart, so waiting for the next post is not an
// option.)
void SessionCore::tick_battery(uint32_t now)
{
    const Battery &b = battery_;
    const int delta = b.pct - battery_reported_.pct;
    const bool changed = !battery_ever_reported_ || delta >= 5 || delta <= -5 ||
                         b.charging != battery_reported_.charging || b.usb != battery_reported_.usb;
    if (changed && (!battery_ever_reported_ || now - battery_report_ms_ >= 60000)) {
        battery_reported_ = b;
        battery_ever_reported_ = true;
        battery_report_ms_ = now;
        send(protocol::encode_ev_battery(b.pct, b.charging, b.usb));
    }
}

// ------------------------------------------------------------------- tick

void SessionCore::tick()
{
    const uint32_t now = env_.now_ms();
    tick_keepalive(now);
    tick_audio(now);
    tick_clock(now);
    if (welcomed_ && battery_ever_reported_) {
        tick_battery(now);  // only a reading the gate held back; the first one is never held
    }
    update_low_latency();
}

// ------------------------------------------------------------------- dump

std::string SessionCore::dump() const
{
    std::string out(1536, char(0));
    const int n = std::snprintf(out.data(), out.size(),
                  "link: wifi %s ssid \"%s\" ip %s (%s); ws %s backoff %lu ms; transport %s, welcomed %s, token \"%s\"\n"
                  "screen: local %d, brain sid %u (%u ids), popup pid %u; keepalive %lu ms, last rx %lu ms ago, last tx %lu ms ago\n"
                  "capture: source %d stream %u; playback: active %d stream %u ended %d frames %lu\n"
                  "settings: brightness %u volume %u gain %u input %s; battery %d%% charging %d usb %d\n"
                  "stats: rx %lu msgs %lu audio (%lu dropped), tx %lu, errors %lu, stale %lu, unknown %lu, bad %lu, "
                  "pings %lu, keepalive drops %lu, hellos %lu, welcomes %lu, resumes %lu\n",
                  wifi_name(link_.wifi), link_.ssid, link_.ip, link_.wifi_detail, ws_name(link_.ws),
                  static_cast<unsigned long>(link_.backoff_ms), link_up_ ? "up" : "down", welcomed_ ? "yes" : "no",
                  token_.c_str(), static_cast<int>(local_), brain_sid_, static_cast<unsigned>(ids_.size()), pid_,
                  static_cast<unsigned long>(keepalive_ms_), static_cast<unsigned long>(env_.now_ms() - last_rx_ms_),
                  static_cast<unsigned long>(env_.now_ms() - last_sent_ms_), static_cast<int>(capture_.source),
                  capture_.stream, play_.active ? 1 : 0, play_.stream, play_.ended ? 1 : 0,
                  static_cast<unsigned long>(play_.frames), settings_.brightness, settings_.volume,
                  settings_.mic_gain_db, protocol::input_mode_name(settings_.input_mode), battery_.pct,
                  battery_.charging ? 1 : 0, battery_.usb ? 1 : 0, static_cast<unsigned long>(stats_.rx_msgs),
                  static_cast<unsigned long>(stats_.rx_audio), static_cast<unsigned long>(stats_.rx_audio_dropped),
                  static_cast<unsigned long>(stats_.tx_msgs), static_cast<unsigned long>(stats_.errors_sent),
                  static_cast<unsigned long>(stats_.stale), static_cast<unsigned long>(stats_.unknown),
                  static_cast<unsigned long>(stats_.bad), static_cast<unsigned long>(stats_.pings_sent),
                  static_cast<unsigned long>(stats_.keepalive_drops), static_cast<unsigned long>(stats_.hellos),
                  static_cast<unsigned long>(stats_.welcomes), static_cast<unsigned long>(stats_.resumes));
    out.resize(n > 0 && static_cast<std::size_t>(n) < out.size() ? static_cast<std::size_t>(n) : 0);
    char t[256];
    std::snprintf(t, sizeof(t),
                  "turn: ptt_start %lu ptt_stop %lu play_cmd %lu first_rx %lu play_start %lu end %lu done %lu stopped %lu\n",
                  static_cast<unsigned long>(trace_.ptt_start_ms), static_cast<unsigned long>(trace_.ptt_stop_ms),
                  static_cast<unsigned long>(trace_.play_cmd_ms), static_cast<unsigned long>(trace_.first_rx_ms),
                  static_cast<unsigned long>(trace_.play_start_ms), static_cast<unsigned long>(trace_.end_cmd_ms),
                  static_cast<unsigned long>(trace_.done_ms), static_cast<unsigned long>(trace_.stopped_ms));
    out += t;
    if (link_.transport == Transport::Ble) {
        std::snprintf(t, sizeof(t), "ble: %s name \"%s\" peer %s mtu %u bonds %u encrypted %d passkey %06lu\n",
                      ble_name(link_.ble), link_.name, link_.peer[0] ? link_.peer : "-", link_.mtu, link_.bonds,
                      link_.encrypted ? 1 : 0, static_cast<unsigned long>(link_.passkey));
        out += t;
    }
    return out;
}

}  // namespace session

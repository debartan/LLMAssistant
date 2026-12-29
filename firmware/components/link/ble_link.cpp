#include "link/ble_link.hpp"

#include <cstdio>
#include <cstring>
#include <new>
#include "core/log.hpp"
#include "core/psram.hpp"
#include "esp_random.h"
#include "host/ble_att.h"
#include "host/ble_gap.h"
#include "host/ble_gatt.h"
#include "host/ble_hs.h"
#include "host/ble_hs_mbuf.h"
#include "host/ble_sm.h"
#include "host/ble_store.h"
#include "host/util/util.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "os/os_mbuf.h"
#include "protocol/limits.hpp"
#include "sdkconfig.h"
#include "services/bas/ble_svc_bas.h"
#include "services/dis/ble_svc_dis.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"

extern "C" void ble_store_config_init(void);

namespace brainlink {

namespace {

const char *TAG = "ble";
constexpr uint32_t kSendTimeoutMs = 4000;        // a stalled central drops the message, not the link
constexpr uint16_t kConnNone = BLE_HS_CONN_HANDLE_NONE;
constexpr uint8_t kHciRemoteUserTerminated = 0x13;  // BLE_ERR_REM_USER_CONN_TERM
constexpr uint16_t kAdvItvlMin = 0x00A0;         // 100 ms
constexpr uint16_t kAdvItvlMax = 0x00F0;         // 150 ms
constexpr std::size_t kRxBufBytes = protocol::kBleReassemblyBytes;  // the larger of the two channel limits

BleLink *g_self = nullptr;

uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

// UUIDs from brain/pocket_brain/protocol/ble.py (b5a3f0xx-7d2e-4c93-9a41-
// 3e1f6d2c8b10), least significant byte first as NimBLE stores them.
#define POCKET_UUID(lo) \
    BLE_UUID128_INIT(0x10, 0x8b, 0x2c, 0x6d, 0x1f, 0x3e, 0x41, 0x9a, 0x93, 0x4c, 0x2e, 0x7d, lo, 0xf0, 0xa3, 0xb5)

const ble_uuid128_t kSvcUuid = POCKET_UUID(0xa0);
const ble_uuid128_t kCtrlTxUuid = POCKET_UUID(0xa1);
const ble_uuid128_t kCtrlRxUuid = POCKET_UUID(0xa2);
const ble_uuid128_t kAudioTxUuid = POCKET_UUID(0xa3);
const ble_uuid128_t kAudioRxUuid = POCKET_UUID(0xa4);
const ble_uuid128_t kInfoUuid = POCKET_UUID(0xa5);

uint16_t g_ctrl_tx = 0;
uint16_t g_ctrl_rx = 0;
uint16_t g_audio_tx = 0;
uint16_t g_audio_rx = 0;
uint16_t g_info = 0;

// Encrypted and authenticated (passkey) access only, on every characteristic
// and on the subscription descriptors of the notifying ones.
constexpr ble_gatt_chr_flags kNotifyFlags =
    BLE_GATT_CHR_F_NOTIFY | BLE_GATT_CHR_F_NOTIFY_INDICATE_ENC | BLE_GATT_CHR_F_NOTIFY_INDICATE_AUTHEN;
constexpr ble_gatt_chr_flags kWriteFlags =
    BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_WRITE_ENC | BLE_GATT_CHR_F_WRITE_AUTHEN;
constexpr ble_gatt_chr_flags kReadFlags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC | BLE_GATT_CHR_F_READ_AUTHEN;

int access_cb(uint16_t, uint16_t attr, ble_gatt_access_ctxt *ctxt, void *)
{
    return g_self ? g_self->on_access(attr, ctxt) : BLE_ATT_ERR_UNLIKELY;
}

int gap_cb(ble_gap_event *ev, void *) { return g_self ? g_self->on_gap(ev) : 0; }

void sync_cb()
{
    if (g_self) {
        g_self->on_host_sync();
    }
}

void reset_cb(int reason)
{
    if (g_self) {
        g_self->on_host_reset(reason);
    }
}

void host_task(void *)
{
    nimble_port_run();              // returns when nimble_port_stop() is called
    nimble_port_freertos_deinit();  // deletes this task
}

const ble_gatt_chr_def kChrs[] = {
    {.uuid = &kCtrlTxUuid.u, .access_cb = access_cb, .flags = kNotifyFlags, .val_handle = &g_ctrl_tx},
    {.uuid = &kCtrlRxUuid.u, .access_cb = access_cb, .flags = kWriteFlags, .val_handle = &g_ctrl_rx},
    {.uuid = &kAudioTxUuid.u, .access_cb = access_cb, .flags = kNotifyFlags, .val_handle = &g_audio_tx},
    {.uuid = &kAudioRxUuid.u, .access_cb = access_cb, .flags = kWriteFlags, .val_handle = &g_audio_rx},
    {.uuid = &kInfoUuid.u, .access_cb = access_cb, .flags = kReadFlags, .val_handle = &g_info},
    {},
};

const ble_gatt_svc_def kSvcs[] = {
    {.type = BLE_GATT_SVC_TYPE_PRIMARY, .uuid = &kSvcUuid.u, .characteristics = kChrs},
    {},
};

void format_addr(char out[18], const ble_addr_t &a)
{
    std::snprintf(out, 18, "%02x:%02x:%02x:%02x:%02x:%02x", a.val[5], a.val[4], a.val[3], a.val[2], a.val[1], a.val[0]);
}

bool parse_addr(const char *s, ble_addr_t &out)
{
    unsigned b[6];
    if (std::sscanf(s, "%2x:%2x:%2x:%2x:%2x:%2x", &b[0], &b[1], &b[2], &b[3], &b[4], &b[5]) != 6) {
        return false;
    }
    for (int i = 0; i < 6; i++) {
        out.val[5 - i] = static_cast<uint8_t>(b[i]);
    }
    return true;
}

}  // namespace

// Per-channel reassembly on the host task.
struct BleLink::Rx {
    uint8_t *ctrl_buf = nullptr;
    uint8_t *audio_buf = nullptr;
    protocol::BleReassembler ctrl;
    protocol::BleReassembler audio;

    Rx(uint8_t *c, uint8_t *a)
        : ctrl_buf(c), audio_buf(a), ctrl(c, protocol::kBleReassemblyBytes, protocol::kMaxAudioBytes),
          audio(a, protocol::kBleReassemblyBytes, protocol::kMaxAudioBytes)
    {
    }
    void reset()
    {
        ctrl.reset();
        audio.reset();
    }
};

// ------------------------------------------------------------------ start

core::Result<void> BleLink::start(const Config &cfg)
{
    cfg_ = cfg;
    sink_ = cfg.sink;
    g_self = this;
    status_.transport = Transport::Ble;
    std::snprintf(name_, sizeof(name_), "%s", cfg.name.empty() ? "pocket" : cfg.name.c_str());
    std::strncpy(status_.name, name_, sizeof(status_.name) - 1);

    CORE_TRY(tx_.init());
    frag_buf_ = new (std::nothrow) uint8_t[protocol::kBleMtu];
    auto *cbuf = static_cast<uint8_t *>(core::psram_malloc(kRxBufBytes));
    auto *abuf = static_cast<uint8_t *>(core::psram_malloc(kRxBufBytes));
    if (!frag_buf_ || !cbuf || !abuf) {
        return ESP_ERR_NO_MEM;
    }
    rx_ = new (std::nothrow) Rx(cbuf, abuf);
    if (!rx_) {
        return ESP_ERR_NO_MEM;
    }
    build_info();

    esp_timer_create_args_t targs = {};
    targs.callback = [](void *arg) { static_cast<BleLink *>(arg)->on_hold_timer(); };
    targs.arg = this;
    targs.name = "ble_hold";
    CORE_CHECK(esp_timer_create(&targs, &hold_timer_));

    CORE_CHECK(nimble_port_init());  // controller + host; the host memory sits in PSRAM (sdkconfig)

    ble_hs_cfg.reset_cb = reset_cb;
    ble_hs_cfg.sync_cb = sync_cb;
    ble_hs_cfg.store_status_cb = ble_store_util_status_rr;  // make room by dropping the oldest bond
    ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_DISP_ONLY;         // the device shows the passkey
    ble_hs_cfg.sm_bonding = 1;
    ble_hs_cfg.sm_mitm = 1;
    ble_hs_cfg.sm_sc = 1;
    ble_hs_cfg.sm_our_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.sm_their_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;

    ble_svc_gap_init();
    ble_svc_gatt_init();
    ble_svc_bas_init();
    ble_svc_dis_init();
    int rc = ble_gatts_count_cfg(kSvcs);
    if (rc == 0) {
        rc = ble_gatts_add_svcs(kSvcs);
    }
    if (rc != 0) {
        LOG_E(TAG, "gatt service registration failed: %d", rc);
        return ESP_FAIL;
    }
    rc = ble_svc_gap_device_name_set(name_);
    if (rc != 0) {
        LOG_W(TAG, "device name: %d", rc);
    }
    (void)ble_svc_dis_model_number_set(cfg_.model.c_str());
#if CONFIG_BT_NIMBLE_SVC_DIS_FIRMWARE_REVISION
    (void)ble_svc_dis_firmware_revision_set(cfg_.fw.c_str());
#endif
#if CONFIG_BT_NIMBLE_SVC_DIS_MANUFACTURER_NAME
    (void)ble_svc_dis_manufacturer_name_set("pocket");
#endif
    ble_att_set_preferred_mtu(protocol::kBleMtu);
    ble_store_config_init();  // bonds in NVS

    if (xTaskCreatePinnedToCore(&BleLink::tx_entry, "link_tx", 4096, this, 6, &tx_task_, 0) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    tx_.set_consumer(tx_task_);
    nimble_port_freertos_init(host_task);
    started_.store(true);
    LOG_I(TAG, "started: name \"%s\", service %s", name_, "b5a3f0a0-7d2e-4c93-9a41-3e1f6d2c8b10");
    return core::Result<void>::success();
}

void BleLink::build_info()
{
    char buf[320];
    std::snprintf(buf, sizeof(buf),
                  "{\"t\":\"info\",\"proto\":%d,\"dev\":\"%s\",\"fw\":\"%s\",\"model\":\"%s\",\"name\":\"%s\","
                  "\"max_msg\":%u,\"max_audio\":%u,\"mtu\":%u,\"mic\":[\"pcm16\",\"adpcm\"],\"spk\":[\"pcm16\",\"adpcm\"]}",
                  protocol::kProtoVersion, cfg_.dev.c_str(), cfg_.fw.c_str(), cfg_.model.c_str(), name_,
                  static_cast<unsigned>(protocol::kMaxJsonBytes), static_cast<unsigned>(protocol::kMaxAudioBytes),
                  static_cast<unsigned>(protocol::kBleMtu));
    info_json_ = buf;
}

// ------------------------------------------------------------- host events

void BleLink::on_host_sync()
{
    int rc = ble_hs_util_ensure_addr(0);
    if (rc == 0) {
        rc = ble_hs_id_infer_auto(0, &own_addr_type_);
    }
    if (rc != 0) {
        LOG_E(TAG, "no usable address: %d", rc);
        return;
    }
    uint8_t addr[6] = {};
    ble_hs_id_copy_addr(own_addr_type_, addr, nullptr);
    // 2M PHY when the central can; the request after encryption asks again.
    (void)ble_gap_set_prefered_default_le_phy(BLE_GAP_LE_PHY_1M_MASK | BLE_GAP_LE_PHY_2M_MASK,
                                              BLE_GAP_LE_PHY_1M_MASK | BLE_GAP_LE_PHY_2M_MASK);
    synced_.store(true);
    const uint8_t bonds = count_bonds();  // calls into NimBLE: never inside a mux_ section
    portENTER_CRITICAL(&mux_);
    status_.bonds = bonds;
    portEXIT_CRITICAL(&mux_);
    LOG_I(TAG, "host ready: address %02x:%02x:%02x:%02x:%02x:%02x (type %u), %u bonded peer(s)", addr[5], addr[4],
          addr[3], addr[2], addr[1], addr[0], static_cast<unsigned>(own_addr_type_), static_cast<unsigned>(bonds));
    if (!user_stopped_.load() && !stopped_.load()) {
        ctl_.fetch_or(kAdvStart);
    }
}

void BleLink::on_host_reset(int reason)
{
    LOG_W(TAG, "host reset: %d", reason);
    synced_.store(false);
    advertising_.store(false);
    if (conn_.load() != kConnNone) {
        on_disconnected(reason);
    }
}

void BleLink::on_hold_timer()
{
    portENTER_CRITICAL(&mux_);
    status_.backoff_ms = 0;
    portEXIT_CRITICAL(&mux_);
    if (!user_stopped_.load() && !stopped_.load()) {
        ctl_.fetch_or(kAdvStart);
    }
}

int BleLink::on_gap(ble_gap_event *ev)
{
    switch (ev->type) {
    case BLE_GAP_EVENT_CONNECT:
        advertising_.store(false);  // legacy advertising ends with the connection
        if (ev->connect.status == 0) {
            on_connected(ev->connect.conn_handle);
        } else {
            LOG_W(TAG, "connection failed: %d", ev->connect.status);
            ctl_.fetch_or(kAdvStart);
        }
        return 0;
    case BLE_GAP_EVENT_DISCONNECT:
        on_disconnected(ev->disconnect.reason);
        return 0;
    case BLE_GAP_EVENT_ADV_COMPLETE:
        advertising_.store(false);
        if (conn_.load() == kConnNone && !user_stopped_.load() && !stopped_.load()) {
            ctl_.fetch_or(kAdvStart);  // never from inside this callback (NimBLE rule)
        }
        return 0;
    case BLE_GAP_EVENT_CONN_UPDATE: {
        ble_gap_conn_desc d;
        if (ev->conn_update.status == 0 && ble_gap_conn_find(ev->conn_update.conn_handle, &d) == 0) {
            LOG_I(TAG, "connection interval %u.%02u ms, latency %u, timeout %u ms",
                  static_cast<unsigned>(d.conn_itvl * 125 / 100), static_cast<unsigned>((d.conn_itvl * 125) % 100),
                  static_cast<unsigned>(d.conn_latency), static_cast<unsigned>(d.supervision_timeout * 10));
        } else if (ev->conn_update.status != 0) {
            LOG_W(TAG, "connection update refused: %d", ev->conn_update.status);
        }
        return 0;
    }
    case BLE_GAP_EVENT_ENC_CHANGE: {
        ble_gap_conn_desc d;
        if (ev->enc_change.status == 0 && ble_gap_conn_find(ev->enc_change.conn_handle, &d) == 0) {
            encrypted_.store(d.sec_state.encrypted != 0);
            const uint8_t bonds = count_bonds();  // outside the critical section (NimBLE takes its own lock)
            portENTER_CRITICAL(&mux_);
            status_.encrypted = d.sec_state.encrypted != 0;
            status_.passkey = 0;
            status_.bonds = bonds;
            portEXIT_CRITICAL(&mux_);
            LOG_I(TAG, "link %s (authenticated %u, bonded %u)", d.sec_state.encrypted ? "encrypted" : "not encrypted",
                  static_cast<unsigned>(d.sec_state.authenticated), static_cast<unsigned>(d.sec_state.bonded));
            if (!d.sec_state.authenticated) {
                LOG_W(TAG, "the central paired without the passkey: it cannot use the service (needs authentication)");
            }
            set_state(BleState::Connected);
            // Fast interval until the link is up: the central's service discovery
            // and the subscriptions take a round trip each, and 60 ms per round
            // trip made a reconnection last 7 s. evaluate_up() relaxes it.
            request_conn_params(true);
            evaluate_up();
        } else {
            portENTER_CRITICAL(&mux_);
            stats_.errors++;
            status_.passkey = 0;
            portEXIT_CRITICAL(&mux_);
            encrypted_.store(false);
            LOG_W(TAG, "pairing or encryption failed: 0x%x", static_cast<unsigned>(ev->enc_change.status));
            set_state(conn_.load() != kConnNone ? BleState::Connected : BleState::Advertising);
        }
        publish_status();
        return 0;
    }
    case BLE_GAP_EVENT_PASSKEY_ACTION: {
        if (ev->passkey.params.action == BLE_SM_IOACT_DISP) {
            ble_sm_io io = {};
            io.action = BLE_SM_IOACT_DISP;
            io.passkey = esp_random() % 1000000;
            const int rc = ble_sm_inject_io(ev->passkey.conn_handle, &io);
            portENTER_CRITICAL(&mux_);
            stats_.ble_pairings++;
            status_.passkey = io.passkey;
            portEXIT_CRITICAL(&mux_);
            LOG_I(TAG, "pairing: passkey %06lu (inject %d)", static_cast<unsigned long>(io.passkey), rc);
            set_state(BleState::Pairing);
            publish_status();
        } else {
            LOG_W(TAG, "pairing asks for io action %u, which this device cannot do",
                  static_cast<unsigned>(ev->passkey.params.action));
        }
        return 0;
    }
    case BLE_GAP_EVENT_REPEAT_PAIRING: {
        // The central lost its bond (or asks to re-pair): drop ours and let it.
        ble_gap_conn_desc d;
        if (ble_gap_conn_find(ev->repeat_pairing.conn_handle, &d) == 0) {
            ble_store_util_delete_peer(&d.peer_id_addr);
        }
        LOG_I(TAG, "re-pairing: old bond deleted");
        return BLE_GAP_REPEAT_PAIRING_RETRY;
    }
    case BLE_GAP_EVENT_SUBSCRIBE: {
        const bool on = ev->subscribe.cur_notify != 0;
        if (ev->subscribe.attr_handle == g_ctrl_tx) {
            ctrl_sub_.store(on);
            LOG_I(TAG, "control notifications %s", on ? "on" : "off");
        } else if (ev->subscribe.attr_handle == g_audio_tx) {
            audio_sub_.store(on);
            LOG_I(TAG, "audio notifications %s", on ? "on" : "off");
        }
        evaluate_up();
        return 0;
    }
    case BLE_GAP_EVENT_MTU:
        mtu_.store(ev->mtu.value);
        portENTER_CRITICAL(&mux_);
        status_.mtu = ev->mtu.value;
        portEXIT_CRITICAL(&mux_);
        LOG_I(TAG, "mtu %u (%u payload bytes per fragment)", static_cast<unsigned>(ev->mtu.value),
              static_cast<unsigned>(protocol::ble_fragment_payload(ev->mtu.value)));
        publish_status();
        return 0;
    case BLE_GAP_EVENT_NOTIFY_TX:
        // Raised synchronously inside ble_gatts_notify_custom() on the
        // sending task, for success and failure alike, so it says nothing
        // about controller buffers freeing up and must not wake notify():
        // doing so turned an ENOMEM retry into a busy loop that starved the
        // power and session tasks on core 0.
        return 0;
    case BLE_GAP_EVENT_PHY_UPDATE_COMPLETE:
        LOG_I(TAG, "phy: tx %uM rx %uM", static_cast<unsigned>(ev->phy_updated.tx_phy),
              static_cast<unsigned>(ev->phy_updated.rx_phy));
        return 0;
    case BLE_GAP_EVENT_DATA_LEN_CHG:
        LOG_I(TAG, "data length: tx %u rx %u octets", static_cast<unsigned>(ev->data_len_chg.max_tx_octets),
              static_cast<unsigned>(ev->data_len_chg.max_rx_octets));
        return 0;
    default:
        return 0;
    }
}

void BleLink::on_connected(uint16_t conn)
{
    conn_.store(conn);
    encrypted_.store(false);
    ctrl_sub_.store(false);
    audio_sub_.store(false);
    mtu_.store(protocol::kBleMinMtu);
    ble_gap_conn_desc d;
    char peer[18] = "?";
    if (ble_gap_conn_find(conn, &d) == 0) {
        format_addr(peer, d.peer_ota_addr);
        LOG_I(TAG, "central %s connected, interval %u.%02u ms", peer, static_cast<unsigned>(d.conn_itvl * 125 / 100),
              static_cast<unsigned>((d.conn_itvl * 125) % 100));
    }
    portENTER_CRITICAL(&mux_);
    std::memcpy(status_.peer, peer, sizeof(status_.peer));  // same size, always NUL-terminated
    status_.mtu = 0;
    status_.encrypted = false;
    status_.passkey = 0;
    stats_.ble_conns++;
    portEXIT_CRITICAL(&mux_);
    rx_->reset();
    set_state(BleState::Connected);
    publish_status();
    // The data length request waits for the encryption to finish (see
    // BLE_GAP_EVENT_ENC_CHANGE): a bonded central starts encrypting as soon as
    // the link is up, and the controller stopped answering HCI on the
    // concurrent LE Set Data Length (timeout, host reset) in the M5 acceptance.
    // A bonded central encrypts at once; a new one gets the pairing request
    // now instead of at its first protected access.
    const int rc = ble_gap_security_initiate(conn);
    if (rc != 0 && rc != BLE_HS_EALREADY) {
        LOG_W(TAG, "security request: %d", rc);
    }
    // The connection parameters are left alone until the link is encrypted:
    // a parameter update requested during the pairing made Windows' pairing
    // time out in the M5 acceptance. The fast interval for the central's
    // service discovery is requested at BLE_GAP_EVENT_ENC_CHANGE.
}

void BleLink::on_disconnected(int reason)
{
    LOG_I(TAG, "central disconnected (reason 0x%x)", static_cast<unsigned>(reason));
    conn_.store(kConnNone);
    encrypted_.store(false);
    ctrl_sub_.store(false);
    audio_sub_.store(false);
    advertising_.store(false);
    portENTER_CRITICAL(&mux_);
    status_.peer[0] = 0;
    status_.passkey = 0;
    status_.mtu = 0;
    status_.encrypted = false;
    portEXIT_CRITICAL(&mux_);
    evaluate_up();  // reports the link down when it was up
    rx_->reset();
    set_state(user_stopped_.load() || stopped_.load() ? BleState::Stopped : BleState::Off);
    if (!user_stopped_.load() && !stopped_.load()) {
        ctl_.fetch_or(kAdvStart);
    }
    publish_status();
}

void BleLink::evaluate_up()
{
    const bool want = conn_.load() != kConnNone && encrypted_.load() && ctrl_sub_.load();
    if (want == up_.load()) {
        return;
    }
    up_.store(want);
    if (want) {
        portENTER_CRITICAL(&mux_);
        stats_.connects++;
        portEXIT_CRITICAL(&mux_);
        set_state(BleState::Up);
        LOG_I(TAG, "link up (mtu %u)", static_cast<unsigned>(mtu_.load()));
        publish_status();
        request_conn_params(low_latency_.load());  // the setup is over: idle (or audio) parameters from here
        if (sink_) {
            sink_->on_link_up();
        }
    } else {
        portENTER_CRITICAL(&mux_);
        stats_.disconnects++;
        portEXIT_CRITICAL(&mux_);
        if (conn_.load() != kConnNone) {
            set_state(BleState::Connected);
        }
        LOG_I(TAG, "link down");
        publish_status();
        if (sink_) {
            sink_->on_link_down();
        }
    }
}

// ------------------------------------------------------------- gatt access

int BleLink::on_access(uint16_t attr, ble_gatt_access_ctxt *ctxt)
{
    if (ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR && (attr == g_ctrl_rx || attr == g_audio_rx)) {
        uint8_t buf[protocol::kBleMtu];
        uint16_t len = 0;
        if (ble_hs_mbuf_to_flat(ctxt->om, buf, sizeof(buf), &len) != 0) {
            portENTER_CRITICAL(&mux_);
            stats_.rx_drops++;
            portEXIT_CRITICAL(&mux_);
            return BLE_ATT_ERR_INSUFFICIENT_RES;
        }
        on_write(attr == g_ctrl_rx ? protocol::BleChannel::Ctrl : protocol::BleChannel::Audio, buf, len);
        return 0;
    }
    if (ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR && attr == g_info) {
        return os_mbuf_append(ctxt->om, info_json_.data(), static_cast<uint16_t>(info_json_.size())) == 0
                   ? 0
                   : BLE_ATT_ERR_INSUFFICIENT_RES;
    }
    return BLE_ATT_ERR_UNLIKELY;
}

void BleLink::on_write(protocol::BleChannel ch, const uint8_t *frag, std::size_t len)
{
    portENTER_CRITICAL(&mux_);
    stats_.rx_chunks++;
    portEXIT_CRITICAL(&mux_);
    protocol::BleReassembler &r = ch == protocol::BleChannel::Ctrl ? rx_->ctrl : rx_->audio;
    protocol::BleReassembler::Event ev[protocol::BleReassembler::kMaxEvents];
    const int n = r.feed(frag, len, ev);
    for (int i = 0; i < n; i++) {
        if (ev[i].kind == protocol::BleReassembler::Event::Message) {
            portENTER_CRITICAL(&mux_);
            (ch == protocol::BleChannel::Ctrl ? stats_.rx_msgs : stats_.rx_audio)++;
            stats_.rx_bytes += static_cast<uint32_t>(ev[i].len);
            portEXIT_CRITICAL(&mux_);
            if (!sink_) {
                continue;
            }
            if (ch == protocol::BleChannel::Ctrl) {
                sink_->on_text(reinterpret_cast<const char *>(ev[i].data), ev[i].len);
            } else {
                sink_->on_binary(ev[i].data, ev[i].len);
            }
        } else {
            portENTER_CRITICAL(&mux_);
            stats_.rx_drops++;
            portEXIT_CRITICAL(&mux_);
            LOG_W(TAG, "%s rx: %s (%s)", ch == protocol::BleChannel::Ctrl ? "control" : "audio", ev[i].code, ev[i].msg);
            if (!sink_) {
                continue;
            }
            if (std::strcmp(ev[i].code, "too_big") == 0 && ch == protocol::BleChannel::Ctrl) {
                sink_->on_text_too_big(ev[i].declared);
            } else {
                sink_->on_link_error(ev[i].code, ev[i].msg);
            }
        }
    }
}

// ---------------------------------------------------------------- tx task

bool BleLink::send_text(std::string_view json)
{
    if (json.size() > protocol::kMaxJsonBytes) {
        return false;
    }
    return tx_.push(TxQueue::kText, false, reinterpret_cast<const uint8_t *>(json.data()), json.size(), nullptr, 0);
}

bool BleLink::send_text_after_audio(std::string_view json)
{
    if (json.size() > protocol::kMaxJsonBytes) {
        return false;
    }
    return tx_.push(TxQueue::kText, true, reinterpret_cast<const uint8_t *>(json.data()), json.size(), nullptr, 0);
}

bool BleLink::send_audio(const uint8_t header[4], const uint8_t *payload, std::size_t len)
{
    if (!up_.load() || len + 4 > protocol::kMaxAudioBytes) {
        return false;
    }
    return tx_.push(TxQueue::kBinary, true, header, 4, payload, len);
}

void BleLink::tx_entry(void *arg) { static_cast<BleLink *>(arg)->tx_loop(); }

void BleLink::tx_loop()
{
    for (;;) {
        const uint32_t ctl = ctl_.exchange(0);
        if (ctl) {
            handle_ctl(ctl);
        }
        TxQueue::Item it;
        if (!tx_.pop(it)) {
            tx_.wait(50);   // push() and NOTIFY_TX wake us; ctl_ is polled at this rate
            continue;
        }
        const bool text = it.kind == TxQueue::kText;
        if (up_.load() && conn_.load() != kConnNone) {
            // Audio needs both subscriptions; the brain subscribes to both before
            // it talks, so an unsubscribed audio characteristic means a stale frame.
            if (!text && !audio_sub_.load()) {
                portENTER_CRITICAL(&mux_);
                stats_.tx_offline++;
                portEXIT_CRITICAL(&mux_);
                tx_.release(it);
                continue;
            }
            uint8_t &counter = text ? ctrl_counter_ : audio_counter_;
            protocol::BleFragmenter f(text ? protocol::BleChannel::Ctrl : protocol::BleChannel::Audio, it.data, it.len,
                                      mtu_.load(), counter);
            bool ok = f.valid();
            std::size_t n = 0;
            while (ok && f.next(frag_buf_, n)) {
                ok = notify(text ? g_ctrl_tx : g_audio_tx, frag_buf_, n);
            }
            // The counter keeps advancing on failure: the brain then sees a gap
            // and reports bad_frag instead of gluing two messages together.
            counter = f.next_counter();
            portENTER_CRITICAL(&mux_);
            if (ok) {
                (text ? stats_.tx_msgs : stats_.tx_audio)++;
                stats_.tx_bytes += static_cast<uint32_t>(it.len);
            } else {
                stats_.tx_fail++;
            }
            portEXIT_CRITICAL(&mux_);
        } else {
            portENTER_CRITICAL(&mux_);
            stats_.tx_offline++;
            portEXIT_CRITICAL(&mux_);
        }
        tx_.release(it);
    }
}

// One notification. ble_gatts_notify_custom() queues to the controller and
// returns BLE_HS_ENOMEM only when the msys pool is exhausted (controller
// backpressure is absorbed in the L2CAP layer). NimBLE gives no event when a
// queued packet completes, so the retry is paced by the 10 ms wait below; a
// push() from a producer may end it early, which only costs one attempt. As
// many fragments are in flight as the stack holds, and a stalled central
// costs this message (after kSendTimeoutMs), never the link.
bool BleLink::notify(uint16_t handle, const uint8_t *frag, std::size_t len)
{
    const uint32_t start = now_ms();
    for (;;) {
        const uint16_t conn = conn_.load();
        if (!up_.load() || conn == kConnNone) {
            return false;
        }
        os_mbuf *om = ble_hs_mbuf_from_flat(frag, static_cast<uint16_t>(len));
        const int rc = om ? ble_gatts_notify_custom(conn, handle, om) : BLE_HS_ENOMEM;
        if (rc == 0) {
            portENTER_CRITICAL(&mux_);
            stats_.tx_frags++;
            portEXIT_CRITICAL(&mux_);
            return true;
        }
        if (rc != BLE_HS_ENOMEM && rc != BLE_HS_EAGAIN && rc != BLE_HS_EBUSY) {
            LOG_W(TAG, "notify failed: %d", rc);
            return false;
        }
        if (now_ms() - start > kSendTimeoutMs) {
            LOG_W(TAG, "notify: no buffer for %lu ms, dropping", static_cast<unsigned long>(kSendTimeoutMs));
            return false;
        }
        portENTER_CRITICAL(&mux_);
        stats_.tx_waits++;
        portEXIT_CRITICAL(&mux_);
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(10));
    }
}

void BleLink::handle_ctl(uint32_t ctl)
{
    if (ctl & kAdvStop) {
        stop_advertising();
    }
    if (ctl & kTerminate) {
        terminate();
    }
    if (ctl & kAdvStart) {
        start_advertising();
    }
}

// --------------------------------------------------------------- control

void BleLink::start_advertising()
{
    if (!synced_.load() || advertising_.load() || conn_.load() != kConnNone || stopped_.load() || user_stopped_.load()) {
        return;
    }
    portENTER_CRITICAL(&mux_);
    const uint32_t hold_until = hold_until_ms_;
    portEXIT_CRITICAL(&mux_);
    if (static_cast<int32_t>(hold_until - now_ms()) > 0) {
        return;  // the hold timer starts us
    }
    ble_hs_adv_fields fields = {};
    fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    fields.uuids128 = &kSvcUuid;
    fields.num_uuids128 = 1;
    fields.uuids128_is_complete = 1;
    int rc = ble_gap_adv_set_fields(&fields);
    if (rc != 0) {
        LOG_W(TAG, "adv fields: %d", rc);
        return;
    }
    ble_hs_adv_fields rsp = {};
    rsp.name = reinterpret_cast<const uint8_t *>(name_);
    rsp.name_len = static_cast<uint8_t>(std::strlen(name_));
    rsp.name_is_complete = 1;
    rsp.tx_pwr_lvl_is_present = 1;
    rsp.tx_pwr_lvl = BLE_HS_ADV_TX_PWR_LVL_AUTO;
    rc = ble_gap_adv_rsp_set_fields(&rsp);
    if (rc != 0) {
        LOG_W(TAG, "scan response: %d", rc);
        return;
    }
    ble_gap_adv_params p = {};
    p.conn_mode = BLE_GAP_CONN_MODE_UND;
    p.disc_mode = BLE_GAP_DISC_MODE_GEN;
    p.itvl_min = kAdvItvlMin;
    p.itvl_max = kAdvItvlMax;
    rc = ble_gap_adv_start(own_addr_type_, nullptr, BLE_HS_FOREVER, &p, gap_cb, nullptr);
    if (rc != 0) {
        LOG_W(TAG, "adv start: %d", rc);
        return;
    }
    advertising_.store(true);
    set_state(BleState::Advertising);
    LOG_I(TAG, "advertising as \"%s\"", name_);
    publish_status();
}

void BleLink::stop_advertising()
{
    if (advertising_.exchange(false)) {
        const int rc = ble_gap_adv_stop();
        if (rc != 0 && rc != BLE_HS_EALREADY) {
            LOG_W(TAG, "adv stop: %d", rc);
        }
        if (conn_.load() == kConnNone) {
            set_state(user_stopped_.load() || stopped_.load() ? BleState::Stopped : BleState::Off);
            publish_status();
        }
    }
}

void BleLink::terminate()
{
    const uint16_t conn = conn_.load();
    if (conn != kConnNone) {
        const int rc = ble_gap_terminate(conn, kHciRemoteUserTerminated);
        if (rc != 0 && rc != BLE_HS_ENOTCONN) {
            LOG_W(TAG, "terminate: %d", rc);
        }
    }
}

void BleLink::request_conn_params(bool low_latency, bool before_encryption)
{
    const uint16_t conn = conn_.load();
    if (conn == kConnNone || (!encrypted_.load() && !before_encryption)) {
        return;
    }
    ble_gap_upd_params p = {};
    if (low_latency) {
        p.itvl_min = 12;   // 15 ms
        p.itvl_max = 24;   // 30 ms
        p.latency = 0;
        p.supervision_timeout = 400;  // 4 s
    } else {
        p.itvl_min = 48;   // 60 ms
        p.itvl_max = 80;   // 100 ms
        p.latency = 2;
        p.supervision_timeout = 600;  // 6 s
    }
    p.min_ce_len = 0;
    p.max_ce_len = 0;
    const int rc = ble_gap_update_params(conn, &p);
    if (rc != 0 && rc != BLE_HS_EALREADY) {
        LOG_W(TAG, "connection parameters (%s): %d", low_latency ? "active" : "idle", rc);
    }
    // No PHY or data-length procedure is started from this side. The central
    // (Windows, Android) asks for 251-byte PDUs and the 2M PHY on its own, and
    // when this controller ran its own procedure beside the central's it
    // asserted (llc_phy_upd.c 731) or stopped answering HCI (M5 acceptance).
    // The default PHY preference set at sync is enough for the central to pick 2M.
}

void BleLink::set_low_latency(bool on)
{
    if (low_latency_.exchange(on) != on) {
        request_conn_params(on);
    }
}

void BleLink::reconnect()
{
    LOG_I(TAG, "dropping the central (reconnect)");
    ctl_.fetch_or(kTerminate);
}

void BleLink::hold(uint32_t ms)
{
    portENTER_CRITICAL(&mux_);
    hold_until_ms_ = now_ms() + ms;
    status_.backoff_ms = ms;
    portEXIT_CRITICAL(&mux_);
    ctl_.fetch_or(kAdvStop | kTerminate);
    if (hold_timer_) {
        esp_timer_stop(hold_timer_);
        esp_timer_start_once(hold_timer_, static_cast<uint64_t>(ms) * 1000);
    }
}

void BleLink::connect()
{
    user_stopped_.store(false);
    ctl_.fetch_or(kAdvStart);
}

void BleLink::disconnect()
{
    user_stopped_.store(true);
    ctl_.fetch_or(kAdvStop | kTerminate);
}

bool BleLink::advertise(bool on)
{
    if (!started_.load()) {
        return false;
    }
    if (on) {
        connect();
    } else {
        user_stopped_.store(true);
        ctl_.fetch_or(kAdvStop);
    }
    return true;
}

void BleLink::stop_for_sleep()
{
    if (!started_.load()) {
        return;
    }
    stopped_.store(true);
    user_stopped_.store(true);
    stop_advertising();
    terminate();
    for (int i = 0; i < 15 && conn_.load() != kConnNone; i++) {
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    if (up_.exchange(false) && sink_) {
        sink_->on_link_down();
    }
    const int rc = nimble_port_stop();
    if (rc == 0) {
        nimble_port_deinit();  // controller off: its RAM and the PM lock go away
    } else {
        LOG_W(TAG, "host stop: %d", rc);
    }
    started_.store(false);
    set_state(BleState::Stopped);
    publish_status();
    LOG_I(TAG, "stopped for sleep");
}

// ----------------------------------------------------------------- bonds

// Walks the NimBLE bond store; ble_store_read takes ble_hs_lock (a FreeRTOS
// mutex) and may log, so this runs in plain task context only, never inside
// portENTER_CRITICAL. Rule for mux_ sections: field copies only.
uint8_t BleLink::count_bonds()
{
    int n = 0;
    if (ble_store_util_count(BLE_STORE_OBJ_TYPE_OUR_SEC, &n) != 0 || n < 0) {
        return 0;
    }
    return static_cast<uint8_t>(n > 255 ? 255 : n);
}

int BleLink::bonded_peers(char (*out)[18], int max)
{
    ble_addr_t addrs[8];
    int n = 0;
    const int want = max < 8 ? max : 8;
    if (ble_store_util_bonded_peers(addrs, &n, want) != 0) {
        return 0;
    }
    for (int i = 0; i < n; i++) {
        format_addr(out[i], addrs[i]);
    }
    return n;
}

bool BleLink::forget(const char *addr_or_all)
{
    int rc;
    if (std::strcmp(addr_or_all, "all") == 0) {
        terminate();
        rc = ble_store_clear();
    } else {
        ble_addr_t a = {};
        if (!parse_addr(addr_or_all, a)) {
            return false;
        }
        a.type = BLE_ADDR_PUBLIC;
        rc = ble_gap_unpair(&a);
        if (rc != 0) {
            a.type = BLE_ADDR_RANDOM;
            rc = ble_gap_unpair(&a);
        }
    }
    const uint8_t bonds = count_bonds();
    portENTER_CRITICAL(&mux_);
    status_.bonds = bonds;
    portEXIT_CRITICAL(&mux_);
    return rc == 0;
}

void BleLink::set_battery(int8_t pct)
{
    if (started_.load() && pct >= 0) {
        (void)ble_svc_bas_battery_level_set(static_cast<uint8_t>(pct));
    }
}

// ----------------------------------------------------------------- status

void BleLink::set_state(BleState s)
{
    portENTER_CRITICAL(&mux_);
    status_.ble = s;
    portEXIT_CRITICAL(&mux_);
}

void BleLink::publish_status()
{
    if (sink_) {
        sink_->on_link_status(status());
    }
}

Status BleLink::status()
{
    portENTER_CRITICAL(&mux_);
    Status s = status_;
    const uint32_t hold_until = hold_until_ms_;
    portEXIT_CRITICAL(&mux_);
    const uint32_t now = now_ms();
    s.backoff_ms = static_cast<int32_t>(hold_until - now) > 0 ? hold_until - now : 0;
    const uint16_t conn = conn_.load();
    if (conn != kConnNone) {
        int8_t rssi = 0;
        if (ble_gap_conn_rssi(conn, &rssi) == 0) {
            s.rssi = rssi;
        }
    }
    return s;
}

Stats BleLink::stats()
{
    portENTER_CRITICAL(&mux_);
    Stats s = stats_;
    portEXIT_CRITICAL(&mux_);
    s.tx_drops = tx_.drops();
    s.ring_high = tx_.ring_high();
    return s;
}

}  // namespace brainlink

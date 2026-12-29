#pragma once
// Protocol v1 constants (docs/PROTOCOL.md sections 5, 6, 8, 9). The brain's
// copy is brain/pocket_brain/protocol/limits.py; keep the two in step.
#include <cstddef>
#include <cstdint>

namespace protocol {

constexpr int kProtoVersion = 1;

constexpr std::size_t kMaxJsonBytes = 2048;       // one text message
constexpr int kMaxJsonDepth = 16;                 // nested arrays/objects per message (v1 needs 3); device-enforced
constexpr std::size_t kMaxAudioBytes = 1604;      // one binary message incl. header
constexpr std::size_t kAudioHeaderBytes = 4;
constexpr std::size_t kMaxReassemblyBytes = 4096; // transport buffer for one message (WebSocket)

// BLE transport (section 10): one fragment per ATT payload, reassembly
// buffers sized to the message limits.
constexpr uint16_t kBleMtu = 517;                   // preferred ATT MTU
constexpr std::size_t kBleReassemblyBytes = 2048;   // control channel; audio uses kMaxAudioBytes
constexpr uint32_t kBleChunkMs = 20;                // 20 ms adpcm = 168 bytes, one fragment at MTU 517
constexpr uint32_t kBlePrerollMs = 600;

constexpr uint8_t kDeviceStreamMin = 1;           // push-to-talk captures
constexpr uint8_t kDeviceStreamMax = 127;
constexpr uint8_t kBrainStreamMin = 128;          // brain captures and playback
constexpr uint8_t kBrainStreamMax = 255;

constexpr uint32_t kSampleRate = 16000;
constexpr uint32_t kMicFrameMs = 20;
constexpr uint32_t kDefaultChunkMs = 40;
constexpr uint32_t kDefaultPrerollMs = 200;
constexpr uint32_t kDefaultAheadMs = 1500;
constexpr uint32_t kAudioReportMs = 250;          // ev.audio playing cadence

constexpr uint32_t kDefaultKeepaliveS = 10;
constexpr uint32_t kKeepaliveMisses = 3;
constexpr uint32_t kReconnectBackoffS[] = {1, 2, 4, 8, 15};
constexpr std::size_t kReconnectBackoffSteps = sizeof(kReconnectBackoffS) / sizeof(kReconnectBackoffS[0]);

// What this device advertises in hello.caps.
constexpr uint32_t kPlayBufMs = 4000;
constexpr uint32_t kTextCapBytes = 16 * 1024;     // screen_model::kMaxTextBytes
constexpr uint32_t kRecLines = 6;                 // screen_model::kMaxRecLines
constexpr uint32_t kListMax = 64;                 // screen_model::kMaxListItems
constexpr uint16_t kScreenW = 184;
constexpr uint16_t kScreenH = 224;
constexpr uint8_t kScreenCols = 30;
constexpr uint8_t kScreenRows = 16;

}  // namespace protocol

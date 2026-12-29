"""BLE constants shared by every brain and the firmware (docs/PROTOCOL.md
section 10): the GATT service and characteristic UUIDs and the fragment
header layout."""

from __future__ import annotations

# One 128-bit base; the short part (xxxx in b5a3xxxx-...) selects the
# characteristic. Chosen once on 2026-12-28 and never changed.
BASE_SUFFIX = "-7d2e-4c93-9a41-3e1f6d2c8b10"
SERVICE_UUID = "b5a3f0a0" + BASE_SUFFIX
CTRL_TX_UUID = "b5a3f0a1" + BASE_SUFFIX     # notify, device to brain (JSON)
CTRL_RX_UUID = "b5a3f0a2" + BASE_SUFFIX     # write without response, brain to device (JSON)
AUDIO_TX_UUID = "b5a3f0a3" + BASE_SUFFIX    # notify, device to brain (audio)
AUDIO_RX_UUID = "b5a3f0a4" + BASE_SUFFIX    # write without response, brain to device (audio)
INFO_UUID = "b5a3f0a5" + BASE_SUFFIX        # read: proto, firmware, capabilities (JSON)

# Standard services the device also exposes.
BATTERY_SERVICE_UUID = "0000180f-0000-1000-8000-00805f9b34fb"
DEVICE_INFO_SERVICE_UUID = "0000180a-0000-1000-8000-00805f9b34fb"

# Fragment header (2 bytes before the payload).
CHANNEL_CTRL = 0
CHANNEL_AUDIO = 1
POS_MIDDLE = 0b00
POS_FIRST = 0b01
POS_LAST = 0b10
POS_SINGLE = 0b11
COUNTER_MOD = 32

ATT_HEADER_BYTES = 3        # opcode + handle of a notify or write-without-response
FRAG_HEADER_BYTES = 2       # position|channel|counter, reserved
LENGTH_BYTES = 2            # total message length in a first or single fragment
MIN_MTU = 23
DEFAULT_MTU = 517

__all__ = [
    "SERVICE_UUID", "CTRL_TX_UUID", "CTRL_RX_UUID", "AUDIO_TX_UUID", "AUDIO_RX_UUID", "INFO_UUID",
    "BATTERY_SERVICE_UUID", "DEVICE_INFO_SERVICE_UUID",
    "CHANNEL_CTRL", "CHANNEL_AUDIO", "POS_MIDDLE", "POS_FIRST", "POS_LAST", "POS_SINGLE", "COUNTER_MOD",
    "ATT_HEADER_BYTES", "FRAG_HEADER_BYTES", "LENGTH_BYTES", "MIN_MTU", "DEFAULT_MTU",
]

# Hardware and environment notes

Everything the first implementation (October 2026, now deleted; see PR #3 in
the history) taught us about this board, the tools and the surroundings.
None of it depends on that code. Read this before touching the firmware.

## The unit

Waveshare ESP32-S3-Touch-AMOLED-1.8, **revision 1**: SH8601 panel (driven
fine by Espressif's `esp_lcd_co5300` driver), FT3168 capacitive touch.
ESP32-S3R8 rev v0.2, WinBond 16 MB flash (QIO, 80 MHz), 8 MB octal PSRAM
(80 MHz). The only exposed port is the chip's native USB (USB-Serial-JTAG):
console, flashing and esptool's automatic reset into the bootloader all
work through it; nobody has to hold BOOT. The board enumerates as VID 303A
PID 1001; the COM number moves (it has been COM17 and COM6).

## I2C bus (SDA GPIO15, SCL GPIO14, 400 kHz, external pull-ups)

| Address | Chip |
| --- | --- |
| 0x18 | ES8311 audio codec |
| 0x20 | TCA9554 IO expander |
| 0x34 | AXP2101 power management |
| 0x38 | FT3168 touch controller |
| 0x51 | PCF85063 real-time clock |
| 0x6b | QMI8658 inertial unit |

Never call `i2c_master_bus_reset()`: it hung the main task on the next
transaction. GPIO15 and GPIO16 (I2S MCLK) are the XTAL_32K pads, so there
is no 32.768 kHz crystal; a BLE low-power clock must use the main crystal.

## TCA9554 expander

Factory configuration register 0x78: EXIO0, 1, 2 and 7 are outputs driven
high, EXIO3-6 inputs.

- **EXIO2 is the touch controller's reset.** After a chip reset that
  interrupts a touch read, the FT3168 stays silent on I2C for good. A 20 ms
  low pulse on EXIO2, then about 50 ms, brings it back. Do this before any
  touch probe at every boot.
- **EXIO4 is the PWR button** (high = pressed). The same button feeds the
  AXP2101 power key: a 6 s hold powers the board off in hardware, so never
  design around long PWR holds.
- EXIO7 is the SD card chip select.
- Whether the expander's interrupt line or the PMU's IRQ line reaches an
  ESP32 GPIO is unknown (schematic not parsed). Until known, the PWR button
  is polled and is not a sleep wake source.

## Buttons and touch

BOOT is GPIO0 (low = pressed). Touch INT is GPIO21. Both are RTC-capable
GPIOs on the S3, so both can wake from light and deep sleep.

The FT3168 is a slightly unreliable I2C peer (measured December 2026):

- It NACKs about one read in every 4 s of polling for no reason. The stock
  `esp_lcd_touch_ft5x06` device handle gives up after a 2 ms clock-stretch
  timeout, and once a read failed while another device (the expander) had
  just been addressed, every later read failed for good.
- What works: read the touch registers through a device handle with a
  20 ms SCL wait, keep the controller in active mode (register 0x86 = 0),
  read the touch before anything else in a poll tick and read the expander
  only every third tick, keep the previous touch state on a lost sample,
  and after 10 consecutive failures re-issue the EXIO2 reset pulse (the
  controller returns within about 70 ms). A press should need two
  consecutive samples; one phantom one-sample tap was seen in 20 boots.
- Polling touch over I2C should move to the INT line (GPIO21) once touch
  is exercised; that removes most idle traffic and the stalls.

## AXP2101 power management

Rails as left by the factory firmware (they persist across chip resets, not
across a power loss): register 0x90 = 0xFF and 0x91 = 0x01 (all LDOs on),
ALDO1 and ALDO2 3.3 V, ALDO3 3.0 V, ALDO4 1.8 V, BLDO1 1.2 V, BLDO2 2.8 V.
The display and everything else came up with these values. Status register
0x00 reads 0x20 on USB with no battery (VBUS good, no battery present);
0x03 reads the chip id 0x4A; 0xA4 is the battery percentage.

Milestone 4 (December 2026) added `firmware/components/power/axp2101.cpp`,
a small driver with the register layout taken from XPowersLib. Reading the
factory values back agrees with that layout: 0x16 = 0x04 (VBUS limit
1500 mA), 0x18 = 0x0a (cell charger and gauge on), 0x27 = 0x14 (power key:
128 ms on, 6 s off, 1.5 s IRQ, which matches the 6 s hardware power-off),
0x30 = 0x1f (all ADC channels on, including TS), 0x61 = 0x05 (125 mA
pre-charge), 0x62 = 0x08 (200 mA constant current), 0x63 = 0x15 (125 mA
termination, enabled), 0x64 = 0x03 (4.2 V). Without a battery the VBAT
ADC reads full scale (16372 mV), VSYS 3.7 V, VBUS 5.16 V on the laptop,
die 34 C; status 0x00/0x01 read 0x20/0x15. `power charger apply [cc_ma]`
writes CC 200 mA, pre-charge 50 mA, termination 25 mA, 4.2 V, VBUS 500 mA
and turns the TS (thermistor) ADC off; it has not been run (no battery) and
the charger registers are still unverified against the datasheet. The
constant current is accepted only between 100 and 500 mA (1C for the
planned cell); anything else is refused, because the chip keeps charger
registers across resets and 0 mA would leave the cell uncharged until
re-applied. The critical-battery power-off trusts the gauge percent only
when VBAT agrees (3450 mV or less, with the ADC reading plausible), since
the gauge has never been trained on a cell. Power off is register 0x10 bit
0 (`power poweroff`, also not exercised: the PWR button must then be
pressed to start again).

## Display

368x448 AMOLED with rounded corners over QSPI (CS GPIO12, PCLK GPIO11, data
GPIO4-7), no reset or backlight GPIO. Brightness is DCS command 0x51 sent
through the panel IO. The panel wants even-aligned update areas. The
esp_lcd SPI IO queues up to 10 transfers and calls `on_color_trans_done`
from an interrupt. Content near the corners is clipped by the glass; the
safe inset has to be measured with a test pattern.

## Audio

ES8311 in slave mode, I2S pins from the vendor board package (MCLK GPIO16,
SCLK GPIO9, LRCLK GPIO45, DOUT GPIO8, DIN GPIO10), power amplifier enable
on GPIO46 (a real GPIO, not an expander pin). The factory firmware opens the
codec with stereo 16-bit slots at 16 kHz; `esp_codec_dev` turns a mono open
into the same slot layout. Verified on 2026-12-28 (milestone 1): tone,
30 s microphone-to-speaker loopback (PCM and ADPCM) with zero underruns,
codec close and reopen.

- `components/audio` creates the I2S channels itself (4 descriptors of
  320 frames, 80 ms of DMA queue each way, `auto_clear` on) and opens one
  IN_OUT `esp_codec_dev` device. The amplifier is driven by the firmware
  (`pa_pin` -1 in the ES8311 config, GPIO46 high while playing and for 30 s
  after); the driver's own PA handling toggles it on every mute/close.
- `esp_codec_dev_open` disables both I2S channels before reconfiguring them
  and `i2s_common` logs two errors for channels that were never enabled.
  Expected on every open; the audio component silences that tag for the call.
- Codec init takes about 140 ms after the first frame and 17 KB of internal
  RAM (two 4-6 KB task stacks, DMA descriptors, driver objects); the pre-roll
  ring, the 2 s playback ring and the frame slot are in PSRAM.
- Microphone and speaker are a few millimetres apart: loopback howls at
  volume 40 and above (level pegged at 100 even at volume 40), and is clean
  at volume 15. Voice turns never capture and play at the same time, so this
  only matters for the loopback diagnostic (no echo cancellation).
- The level meter maps about 6000 RMS to 100; a quiet room reads 0 or 1.

## Power management (milestone 4)

`firmware/components/power` holds the policy (Active -> Dim after 20 s ->
ScreenOff after 60 s -> deep sleep after 10 more minutes on battery; audio
and brain screen changes count as activity) on top of ESP-IDF power
management: `CONFIG_PM_ENABLE` with dynamic frequency scaling 240/80 MHz
(APB stays at 80 MHz, so no peripheral notices) and automatic light sleep.
Two locks named `screen_on` (`CPU_FREQ_MAX` and `NO_LIGHT_SLEEP`) are held
while the screen is on and released at screen-off **only on battery**.

- Lock holders seen in `power dump`: `wifi APB_FREQ_MAX` while Wi-Fi power
  save is off (the session keeps it off for 20 s after activity),
  `i2s_driver APB_FREQ_MAX` twice while the codec is open (so the audio
  component is suspended at screen-off, which also releases them),
  `I2C_0 NO_LIGHT_SLEEP` and `spi_master APB_FREQ_MAX` during transfers,
  and `usb_serial_jtag NO_LIGHT_SLEEP` while a USB host is connected
  (`CONFIG_USJ_NO_AUTO_LS_ON_CONNECTION`).
- **The USB console does not survive the low-power mode.** On the first
  bench run the firmware released its two locks at screen-off while on the
  laptop's USB: the console went silent at once, the device also dropped
  off Wi-Fi, and afterwards neither the RTS/DTR reset nor esptool could
  reach the chip although Windows kept COM6 listed. Only unplugging the
  board recovers it. ESP-IDF documents that the USB Serial/JTAG controller
  cannot work during or after light sleep and that the host may not
  re-enumerate because D+ stays pulled up; whether frequency scaling alone
  is enough to kill it is not yet known (IDF's own USB lock was active in
  the dump). The rule now: with VBUS present the chip stays at full speed
  with light sleep blocked whatever the screen does; `power usb-ignore on`
  lifts that for a deliberate test, and `power lowpower test <s>` runs the
  low-power mode for a few seconds, records the outcome in NVS and restarts
  the chip so the console comes back.
- Deep sleep (`power sleep now [s]`, and the policy on battery) stops the
  link cleanly (WebSocket close, Wi-Fi stop), parks the codec and the
  panel (SLPIN) and wakes on BOOT (ext0, GPIO0 low), on the touch INT
  (ext1, GPIO21 any-low, armed only when the line reads high) or on a
  bench timer. The session token survives in RTC memory so the brain
  resumes the session after the wake reboot. A three-boot history (reset
  reason and wake cause) lives in NVS because every pyserial open of COM6
  resets the board and would otherwise erase the evidence.
- Not measured yet: current in any state. That needs a battery, or a plain
  USB charger (no host, so the USB lock is released) and a meter in line.
  The plan's estimates (2-5 mA light sleep, under 0.5 mA deep sleep) stand
  until then.

## Bluetooth LE (milestone 5)

`firmware/components/link/ble_link.cpp` is a NimBLE GATT peripheral behind
the same `brainlink::Link` interface as the WebSocket link; the
`transport` setting (NVS, console `transport ws|ble`) picks one at boot and
the two never run together. Choices made for this board, all in
`firmware/sdkconfig.defaults`:

- NimBLE host memory in PSRAM (`CONFIG_BT_NIMBLE_MEM_ALLOC_MODE_EXTERNAL`),
  one connection, peripheral + broadcaster roles only, 3 bonds in NVS,
  preferred MTU 517, host task stack 5120 (the GATT write callback keeps a
  517-byte fragment on its stack), 24+24 msys blocks so a stalled central
  gets a few fragments of headroom before the tx task waits.
- Controller: 3 activities (one connection plus advertising, with a spare),
  scan duplicate filter and DTM off, coexistence code off (`transport ws`
  never starts the controller and releases its memory with
  `esp_bt_mem_release` at boot). The controller code stays in ROM/IRAM;
  `CONFIG_BT_CTRL_RUN_IN_FLASH_ONLY` would save about 20 kB of IRAM but
  makes BLE fragile during flash erases (bond and settings writes), so it
  is left off until memory forces it.
- Security: DisplayOnly IO capability, bonding, MITM and Secure
  Connections on; every characteristic requires an encrypted and
  authenticated link, so the central has to type the passkey the device
  shows (random 6 digits per pairing, `%06u`). The device sends a Security
  Request right after a central connects. `BLE_GAP_EVENT_REPEAT_PAIRING`
  deletes the stale bond and retries, so a phone that forgot the device
  can pair again without the console.
- Power: the ESP32-S3 controller holds an `APB_FREQ_MAX` lock (and, with
  modem sleep off, blocks light sleep) while it is enabled. Modem sleep
  needs a low-power clock; the board has no 32 kHz crystal, so the only
  option would be the main XTAL kept up in light sleep
  (`CONFIG_BT_CTRL_LPCLK_SEL_MAIN_XTAL` + `BT_CTRL_MAIN_XTAL_PU_DURING_LIGHT_SLEEP`),
  not tried yet. Deep sleep stops the host and controller first
  (`nimble_port_stop` + `nimble_port_deinit`), which also returns the lock.
- Measured on the board (2026-12-28, Windows 11 laptop as the central,
  `firmware/tools/m5_ble_check.py`): pairing with the typed passkey in
  2.6 to 4.2 s (ENCRYPTION_AND_AUTHENTICATION); MTU 517, 2M PHY and
  251-byte PDUs, all requested by Windows; ping round trip 31 to 78 ms;
  `device_check.py --ble` 14 of 14 (2 s paced adpcm playback without
  underrun, microphone frames 47 ms after `mic.start`, `audio.stop`
  acknowledged in 94 ms, session resumed 1.2 s after a drop); 5 of 5 voice
  turns through `brain/tools/ble_bridge.py` with adpcm both ways and no
  underrun, first audio 0.8 to 1.2 s after the release. Internal heap with
  the BLE link started: 153 kB free at `ready` (Wi-Fi mode: 125 kB).
- The ESP32-S3 controller must not run its own link-layer procedures
  beside the central's. A `ble_gap_set_data_len` at connect, while a bonded
  Windows started encryption and its own data-length update, left the
  controller silent on HCI (`HCI wait for ack returned 19`, host reset);
  a `ble_gap_set_prefered_le_phy` per connection, while Windows was
  changing the PHY, tripped the controller assert `llc_phy_upd.c 731` and
  the pairing timed out. The firmware now initiates neither: the default
  PHY preference set at sync is enough, and Windows (and Android) ask for
  251-byte PDUs and 2M themselves. Connection parameter *requests* are
  fine (the central runs that procedure): fast interval after encryption
  until the link is up, then 60 to 100 ms with latency 2, or 15 to 30 ms
  during audio.
- bleak on Windows can report `mtu_size` 23 right after a connect that
  reused the cached GATT services although the exchange settled at 517;
  the brain's `BleLink` adopts the MTU the device reports in its INFO
  characteristic. A discovery cut short by a drop leaves Windows with a
  GATT cache without our characteristics
  (`BleakCharacteristicNotFoundError`); the connector then reconnects with
  `use_cached_services` off once.
- bleak only knows "just works" pairing. The passkey ceremony is driven
  with WinRT custom pairing (`DeviceInformationCustomPairing`, kind
  `ProvidePin`, `accept_with_pin`); `m5_ble_check.py` reads the code from
  the device's console log and types it, which is also how to automate a
  Windows pairing in general. Windows drops its pairing connection right
  after the bond (reason 0x213); the device re-advertises and the data
  connection follows.

## Vendor board package (waveshare/esp32_s3_touch_amoled_1_8 2.0.3)

Not used by the new firmware: it hard-depends on LVGL, `bsp_display_start()`
aborts the boot when the touch probe fails, and `CONFIG_BSP_ERROR_CHECK=n`
does not compile. Its display and touch bring-up (about 120 lines: init
command table, pin map, panel and touch creation) is what `firmware/
components/board` reproduces on top of the plain `esp_lcd_co5300` 2.2 and
`esp_lcd_touch_ft5x06` 1.1 components. `bsp_i2c_init()` was idempotent.

## Radio and network

The ESP32-S3 radio is 2.4 GHz only. The home network "Flexo" was 5 GHz
only until 2.4 GHz was enabled on it; the device then joined on channel 6.
Windows Mobile Hotspot on the laptop could not be made to transmit on
2.4 GHz while the laptop itself was on a 5 GHz network. A Windows Firewall
rule allowing inbound TCP 8765 exists on the laptop (all profiles).

Milestone 2 (December 2026) added:

- The shared building network the laptop was on (WPA2/WPA3 mixed,
  2.4 GHz channel 11) has client isolation: the device joined and got an
  address in the same /8 as the laptop, but no traffic passes between
  clients (pings and TCP both die silently). Nothing on the device can fix
  that; use a network you control.
- The laptop's Mobile Hotspot (WPA3-SAE, 2.4 GHz when the
  laptop itself is on 2.4 GHz) works: the device joins in about 3 s with
  rssi around -33 dBm, the laptop is 192.168.137.1, clients get
  192.168.137.x. The hotspot can be started without the UI through the
  WinRT tethering API (Windows PowerShell 5.1; see the dev notes). The
  laptop negotiates GCMP-256 with WPA3 networks, so the firmware enables
  `CONFIG_ESP_WIFI_GCMP_SUPPORT`.
- With `WIFI_PS_MIN_MODEM` every message from the brain waits for the next
  DTIM beacon: 300 ms on the hotspot (DTIM 3), 100 ms on a typical router.
  Ping round trips measured 110-310 ms with power save on and 0-16 ms with
  it off. The session keeps power save off while connected and active and
  turns it back on after 20 s of quiet (`SessionCore::update_low_latency`).
- The WebSocket client's own transport leaves Nagle on; the link builds its
  own tcp+ws transport pair so it can set `TCP_NODELAY` after connecting
  (20 ms microphone frames and key events must not wait for ACKs).
- With Wi-Fi, lwIP and the WebSocket client up, the internal heap at
  `ready` is about 172 kB free (266 kB before the link, 249 kB after the
  codec); static DIRAM use is 33 %.
- Console provisioning: `wifi set "<ssid with spaces>" <password>` (the
  console splits on spaces, quotes work), `brain set ws://host:8765`,
  then `reboot`. The `settings` dump never prints the password.

## Memory

With the old LVGL build, the internal heap at boot was about 272 kB and
static DIRAM use was 35 %. Internal RAM is the scarce resource; keep large
buffers in PSRAM and keep Wi-Fi code in flash.

## Laptop setup (Windows 11)

| Item | Location |
| --- | --- |
| ESP-IDF v5.5.5 | `C:\esp\esp-idf` (shallow clone), tools in `C:\esp\tools` (`IDF_TOOLS_PATH`) |
| Export | `. C:\esp\esp-idf\export.ps1` in PowerShell (the `.bat` form did not run in the agent shell) |
| Build dir | `C:\esp\build\<project>`, deliberately outside OneDrive |
| Helpers | `C:\esp\work\idf.ps1 <args>` (exports and runs idf.py with that build dir; pass `--port COMx`, not `-p`), `serial_log.py COMx out.log --seconds N --reset` (needs pyserial), `apply_config.ps1` (writes Wi-Fi credentials from the Windows profile store into sdkconfig) |
| CMake 3.30 and Ninja 1.12 | `C:\esp\tools\tools` |
| Speech tools | piper + `en_US-lessac-medium` voice at `C:\esp\bin\piper` (2 s of speech in 0.5 s); faster-whisper `base` on CPU (0.9 s for a 2 s utterance; no CUDA runtime) |
| Anthropic CLI | `C:\esp\bin\ant.exe` 1.42.0, not signed in |
| Reference sources | `C:\esp\work\wououi_src` (WouoUI-PageVersion, the C99 MonoUI look-alike, MPL-2.0; idioms only) |

A portable MinGW-w64 GCC 16.2 lives at `C:\esp\mingw64` (no installer,
no admin) for the firmware's host-side tests. No WSL distribution.

## Model access

The user does not want an Anthropic API key, and declined the Anthropic
CLI sign-in because it signs into the Claude Platform organisation. The
Claude Agent SDK documentation states that third-party developers may not
offer claude.ai login through Agent SDK products without approval; using it
for a personal brain on one's own machine is the user's call. Keep the
model behind a pluggable interface.

## MonoUI

The original MonoUI (Peng Zhihui's HelloWord Dynamic module UI) was never
published; the repository's IDE files point at a private folder.
`CmST0us/MonoUI` is a Swift reimplementation for the RISC-V ESP32-C6 and
cannot run on this Xtensa chip. `Sheep118/WouoUI-PageVersion` is the
portable C99 look-alike: integer ease-out animation, XOR selection box
fitted to the text width, thin scrollbar, popup that morphs out of the
selection box, dithered fades. We re-implement those idioms rather than
vendor the code.

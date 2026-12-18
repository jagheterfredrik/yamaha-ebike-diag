# YAMAHA e-Bike diag v2.0.0 — serial/CAN protocol (static analysis)

Source: `YAMAHA_e-Bike_diag.exe` 2.0.0.0 (32-bit MFC, VC2008), decompiled with IDA 9.4 + Hex-Rays.
Everything below comes from reading code; none of it was observed on the wire.

## Transport

| Item | Value | Where |
|---|---|---|
| Port | `COMn` (from registry `Setting\CommPortNo`), `\\.\COMn` for n ≥ 10 | `sub_413690`, `sub_404570` |
| Baud | **115200** (index 5 of table 4800/9600/19200/38400/57600/115200) | `sub_404570` sets idx 5 |
| Format | **8 data bits, even parity, 1 stop bit (8E1)** | byte-size idx 1→8, parity idx 1→EVEN, stop idx 0→1 |
| Port probe | Opens each candidate port at 9600 8N1 just to see whether it opens, then closes it | `sub_410020` |
| Lines | RTS asserted after open (`EscapeCommFunction(SETRTS)`), 10 ms delay | `sub_413690` |
| Timeouts | Non-blocking reads (ReadIntervalTimeout = MAXDWORD); the app polls `ClearCommError` itself | `sub_413690`, `sub_413CB0` |

The PC talks to a USB-serial **CAN gateway**. Each serial frame either goes to the
gateway itself or wraps one CAN frame.

## Frame format (both directions)

```
byte 0     0xAD                         sync
byte 1     (N << 4) | type              N = number of bytes between byte 1 and the checksum
byte 2..   payload (N bytes)
last       checksum = (-(sum of byte1..last-1)) & 0xFF   (so sum of byte1..checksum ≡ 0 mod 256)
```
Total length = N + 3. The receiver reads 3 bytes, checks for `0xAD`, then takes N from the high nibble of byte 1.

### type nibble (low 4 bits of byte 1)
| type | Meaning (inferred) |
|---|---|
| 1 | CAN data frame (TX request / RX response) |
| 2 | Gateway command: set receive filter (PC → gateway) |
| 3 | Gateway acknowledgement of command 2 (echoes its data) |
| 6 | Ignored by the receiver (possibly keep-alive or async status); the receiver skips it and keeps waiting |

### CAN-wrapped payload (type 1)
```
byte 2-3   u16 LE:  bits 0-10 = 11-bit CAN ID
                    bit 11    = flag (set from request field; response must match, else E113)
                    bits 12-15 = DLC
byte 4..   CAN data (DLC bytes, max 8)
```
So N = DLC + 2.

## Gateway initialisation (sent first after opening the port)

```
TX  AD 42 F0 03 F0 02 D9      type 2, data F0 03 F0 02  (likely 0x03F0 / 0x02F0 as an ID filter or mask)
RX  AD 43 F0 03 F0 02 xx      type 3, echo
```
Same frame is reused by job 6 (`sub_412B40`).

## CAN nodes / IDs

| Request ID | Response ID | Use |
|---|---|---|
| `0x6E4` | `0x6F4` | Main diagnostic service channel ("read value" protocol below) |
| `0x6E0` | `0x6F0` / `0x6F1` | Second node, a command sequence that ends in an 8-byte raw read on `0x6F1` |
| `0x2ED` | `0x2FD` | **Erase malfunction history**: single command `02 FF`, answer is a 1-byte status (job 6). The program then re-reads the 1 KB block to check the history is empty ("Erase failed" otherwise) |

Which physical unit (drive unit, battery, display) owns which ID cannot be read from the code.
Because the battery and the drive unit/display are separate screens, these are probably the
drive unit on one ID set and the battery on the other, but that is an inference.

The receiver treats responses from `0x6F1` and `0x2FD` specially: it accepts their data without the echo check.

### 0x6E4 → 0x6F4 "read" service
```
request  DLC 2:  [svc, idx]
response DLC 7:  [svc, idx, status, v0, v1, v2, v3]     value = u32 LE
```
* `svc` and `idx` must be echoed back (otherwise E106 "Data is invalid"); the app also compares `svc` directly.
* `status` 0 = OK; `0x10` = busy (retried up to 6× at 50 ms); anything else → **E109 "Response code error [XX]"**.

| svc | idx | Used by (job #) | Notes |
|---|---|---|---|
| 0x00 | 0 | handshake after connect (`sub_4116F0`) | status *and* idx must be 0 |
| 0x01 | 0 | job 0 (`sub_411870`, menu **Retry**) and the background link check (`sub_411760`) | status read, used to confirm the connection |
| 0xFF | 0 | job 1 (`sub_411960`, menu **Drive Unit System off**, F4) | **switches the drive unit system off**. Not a read |
| 0x03 | 0–3 | job 2/7 battery read (`sub_411A50`) | battery live values, see field map |
| 0x02 | 0–2 | job 3/8 drive-unit read (`sub_4121B0`) | drive-unit test values, see field map |
| 0x10 | 0 | job 9 / 2 | sent after the 0x12 loop (probably closes it) |
| 0x11 | 0 | job 9 / 2 | sent before the 0x12 loop (probably opens it) |
| 0x12 | 0–63 | job 9 / 2 | 64 × 4 bytes = a 256-byte battery data block, see field map |
| 0x20 | 1 / 0 | job 4 (`sub_412840`, button **Display unit function check**) | lights all display segments; idx toggles on (1) and off (0) |
| 0x30 | 0 | job 5 (`sub_412940`, button **Motor rotation check**) | starts turning the motor… |
| 0x31 | 0 | job 5 | …then polled every 90 ms while a progress bar runs (about 50 polls, ~5 s). `v0 == 2` at any poll means "Can not detect motor rotation"; otherwise the result is "Motor working". `v0 > 2` → E106 |

### 0x6E0 memory read (jobs 2, 3, 6, 10)
```
TX 0x6E0 [11]                         → 0x6F0 [11 00]     start (status 0 = ok, else E109)
TX 0x6E0 [12, lenLo, lenHi, aLo, aHi] → 0x6F0 [12 00]     set length and address (u16 LE each)
TX 0x6E0 [13]                         → 0x6F1 [8 bytes]   repeat until `len` bytes have arrived (8 per reply)
```
| Job | `[12 …]` sent | Reads |
|---|---|---|
| 2/7 battery | `12 08 00 40 01` | 8 bytes at 0x0140. Only the first 4 are kept: the **odometer** |
| 3/8 drive unit | `12 00 04 00 00` | 1024 bytes at 0x0000: the **drive-unit data block** |
| 10 (`sub_412560`), also run at the end of job 6 | `12 00 04 00 00` | the same 1 KB at 0x0000. Its loop counter steps by 768 up to 98304, but that only drives the progress bar: 128 replies × 8 bytes = 1024 bytes |

**Readable range (tested on hardware):** only 0x000–0x3FF, which looks like a 1 KB EEPROM. A `[12 …]` setup for any address from 0x400 up to 0xFFF8 is refused with status `02` in the `0x6F0` reply.

There is also an unused template `0x6E0 [10]` → `0x6F0 [10 00]`.

## Jobs and what starts them

The program runs each CAN conversation as a numbered "job" on a background thread (`sub_410E40`, dispatcher `sub_4117E0`). The menu commands that queue them, from the menu resources:

| Job | Menu / button (command ID) | What goes on the bus | Effect on the bike |
|---|---|---|---|
| 0 | Retry (32811) | 0x6E4 svc 01 | none (status read) |
| 1 | **Drive Unit System off**, F4 (32775) | 0x6E4 svc FF | **switches the system off** |
| 2 | Battery, F3 (32773) | svc 03 ×4, then 0x6E0 read of 8 bytes at 0x140 | none |
| 3 | Drive Unit/Display, F2 (32774) | svc 02 ×3, then 0x6E0 read of 1 KB | none |
| 4 | **Display unit function check** (Check1, 32814) | svc 20, idx 1 = on / 0 = off | lights all display segments |
| 5 | **Motor rotation check** (Check2, 32815) | svc 30, then svc 31 polled | **turns the motor** |
| 6 | **Erase**, F6 (32790), after an "Erase malfunction history ?" prompt | 0x2ED [02 FF], then job 10 | **erases the malfunction history** |
| 7 / 8 | Scan (32813) on the battery / drive-unit screens | same as jobs 2 / 3 | none |
| 9 | Save (32820) on the battery screen | svc 11, svc 12 ×64, svc 10 | none |
| 10 | Save, F12 (32784) on the drive-unit screen | 0x6E0 read of 1 KB | none |

The Python client and web page implement only the jobs marked "none", and `yamaha_diag.py value` refuses svc 20, 30, 31 and FF.

### Connection and link check

After opening the port the thread sends the gateway filter frame (type 2), then the svc 00 handshake. It repeats the type-2 frame until the gateway acknowledges it, then sends the svc 00 handshake on a timer (500 ms, shortened to 100 ms once the link is up) and reads svc 01 once. So the drive unit sees a steady stream of requests whenever the program is connected. If a handshake fails with E104 the program closes the port and reconnects.

## Field map (where each on-screen value comes from)

The document object keeps two raw blocks that the jobs fill and the screens read:
* **Battery block**, document +632, 0x114 bytes (`sub_411A50`)
* **Drive-unit block**, document +908, 0x40C bytes (`sub_4121B0`)

The labels come from the exe's string table (English, lang 0x409). The units and scaling come from the format calls.

### Battery screen (`sub_41A040`, printed by `sub_409A80`)
| Label | Source | Decode |
|---|---|---|
| (not shown) | 0x6E4 svc 03 idx 0 | u32 |
| Battery voltage | 0x6E4 svc 03 idx 1 | u32 × 0.05 → V |
| Inside temperature | 0x6E4 svc 03 idx 2 | s32 × 0.1 → °C |
| Residual battery capacity | 0x6E4 svc 03 idx 3 | u32 → % |
| Total number of battery charging cycles | svc 12 block, byte 0x4C | u16 **big-endian** → times |
| Total time since first charge | svc 12 block, bytes 0x56–0x59 | u32 **big-endian** seconds ÷ 86400 → days |
| Charge start from 75–100 % | svc 12 block, 0x5A | u16 BE → count |
| Charge start from 50–74 % | svc 12 block, 0x5C | u16 BE → count |
| Charge start from 25–49 % | svc 12 block, 0x5E | u16 BE → count |
| Charge start from 0–24 % | svc 12 block, 0x60 | u16 BE → count |
| Mileage (customer info, pre-filled) | 0x6E0 read at 0x0140, first 4 bytes | u32 LE ÷ 100 → km, or × 10 ÷ 1609 → miles |

"svc 12 block" means the 256 bytes made by concatenating the 4 value bytes of svc 12 idx 0…63, in wire order.
The program reads multi-byte fields from it as big-endian.

### Drive unit / Display screen (`sub_41F650`, `sub_41E380`, printed by `sub_40AE60`)
"System function test":

| Label | Source | Decode |
|---|---|---|
| Speed sensor | 0x6E4 svc 02 idx 0 | u32 → times |
| Torque sensor reference voltage | 0x6E4 svc 02 idx 1 | u32 ÷ 10 → V |
| Motor output current | 0x6E4 svc 02 idx 2 | u32 → % |

The OK/Failed results for the five tests (speed sensor, motor output current, torque reference voltage, display check, motor rotation check) come from `sub_406F20`. I did not decode that function.

**Malfunction history.** These are 16-byte records at offset 0x100 of the 1 KB drive-unit block (from the 0x6E0 read). The screen and printout show the first 3:

| Rec. byte | Label | Decode |
|---|---|---|
| 0 | malfunction code | u8; look it up in the code table below (0 = empty slot) |
| 2 | Occurrence time from system ON | u8 minutes → "h hour mm min" |
| 5 | Speed | u8 km/h (mph = × 1000 ÷ 1609) |
| 6 | Cadence | u8 rpm |
| 9 | Torque sensor reference voltage | u8 × 0.02 → V |
| 11 | Battery voltage | u8 → V |
| 12 | Drive Unit inside temperature | s8 → °C |
| 13–15 | "Mileage:" | u24 LE. Note that the format string prints the number as "%.0f hour" |

There is a second layout. When the byte at document +287 is 2, the codes come from a list of 16 bytes at offset 0xA0 of the same block instead (`sub_406B40`). That byte probably marks a different drive-unit or display generation, but that is unconfirmed.

### Malfunction code table (0x436E98: `{code, n, string id}`, ends at 255)
The middle number is probably the code the bike's display shows (unconfirmed).

| Code | n | Meaning |
|---|---|---|
| 0x01 | 49 | No communication signals |
| 0x10 / 0x11 / 0x12 | 49 | Disconnected / Short-circuited / Wiring failure torque sensor ↔ controller |
| 0x13, 0x14 | 50 | Wiring failure coil ↔ circuit board (wire nearly disconnected) |
| 0x20 | 51 | Abnormal no-load voltage |
| 0x21–0x24 | 52–55 | Abnormal voltage while running (high constant voltage / others / low speed) |
| 0x25 | 56 | Torque sensor or crank sensor failure |
| 0x26 | 57 | Short-circuited or crank sensor failure |
| 0x30, 0x31 | 97 | Abnormal U-phase / W-phase current sensor voltage while the motor is stopped |
| 0x32–0x37 | 98 | Over current on motor phase U/V/W |
| 0x40 | 99 | Failure in data reading |
| 0x41 / 0x42 | 102 | External memory data error / EEPROM error |
| 0x50 / 0x51 / 0x52 | 100 | Board temperature too low (−20 °C) / too high (125 °C) / sensor nearly detached |
| 0x60–0x63 | 103 | 3 leads / yellow (U) / blue (V) / white (W) lead disconnected |
| 0x70 / 0x71 | 104 | Red lead disconnected or shorted / black lead shorted |
| 0x80 | 113 | Can't receive data from battery correctly |
| 0x81 | 115 | Battery voltage too high (45 V) |
| 0x83–0x8D | 116 | Battery: charging over current, discharging over current, under voltage, overcharging, cell temp, short circuit, AFE fault, FET temp, zero charging current, charge timeout, charge timeout (temp) |
| 0x90 | 121 | Abnormal DC current |

### Example wire bytes
```
AD 41 E4 26 00 00 B5          0x6E4 [00 00]   handshake
AD 41 E4 26 12 05 9E          0x6E4 [12 05]   read battery block bytes 0x14-0x17
AD 31 E0 16 13 C6             0x6E0 [13]
AD 41 ED 22 02 FF AF          0x2ED [02 FF]
```

## Error codes (`sub_412F70`, table at 0x4379A0/0x4379D0)
| Code | Text | Raised when |
|---|---|---|
| E101 | Communication thread start error | |
| E102 | Communication port open error | `CreateFile`/`SetCommState` failed |
| E103 | Receive error | no valid response before timeout |
| E104 | Transmission error | `WriteFile` failed or was short |
| E105 | Checksum error | response checksum bad |
| E106 | Data is invalid | echoed svc/idx mismatch |
| E107 | Device ID is invalid | |
| E108 | Data length error | response length ≠ expected DLC |
| E109 | Response code error `[XX]` | non-zero status byte (XX shown) |
| E110 | Response is inappropriate | |
| E111 | CAN-ID is invalid | |
| E112 | (B)CAN-ID is invalid | response type/data does not match the expected template |
| E113 | (no text; shown as "E113") | flag bit 11 mismatch |

## Code map
| Function | Role |
|---|---|
| `0x413690` | open + configure COM port |
| `0x4139E0` | write raw bytes |
| `0x413CB0` | read one `0xAD` frame |
| `0x413B10` | wait for a frame from a specific CAN ID |
| `0x412C20` | build request, send, receive and validate response |
| `0x413040` | checksum |
| `0x410E40` | communication thread (connect, init, job queue) |
| `0x4117E0` | job dispatcher (jobs 0–10) |
| `0x436A00…0x436BA4` | 28-byte request templates (`u16 id; u8 type; u8 dlc; u8 flag; u8 data[9]; u16 resp_id; u8 resp_type; u8 resp_dlc; u8 resp_flag; u8 resp_data[9]`) |

## Python client

`yamaha_diag.py` implements the read-only parts of this protocol. It needs pyserial (`pip install pyserial`).

```
python3 yamaha_diag.py ports                         # list serial devices
python3 yamaha_diag.py --port DEV -v ping            # gateway init + handshake, with frame trace
python3 yamaha_diag.py --port DEV battery [--hex]    # battery screen values
python3 yamaha_diag.py --port DEV du [--hex]         # drive-unit test values + malfunction history
python3 yamaha_diag.py --port DEV value 0x03 1       # one raw 0x6E4 read
python3 yamaha_diag.py --port DEV dump --length 1024 --addr 0 -o du.bin
python3 yamaha_diag.py --port DEV monitor --seconds 10
```
It deliberately leaves out svc 0x20/0x30/0x31 and 0x2ED `02 FF`, because one of them is probably the erase action.

## Observed on hardware (2026-12-17)

Adapter: STM32 Virtual ComPort, USB 0483:5740. (Raw traces and dumps from this bike are not published.)

* Framing, checksums, the gateway init/ack, the CAN IDs, the svc echo/status, busy = 0x10 (four busy replies before svc 12 idx 0 answered) and the 0x6E0 memory read all behaved exactly as decoded.
* Battery values were plausible: 37.0 V, 6.3 °C, 51 %, 574 cycles, 2725 days, 20 085 km.
* svc 03 idx 0 returned 11000, which is probably the nominal capacity in mAh (11 Ah). This is a guess.
* The 0x6E0 memory is the **drive unit's**. Its address 0x140 holds the odometer, and the battery job reads that same value.
* Drive-unit block bytes 0x04–0x09 / 0x10–0x14 contain ASCII `PX0S70` / `X0S70`, possibly a model or part code.
* The malfunction history at 0x100 was empty. Instead, the alternate code list at 0xA0 held `17 17 17`, and three 16-byte records starting with 0x17 sit at 0xC0, 0xD0 and 0xE0. Code 0x17 is **not** in v2.0.0's code table, and the bytes do not decode sensibly with the 0x100 record layout. This drive unit may be a newer generation than this program version fully supports.

## Confirmed by Yamaha's own documents (service manual and the software's quick guide)

* **The "adapter" is the display unit.** The quick guide connects a USB cable straight to the display's USB port, then puts it in PC mode by holding *assist down* + *power* for 2 s ("Pc" / "USB PC CONN" appears). This explains why the bus monitor heard nothing: the display relays only replies to its own requests.
* **Speed sensor:** the count goes up while the wheel with the sensor magnet turns. **Motor output current:** goes up while you hold the rear brake and push hard on the pedals.
* **Other buttons in the program:**
  * *Erase malfunction history* deletes all of it.
  * *Display check* lights all segments.
  * *Motor rotation check*: actually turns the motor.
  * *Power off* turns the system off.

  These match the commands left unimplemented (svc 0x20 with a parameter, svc 0x30/0x31 with a progress bar, 0x2ED `02 FF`). Which command is which is not proven.
* **Malfunction records = "freeze frame data" (FFD):** the drive-unit conditions at the moment a fault was detected.
* **Battery data is stored in the BMC** (the battery management controller). Residual capacity is the state of charge, not battery wear.
* **Display error codes:** the middle number `n` in the program's code table, written in hex, is the code the display shows. For example, internal 0x25 has n = 56 = 0x38, which is code **38** "Crank sensor" in the DU-01 manual. Codes 31–39 are torque/crank sensor, 61–68 controller/motor/encoder, 71/73 battery, 79 DC/DC, 12/13 display communication.

## Candidate fields not used by the program (from this bike's dumps, unconfirmed)

Battery block (big-endian):
| Offset | Value seen | Candidate meaning | Basis |
|---|---|---|---|
| svc 03 idx 0 | 11000 | nominal capacity 11 Ah | |
| 0x62 u32 | 4 024 271 | total discharge (riding) time in s = 1 118 h | 0x6E+0x72+0x76+0x7A add up to exactly this; 20 085 km ÷ 1 118 h ≈ 18 km/h |
| 0x6E/0x72/0x76/0x7A u32 | 3 381 614 / 605 150 / 31 469 / 6 038 | that time split into 4 bins (current or temperature bands?) | exact sum |
| 0x66 u32 | 3 580 591 | total charging time in s = 995 h (≈ 1.7 h per charge over 574 charges) | plausible magnitude |
| 0x6A u32 | 227 908 381 | another age in s (2 638 days; 88 days less than "since first charge") | magnitude |
| 0xB6–0xC1 s16 pairs | 446/−60, 446/−51, 516/−70 | lifetime max/min temperatures × 0.1 °C for three sensors (44.6/−6.0, 44.6/−5.1, 51.6/−7.0 °C) | same scale as the live temperature |
| 0x10–0x37 | two increasing lists of 10 u16 (9001…9139, 14240…14330) | some kind of log | unknown |

Drive-unit block (little-endian like the odometer):
| Offset | Value seen | Candidate meaning |
|---|---|---|
| 0x04 / 0x10 | ASCII `PX0S70` and `X0S70`, each followed by two bytes | part code plus a number that may be a serial (values not published) |
| 0x160–0x16F u32 ×4 | 3 480 323 / 3 151 648 / 2 632 540 / 3 769 509 | per-assist-mode distance in m? Sums to 13 034 km = 65 % of the odometer |
| 0x98 u16 | 1118 | matches the battery's 1 118 h exactly; possibly a battery-hours mirror |
| 0x144 / 0x150 u32 | 43 796 / 48 437 | time counters (minutes?) |

The way to confirm these is to read again after a known ride or charge and compare which values changed, and by how much.

## Open questions
* Battery and drive-unit data both come through **0x6E4 / 0x6E0**, so these IDs probably belong to the drive unit (or display), which relays battery data. The code does not prove this.
* What the value returned by svc 0x01 means (the program only checks that the read succeeds).
* The OK/Failed logic in `sub_406F20`, the meaning of the byte at document +287, and the gateway's type-6 frames.
* Serial numbers (DU, battery, frame) appear to be typed in by the user on the print/save form. I found no code that reads them over CAN.

## Related work

[bobmorane83/Giant-CanBus](https://github.com/bobmorane83/Giant-CanBus) sniffed the CAN bus of a Giant Trance E+ 2019, whose SyncDrive Pro motor is a Yamaha PW-X. It is the same kind of bus, one layer down: it records the units' normal traffic at 500 kbit/s with a Raspberry Pi, while this document covers the diagnostic request/reply service that the display passes on to a PC. None of the diagnostic IDs here (0x6E0/0x6E4/0x2ED and their replies) appear in those logs, which is expected since no diagnostic tool was connected. About two-thirds of the logged frames are remote frames and many have random-looking 29-bit IDs, so parts of that capture look corrupted.

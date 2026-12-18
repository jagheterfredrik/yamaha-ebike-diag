#!/usr/bin/env python3
"""Read-only client for the Yamaha e-Bike diagnostic USB/CAN adapter.

Re-implements the protocol described in PROTOCOL.md (which was recovered from
YAMAHA_e-Bike_diag.exe v2.0.0). Only *read* operations are implemented. The commands that act on the bike
are deliberately left out and refused by `value`: 0x6E4 svc 0x20 (display
function check), 0x30/0x31 (motor rotation check), 0xFF (drive unit system
off) and 0x2ED [02 FF] (erase malfunction history).

Requires pyserial:  pip install pyserial

Examples:
    python3 yamaha_diag.py ports
    python3 yamaha_diag.py --port /dev/cu.usbserial-XXXX battery
    python3 yamaha_diag.py --port /dev/cu.usbserial-XXXX du
    python3 yamaha_diag.py --port /dev/cu.usbserial-XXXX dump --length 1024 --addr 0 -o du.bin
    python3 yamaha_diag.py --port /dev/cu.usbserial-XXXX -v monitor
    python3 yamaha_diag.py selftest
"""
from __future__ import annotations

import argparse
import struct
import sys
import time
from dataclasses import dataclass

SYNC = 0xAD

# frame types (low nibble of byte 1)
T_CAN = 1          # wrapped CAN frame
T_GW_FILTER = 2    # PC -> adapter: filter setup
T_GW_ACK = 3       # adapter -> PC: echo of the filter setup
T_IGNORE = 6       # skipped by the original program

# CAN IDs
ID_SVC_REQ, ID_SVC_RSP = 0x6E4, 0x6F4       # [svc, idx] value service
ID_MEM_REQ, ID_MEM_RSP = 0x6E0, 0x6F0       # memory-read control
ID_MEM_DATA = 0x6F1                          # memory-read data (8 bytes)

GW_INIT_DATA = bytes([0xF0, 0x03, 0xF0, 0x02])

STATUS_BUSY = 0x10


class DiagError(Exception):
    """Protocol-level failure. `code` matches the original program's E1xx codes."""

    def __init__(self, code: int, msg: str):
        super().__init__(f"E{code} {msg}")
        self.code = code


# --------------------------------------------------------------------------- framing


# 0x6E4 services that make the bike do something (from the original program's menus).
UNSAFE_SVC = {0x20: "Display unit function check", 0x30: "Motor rotation check (start)",
              0x31: "Motor rotation check (poll)", 0xFF: "Drive Unit System off"}

def checksum(body: bytes) -> int:
    """Two's-complement of the byte sum, over everything after the 0xAD sync byte."""
    return (-sum(body)) & 0xFF


def encode_frame(ftype: int, payload: bytes) -> bytes:
    if len(payload) > 15:
        raise ValueError("payload too long (max 15 bytes)")
    body = bytes([(len(payload) << 4) | (ftype & 0x0F)]) + payload
    return bytes([SYNC]) + body + bytes([checksum(body)])


def encode_can(can_id: int, data: bytes, flag: bool = False) -> bytes:
    if len(data) > 8:
        raise ValueError("CAN data too long (max 8 bytes)")
    word = (can_id & 0x7FF) | (0x800 if flag else 0) | (len(data) << 12)
    return encode_frame(T_CAN, struct.pack("<H", word) + data)


@dataclass
class Frame:
    ftype: int
    payload: bytes
    raw: bytes

    @property
    def is_can(self) -> bool:
        return self.ftype == T_CAN and len(self.payload) >= 2

    @property
    def can_id(self) -> int:
        return struct.unpack_from("<H", self.payload)[0] & 0x7FF

    @property
    def can_flag(self) -> bool:
        return bool(struct.unpack_from("<H", self.payload)[0] & 0x800)

    @property
    def can_data(self) -> bytes:
        dlc = struct.unpack_from("<H", self.payload)[0] >> 12
        return self.payload[2:2 + dlc]

    def __str__(self) -> str:
        if self.is_can:
            return f"CAN 0x{self.can_id:03X} [{self.can_data.hex(' ')}]"
        return f"type {self.ftype} [{self.payload.hex(' ')}]"


def decode_frame(raw: bytes) -> Frame:
    if len(raw) < 3 or raw[0] != SYNC:
        raise DiagError(103, "bad sync")
    n = raw[1] >> 4
    if len(raw) != n + 3:
        raise DiagError(108, "data length error")
    if sum(raw[1:]) & 0xFF:
        raise DiagError(105, "checksum error")
    return Frame(raw[1] & 0x0F, raw[2:2 + n], raw)


# --------------------------------------------------------------------------- link

class Adapter:
    def __init__(self, ser, verbose: bool = False, timeout: float = 1.0):
        self.ser = ser
        self.verbose = verbose
        self.timeout = timeout

    @classmethod
    def open(cls, port: str, **kw) -> "Adapter":
        try:
            import serial  # type: ignore
        except ImportError:
            sys.exit("pyserial is required: pip install pyserial")
        ser = serial.Serial(port, baudrate=115200, bytesize=8,
                            parity=serial.PARITY_EVEN, stopbits=1, timeout=0.05)
        ser.rts = True
        time.sleep(0.01)
        ser.reset_input_buffer()
        return cls(ser, **kw)

    def close(self):
        self.ser.close()

    def _log(self, direction: str, raw: bytes, frame: Frame | None = None):
        if self.verbose:
            extra = f"   {frame}" if frame else ""
            print(f"{direction} {raw.hex(' ')}{extra}", file=sys.stderr)

    def send(self, raw: bytes):
        self._log("TX", raw, decode_frame(raw))
        self.ser.write(raw)
        self.ser.flush()

    def _read_exact(self, n: int, deadline: float) -> bytes:
        buf = b""
        while len(buf) < n:
            if time.monotonic() > deadline:
                raise DiagError(103, "receive timeout")
            buf += self.ser.read(n - len(buf))
        return buf

    def recv_frame(self, timeout: float | None = None) -> Frame:
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:  # resync on the 0xAD byte
            b = self._read_exact(1, deadline)
            if b[0] == SYNC:
                break
            self._log("??", b)
        hdr = self._read_exact(1, deadline)
        rest = self._read_exact((hdr[0] >> 4) + 1, deadline)
        raw = b + hdr + rest
        frame = decode_frame(raw)
        self._log("RX", raw, frame)
        return frame

    def wait_can(self, ids: tuple[int, ...], timeout: float | None = None) -> Frame:
        """Wait for a CAN frame from one of `ids`, skipping everything else."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise DiagError(103, f"no response from {'/'.join(hex(i) for i in ids)}")
            f = self.recv_frame(left)
            if f.ftype == T_IGNORE:
                continue
            if f.is_can and f.can_id in ids:
                if f.can_flag:
                    raise DiagError(113, "unexpected flag bit")
                return f

    # ---------------------------------------------------------------- operations

    def init_gateway(self):
        self.send(encode_frame(T_GW_FILTER, GW_INIT_DATA))
        deadline = time.monotonic() + self.timeout
        while True:
            f = self.recv_frame(max(0.0, deadline - time.monotonic()))
            if f.ftype == T_GW_ACK:
                if f.payload != GW_INIT_DATA:
                    raise DiagError(106, f"unexpected gateway ack {f.payload.hex(' ')}")
                return

    def read_value(self, svc: int, idx: int = 0, retries: int = 6) -> bytes:
        """0x6E4 [svc, idx] -> 0x6F4 [svc, idx, status, 4 value bytes]."""
        for _ in range(retries + 1):
            self.send(encode_can(ID_SVC_REQ, bytes([svc, idx])))
            d = self.wait_can((ID_SVC_RSP,)).can_data
            if len(d) != 7:
                raise DiagError(108, f"svc {svc:#04x}: expected 7 bytes, got {len(d)}")
            if d[0] != svc or d[1] != idx:
                raise DiagError(106, f"svc {svc:#04x}/{idx}: echo mismatch {d.hex(' ')}")
            if d[2] == STATUS_BUSY:
                time.sleep(0.05)
                continue
            if d[2] != 0:
                raise DiagError(109, f"response code error [{d[2]:02X}] (svc {svc:#04x}/{idx})")
            return bytes(d[3:7])
        raise DiagError(109, f"response code error [{STATUS_BUSY:02X}] (busy, svc {svc:#04x}/{idx})")

    def read_u32(self, svc: int, idx: int = 0) -> int:
        return struct.unpack("<I", self.read_value(svc, idx))[0]

    def _mem_cmd(self, data: bytes):
        self.send(encode_can(ID_MEM_REQ, data))
        d = self.wait_can((ID_MEM_RSP,)).can_data
        if len(d) != 2 or d[0] != data[0]:
            raise DiagError(106, f"mem cmd {data.hex(' ')}: bad reply {d.hex(' ')}")
        if d[1] != 0:
            raise DiagError(109, f"response code error [{d[1]:02X}] (mem cmd {data[0]:#04x})")

    def read_memory(self, length: int, addr: int, progress=None) -> bytes:
        """0x6E0 [11]; [12 len addr]; then [13] repeatedly -> 8 bytes per reply from 0x6F1."""
        if not (0 < length <= 0xFFFF and 0 <= addr <= 0xFFFF):
            raise ValueError("length/addr must fit in 16 bits")
        self._mem_cmd(bytes([0x11]))
        time.sleep(0.2)
        self._mem_cmd(bytes([0x12]) + struct.pack("<HH", length, addr))
        time.sleep(0.05)
        out = bytearray()
        while len(out) < length:
            self.send(encode_can(ID_MEM_REQ, bytes([0x13])))
            f = self.wait_can((ID_MEM_DATA, ID_MEM_RSP))
            if f.can_id == ID_MEM_RSP:
                raise DiagError(109, f"memory read refused: {f.can_data.hex(' ')}")
            out += f.can_data
            if progress:
                progress(min(len(out), length), length)
            time.sleep(0.01)
        return bytes(out[:length])

    def handshake(self):
        """svc 0x00: the original requires status 0 and index echo 0."""
        self.read_value(0x00, 0)


# --------------------------------------------------------------------------- high level

def be16(b: bytes, o: int) -> int:
    return struct.unpack_from(">H", b, o)[0]


def be32(b: bytes, o: int) -> int:
    return struct.unpack_from(">I", b, o)[0]


def read_battery(a: Adapter, with_block: bool = True) -> dict:
    v = [a.read_value(0x03, i) for i in range(4)]
    u = [struct.unpack("<I", x)[0] for x in v]
    res = {
        "svc03_idx0_raw": u[0],
        "battery_voltage_V": round(u[1] * 0.05, 2),
        "inside_temperature_C": round(struct.unpack("<i", v[2])[0] * 0.1, 1),
        "residual_capacity_pct": u[3],
    }
    if with_block:
        odo = a.read_memory(8, 0x0140)
        odo_raw = struct.unpack_from("<I", odo)[0]
        res["mileage_km"] = odo_raw / 100
        res["mileage_mile"] = round(odo_raw * 10 / 1609, 1)

        a.read_value(0x11, 0)
        block = b"".join(a.read_value(0x12, i) for i in range(64))
        a.read_value(0x10, 0)
        res.update({
            "charge_cycles": be16(block, 0x4C),
            "days_since_first_charge": be32(block, 0x56) // 86400,
            "charge_start_0_24pct": be16(block, 0x60),
            "charge_start_25_49pct": be16(block, 0x5E),
            "charge_start_50_74pct": be16(block, 0x5C),
            "charge_start_75_100pct": be16(block, 0x5A),
            "battery_block_hex": block.hex(),
        })
    return res


MALFUNCTION = {
    0x01: "No communication signals", 0x10: "Disconnected", 0x11: "Short-circuited",
    0x12: "Wiring failure between torque sensor and controller",
    0x13: "Wiring failure coil/circuit board (nearly disconnected)",
    0x14: "Wiring failure coil/circuit board (nearly disconnected)",
    0x20: "Abnormal no-load voltage",
    0x21: "Abnormal voltage (running, high constant voltage)",
    0x22: "Abnormal voltage (running, high constant voltage)",
    0x23: "Abnormal voltage (running, others)",
    0x24: "Abnormal voltage (running at low speed)",
    0x25: "Torque sensor or crank sensor failure",
    0x26: "Short-circuited or crank sensor failure",
    0x30: "Abnormal U-phase current sensor voltage (motor stopped)",
    0x31: "Abnormal W-phase current sensor voltage (motor stopped)",
    0x32: "Over current U phase", 0x33: "Over current V phase", 0x34: "Over current W phase",
    0x35: "Over current U phase", 0x36: "Over current V phase", 0x37: "Over current W phase",
    0x40: "Failure in data reading", 0x41: "External memory data error", 0x42: "EEPROM error",
    0x50: "Board temperature too low (-20C)", 0x51: "Board temperature too high (125C)",
    0x52: "Board temperature sensor nearly detached",
    0x60: "3 lead wires disconnected", 0x61: "Yellow lead disconnected (U)",
    0x62: "Blue lead disconnected (V)", 0x63: "White lead disconnected (W)",
    0x70: "Red lead disconnected or short-circuited", 0x71: "Black lead short-circuited",
    0x80: "Can't receive data from battery", 0x81: "Battery voltage too high (45V)",
    0x83: "Charging over current", 0x84: "Discharging over current", 0x85: "Under voltage",
    0x86: "Overcharging", 0x87: "Cell temperature fault", 0x88: "Short circuit",
    0x89: "AFE fault", 0x8A: "FET temperature fault", 0x8B: "Zero charging current",
    0x8C: "Charge time out", 0x8D: "Charge time out (temperature)", 0x90: "Abnormal DC current",
}


def decode_du_record(rec: bytes) -> dict | None:
    if rec[0] == 0:
        return None
    return {
        "code": f"0x{rec[0]:02X}",
        "meaning": MALFUNCTION.get(rec[0], "unknown"),
        "time_since_on": f"{rec[2] // 60}h{rec[2] % 60:02d}m",
        "speed_kmh": rec[5],
        "cadence_rpm": rec[6],
        "torque_ref_V": round(rec[9] * 0.02, 2),
        "battery_V": rec[11],
        "du_temp_C": struct.unpack_from("b", rec, 12)[0],
        "field_13_15": rec[13] | rec[14] << 8 | rec[15] << 16,
    }


def read_du(a: Adapter, with_block: bool = True, progress=None) -> dict:
    u = [a.read_u32(0x02, i) for i in range(3)]
    res = {
        "speed_sensor_count": u[0],
        "torque_sensor_ref_V": u[1] / 10,
        "motor_output_current_pct": u[2],
    }
    if with_block:
        block = a.read_memory(1024, 0x0000, progress)
        recs = [decode_du_record(block[0x100 + 16 * i:0x110 + 16 * i]) for i in range(3)]
        res["malfunction_history"] = [r for r in recs if r]
        res["alt_code_list_0xA0"] = [f"0x{c:02X}" for c in block[0xA0:0xB0] if c]
        res["du_block_hex"] = block.hex()
    return res


# --------------------------------------------------------------------------- selftest

def selftest():
    # Frames computed by hand from the decompiled encoder (see PROTOCOL.md).
    cases = {
        encode_frame(T_GW_FILTER, GW_INIT_DATA): "ad 42 f0 03 f0 02 d9",
        encode_can(0x6E4, bytes([0x00, 0x00])): "ad 41 e4 26 00 00 b5",
        encode_can(0x6E4, bytes([0x12, 0x05])): "ad 41 e4 26 12 05 9e",
        encode_can(0x6E0, bytes([0x13])): "ad 31 e0 16 13 c6",
        encode_can(0x2ED, bytes([0x02, 0xFF])): "ad 41 ed 22 02 ff af",
        encode_can(0x6E0, bytes([0x12, 0x08, 0x00, 0x40, 0x01])): "ad 71 e0 56 12 08 00 40 01 fe",
    }
    for got, want in cases.items():
        assert got.hex(" ") == want, (got.hex(" "), want)
        f = decode_frame(got)
        assert f.raw == got
    f = decode_frame(bytes.fromhex("ad41e4260000b5"))
    assert f.can_id == 0x6E4 and f.can_data == b"\0\0"
    try:
        decode_frame(bytes.fromhex("ad41e4260000b6"))
        raise AssertionError("bad checksum accepted")
    except DiagError as e:
        assert e.code == 105
    print("selftest OK")


# --------------------------------------------------------------------------- CLI

def _print_dict(d: dict, skip_hex: bool):
    for k, v in d.items():
        if skip_hex and k.endswith("_hex"):
            continue
        if isinstance(v, list) and v and isinstance(v[0], dict):
            print(f"{k}:")
            for i, r in enumerate(v):
                print(f"  [{i}] " + ", ".join(f"{a}={b}" for a, b in r.items()))
        else:
            print(f"{k}: {v}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--port", help="serial device, e.g. /dev/cu.usbserial-XXXX or COM3")
    p.add_argument("-v", "--verbose", action="store_true", help="print every frame")
    p.add_argument("--timeout", type=float, default=1.0, help="response timeout in seconds")
    p.add_argument("--no-init", action="store_true", help="skip the gateway filter setup")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ports", help="list serial ports")
    sub.add_parser("selftest", help="check frame encoding offline")
    sub.add_parser("ping", help="gateway init + svc 0x00 handshake")
    for name in ("battery", "du"):
        s = sub.add_parser(name, help=f"read {name} values")
        s.add_argument("--quick", action="store_true", help="skip the block/memory reads")
        s.add_argument("--hex", action="store_true", help="also print the raw blocks")
    s = sub.add_parser("value", help="raw 0x6E4 [svc, idx] read (read-only services only)")
    s.add_argument("svc", type=lambda x: int(x, 0))
    s.add_argument("idx", type=lambda x: int(x, 0), nargs="?", default=0)
    s = sub.add_parser("dump", help="memory read via 0x6E0")
    s.add_argument("--length", type=lambda x: int(x, 0), default=1024)
    s.add_argument("--addr", type=lambda x: int(x, 0), default=0)
    s.add_argument("-o", "--out", required=True)
    s = sub.add_parser("monitor", help="print every frame received (after init)")
    s.add_argument("--seconds", type=float, default=10)
    args = p.parse_args(argv)

    if args.cmd == "selftest":
        return selftest()
    if args.cmd == "ports":
        try:
            from serial.tools import list_ports  # type: ignore
        except ImportError:
            sys.exit("pyserial is required: pip install pyserial")
        for port in list_ports.comports():
            print(f"{port.device}\t{port.description}\t{port.hwid}")
        return
    if not args.port:
        p.error("--port is required")

    if args.cmd == "value" and args.svc in UNSAFE_SVC:
        raise SystemExit(f"svc {args.svc:#04x} is '{UNSAFE_SVC[args.svc]}', which acts on the bike; refusing")
    a = Adapter.open(args.port, verbose=args.verbose, timeout=args.timeout)
    try:
        if not args.no_init:
            a.init_gateway()
        time.sleep(0.1)
        if args.cmd == "ping":
            a.handshake()
            print("adapter and bike answered")
        elif args.cmd == "value":
            v = a.read_value(args.svc, args.idx)
            print(f"svc {args.svc:#04x} idx {args.idx}: {v.hex(' ')}  (u32 LE {struct.unpack('<I', v)[0]})")
        elif args.cmd == "battery":
            a.handshake()
            _print_dict(read_battery(a, not args.quick), not args.hex)
        elif args.cmd == "du":
            a.handshake()
            prog = (lambda n, t: print(f"\r{n}/{t} bytes", end="", file=sys.stderr))
            res = read_du(a, not args.quick, prog)
            print(file=sys.stderr)
            _print_dict(res, not args.hex)
        elif args.cmd == "dump":
            a.handshake()
            data = a.read_memory(args.length, args.addr,
                                 lambda n, t: print(f"\r{n}/{t} bytes", end="", file=sys.stderr))
            print(file=sys.stderr)
            with open(args.out, "wb") as fh:
                fh.write(data)
            print(f"wrote {len(data)} bytes to {args.out}")
        elif args.cmd == "monitor":
            end = time.monotonic() + args.seconds
            while time.monotonic() < end:
                try:
                    f = a.recv_frame(end - time.monotonic())
                    print(f"{f.raw.hex(' ')}   {f}")
                except DiagError as e:
                    if e.code != 103:
                        print(e)
    except DiagError as e:
        sys.exit(str(e))
    finally:
        a.close()


if __name__ == "__main__":
    main()

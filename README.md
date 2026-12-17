# Yamaha e-bike diagnostics (unofficial)

A read-only reader for Yamaha e-bike drive units and batteries. It talks to the bike through the display's USB port, using the protocol of Yamaha's *e-Bike diagnostic software* v2.0.0 (2018), which was worked out by reverse engineering that program.

**Try it in the browser:** https://jagheterfredrik.github.io/yamaha-ebike-diag/
It needs Chrome or Edge on a computer (Web Serial). Add `?demo` to the address to try it with a simulated bike.

> Unofficial and not affiliated with or endorsed by Yamaha Motor. Use at your own risk. Only read commands are implemented, on purpose: see [Safety](#safety).

## What's here

| File | What it is |
|---|---|
| [`PROTOCOL.md`](PROTOCOL.md) | The protocol: serial settings, framing and checksum, CAN IDs, the read services, the memory read, the field map with units, error and malfunction codes, and what was checked on a real bike |
| [`web/index.html`](web/index.html) | The Web Serial page (single file, no build step), also served on GitHub Pages |
| [`yamaha_diag.py`](yamaha_diag.py) | Command-line client in Python (needs `pip install pyserial`) |

## Connecting

1. Plug a USB cable into the **display unit's** USB port. It appears as an STM32 virtual COM port (USB `0483:5740`). macOS and Linux need no driver.
2. Put the display into PC mode: hold **assist down + power** for about 2 seconds until it shows "Pc" or "USB PC CONN".
3. Open the web page and click **Connect adapter**, or use the script:

```bash
pip install pyserial
python3 yamaha_diag.py ports
python3 yamaha_diag.py --port /dev/cu.usbmodemXXXX -v ping
python3 yamaha_diag.py --port /dev/cu.usbmodemXXXX battery
python3 yamaha_diag.py --port /dev/cu.usbmodemXXXX du
```

The serial link is 115200 baud, 8 data bits, even parity, 1 stop bit.

## What you can read

* **Battery:** voltage, temperature, state of charge, charging cycles, days since first charge, how full it usually was when charging started, and the odometer.
* **Drive unit:** system-test values (speed sensor pulses, torque sensor reference voltage, motor output current), the stored malfunction history ("freeze frame data") with display error codes, and the drive unit's 1 KB data block as a download.

## Safety

The original program can also erase the malfunction history, run a motor rotation check (the motor turns), light all display segments and switch the system off. Those commands are identified in `PROTOCOL.md` but **deliberately not implemented** here. Nothing in this project writes to the bike. Its readable memory is limited to 1 KB (addresses 0x000–0x3FF); the drive unit refuses anything above that.

## Status

Tested on one bike (drive unit reporting part code PX0S70). Values that the original program does not display are listed in `PROTOCOL.md` as unconfirmed candidates. Newer drive units appear to store faults in a layout the 2018 software does not fully understand.

## License

MIT, see [LICENSE](LICENSE). This repository contains no Yamaha software or documents.

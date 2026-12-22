#!/usr/bin/env python3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tn3270 import Screen, decode_address, encode_address, Tn3270Session


def sba(addr: int) -> bytes:
    return bytes([0x11]) + encode_address(addr)


class AddressTests(unittest.TestCase):
    def test_roundtrip_12bit(self):
        for addr in (0, 1, 79, 80, 1919):
            b1, b2 = encode_address(addr)
            self.assertEqual(decode_address(b1, b2), addr)


class ColorTests(unittest.TestCase):
    def test_basic_attributes_use_3279_colors(self):
        screen = Screen()
        # protected normal 0xF0, unprotected intensified 0xD8, protected intensified 0xF8
        payload = bytes([0xC2])
        payload += sba(0) + bytes([0x1D, 0xF0, 0xC8])
        payload += sba(10) + bytes([0x1D, 0xD8, 0xD9])
        payload += sba(20) + bytes([0x1D, 0xF8, 0xE6])
        screen.apply_write(payload, erase=True)
        cells = screen.snapshot()["cells"][0]
        self.assertEqual((cells[1]["ch"], cells[1]["color"]), ("H", "blue"))
        self.assertEqual((cells[11]["ch"], cells[11]["color"]), ("R", "red"))
        self.assertEqual((cells[21]["ch"], cells[21]["color"]), ("W", "white"))

    def test_sa_and_sfe_override_field_color(self):
        screen = Screen()
        payload = bytes([
            0xC2,
            0x11, 0x40, 0x40,
            0x1D, 0x40,          # unprotected field
            0x28, 0x42, 0xF6,    # SA yellow
            0x28, 0x41, 0xF4,    # SA underscore
            0xE8,                # Y
            0x29, 0x02, 0xC0, 0xF0, 0x42, 0xF3,  # SFE protected + pink
            0xD7,                # P
        ])
        screen.apply_write(payload, erase=True)
        cells = screen.snapshot()["cells"][0]
        self.assertEqual(cells[1]["ch"], "Y")
        self.assertEqual(cells[1]["color"], "yellow")
        self.assertEqual(cells[1]["highlight"], "underscore")
        self.assertEqual(cells[3]["ch"], "P")
        self.assertEqual(cells[3]["color"], "pink")

    def test_snapshot_stays_cheap(self):
        screen = Screen()
        payload = bytearray([0xC2, 0x11, 0x40, 0x40, 0x1D, 0xF0])
        payload.extend(b"\xC8" * 79)
        screen.apply_write(bytes(payload), erase=True)
        started = __import__("time").perf_counter()
        for _ in range(30):
            screen.snapshot()
        elapsed = __import__("time").perf_counter() - started
        self.assertLess(elapsed, 0.5)


class ScreenTests(unittest.TestCase):
    def test_erase_write_text(self):
        screen = Screen()
        # EW, WCC unlock, SBA 0,0 text "HI" in cp1047
        payload = bytes([0xC3, 0x11, 0x40, 0x40, 0xC8, 0xC9])
        screen.apply_write(payload, erase=True)
        snap = screen.snapshot()
        self.assertTrue(snap["text"][0].startswith("HI"))

    def test_type_and_read_modified(self):
        screen = Screen()
        # unprotected field at address 0
        payload = bytes([0xC3, 0x11, 0x40, 0x40, 0x1D, 0x00])
        screen.apply_write(payload, erase=True)
        screen.cursor = 1
        screen.type_text("AB")
        rec = screen.read_modified(0x7D)
        self.assertEqual(rec[0], 0x7D)
        self.assertIn(0xC1, rec)  # 'A' in cp1047
        self.assertIn(0xC2, rec)


class CapturedHerculesScreenTests(unittest.TestCase):
    def test_parse_live_capture_if_present(self):
        capture = Path("/tmp/herc-3270-screen.bin")
        if not capture.is_file():
            self.skipTest("no live capture")
        raw = capture.read_bytes()
        # strip telnet negotiation prefix and trailing IAC EOR
        start = raw.find(b"\xf5")
        self.assertGreaterEqual(start, 0)
        record = raw[start:]
        if record.endswith(b"\xff\xef"):
            record = record[:-2]
        session = Tn3270Session()
        session._handle_record(record)
        text = "\n".join(session.screen.snapshot()["text"])
        self.assertIn("Hercules", text)
        self.assertIn("4.9.1", text)


if __name__ == "__main__":
    unittest.main()

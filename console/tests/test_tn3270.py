#!/usr/bin/env python3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tn3270 import Screen, decode_address, encode_address, Tn3270Session


class AddressTests(unittest.TestCase):
    def test_roundtrip_12bit(self):
        for addr in (0, 1, 79, 80, 1919):
            b1, b2 = encode_address(addr)
            self.assertEqual(decode_address(b1, b2), addr)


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

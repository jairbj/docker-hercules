#!/usr/bin/env python3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import HerculesConsole, LineGate


class LineGateTests(unittest.TestCase):
    def test_collapses_a_flood_of_one_message(self):
        gate = LineGate(per_sec=2)
        shown = 0
        notes = []
        now = 10.0
        for i in range(100):
            line, note = gate.feed(f"12:00:00 HHC02269I n={i}", now)
            if line:
                shown += 1
            if note:
                notes.append(note)
        self.assertEqual(shown, 2)
        self.assertEqual(notes, [])
        line, note = gate.feed("12:00:01 HHC02269I later", now + 1.1)
        self.assertIsNotNone(line)
        self.assertIn("repeated 98 times", note)


class DuplicateLogTests(unittest.TestCase):
    def test_identical_banner_stays_one_row(self):
        console = HerculesConsole(["herclin"])
        for second in range(30):
            console._append_line(
                f"16:22:{second:02d} HHC01413I Hercules version 4.9.1.1",
                "log",
            )
        output = console.snapshot()["output"]
        self.assertEqual(output.count("HHC01413I"), 1)
        self.assertIn("(repeated 30 times)", output)

    def test_different_text_still_appears(self):
        console = HerculesConsole(["herclin"])
        console._append_line("16:22:00 HHC00811I Processor CP00: architecture mode z/Arch", "log")
        console._append_line("16:22:01 HHC01018I 0:0060 COMM: client 127.0.0.1 devtype 3270: connected", "log")
        output = console.snapshot()["output"]
        self.assertIn("architecture mode", output)
        self.assertIn("0:0060", output)


class LogFollowTests(unittest.TestCase):
    def test_tail_shows_new_lines_and_hides_the_flood(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hercules.log"
            path.write_text("16:21:47 HHC02104I Logger: log switched to /zos/logs/hercules.log\n", encoding="utf-8")
            console = HerculesConsole(["herclin"])
            try:
                console.follow_log(str(path))
                self.assertTrue(self._wait(lambda: "log switched" in console.snapshot()["output"]))
                with path.open("a", encoding="utf-8") as handle:
                    handle.write("16:22:00 HHC00811I Processor CP00: architecture mode z/Arch\n")
                    for i in range(80):
                        handle.write(f"16:22:01 HHC02269I CP00: R0={i:08X}\n")
                self.assertTrue(self._wait(lambda: "architecture mode" in console.snapshot()["output"]))
                time.sleep(1.1)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write("16:22:02 HHC02269I CP00: R0=FFFFFFFF\n")
                self.assertTrue(self._wait(lambda: "repeated" in console.snapshot()["output"]))
                output = console.snapshot()["output"]
                self.assertLess(output.count("HHC02269I CP00"), 10)
            finally:
                console.stop()

    def _wait(self, ready) -> bool:
        deadline = time.time() + 3
        while time.time() < deadline:
            if ready():
                return True
            time.sleep(0.05)
        return False


if __name__ == "__main__":
    unittest.main()

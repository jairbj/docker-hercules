"""Persistent TN3270 client and 3270 screen buffer.

The session stays connected on the server so a browser reload cannot drop
the Hercules console device. z/OS master consoles often refuse a second
connect after the first client disconnects.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Callable

IAC = 255
DONT = 254
DO = 253
WONT = 252
WILL = 251
SB = 250
SE = 240
EOR = 239

OPT_BINARY = 0
OPT_TTYPE = 24
OPT_EOR = 25
OPT_TN3270E = 40

CMD_WRITE = {0x01, 0xF1}
CMD_READ_BUFFER = {0x02, 0xF2}
CMD_WRITE_SF = {0x11, 0xF3}
CMD_ERASE_WRITE = {0x05, 0xF5}
CMD_READ_MODIFIED = {0x06, 0xF6}
CMD_ERASE_WRITE_ALT = {0x0D, 0x7E}
CMD_READ_MODIFIED_ALL = {0x0E, 0x6E}
CMD_ERASE_ALL_UNPROTECTED = {0x0F, 0x6F}

ORDER_PT = 0x05
ORDER_GE = 0x08
ORDER_SBA = 0x11
ORDER_EUA = 0x12
ORDER_IC = 0x13
ORDER_SF = 0x1D
ORDER_SA = 0x28
ORDER_SFE = 0x29
ORDER_MF = 0x2C
ORDER_RA = 0x3C

ATTR_PROTECTED = 0x20
ATTR_NUMERIC = 0x10
ATTR_MDT = 0x01
ATTR_DISPLAY_MASK = 0x0C
ATTR_NONDISPLAY = 0x0C
ATTR_INTENSIFIED = 0x08

# Extended attribute types (SA / SFE).
XA_3270 = 0xC0
XA_HIGHLIGHTING = 0x41
XA_FOREGROUND = 0x42

# 3279 color bytes are 0xF0 + the host color index. 0x00 and 0xF0 mean
# "use the field default", which is how a real 3270 paints basic attributes:
# unprotected green, unprotected intensified red, protected blue,
# protected intensified white.
COLOR_BY_CODE = {
    0xF1: "blue",
    0xF2: "red",
    0xF3: "pink",
    0xF4: "green",
    0xF5: "turquoise",
    0xF6: "yellow",
    0xF7: "white",
    0xF8: "black",
    0xF9: "blue",
    0xFA: "orange",
    0xFB: "purple",
    0xFC: "green",
    0xFD: "turquoise",
    0xFE: "white",
    0xFF: "white",
}
HIGHLIGHT_BY_CODE = {
    0xF1: "blink",
    0xF2: "reverse",
    0xF4: "underscore",
    0xF8: "intense",
}


def default_color(attr: int) -> str:
    if (attr & ATTR_DISPLAY_MASK) == ATTR_NONDISPLAY:
        return "green"
    protected = bool(attr & ATTR_PROTECTED)
    intense = (attr & ATTR_DISPLAY_MASK) == ATTR_INTENSIFIED
    if protected and intense:
        return "white"
    if protected:
        return "blue"
    if intense:
        return "red"
    return "green"


def color_name(code: int, attr: int) -> str:
    if code in COLOR_BY_CODE:
        return COLOR_BY_CODE[code]
    return default_color(attr)

AID_NONE = 0x60
AID_ENTER = 0x7D
AID_CLEAR = 0x6D
AID_PA = {1: 0x6C, 2: 0x6E, 3: 0x6B}
AID_PF = {
    1: 0xF1, 2: 0xF2, 3: 0xF3, 4: 0xF4, 5: 0xF5, 6: 0xF6,
    7: 0xF7, 8: 0xF8, 9: 0xF9, 10: 0x7A, 11: 0x7B, 12: 0x7C,
    13: 0xC1, 14: 0xC2, 15: 0xC3, 16: 0xC4, 17: 0xC5, 18: 0xC6,
    19: 0xC7, 20: 0xC8, 21: 0xC9, 22: 0x4A, 23: 0x4B, 24: 0x4C,
}

# 3270 6-bit address encoding table.
ADDR_TABLE = bytes([
    0x40, 0xC1, 0xC2, 0xC3, 0xC4, 0xC5, 0xC6, 0xC7,
    0xC8, 0xC9, 0x4A, 0x4B, 0x4C, 0x4D, 0x4E, 0x4F,
    0x50, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7,
    0xD8, 0xD9, 0x5A, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F,
    0x60, 0x61, 0xE2, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7,
    0xE8, 0xE9, 0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x6F,
    0xF0, 0xF1, 0xF2, 0xF3, 0xF4, 0xF5, 0xF6, 0xF7,
    0xF8, 0xF9, 0x7A, 0x7B, 0x7C, 0x7D, 0x7E, 0x7F,
])


def decode_address(b1: int, b2: int) -> int:
    if b1 & 0xC0:
        return ((b1 & 0x3F) << 6) | (b2 & 0x3F)
    return ((b1 & 0x3F) << 8) | b2


def encode_address(addr: int) -> bytes:
    return bytes([ADDR_TABLE[(addr >> 6) & 0x3F], ADDR_TABLE[addr & 0x3F]])


def ebcdic_decode(data: bytes, encoding: str = "cp1047") -> str:
    try:
        return data.decode(encoding)
    except LookupError:
        return data.decode("cp037", errors="replace")
    except UnicodeDecodeError:
        return data.decode(encoding, errors="replace")


def ebcdic_encode(text: str, encoding: str = "cp1047") -> bytes:
    try:
        return text.encode(encoding)
    except LookupError:
        return text.encode("cp037", errors="replace")
    except UnicodeEncodeError:
        return text.encode(encoding, errors="replace")


class Screen:
    """IBM 3270 display buffer, default 24x80."""

    def __init__(self, rows: int = 24, cols: int = 80, encoding: str = "cp1047"):
        self.rows = rows
        self.cols = cols
        self.encoding = encoding
        self.size = rows * cols
        self.sa_color = 0
        self.sa_hl = 0
        self.keyboard_locked = False
        self.alarm = False
        self.generation = 0
        self._alloc()

    def _alloc(self) -> None:
        self.size = self.rows * self.cols
        self.buffer = bytearray(self.size)  # 0 = empty/null
        self.fields = [0] * self.size  # field attribute at start, else 0
        self.is_field = [False] * self.size
        self.field_color = bytearray(self.size)
        self.field_hl = bytearray(self.size)
        self.char_color = bytearray(self.size)
        self.char_hl = bytearray(self.size)
        self.cursor = 0

    def clear(self) -> None:
        self._alloc()
        self.sa_color = 0
        self.sa_hl = 0
        self.generation += 1

    def _inc(self, addr: int) -> int:
        return (addr + 1) % self.size

    def field_start(self, addr: int) -> int | None:
        for i in range(self.size):
            pos = (addr - i) % self.size
            if self.is_field[pos]:
                return pos
        return None

    def field_attr(self, addr: int) -> int:
        start = self.field_start(addr)
        if start is None:
            return 0
        return self.fields[start]

    def is_protected(self, addr: int) -> bool:
        if self.is_field[addr]:
            return True
        return bool(self.field_attr(addr) & ATTR_PROTECTED)

    def apply_write(self, data: bytes, erase: bool) -> None:
        if not data:
            return
        wcc = data[0]
        if erase:
            self.clear()
        if wcc & 0x01:
            for i in range(self.size):
                if self.is_field[i]:
                    self.fields[i] &= ~ATTR_MDT
        self._process_orders(data[1:])
        if wcc & 0x02:
            self.keyboard_locked = False
        if wcc & 0x04:
            self.alarm = True
        self.generation += 1

    def erase_unprotected(self) -> None:
        for i in range(self.size):
            if not self.is_field[i] and not self.is_protected(i):
                self.buffer[i] = 0
                start = self.field_start(i)
                if start is not None:
                    self.fields[start] &= ~ATTR_MDT
        # cursor to first unprotected
        for i in range(self.size):
            if not self.is_protected(i):
                self.cursor = i
                break
        self.keyboard_locked = False
        self.generation += 1

    def _process_orders(self, data: bytes) -> None:
        i = 0
        addr = self.cursor
        n = len(data)
        while i < n:
            b = data[i]
            if b == ORDER_SBA and i + 2 < n:
                addr = decode_address(data[i + 1], data[i + 2]) % self.size
                i += 3
            elif b == ORDER_IC:
                self.cursor = addr
                i += 1
            elif b == ORDER_SF and i + 1 < n:
                self._start_field(addr, data[i + 1], 0, 0)
                addr = self._inc(addr)
                i += 2
            elif b == ORDER_SFE and i + 1 < n:
                count = data[i + 1]
                i += 2
                attr = color = hl = 0
                for _ in range(count):
                    if i + 1 >= n:
                        break
                    atype, aval = data[i], data[i + 1]
                    i += 2
                    if atype == XA_3270:
                        attr = aval
                    elif atype == XA_HIGHLIGHTING:
                        hl = aval
                    elif atype == XA_FOREGROUND:
                        color = aval
                self._start_field(addr, attr, color, hl)
                addr = self._inc(addr)
            elif b == ORDER_SA and i + 2 < n:
                atype, aval = data[i + 1], data[i + 2]
                if atype == XA_HIGHLIGHTING:
                    self.sa_hl = aval
                elif atype == XA_FOREGROUND:
                    self.sa_color = aval
                i += 3
            elif b == ORDER_MF and i + 1 < n:
                count = data[i + 1]
                i += 2 + (count * 2)
            elif b == ORDER_RA and i + 3 < n:
                stop = decode_address(data[i + 1], data[i + 2]) % self.size
                ch = data[i + 3]
                i += 4
                while True:
                    if not self.is_field[addr]:
                        self._put_char(addr, ch)
                    if addr == stop:
                        break
                    addr = self._inc(addr)
                    if addr == stop:
                        break
                addr = stop
            elif b == ORDER_EUA and i + 2 < n:
                stop = decode_address(data[i + 1], data[i + 2]) % self.size
                i += 3
                while addr != stop:
                    if not self.is_field[addr] and not self.is_protected(addr):
                        self._put_char(addr, 0)
                    addr = self._inc(addr)
            elif b == ORDER_PT:
                # advance to next unprotected field
                start = addr
                addr = self._inc(addr)
                while addr != start:
                    if not self.is_protected(addr):
                        break
                    addr = self._inc(addr)
                i += 1
            elif b == ORDER_GE and i + 1 < n:
                if not self.is_field[addr]:
                    self._put_char(addr, data[i + 1])
                addr = self._inc(addr)
                i += 2
            elif b < 0x40 and b not in (0x00,):
                # unknown order; skip
                i += 1
            else:
                self._put_char(addr, b)
                addr = self._inc(addr)
                i += 1
        self.cursor = addr if self.cursor >= self.size else self.cursor

    def _start_field(self, addr: int, attr: int, color: int, hl: int) -> None:
        self.is_field[addr] = True
        self.fields[addr] = attr
        self.field_color[addr] = color
        self.field_hl[addr] = hl
        self.buffer[addr] = 0
        self.char_color[addr] = 0
        self.char_hl[addr] = 0
        # A field boundary resets the character attributes that follow it.
        self.sa_color = 0
        self.sa_hl = 0

    def _put_char(self, addr: int, ch: int) -> None:
        if self.is_field[addr]:
            self.is_field[addr] = False
            self.fields[addr] = 0
            self.field_color[addr] = 0
            self.field_hl[addr] = 0
        self.buffer[addr] = ch
        self.char_color[addr] = self.sa_color
        self.char_hl[addr] = self.sa_hl

    def type_text(self, text: str) -> None:
        raw = ebcdic_encode(text, self.encoding)
        for ch in raw:
            self._type_byte(ch)
        self.generation += 1

    def _type_byte(self, ch: int) -> None:
        # skip protected cells
        start = self.cursor
        while self.is_protected(self.cursor):
            self.cursor = self._inc(self.cursor)
            if self.cursor == start:
                return
        self._put_char(self.cursor, ch)
        field = self.field_start(self.cursor)
        if field is not None:
            self.fields[field] |= ATTR_MDT
        self.cursor = self._inc(self.cursor)

    def move_cursor(self, row: int, col: int) -> None:
        row = max(0, min(self.rows - 1, row))
        col = max(0, min(self.cols - 1, col))
        self.cursor = row * self.cols + col
        self.generation += 1

    def first_unprotected(self) -> int | None:
        for i in range(self.size):
            if not self.is_protected(i):
                return i
        return None

    def read_modified(self, aid: int) -> bytes:
        out = bytearray([aid])
        out += encode_address(self.cursor)
        if aid in (AID_CLEAR, *AID_PA.values()):
            return bytes(out)
        starts = [i for i in range(self.size) if self.is_field[i] and (self.fields[i] & ATTR_MDT)]
        for start in starts:
            out.append(ORDER_SBA)
            data_addr = self._inc(start)
            out += encode_address(data_addr)
            pos = data_addr
            while not self.is_field[pos]:
                ch = self.buffer[pos]
                if ch:
                    out.append(ch)
                pos = self._inc(pos)
                if pos == start:
                    break
        return bytes(out)

    def read_buffer(self, aid: int) -> bytes:
        out = bytearray([aid])
        out += encode_address(self.cursor)
        for i in range(self.size):
            if self.is_field[i]:
                out.append(ORDER_SF)
                out.append(self.fields[i] or 0x40)
            else:
                out.append(self.buffer[i] or 0x00)
        return bytes(out)

    def snapshot(self) -> dict:
        lines = []
        cells = []
        attr = 0
        field_color = 0
        field_hl = 0
        have_field = False
        for r in range(self.rows):
            raw = bytearray(self.cols)
            row_cells = []
            for c in range(self.cols):
                addr = r * self.cols + c
                if self.is_field[addr]:
                    have_field = True
                    attr = self.fields[addr]
                    field_color = self.field_color[addr]
                    field_hl = self.field_hl[addr]
                    raw[c] = 0x40
                    row_cells.append(self._cell(" ", True, False, False, "blue", ""))
                    continue
                hidden = have_field and (attr & ATTR_DISPLAY_MASK) == ATTR_NONDISPLAY
                intensified = have_field and (attr & ATTR_DISPLAY_MASK) == ATTR_INTENSIFIED
                protected = bool(attr & ATTR_PROTECTED) if have_field else False
                value = 0 if hidden else self.buffer[addr]
                raw[c] = value or 0x40
                color_code = self.char_color[addr] or field_color
                hl_code = self.char_hl[addr] or field_hl
                if hl_code == 0xF8:
                    intensified = True
                highlight = HIGHLIGHT_BY_CODE.get(hl_code, "")
                if highlight == "intense":
                    highlight = ""
                row_cells.append(self._cell(
                    " ",
                    protected,
                    intensified,
                    hidden,
                    color_name(color_code, attr if have_field else 0),
                    highlight,
                ))
            text = self._decode_row(raw)
            for c, cell in enumerate(row_cells):
                ch = text[c] if c < len(text) and text[c] not in ("\x00", "") else " "
                cell["ch"] = ch
            lines.append(text.rstrip())
            cells.append(row_cells)
        cols = self.cols or 1
        return {
            "rows": self.rows,
            "cols": self.cols,
            "cursor": {"row": self.cursor // cols, "col": self.cursor % cols, "address": self.cursor},
            "keyboard_locked": self.keyboard_locked,
            "text": lines,
            "cells": cells,
            "generation": self.generation,
        }

    def _decode_row(self, raw: bytearray) -> str:
        if not raw:
            return ""
        text = ebcdic_decode(bytes(raw), self.encoding).replace("\x00", " ")
        if len(text) < len(raw):
            text = text.ljust(len(raw))
        return text[: len(raw)]

    @staticmethod
    def _cell(ch: str, protected: bool, intensified: bool, hidden: bool, color: str, highlight: str) -> dict:
        return {
            "ch": ch,
            "protected": protected,
            "intensified": intensified,
            "hidden": hidden,
            "color": color,
            "highlight": highlight,
        }


class Tn3270Session:
    """Background TN3270 session that survives browser disconnects."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 3270,
        device: str = "001F",
        encoding: str = "cp1047",
        on_update: Callable[[], None] | None = None,
    ):
        self.host = host
        self.port = port
        self.device = device.upper().lstrip("0") and device.upper() or device
        self.device = device.upper()
        self.encoding = encoding
        self.on_update = on_update
        self.screen = Screen(encoding=encoding)
        self.connected = False
        self.negotiated = False
        self.last_error = ""
        self.connect_count = 0
        self.terminal_type = f"IBM-3278-2-E@{self.device}"
        self._sock: socket.socket | None = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._rx = bytearray()
        self._tn3270_mode = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="tn3270-session", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._close_socket()
        if self._thread:
            self._thread.join(timeout=2)

    def status(self, generation: int | None = None) -> dict:
        with self._lock:
            gen = self.screen.generation
            payload = {
                "connected": self.connected,
                "negotiated": self.negotiated,
                "host": self.host,
                "port": self.port,
                "device": self.device,
                "terminal_type": self.terminal_type,
                "connect_count": self.connect_count,
                "last_error": self.last_error,
                "persistent": True,
                "unchanged": False,
            }
            if generation is not None and generation == gen:
                payload["unchanged"] = True
                payload["screen"] = {
                    "generation": gen,
                    "rows": self.screen.rows,
                    "cols": self.screen.cols,
                }
                return payload
            payload["screen"] = self.screen.snapshot()
            return payload

    def send_command(self, text: str, enter: bool = True) -> dict:
        with self._lock:
            if not self.connected:
                raise RuntimeError("3270 session is not connected")
            target = self.screen.first_unprotected()
            if target is not None:
                self.screen.cursor = target
            if text:
                self.screen.type_text(text)
            if enter:
                self._send_aid_locked(AID_ENTER)
            self._notify()
            return self.status()

    def send_aid(self, name: str) -> dict:
        aid = self._aid_from_name(name)
        with self._lock:
            if not self.connected:
                raise RuntimeError("3270 session is not connected")
            self._send_aid_locked(aid)
            self._notify()
            return self.status()

    def type_text(self, text: str) -> dict:
        with self._lock:
            if not self.connected:
                raise RuntimeError("3270 session is not connected")
            self.screen.type_text(text)
            self._notify()
            return self.status()

    def set_cursor(self, row: int, col: int) -> dict:
        with self._lock:
            self.screen.move_cursor(row, col)
            self._notify()
            return self.status()

    def _aid_from_name(self, name: str) -> int:
        key = name.strip().upper()
        if key in ("ENTER", "RETURN"):
            return AID_ENTER
        if key in ("CLEAR", "CLR"):
            return AID_CLEAR
        if key.startswith("PF") and key[2:].isdigit():
            n = int(key[2:])
            if n in AID_PF:
                return AID_PF[n]
        if key.startswith("PA") and key[2:].isdigit():
            n = int(key[2:])
            if n in AID_PA:
                return AID_PA[n]
        raise ValueError(f"unsupported AID {name}")

    def _notify(self) -> None:
        if self.on_update:
            try:
                self.on_update()
            except Exception:
                pass

    def _run(self) -> None:
        delay = 0.5
        while not self._stop.is_set():
            try:
                self._connect_once()
                delay = 0.5
                self._read_loop()
            except Exception as exc:
                self.last_error = str(exc)
            finally:
                with self._lock:
                    self.connected = False
                    self.negotiated = False
                    self._tn3270_mode = False
                self._close_socket()
                self._notify()
            if self._stop.is_set():
                break
            time.sleep(delay)
            delay = min(delay * 1.5, 5.0)

    def _connect_once(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=5)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except (AttributeError, OSError):
            pass
        sock.settimeout(1.0)
        with self._lock:
            self._sock = sock
            self._rx = bytearray()
            self.connected = True
            self.negotiated = False
            self._tn3270_mode = False
            self.connect_count += 1
            self.last_error = ""
        self._notify()

    def _close_socket(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _send(self, data: bytes) -> None:
        sock = self._sock
        if sock is None:
            raise RuntimeError("3270 socket is closed")
        sock.sendall(data)

    def _send_record(self, payload: bytes) -> None:
        escaped = payload.replace(bytes([IAC]), bytes([IAC, IAC]))
        self._send(escaped + bytes([IAC, EOR]))

    def _send_aid_locked(self, aid: int) -> None:
        payload = self.screen.read_modified(aid)
        self.screen.keyboard_locked = True
        self._send_record(payload)

    def _read_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError("3270 connection closed by Hercules")
            self._rx.extend(chunk)
            self._consume()

    def _consume(self) -> None:
        buf = self._rx
        i = 0
        data = bytearray()
        while i < len(buf):
            b = buf[i]
            if b != IAC:
                data.append(b)
                i += 1
                continue
            if i + 1 >= len(buf):
                break
            cmd = buf[i + 1]
            if cmd == IAC:
                data.append(IAC)
                i += 2
                continue
            if cmd == EOR:
                if data:
                    self._handle_record(bytes(data))
                    data = bytearray()
                i += 2
                continue
            if cmd in (DO, DONT, WILL, WONT):
                if i + 2 >= len(buf):
                    break
                self._negotiate(cmd, buf[i + 2])
                i += 3
                continue
            if cmd == SB:
                se = buf.find(bytes([IAC, SE]), i + 2)
                if se < 0:
                    break
                self._subnegotiate(bytes(buf[i + 2:se]))
                i = se + 2
                continue
            # NOP / other 2-byte commands
            i += 2
        leftover = bytes(data)
        rest = bytes(buf[i:])
        self._rx = bytearray(leftover) + bytearray(rest)

    def _negotiate(self, cmd: int, opt: int) -> None:
        if cmd == DO:
            if opt == OPT_TTYPE:
                self._send(bytes([IAC, WILL, OPT_TTYPE]))
            elif opt == OPT_BINARY:
                self._send(bytes([IAC, WILL, OPT_BINARY]))
            elif opt == OPT_EOR:
                self._send(bytes([IAC, WILL, OPT_EOR]))
                self._send(bytes([IAC, DO, OPT_EOR]))
                self._tn3270_mode = True
            elif opt == OPT_TN3270E:
                self._send(bytes([IAC, WONT, OPT_TN3270E]))
            else:
                self._send(bytes([IAC, WONT, opt]))
        elif cmd == WILL:
            if opt in (OPT_BINARY, OPT_EOR):
                self._send(bytes([IAC, DO, opt]))
                if opt == OPT_EOR:
                    self._tn3270_mode = True
                    with self._lock:
                        self.negotiated = True
                    self._notify()
            elif opt == OPT_TN3270E:
                self._send(bytes([IAC, DONT, OPT_TN3270E]))
            else:
                self._send(bytes([IAC, DONT, opt]))
        elif cmd == DONT:
            self._send(bytes([IAC, WONT, opt]))
        elif cmd == WONT:
            self._send(bytes([IAC, DONT, opt]))

    def _subnegotiate(self, data: bytes) -> None:
        if len(data) >= 2 and data[0] == OPT_TTYPE and data[1] == 1:
            payload = bytes([OPT_TTYPE, 0]) + self.terminal_type.encode("ascii")
            self._send(bytes([IAC, SB]) + payload + bytes([IAC, SE]))

    def _handle_record(self, record: bytes) -> None:
        if not record:
            return
        cmd = record[0]
        body = record[1:]
        with self._lock:
            if cmd in CMD_ERASE_WRITE or cmd in CMD_ERASE_WRITE_ALT:
                if cmd in CMD_ERASE_WRITE_ALT:
                    self.screen.rows = 24
                    self.screen.cols = 80
                self.screen.apply_write(body, erase=True)
            elif cmd in CMD_WRITE:
                self.screen.apply_write(body, erase=False)
            elif cmd in CMD_ERASE_ALL_UNPROTECTED:
                self.screen.erase_unprotected()
            elif cmd in CMD_READ_MODIFIED or cmd in CMD_READ_MODIFIED_ALL:
                self._send_record(self.screen.read_modified(AID_NONE))
            elif cmd in CMD_READ_BUFFER:
                self._send_record(self.screen.read_buffer(AID_NONE))
            elif cmd in CMD_WRITE_SF:
                self._handle_wsf(body)
            self.negotiated = True
            self._tn3270_mode = True
        self._notify()

    def _handle_wsf(self, body: bytes) -> None:
        # Minimal WSF: respond to Read Partition Query with a Query Reply summary.
        i = 0
        while i + 2 <= len(body):
            length = (body[i] << 8) | body[i + 1]
            if length < 3 or i + length > len(body):
                break
            sfid = body[i + 2] if length >= 3 else 0
            if sfid == 0x01:  # Read Partition
                self._send_query_reply()
            i += length

    def _send_query_reply(self) -> None:
        # Advertise only the replies we actually send. Color and highlighting
        # are what make z/OS paint a 3279 instead of a monochrome fallback.
        def sf(body: bytes) -> bytes:
            length = len(body) + 2
            return bytes([(length >> 8) & 0xFF, length & 0xFF]) + body

        summary = sf(bytes([0x81, 0x80, 0x80, 0x81, 0x86, 0x87, 0x88, 0xA6]))
        usable = bytes([
            0x00, 0x17,
            0x81, 0x81,  # Usable Area
            0x01,        # 12/14-bit addressing
            0x00, 0x00,
            0x00, 0x50,  # 80 cols
            0x00, 0x18,  # 24 rows
            0x00, 0x0A, 0x00, 0x0A,
            0x00, 0x50, 0x00, 0x18,
            0x00, 0x00, 0x00, 0x00,
        ])
        # 16 colors, default green, matching a 3279 query reply.
        color_pairs = bytes([0x00, 0xF4])
        for code in range(0xF1, 0x100):
            color_pairs += bytes([code, code])
        color = sf(bytes([0x81, 0x86, 0x00, 16]) + color_pairs)
        highlight = sf(bytes([
            0x81, 0x87,
            5,
            0x00, 0xF0,  # default -> normal
            0xF1, 0xF1,  # blink
            0xF2, 0xF2,  # reverse
            0xF4, 0xF4,  # underscore
            0xF8, 0xF8,  # intensify
        ]))
        reply_modes = sf(bytes([0x81, 0x88, 0x00, 0x01, 0x02]))
        implicit = sf(bytes([
            0x81, 0xA6,
            0x00, 0x00,
            0x0B, 0x01, 0x00,
            0x00, 0x50,  # 80
            0x00, 0x18,  # 24
            0x00, 0x50,
            0x00, 0x18,
        ]))
        self._send_record(bytes([0x88]) + summary + usable + color + highlight + reply_modes + implicit)

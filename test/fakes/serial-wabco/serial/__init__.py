"""Test stand-in for pyserial: a K-line with a Wabco ABS unit that answers like the reference Defender did
on 12 Dec 2026 (real answers from the Dashboard's raw log). Echoes every write like a KKL cable.

FAKE_WABCO_MODE: normal | refuse (pump run and bleeds refused) | moving (wheel speeds not still) |
                 wiggle (current faults and a switch bit come and go) | silent
FAKE_WABCO_STATE: json file that remembers a clear between runs.
FAKE_SERIAL_LOG: every frame written is appended here.
FAKE_TD5_SERIAL: path to serial-td5's __init__.py. If set, a wake-up addressed to the engine ECU
                 (0x13) is answered by that fake's answer(), so the dev run has the whole vehicle.
"""
import json, os, threading, time

EIGHTBITS = 8; PARITY_NONE = "N"; STOPBITS_ONE = 1
class SerialException(Exception): pass
class SerialTimeoutException(SerialException): pass
class SerialBase: pass

LOG = os.environ.get("FAKE_SERIAL_LOG")
MODE = os.environ.get("FAKE_WABCO_MODE", "normal")
STATE = os.environ.get("FAKE_WABCO_STATE")

H = bytes.fromhex
ANSWERS = {
    "1a 8a": H("5a8a00374460440750ff3310057884ff080800000000ff0000a0"),
    "1a 8b": b"\x5a\x8bKRDE14A0\x00EBTE87A0\x00CDDE86C0\x00KWDE11A0\x00",
    "21 42": H("614204"),
    "21 43": H("61437c007c007c007c00"),
    "21 44": H("6144" "007f0100000000000000" "0233cecc"),
    "21 48": H("61489756"),
    "21 50": H("615072777677"),
    "3e": H("7e"), "82": H("c2"), "20": H("60"),
}
REFUSE_21 = {"54", "56", "58", "3b"}
# The bleed routines (31 22) as discovery2-diag captured them: the unit answers 71 22 20.
BLEEDS = {H("3122040049c4") + bytes(8), H("312204004000") + bytes(8)} | \
         {H("3122") + bytes([sub]) + H("00c07d00bb") + bytes(6) for sub in (0x11, 0x12, 0x13, 0x14)}

_TD5 = None
if os.environ.get("FAKE_TD5_SERIAL"):
    import importlib.util
    _spec = importlib.util.spec_from_file_location("_fake_td5", os.environ["FAKE_TD5_SERIAL"])
    _TD5 = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_TD5)


def _state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {"cleared": False}


def _save(st):
    if STATE:
        json.dump(st, open(STATE, "w"))


def frame(data):
    body = bytes([0x00, len(data)]) + data
    return body + bytes([sum(body) & 0xFF])


class FakeSerial(SerialBase):
    reads = 0

    def __init__(self, url, **kw):
        self.port, self.baudrate, self.timeout = url, kw.get("baudrate", 10400), kw.get("timeout", 1.0)
        self.unit = 0x29   # the unit the last addressed wake-up went to
        self.break_condition = False
        self.buf = bytearray()
        self.lock = threading.Lock()

    @property
    def in_waiting(self):
        return len(self.buf)

    def _answer(self, data):
        key = data.hex(" ")
        sid = data[0]
        if MODE == "silent":
            return None
        if sid == 0x81:
            return H("c1578f")
        if key == "21 43" and MODE == "moving":
            return H("6143900080007c007c00")
        if key == "21 43" and MODE == "wiggle":
            return H("61437c00a5007c007c00") if (FakeSerial.reads // 6) % 2 else ANSWERS[key]
        if key in ANSWERS:
            return ANSWERS[key]
        st = _state()
        if key in ("21 47", "21 11"):
            FakeSerial.reads += 1
            current = H("10") + bytes(11)
            if MODE == "wiggle" and (FakeSerial.reads // 6) % 2:
                current = H("50") + bytes(11)     # 01-07 comes and goes
            if key == "21 47":
                return H("6147") + current
            logged = (H("10") if st["cleared"] else H("50")) + bytes(11)
            return H("6111") + logged
        if sid == 0x21 and data[1:2].hex() in REFUSE_21:
            return bytes([0x7F, 0x21, 0x12])
        if key == "14 ff ff":
            st["cleared"] = True
            _save(st)
            return H("54")
        if key == "31 25 08 fa":
            return H("7f3112") if MODE == "refuse" else H("712520")
        if data in BLEEDS:
            return H("7f3112") if MODE == "refuse" else H("712220")
        if key == "21 43" and MODE == "moving":
            return H("6143900080007c007c00")
        return bytes([0x7F, sid, 0x11])

    def write(self, data):
        data = bytes(data)
        if LOG:
            with open(LOG, "a") as f:
                f.write(data.hex(" ") + "\n")
        with self.lock:
            self.buf += data                      # the KKL cable's echo
            fmt = data[0]
            if fmt & 0xC0:                        # address bytes present
                payload = data[3:3 + (fmt & 0x3F)]
                if payload[:1] == b"\x81":
                    self.unit = data[1]
            elif fmt == 0:
                payload = data[2:2 + data[1]]
            else:
                payload = data[1:1 + fmt]
            if _TD5 and self.unit == 0x13 and payload:
                ans = _TD5.answer(payload)
            elif MODE == "wiggle" and payload == H("2148"):
                ans = H("61489757") if (FakeSerial.reads // 6) % 2 else H("61489756")
            else:
                ans = self._answer(payload) if payload else None
            if ans is not None:
                self.buf += frame(ans)
        return len(data)

    def read(self, size=1):
        deadline = time.monotonic() + min(self.timeout or 0.05, 0.08)
        while time.monotonic() < deadline:
            with self.lock:
                if self.buf:
                    out = bytes(self.buf[:size])
                    del self.buf[:size]
                    return out
            time.sleep(0.002)
        return b""

    def flush(self): pass
    def reset_input_buffer(self):
        with self.lock:
            self.buf.clear()
    def reset_output_buffer(self): pass
    def close(self): pass
    @property
    def is_open(self): return True


def serial_for_url(url, **kw):
    return FakeSerial(url, **kw)


Serial = FakeSerial

"""Test stand-in for pyserial: a K-line with the Td5 engine ECU (0x13) on it, answering like the
reference Defender did on 10 Dec 2026 (raw-td5-20261210-171333.log and ecu-info.json). Echoes every write
like a KKL cable. Used by the guard tests, so the engine helpers get a real session and unlock.

TD5_TEST_STATE/pedal: the 21 1E answer (default 03 C2, foot off).
TD5_TEST_STATE/engine-cleared: made by a fault clear (31 DD), so 21 3B gives the after-clear block.
TD5_TEST_STATE/rpm: engine speed for 21 09 (default 0, engine stopped).
Output tests (30 xx FF) and injector clicks (31 C2 0n) are acknowledged; the glow plugs and fuel
pump pull the battery voltage (21 10) down for a few seconds, as they would in the vehicle.
FAKE_SERIAL_LOG: every write is appended here as one line of hex.

answer(payload) is the ECU on its own, for other fakes to use (serial-wabco plays the whole vehicle
with it in the dev run).
"""
import os
import threading
import time

EIGHTBITS = 8; PARITY_NONE = "N"; STOPBITS_ONE = 1
class SerialException(Exception): pass
class SerialTimeoutException(SerialException): pass
class SerialBase: pass

LOG = os.environ.get("FAKE_SERIAL_LOG")
STATE = os.environ.get("TD5_TEST_STATE")

H = bytes.fromhex
ANSWERS = {
    "81": H("c1578f"),                     # 03 C1 57 8F AA on the reference Defender
    "82": H("c2"),
    "10 a0": H("50"),                      # 01 50 51
    "27 01": H("67014196"),  # seed 41 96
    "3e 01": H("7e01"), "3e": H("7e"),
    "20": H("60"),
    "21 1b": H("611b026611420000139d"),   # early ECU: 8 bytes, supply at 6
    "21 32": H("6132") + b"sttlp005sthle0164143    ",
    "1a 87": H("7f1a12"),                  # not an NNN: no long VIN answer
}
# 21 3B, the fault block, before and after the clears (raw-td5-20261210-171657.log and -171809.log)
FAULTS_BEFORE = H("00 00 00 00 00 00 00 00 00 13 00 00 00 11 02 40 00 00 00 00 02 00 00 80 00 20 00 00 00 00 08 00 00 00 00")
FAULTS_AFTER = H("00 00 00 00 00 00 00 00 00 11 00 00 00 11 00 00 00 00 00 00 00 00 00 00 00 20 00 00 00 00 00 00 00 00 00")
CLEAR = H("31dd") + bytes(18)
TEMPS = H("611a0b310c940aad0eee10880004 0ae40df9".replace(" ", ""))   # 21 1A on the reference Defender, cold
LOADS = {0xB3: (1.1, 5.0), 0xA1: (0.3, 3.0)}     # output: (volts it pulls, for how long)
_load = [0.0, 0.0]                               # volts pulled, until when


def _rpm():
    try:
        return int(open(os.path.join(STATE, "rpm")).read().strip())
    except Exception:
        return 0


def _cleared_flag():
    return os.path.join(STATE, "engine-cleared") if STATE else None


def _pedal():
    try:
        return H(open(os.path.join(STATE, "pedal")).read().replace(" ", "").strip())
    except Exception:
        return H("03c2")


def frame(data):
    body = bytes([len(data)]) + data       # unaddressed, length in the format byte
    return body + bytes([sum(body) & 0xFF])


def answer(data):
    key = data.hex(" ")
    sid = data[0]
    if key in ANSWERS:
        return ANSWERS[key]
    if sid == 0x27 and data[1:2] == b"\x02":
        return H("6702")                    # any key is accepted here
    if key == "21 1e":
        return H("611e") + _pedal()
    if key == "21 09":
        return H("6109") + _rpm().to_bytes(2, "big")
    if key == "21 10":
        drop = _load[0] if time.monotonic() < _load[1] else 0.0
        mv = int((12.62 - drop) * 1000) if not _rpm() else 13832
        return H("6110") + mv.to_bytes(2, "big") + mv.to_bytes(2, "big")
    if key == "21 1a":
        return TEMPS
    if sid == 0x30 and len(data) == 3 and data[2] == 0xFF:
        drop, secs = LOADS.get(data[1], (0.05, 2.0))
        _load[:] = [drop, time.monotonic() + secs]
        return H("70") + data[1:2]
    if sid == 0x31 and data[1:2] == b"\xc2" and len(data) == 3 and 1 <= data[2] <= 5:
        return H("71c2")
    flag = _cleared_flag()
    if key == "21 3b":
        return H("613b") + (FAULTS_AFTER if flag and os.path.exists(flag) else FAULTS_BEFORE)
    if data == CLEAR:
        if flag:
            open(flag, "w").close()
        return H("71dd")
    return bytes([0x7F, sid, 0x11])


class FakeSerial(SerialBase):
    def __init__(self, url, **kw):
        self.port, self.baudrate, self.timeout = url, kw.get("baudrate", 10400), kw.get("timeout", 1.0)
        self.break_condition = False
        self.buf = bytearray()
        self.lock = threading.Lock()

    @property
    def in_waiting(self):
        return len(self.buf)

    def _answer(self, data):
        return answer(data)

    def write(self, data):
        data = bytes(data)
        if LOG:
            with open(LOG, "a") as f:
                f.write(data.hex(" ") + "\n")
        with self.lock:
            self.buf += data                  # the KKL cable's echo
            fmt = data[0] if data else 0
            if fmt & 0xC0:
                payload = data[3:3 + (fmt & 0x3F)]
            elif fmt == 0:
                payload = data[2:2 + data[1]] if len(data) > 1 else b""
            else:
                payload = data[1:1 + fmt]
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

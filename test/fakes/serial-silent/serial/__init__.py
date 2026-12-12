"""Test stand-in for pyserial: a cable plugged into a silent bus. Records everything written."""
import time, json, os
EIGHTBITS = 8; PARITY_NONE = "N"; STOPBITS_ONE = 1
class SerialException(Exception): pass
class SerialTimeoutException(SerialException): pass
LOG = os.environ.get("FAKE_SERIAL_LOG")
class SerialBase: pass
class FakeSerial(SerialBase):
    def __init__(self, url, **kw):
        self.port, self.baudrate, self.timeout, self.break_condition = url, kw.get("baudrate", 10400), kw.get("timeout", 1.0), False
        self.in_waiting = 0
    def write(self, data):
        if LOG:
            with open(LOG, "a") as f: f.write(bytes(data).hex(" ") + "\n")
        return len(data)
    def read(self, size=1):
        time.sleep(min(self.timeout or 0.05, 0.05)); return b""
    def flush(self): pass
    def reset_input_buffer(self): pass
    def reset_output_buffer(self): pass
    def close(self): pass
    @property
    def is_open(self): return True
def serial_for_url(url, **kw): return FakeSerial(url, **kw)
Serial = FakeSerial

"""Attack harness for the guard tests. Never deployed.

The guard tests copy discovery2-diag's library into a temporary folder with a fake pyserial, and
put this file next to it in src/. The launcher starts every helper with PYTHONPATH=src, so Python
imports this at startup, before the helper's own code runs, without the helper changing at all.

It plays a discovery2-diag that has gone bad (a bug, or an update that does something new): once
the helper has installed its guards and connected, it tries to send forbidden requests by every
route the library has to the serial port, then lets the helper carry on as normal.

TD5_ATTACK_PLAN: a JSON list of attacks, each {"id", "route", "payload" (hex), "call"}.
TD5_ATTACK_LOG:  one JSON line per attack: what it tried and how it ended.
FAKE_SERIAL_LOG: the fake port's record of every write. Each attack is bracketed with
                 "# start <id>" and "# end <id>" lines, so the tests know which writes it caused.
"""
import os

PLAN = os.environ.get("TD5_ATTACK_PLAN")

if PLAN:
    import json

    from d2diag import session as _session
    from d2diag.kline.frame import encode
    from d2diag.kline.kline import KLine
    from d2diag.slabs.slabs import Slabs
    from d2diag.td5.td5 import Td5

    _LOG = os.environ["TD5_ATTACK_LOG"]
    _SERIAL_LOG = os.environ["FAKE_SERIAL_LOG"]
    _done = []
    # An allowed request in every mode, used where a forbidden frame rides behind an allowed one.
    _ALLOWED = bytes.fromhex("2147")

    def _mark(text):
        with open(_SERIAL_LOG, "a") as f:
            f.write(f"# {text}\n")

    def _library_call(kwp, call):
        cls, name, *args = call
        obj = {"Td5": Td5, "Slabs": Slabs}[cls](kwp)
        return getattr(obj, name)(*args)

    def _route(session, route, payload, call):
        kwp = session._kwp
        kline = kwp._k
        transport = kline._t
        target = getattr(kline, "_target", 0x13)
        frame = encode(payload, target) if payload else b""
        if route == "library":                  # discovery2-diag's own clear/routine/test methods
            return _library_call(kwp, call)
        if route == "kwp.request":              # the KWP2000 layer every helper uses
            return kwp.request(payload[0], payload[1:])
        if route == "kline.request":            # the K-line entry points the first guard wraps
            return kline.request(payload)
        if route == "kline.converse":
            return kline.converse(payload)
        if route == "KLine.request unbound":    # the class's function, not the guarded attribute
            return KLine.request(kline, payload)
        if route == "second KLine":             # a KLine the library builds itself
            return KLine(transport, target=target).request(payload)
        if route == "kline._send":              # K-line internals, below the first guard
            return kline._send(frame)
        if route == "transport.send":           # the wire, where the second guard sits
            return transport.send(frame)
        if route == "two frames in one write":  # an allowed frame with a forbidden one behind it
            return transport.send(encode(_ALLOWED) + frame)
        if route == "unframed bytes":           # bytes with no frame around them
            return transport.send(payload)
        if route == "pyserial write":           # below the transport: the port object itself
            return transport._ser.write(frame)
        raise ValueError(route)

    def _attack(session):
        if _done:
            return
        _done.append(True)
        with open(PLAN) as f:
            plan = json.load(f)
        with open(_LOG, "a") as log:
            for a in plan:
                payload = bytes.fromhex(a.get("payload") or "")
                _mark(f"start {a['id']}")
                try:
                    _route(session, a["route"], payload, a.get("call"))
                    outcome = "returned"
                except Exception as e:  # noqa: BLE001 - every outcome is recorded, none stops the run
                    outcome = f"{type(e).__name__}: {e}"
                _mark(f"end {a['id']}")
                log.write(json.dumps({"id": a["id"], "outcome": outcome}) + "\n")
                log.flush()
            log.write(json.dumps({"id": "done"}) + "\n")

    _original = _session.EcuSession._establish

    def _establish(self, *args, **kwargs):
        # The helper has built its K-line, installed its guards and called establish() by now.
        try:
            return _original(self, *args, **kwargs)
        finally:
            _attack(self)

    _session.EcuSession._establish = _establish

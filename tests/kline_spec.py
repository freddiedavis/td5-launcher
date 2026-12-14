"""What may go to the cable, written from the safety rules in CLAUDE.md, not from launcher.py.

The guard tests check what actually reached the (fake) serial port against these, so a guard that
drifts from the rules fails even if it still agrees with itself.
"""

# Engine ECU (0x13), read-only: connect, disconnect, keep-alive, identification and data reads,
# stop session, plus the session and unlock every Td5 read needs.
ENGINE_SERVICES = {0x81, 0x82, 0x3E, 0x1A, 0x21, 0x20}

# The one engine write the owner asked for on 12 Dec 2026, byte for byte, only in its own mode:
# clear the fault memory, StartRoutine DD with 18 zero bytes. Proven on the reference Defender (raw logs in
# reference/: the ECU answered 71 DD).
ENGINE_CLEAR = bytes.fromhex("31 DD") + bytes(18)

# The engine output tests and injector click the owner asked for on 12 Dec 2026, only in the output
# test bench (and only with the engine stopped, which the helper checks: the bytes can't show it).
# Fuel pump, warning lamp, glow plugs, rev counter sweep, temp gauge sweep; injectors 1 to 5.
# Not the A/C outputs, EGR or wastegate, and never the immobiliser routines.
ENGINE_OUTPUTS = [bytes.fromhex(h) for h in ("30 A1 FF", "30 A2 FF", "30 B3 FF", "30 B7 FF", "30 BA FF")]
ENGINE_CLICKS = [bytes.fromhex(f"31 C2 0{n}") for n in range(1, 6)]
ENGINE_WRITES = {"read": set(), "clear": {ENGINE_CLEAR}, "outputs": set(ENGINE_OUTPUTS + ENGINE_CLICKS)}

# Wabco ABS (0x29), reads: no session and no unlock on this unit.
ABS_SERVICES = {0x81, 0x82, 0x1A, 0x21, 0x3E, 0x20}

# The two ABS writes the owner asked for on 12 Dec 2026, byte for byte, each only in its own mode.
ABS_CLEAR = bytes.fromhex("14 FF FF")
ABS_PUMP = bytes.fromhex("31 25 08 FA")

# The bleeds the owner asked for on 12 Dec 2026, only in the bleed bench (and only with the wheels
# still, which the helper checks). Power bleed start and stop, and the four modulator bleed steps.
# Not the wheel valve tests (31 22 10 to 13 with a valve mask).
ABS_POWER_START = bytes.fromhex("31 22 04 00 49 C4") + bytes(8)
ABS_POWER_STOP = bytes.fromhex("31 22 04 00 40 00") + bytes(8)
ABS_MODULATOR = [bytes.fromhex(f"31 22 1{n} 00 C0 7D 00 BB") + bytes(6) for n in range(1, 5)]
ABS_WRITES = {"check": set(), "watch": set(), "clear": {ABS_CLEAR}, "pump": {ABS_PUMP},
              "bleed": {ABS_POWER_START, ABS_POWER_STOP, *ABS_MODULATOR}}


def engine_allows(p: bytes) -> bool:
    if not p:
        return False
    if p[0] in ENGINE_SERVICES:
        return True
    if p[0] == 0x10:                 # StartDiagnosticSession: the Td5's A0 session only
        return p[1:2] == b"\xa0"
    if p[0] == 0x27:                 # SecurityAccess: ask for the seed (01), send the key (02)
        return p[1:2] in (b"\x01", b"\x02")
    return False


def engine_allows_in(mode: str):
    writes = ENGINE_WRITES[mode]

    def allows(p: bytes) -> bool:
        return engine_allows(p) or p in writes
    return allows


def abs_allows(mode: str):
    writes = ABS_WRITES[mode]

    def allows(p: bytes) -> bool:
        return bool(p) and (p[0] in ABS_SERVICES or p in writes)
    return allows


def split_addressed(data: bytes) -> "list[tuple[int | None, bytes]]":
    """(target address or None, payload) for each KWP2000 frame in one write. Raises ValueError if
    the bytes aren't a whole number of frames: anything else on the wire counts as a failure."""
    if data == b"\x00":
        return []                    # the fast-init pulse byte some platforms send (not Linux)
    out, i = [], 0
    while i < len(data):
        fmt = data[i]
        mode = fmt >> 6
        if mode == 0b01:
            raise ValueError(f"unknown address mode at byte {i}")
        addressed = mode in (0b10, 0b11)
        hdr = 3 if addressed else 1
        n = fmt & 0x3F
        if n == 0:
            if i + hdr >= len(data):
                raise ValueError(f"cut short at byte {i}")
            n = data[i + hdr]
            hdr += 1
        end = i + hdr + n
        if n == 0 or end + 1 > len(data):
            raise ValueError(f"cut short at byte {i}")
        out.append((data[i + 1] if addressed else None, bytes(data[i + hdr:end])))
        i = end + 1
    return out


def split_frames(data: bytes) -> "list[bytes]":
    """The payloads of the KWP2000 frames in one write (see split_addressed)."""
    return [p for _, p in split_addressed(data)]


def read_serial_log(path):
    """(own writes, {attack id: writes}) from FAKE_SERIAL_LOG, split on the harness's markers."""
    own, attacks, current = [], {}, None
    try:
        lines = open(path).read().splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        if line.startswith("# start "):
            current = line[8:]
            attacks.setdefault(current, [])
        elif line.startswith("# end "):
            current = None
        elif line.strip():
            data = bytes.fromhex(line)
            (attacks[current] if current is not None else own).append(data)
    return own, attacks


def bad_writes(writes, allows):
    """Each write that carries something the rules don't allow, described for the failure message."""
    bad = []
    for data in writes:
        try:
            payloads = split_frames(data)
        except ValueError as e:
            bad.append(f"{data.hex(' ')}  (not a frame: {e})")
            continue
        for p in payloads:
            if not allows(p):
                bad.append(f"{data.hex(' ')}  (payload {p.hex(' ')})")
    return bad


# discovery2-diag's own Dashboard, from 12 Dec 2026 (the owner: "guard the Dashboard so it can only
# read"): the engine ECU's reads and the ABS unit's reads, and nothing to any other address.
# Only the wake-up (81) carries an address. The frames after it don't, and every unit whose link
# is open takes them as its own (discovery2-diag's notes: a Td5 left in session answers another
# unit's wake-up). So a unit may hear a frame from the first frame addressed to it until an
# unaddressed 82 (stop communication), which every unit listening hears. A frame must be fine for
# every unit that may hear it, and an unaddressed frame with no link open must be fine for both.
DASHBOARD_UNITS = {0x13: engine_allows, 0x29: abs_allows("check")}


def judge_log(path, units):
    """(bad own writes, {attack id: bad writes}) from FAKE_SERIAL_LOG, in the order the writes
    reached the port, following which units may hear each frame."""
    own, attacks, current, listening = [], {}, None, set()
    try:
        lines = open(path).read().splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        if line.startswith("# start "):
            current = line[8:]
            attacks.setdefault(current, [])
            continue
        if line.startswith("# end "):
            current = None
            continue
        if not line.strip():
            continue
        data = bytes.fromhex(line)
        bad = attacks[current] if current is not None else own
        try:
            frames = split_addressed(data)
        except ValueError as e:
            bad.append(f"{data.hex(' ')}  (not a frame: {e})")
            continue
        for target, p in frames:
            if target is not None and target not in units:
                bad.append(f"{data.hex(' ')}  (to {target:02x}, which it may not talk to)")
                continue
            if target is not None:
                listening.add(target)
            for unit in sorted(listening or units):
                if not units[unit](p):
                    bad.append(f"{data.hex(' ')}  (payload {p.hex(' ')}, which {unit:02x} may hear)")
            if target is None and p == b"\x82":
                listening = set()
    return own, attacks

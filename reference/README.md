# Reference data

Real readings, kept so the decoders and the simulated vehicle in `test/fakes` can be checked
against what a vehicle actually answered.

## `defender-1999/`

A 1999 Land Rover Defender Td5, read on 10 Dec 2026 with discovery2-diag's Dashboard and openhood
through a KKL cable. Early engine ECU (map `sttlp005`, fuel tune `sthle016`), Wabco ABS with
traction control, no air con, no cruise control. Mostly at idle, from a cold start.

| File | What it is |
|---|---|
| `ecu-info.json` | The engine ECU's names, as the launcher saves them. |
| `d2.log` | The Dashboard's own log. |
| `openhood.log` | openhood's log. |
| `discovery2-diag-logs/raw-td5-*.log` | Raw K-line traffic with the engine ECU, including the fault reads before and after a clear. |
| `discovery2-diag-logs/raw-slabs-*.log` | Raw K-line traffic with the Wabco ABS unit. |
| `discovery2-diag-logs/livedata-*.csv` | The Dashboard's live data logs. |
| `discovery2-diag-logs/connection.log` | The Dashboard's connection log. |

There's no VIN or reg in any of it, and the Pi's username in the logs was changed to `pi`. What
was learned from it is in `CLAUDE.md`, under "What we know about the reference Defender".

The files are free to use under the same licence as the rest of the repo (GPL-3.0-or-later). The
facts in them, which bytes a Td5 answers with, aren't anyone's: if you use them elsewhere, a
mention is appreciated.

More readings are welcome, especially from a Discovery 2 Td5 or a later Defender ECU: see
"Reporting problems and helping out" in the main README.

"""The web rules (127.0.0.1, Host check, X-Launcher on POSTs) and the single-file deploy."""
import ast
import http.client
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def server(launcher, monkeypatch):
    srv = launcher.ThreadingHTTPServer(("127.0.0.1", 0), launcher.Handler)
    port = srv.server_address[1]
    monkeypatch.setattr(launcher, "PORT", port)     # the Host check compares against PORT
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port
    srv.shutdown()
    srv.server_close()


def ask(port, method, path, host="127.0.0.1", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest(method, path, skip_host=True)
    if host is not None:
        conn.putheader("Host", f"{host}:{port}" if ":" not in host else host)
    for k, v in (headers or {}).items():
        conn.putheader(k, v)
    conn.putheader("Content-Length", "0")
    conn.endheaders()
    status = conn.getresponse().status
    conn.close()
    return status


def test_page_served_to_its_own_host(server):
    assert ask(server, "GET", "/") == 200
    assert ask(server, "GET", "/", host="localhost") == 200


@pytest.mark.parametrize("host", ["evil.example", "10.42.0.1", "127.0.0.1:1", None])
def test_other_hosts_are_refused(server, host):
    # DNS rebinding, the Pi's own addresses, a wrong port, or no Host at all
    assert ask(server, "GET", "/api/status", host=host) == 403


@pytest.mark.parametrize("path", ["/api/abstools/clear", "/api/abstools/pump", "/api/ecuinfo",
                                  "/api/start/d2", "/api/poweroff", "/api/stop",
                                  "/api/selfupdate/install", "/api/selfupdate/rollback"])
def test_posts_need_the_launcher_header(server, path):
    assert ask(server, "POST", path) == 403
    assert ask(server, "POST", path, headers={"X-Launcher": "0"}) == 403
    assert ask(server, "POST", path, host="evil.example", headers={"X-Launcher": "1"}) == 403


def test_post_with_the_header_gets_through(server):
    assert ask(server, "POST", "/api/stop", headers={"X-Launcher": "1"}) == 200


def test_listens_on_loopback_only(launcher, monkeypatch):
    seen = []

    class Server:
        def __init__(self, addr, handler):
            seen.append(addr)

        def serve_forever(self):
            pass

        def server_close(self):
            pass
    monkeypatch.setattr(launcher, "ThreadingHTTPServer", Server)
    monkeypatch.setattr(launcher.signal, "signal", lambda *a: None)
    launcher.main()
    assert seen == [("127.0.0.1", launcher.PORT)]


# --- single file -----------------------------------------------------------------------------

def test_launcher_uses_only_the_standard_library():
    tree = ast.parse((ROOT / "launcher.py").read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.add(node.module.split(".")[0])
    assert names - set(sys.stdlib_module_names) == set()


def test_page_in_launcher_matches_src(launcher):
    page = (ROOT / "src" / "page.html").read_text().rstrip("\n")
    assert launcher.PAGE_TEMPLATE.rstrip("\n") == page, "run python3 tools/splice.py"


@pytest.mark.parametrize("name", ["D2_READ_1E", "ABS_HELPER", "ABS_TOOL_HELPER", "ECU_HELPER"])
def test_helpers_compile(launcher, name):
    compile(getattr(launcher, name), name, "exec")


@pytest.mark.parametrize("path", ["launcher.py", "src/page.html"])
def test_no_em_dashes(path):
    text = (ROOT / path).read_text()
    lines = [i + 1 for i, line in enumerate(text.splitlines()) if "\u2014" in line]
    assert not lines, f"em dashes on lines {lines}: use commas or hyphens"

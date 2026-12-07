import json
import threading
from dataclasses import dataclass, field
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from click.testing import CliRunner
import pytest

import shot_scraper.cli as cli_module
from shot_scraper.cli import cli

# auth always opens a visible browser for the user; this keeps it off screen
HIDE_BROWSER = ["--browser-arg", "--headless=new"]


@dataclass
class SignallingServer:
    """A local site whose pages can signal progress by requesting a path."""

    base_url: str
    base_dir: Path
    requested: set = field(default_factory=set)
    condition: threading.Condition = field(default_factory=threading.Condition)

    def page(self, script, name="index.html"):
        (self.base_dir / name).write_text(f"<html><body><script>{script}</script>")

    def record(self, path):
        with self.condition:
            self.requested.add(path)
            self.condition.notify_all()

    def wait_for(self, path, timeout=10):
        """Return True once a page has requested ``path``, False on timeout."""
        with self.condition:
            return self.condition.wait_for(
                lambda: path in self.requested, timeout=timeout
            )


@pytest.fixture
def server(tmp_path):
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    signalling_server = None

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            signalling_server.record(self.path)
            super().do_GET()

        def log_message(self, format, *args):
            pass

    httpd = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(Handler, directory=str(site_dir))
    )
    signalling_server = SignallingServer(
        base_url=f"http://127.0.0.1:{httpd.server_port}", base_dir=site_dir
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield signalling_server
    finally:
        httpd.shutdown()
        httpd.server_close()


def user_presses_enter(mocker, *, when):
    """Stand in for the user, who presses Enter once ``when()`` returns."""
    mocker.patch.object(cli_module, "input", create=True, side_effect=lambda: when())


def run_auth(url, auth_file, *options):
    result = CliRunner().invoke(
        cli, ["auth", url, str(auth_file), *HIDE_BROWSER, *options]
    )
    assert result.exit_code == 0, result.output
    return json.loads(auth_file.read_text())


def local_storage(state):
    return {
        item["name"]: item["value"]
        for origin in state["origins"]
        for item in origin["localStorage"]
    }


def test_auth_signs_in_with_the_given_user_agent(server, mocker, tmp_path):
    server.page("""
        localStorage.setItem("user_agent", navigator.userAgent);
        fetch("/ready");
        """)
    user_presses_enter(mocker, when=lambda: server.wait_for("/ready"))

    state = run_auth(
        server.base_url, tmp_path / "auth.json", "--user-agent", "shot-scraper-tests"
    )

    assert local_storage(state) == {"user_agent": "shot-scraper-tests"}


def test_auth_leaves_a_prompt_open_for_the_user_to_answer(server, mocker, tmp_path):
    server.page("""
        localStorage.setItem("asked", "yes");
        fetch("/asked");
        const email = prompt("Email address?");
        localStorage.setItem("email", String(email));
        fetch("/answered");
        """)

    def user_reads_the_prompt():
        server.wait_for("/asked")
        # Long enough for a dismissed prompt to reach the page's storage
        server.wait_for("/answered", timeout=1)

    user_presses_enter(mocker, when=user_reads_the_prompt)

    state = run_auth(server.base_url, tmp_path / "auth.json")

    assert local_storage(state) == {"asked": "yes"}


SAVE_TOKEN_IN_INDEXED_DB = """
    const request = indexedDB.open("auth", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("session");
    request.onsuccess = () => {
        const transaction = request.result.transaction("session", "readwrite");
        transaction.objectStore("session").put("token-from-sign-in", "token");
        transaction.oncomplete = () => fetch("/ready");
    };
"""

READ_TOKEN_FROM_INDEXED_DB = """
new Promise(resolve => {
    const request = indexedDB.open("auth");
    request.onsuccess = () => {
        const db = request.result;
        if (!db.objectStoreNames.contains("session")) {
            resolve(null);
            return;
        }
        const read = db.transaction("session").objectStore("session").get("token");
        read.onsuccess = () => resolve(read.result);
    };
})
"""


def test_auth_with_indexed_db_keeps_a_fresh_browser_signed_in(server, mocker, tmp_path):
    server.page(SAVE_TOKEN_IN_INDEXED_DB)
    server.page("", name="signed-in.html")
    user_presses_enter(mocker, when=lambda: server.wait_for("/ready"))
    auth_file = tmp_path / "auth.json"
    run_auth(server.base_url, auth_file, "--indexed-db")

    result = CliRunner().invoke(
        cli,
        [
            "javascript",
            f"{server.base_url}/signed-in.html",
            READ_TOKEN_FROM_INDEXED_DB,
            "--auth",
            str(auth_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == "token-from-sign-in"


def test_auth_leaves_indexed_db_out_by_default(server, mocker, tmp_path):
    server.page('localStorage.setItem("signed_in", "yes");' + SAVE_TOKEN_IN_INDEXED_DB)
    user_presses_enter(mocker, when=lambda: server.wait_for("/ready"))

    state = run_auth(server.base_url, tmp_path / "auth.json")

    assert state["origins"] == [
        {
            "origin": server.base_url,
            "localStorage": [{"name": "signed_in", "value": "yes"}],
        }
    ]

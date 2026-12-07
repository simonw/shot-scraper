import os
import pathlib
import signal
import socket
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
import textwrap
import click
from click.testing import CliRunner
import pytest
import shot_scraper.cli as cli_module
from shot_scraper.cli import cli
import zipfile
import json
from conftest import find_free_port


def test_version():
    runner = CliRunner()
    with runner.isolated_filesystem():
        result = runner.invoke(cli, ["--version"])
        assert result.exit_code == 0
        assert result.output.startswith("cli, version ")


SERVER_YAML = """
- server: python -m http.server 9023
- url: http://localhost:9023/
  output: output.png
""".strip()

SERVER_YAML2 = """
- server:
  - python
  - -m
  - http.server
  - 9023
- url: http://localhost:9023/
  output: output.png
""".strip()

COMMANDS_YAML = """
- sh: echo "hello world" > index.html
- sh:
  - touch
  - touched.html
- python: |
    content = open("index.html").read()
    open("index.html", "w").write(content.upper())
"""


@pytest.mark.parametrize("yaml", (SERVER_YAML, SERVER_YAML2))
def test_multi_server(yaml):
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("server.yaml", "w").write(yaml)
        result = runner.invoke(cli, ["multi", "server.yaml"])
        assert result.exit_code == 0, result.output
        assert pathlib.Path("output.png").exists()


def test_multi_server_slow_start():
    # https://github.com/simonw/shot-scraper/issues/197
    # A server that takes longer than one second to start listening
    # should not cause the first shot to fail
    port = find_free_port()
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("slow_server.py", "w").write(textwrap.dedent(f"""
                import http.server, socketserver, time
                time.sleep(2.5)
                with socketserver.TCPServer(
                    ("127.0.0.1", {port}), http.server.SimpleHTTPRequestHandler
                ) as httpd:
                    httpd.serve_forever()
                """))
        open("index.html", "w").write("<h1>Slow server</h1>")
        open("server.yaml", "w").write(
            f"- server: python slow_server.py\n"
            f"- url: http://127.0.0.1:{port}/\n"
            f"  output: output.png\n"
        )
        result = runner.invoke(cli, ["multi", "server.yaml"])
        assert result.exit_code == 0, result.output
        assert pathlib.Path("output.png").exists()


def test_multi_server_exits_with_error():
    # If the server process fails on startup the error should be reported
    port = find_free_port()
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("server.yaml", "w").write(
            f'- server: python -c "import sys; sys.exit(3)"\n'
            f"- url: http://127.0.0.1:{port}/\n"
            f"  output: output.png\n"
        )
        result = runner.invoke(cli, ["multi", "server.yaml"])
        assert result.exit_code != 0
        assert "exited with code 3" in result.output
        assert not pathlib.Path("output.png").exists()


# A server command that, like "uv run" or "npm run", starts the real
# server as a child process and does not pass SIGKILL on to it
WRAPPER_SERVER = textwrap.dedent("""
    import subprocess, sys
    child = subprocess.Popen([sys.executable] + sys.argv[1:])
    open("child.pid", "w").write(str(child.pid))
    child.wait()
""")


def _wait_for_file(path, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pathlib.Path(path).exists() and pathlib.Path(path).read_text():
            return pathlib.Path(path).read_text()
        time.sleep(0.05)
    raise AssertionError(f"{path} was not written")


def _process_gone(pid, timeout=5):
    # An orphaned process is reaped by init shortly after it exits
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


posix_only = pytest.mark.skipif(
    os.name != "posix", reason="Servers run in their own process group on POSIX"
)


@posix_only
def test_multi_server_stops_processes_started_by_server(tmp_path, monkeypatch):
    # A server behind a wrapper command used to be left running
    monkeypatch.chdir(tmp_path)
    port = find_free_port()
    (tmp_path / "wrapper.py").write_text(WRAPPER_SERVER)
    (tmp_path / "index.html").write_text("<h1>Wrapped server</h1>")
    (tmp_path / "server.yaml").write_text(
        "- server:\n"
        f"  - {sys.executable}\n"
        "  - wrapper.py\n"
        "  - -m\n"
        "  - http.server\n"
        f"  - {port}\n"
        f"- url: http://127.0.0.1:{port}/\n"
        "  output: output.png\n"
    )
    result = CliRunner().invoke(cli, ["multi", "server.yaml"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "output.png").exists()
    child_pid = int(_wait_for_file(tmp_path / "child.pid"))
    try:
        assert _process_gone(child_pid), "The wrapped server is still running"
    finally:
        try:
            os.kill(child_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@posix_only
def test_stop_server_stops_shell_command_children(tmp_path):
    # A shell string runs under sh, which may run its commands as children
    process, _ = cli_module._start_server(
        f"cd {tmp_path} && {sys.executable} -c "
        '\'import os, time; open("child.pid", "w").write(str(os.getpid())); '
        "time.sleep(600)'; echo done"
    )
    child_pid = int(_wait_for_file(tmp_path / "child.pid"))
    cli_module._stop_server(process)
    assert process.returncode is not None
    assert _process_gone(child_pid)


@posix_only
def test_stop_server_kills_processes_that_ignore_sigterm(tmp_path):
    process, _ = cli_module._start_server(
        [
            sys.executable,
            "-c",
            "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"open({str(tmp_path / 'ready')!r}, 'w').write('1'); time.sleep(600)",
        ]
    )
    _wait_for_file(tmp_path / "ready")
    start = time.monotonic()
    cli_module._stop_server(process, timeout=0.5)
    assert time.monotonic() - start < 5
    assert process.returncode == -signal.SIGKILL


def test_wait_for_server_waits_for_port_to_open():
    port = find_free_port()

    class RunningProcess:
        def poll(self):
            return None

    holder = {}

    def listen_after_delay():
        time.sleep(0.5)
        holder["sock"] = socket.create_server(("127.0.0.1", port))

    thread = threading.Thread(target=listen_after_delay, daemon=True)
    thread.start()
    try:
        start = time.monotonic()
        cli_module._wait_for_server(
            [(RunningProcess(), "cmd")], f"http://127.0.0.1:{port}/", timeout=10
        )
        elapsed = time.monotonic() - start
        # Should have waited for the port, but returned well before the timeout
        assert 0.4 < elapsed < 8
    finally:
        thread.join()
        if "sock" in holder:
            holder["sock"].close()


def test_wait_for_server_errors_if_server_process_exits():
    class DeadProcess:
        def poll(self):
            return 3

    with pytest.raises(click.ClickException) as excinfo:
        cli_module._wait_for_server(
            [(DeadProcess(), "python broken.py")], "http://127.0.0.1:1/", timeout=2
        )
    assert "exited with code 3" in excinfo.value.message
    assert "python broken.py" in excinfo.value.message


def test_html_js_file():
    # https://github.com/simonw/shot-scraper/issues/192
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write("<h1>Original</h1>")
        open("mod.js", "w").write("document.querySelector('h1').innerText = 'Modified'")
        result = runner.invoke(
            cli,
            ["html", "index.html", "-o", "out.html", "--js-file", "mod.js"],
        )
        assert result.exit_code == 0, result.output
        assert "Modified" in open("out.html").read()


def test_html_js_file_stdin():
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write("<h1>Original</h1>")
        result = runner.invoke(
            cli,
            ["html", "index.html", "-o", "out.html", "--js-file", "-"],
            input="document.querySelector('h1').innerText = 'FromStdin'",
        )
        assert result.exit_code == 0, result.output
        assert "FromStdin" in open("out.html").read()


def test_js_file_missing_file():
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write("<h1>Original</h1>")
        result = runner.invoke(
            cli,
            ["html", "index.html", "-o", "out.html", "--js-file", "nope.js"],
        )
        assert result.exit_code != 0
        assert "Failed to read file 'nope.js'" in result.output


@pytest.mark.parametrize("command", ("shot", "pdf", "html", "accessibility", "har"))
def test_javascript_and_js_file_error(command):
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("some.js", "w").write("1 + 1")
        result = runner.invoke(
            cli,
            [
                command,
                "https://example.com/",
                "-j",
                "1 + 1",
                "--js-file",
                "some.js",
            ],
        )
        assert result.exit_code != 0
        assert "Cannot use both" in result.output


def test_multi_js_file():
    # js_file: key in YAML should load and execute the script
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write("<h1>Original</h1>")
        open("boom.js", "w").write("throw new Error('boom-marker')")
        open("shots.yaml", "w").write(
            "- url: index.html\n  output: output.png\n  js_file: boom.js\n"
        )
        result = runner.invoke(cli, ["multi", "shots.yaml"])
        # The error raised by the script proves it was loaded and executed
        assert result.exit_code != 0
        assert "boom-marker" in result.output


def test_javascript_command_timeout():
    # https://github.com/simonw/shot-scraper/issues/118
    # A listening socket that never responds, to make page.goto hang
    server_socket = socket.create_server(("127.0.0.1", 0))
    port = server_socket.getsockname()[1]
    runner = CliRunner()
    try:
        result = runner.invoke(
            cli,
            [
                "javascript",
                f"http://127.0.0.1:{port}/",
                "document.title",
                "--timeout",
                "800",
            ],
        )
        assert result.exit_code != 0
        assert "Timeout 800ms exceeded" in result.output
    finally:
        server_socket.close()


def test_html_command_timeout():
    server_socket = socket.create_server(("127.0.0.1", 0))
    port = server_socket.getsockname()[1]
    runner = CliRunner()
    try:
        with runner.isolated_filesystem():
            result = runner.invoke(
                cli,
                [
                    "html",
                    f"http://127.0.0.1:{port}/",
                    "-o",
                    "out.html",
                    "--timeout",
                    "800",
                ],
            )
            assert result.exit_code != 0
            assert "Timeout 800ms exceeded" in result.output
    finally:
        server_socket.close()


def test_javascript_command_timeout_not_exceeded():
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write("<title>Hi</title>")
        result = runner.invoke(
            cli,
            ["javascript", "index.html", "document.title", "--timeout", "10000"],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == "Hi"


def test_multi_commands():
    runner = CliRunner()
    with runner.isolated_filesystem():
        yaml_file = "commands.yaml"
        open(yaml_file, "w").write(COMMANDS_YAML)
        result = runner.invoke(cli, ["multi", yaml_file], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        assert pathlib.Path("touched.html").exists()
        assert pathlib.Path("index.html").exists()
        assert open("index.html").read().strip() == "HELLO WORLD"


@pytest.mark.parametrize(
    ("yaml", "expected"),
    (
        (
            """
- sh: exit 3
- sh: touch should-not-run
""".strip(),
            "Error: sh command exited with status 3\n",
        ),
        (
            """
- python: |
    raise SystemExit(4)
- sh: touch should-not-run
""".strip(),
            "Error: python code exited with status 4\n",
        ),
    ),
)
def test_multi_commands_fail_on_non_zero_exit(yaml, expected):
    runner = CliRunner()
    with runner.isolated_filesystem():
        yaml_file = "commands.yaml"
        open(yaml_file, "w").write(yaml)
        result = runner.invoke(cli, ["multi", yaml_file])
        assert result.exit_code == 1
        assert result.output == expected
        assert not pathlib.Path("should-not-run").exists()


@pytest.mark.parametrize("input", ("key: value", "This is a string", "3.55"))
def test_multi_error_on_non_list(input):
    runner = CliRunner()
    result = runner.invoke(cli, ["multi", "-"], input=input)
    assert result.exit_code == 1
    assert result.output == "Error: YAML file must contain a list\n"


@pytest.mark.parametrize(
    "args,expected_shot_count",
    (
        ([], 2),
        (["--no-clobber"], 1),
        (["-n"], 1),
    ),
)
def test_multi_noclobber(mocker, args, expected_shot_count):
    take_shot = mocker.patch("shot_scraper.cli.take_shot")
    runner = CliRunner()
    with runner.isolated_filesystem():
        yaml = textwrap.dedent("""
        - url: https://www.example.com/
          output: example.jpg
        - url: https://www.google.com/
          output: google.jpg
        """).strip()
        open("shots.yaml", "w").write(yaml)
        open("example.jpg", "wb").write(b"")
        result = runner.invoke(cli, ["multi", "shots.yaml"] + args, input=yaml)
        assert result.exit_code == 0, str(result.exception)
        assert take_shot.call_count == expected_shot_count


TEST_HTML = """
<!DOCTYPE html>
<html>
<head>
<title>Test title</title>
</head>
<body>
<h1>Test</h1>
<p>Paragraph 1</p>
</body>
</html>
"""


@pytest.mark.parametrize(
    "args,expected",
    (
        (["document.title"], '"Test title"\n'),
        (["document.title", "-r"], "Test title"),
        (["document.title", "--raw"], "Test title"),
        (["4 * 5"], "20\n"),
        (["4 * 5", "--raw"], "20"),
    ),
)
def test_javascript(args, expected):
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write(TEST_HTML)
        result = runner.invoke(cli, ["javascript", "index.html"] + args)
        assert result.exit_code == 0, str(result.exception)
        assert result.output == expected


def test_javascript_width_height():
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write(TEST_HTML)
        result = runner.invoke(
            cli,
            [
                "javascript",
                "index.html",
                "--width",
                "555",
                "--height",
                "444",
                "({width: window.innerWidth, height: window.innerHeight})",
            ],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {"width": 555, "height": 444}


def test_javascript_input_file():
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write(TEST_HTML)
        open("script.js", "w").write("document.title")
        result = runner.invoke(cli, ["javascript", "index.html", "-i", "script.js"])
        assert result.exit_code == 0, str(result.exception)
        assert result.output == '"Test title"\n'


def test_javascript_input_github():
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.read.return_value = b"document.title"
    mock_urlopen = MagicMock()
    mock_urlopen.__enter__.return_value = mock_response
    mock_context = MagicMock()
    mock_context.return_value = mock_urlopen

    runner = CliRunner()
    with patch("urllib.request.urlopen", mock_context):
        with runner.isolated_filesystem():
            open("index.html", "w").write(TEST_HTML)
            result = runner.invoke(
                cli, ["javascript", "index.html", "-i", "gh:simonw/title"]
            )
            assert result.exit_code == 0, str(result.exception)
            assert result.output == '"Test title"\n'
            mock_context.assert_called_once_with(
                "https://raw.githubusercontent.com/simonw/shot-scraper-scripts/main/title.js"
            )


@pytest.mark.parametrize(
    "args,expected",
    (
        ([], TEST_HTML),
        (
            ["-j", "document.body.removeChild(document.querySelector('h1'))"],
            (
                "<!DOCTYPE html><html><head><title>Test title</title></head>"
                "<body><p>Paragraph 1</p></body></html>"
            ),
        ),
        (
            [
                "-j",
                "document.querySelector('h1').innerText = navigator.userAgent",
                "--user-agent",
                "boo",
            ],
            (
                "<!DOCTYPE html><html><head><title>Test title</title></head>"
                "<body><h1>boo</h1><p>Paragraph 1</p></body></html>"
            ),
        ),
        (
            [
                "-s",
                "h1",
            ],
            ("<h1>Test</h1>"),
        ),
    ),
)
def test_html(args, expected):
    runner = CliRunner()
    with runner.isolated_filesystem():
        open("index.html", "w").write(TEST_HTML)
        result = runner.invoke(cli, ["html", "index.html"] + args)
        assert result.exit_code == 0, result.output
        # Whitespace is not preserved
        assert result.output.replace("\n", "") == expected.replace("\n", "")


@pytest.mark.parametrize(
    "yaml,expected",
    (
        ("", "Error: Storyboard YAML file cannot be empty\n"),
        ("- output: demo.webm", "Error: Storyboard YAML file must contain a mapping\n"),
        (
            "url: https://example.com/\nscenes:\n- name: one\n",
            "Error: Storyboard must define output: or use --output\n",
        ),
        (
            "output: demo.webm\nurl: https://example.com/\n",
            "Error: Storyboard must define a non-empty scenes: list\n",
        ),
        (
            "output: demo.webm\nscenes:\n- name: one\n",
            "Error: Storyboard must define url: or open: in the first scene\n",
        ),
        (
            """output: demo.webm
url: https://example.com/
scenes:
- do:
  - fill:
      into: "#q"
""",
            "Error: scenes.0.do.0.fill.text: Field required\n",
        ),
        (
            """output: demo.webm
url: https://example.com/
scenes:
- name: one
  banana: true
""",
            "Error: scenes.0.banana: Extra inputs are not permitted\n",
        ),
    ),
)
def test_video_validation(yaml, expected):
    runner = CliRunner()
    result = runner.invoke(cli, ["video", "-"], input=yaml)
    assert result.exit_code == 1
    assert result.output == expected


def test_video_help_documents_storyboard_format():
    runner = CliRunner()
    result = runner.invoke(cli, ["video", "--help"])
    assert result.exit_code == 0
    assert "Example storyboard.yml:" in result.output
    assert (
        "      output: demo.webm\n"
        "      url: https://shot-scraper.datasette.io/en/stable/"
    ) in result.output
    assert "      - name: Open installation docs" in result.output
    assert (
        "        - click: \".sidebar-tree a[href='installation.html']\""
        in result.output
    )
    assert "        - wait_for: 'h1:has-text(\"Installation\")'" in result.output
    assert "      - name: Search the docs" in result.output
    assert '        - click: "input.sidebar-search"' in result.output
    assert "Top-level YAML keys:" in result.output
    assert "Scene YAML keys:" in result.output
    assert "Actions for a scene's do: list:" in result.output
    assert '      - click: "selector"' in result.output
    assert (
        '      - type: {into: "selector", text: "value", delay_ms: 25}' in result.output
    )
    assert "  --mp4" in result.output
    assert "  --fps" in result.output
    assert "\b" not in result.output


@pytest.mark.parametrize(
    "fps_yaml,args,expected",
    (
        ("", [], 25),
        ("fps: 60", [], 60),
        ("", ["--fps", "30"], 30),
        ("fps: 60", ["--fps", "30"], 30),
        ("fps: 60", ["--fps", "1"], 1),
    ),
)
def test_video_fps_option(mocker, fps_yaml, args, expected):
    record_storyboard = mocker.patch.object(cli_module, "_record_storyboard")
    result = CliRunner().invoke(
        cli,
        ["video", "-", *args],
        input=f"""
output: demo.webm
url: https://example.com/
{fps_yaml}
scenes:
- name: Home
""",
    )

    assert result.exit_code == 0, result.output
    record_storyboard.assert_called_once()
    assert record_storyboard.call_args.args[0].fps == expected


@pytest.mark.parametrize("fps", ("0", "-1", "29.97", "true", "fast"))
def test_video_rejects_invalid_fps_option(mocker, fps):
    record_storyboard = mocker.patch.object(cli_module, "_record_storyboard")
    result = CliRunner().invoke(cli, ["video", "-", "--fps", fps], input="")

    assert result.exit_code == 2
    assert "Invalid value for '--fps'" in result.output
    record_storyboard.assert_not_called()


def test_video_rejects_invalid_storyboard_fps(mocker):
    record_storyboard = mocker.patch.object(cli_module, "_record_storyboard")
    result = CliRunner().invoke(
        cli,
        ["video", "-"],
        input="""
output: demo.webm
url: https://example.com/
fps: 0
scenes:
- name: Home
""",
    )

    assert result.exit_code == 1
    assert "Error: fps:" in result.output
    record_storyboard.assert_not_called()


def test_video_records_video():
    runner = CliRunner()
    port = find_free_port()
    with runner.isolated_filesystem():
        pathlib.Path("index.html").write_text("""<!DOCTYPE html>
<html>
<body style="min-height: 1600px">
    <h1>Home</h1>
    <a id="more" href="/more.html">More</a>
</body>
</html>""")
        pathlib.Path("more.html").write_text("""<!DOCTYPE html>
<html>
<body style="min-height: 1600px">
    <h1 id="more-heading">More information</h1>
    <input id="search">
    <p class="ready">Ready</p>
</body>
</html>""")
        pathlib.Path("storyboard.yml").write_text(f"""
output: demo.webm
server:
- {sys.executable}
- -m
- http.server
- {port}
url: http://localhost:{port}/
cursor: true
fps: 60
viewport:
  width: 640
  height: 360
scenes:
  - name: Home
    sh: echo "scene shell" > scene-shell.txt
    python: |
      open("scene-python.txt", "w").write("scene python")
    wait_for: "#shot-scraper-cursor"
    do:
      - wait_for: "#more"
      - pause: 0.1
  - name: Details
    do:
      - click: "#more"
      - wait_for: "#more-heading"
      - fill:
          into: "#search"
          text: "shot-scraper"
      - press:
          selector: "#search"
          key: "Control+A"
      - type:
          into: "#search"
          text: "storyboard"
          delay_ms: 5
      - screenshot: details.png
      - screenshot:
          output: heading.png
          selector: "#more-heading"
      - sh: echo "action shell" > action-shell.txt
      - python: |
          open("action-python.txt", "w").write("action python")
      - scroll:
          y: 200
          duration: 0.05
      - js: document.body.dataset.storyboard = "yes"
      - pause: 0.1
""".strip())
        result = runner.invoke(cli, ["video", "storyboard.yml"])
        assert result.exit_code == 0, result.output
        assert "Recording video to 'demo.webm'" in result.output
        assert "Scene 1: Home" in result.output
        assert "Scene 2: Details" in result.output
        assert "Video written to 'demo.webm'" in result.output
        video = pathlib.Path("demo.webm")
        assert video.exists()
        assert video.stat().st_size > 0
        for filename in ("details.png", "heading.png"):
            screenshot = pathlib.Path(filename)
            assert screenshot.exists()
            assert screenshot.stat().st_size > 0
        assert pathlib.Path("scene-shell.txt").read_text().strip() == "scene shell"
        assert pathlib.Path("scene-python.txt").read_text() == "scene python"
        assert pathlib.Path("action-shell.txt").read_text().strip() == "action shell"
        assert pathlib.Path("action-python.txt").read_text() == "action python"


@pytest.mark.parametrize(
    ("output_filename", "mp4_filename"),
    (
        ("demo.webm", "demo.mp4"),
        ("recording.video", "recording.mp4"),
        ("demo", "demo.mp4"),
    ),
)
def test_video_mp4_converts_webm_after_recording(mocker, output_filename, mp4_filename):
    runner = CliRunner()
    events = []

    def record_storyboard(storyboard_config, **kwargs):
        events.append(("record", storyboard_config.output))
        pathlib.Path(storyboard_config.output).write_bytes(b"webm")

    def run_ffmpeg(args, **kwargs):
        events.append(("ffmpeg", args, kwargs))
        assert pathlib.Path(args[3]).exists()
        pathlib.Path(args[-1]).write_bytes(b"mp4")
        return cli_module.subprocess.CompletedProcess(args, 0)

    mocker.patch.object(cli_module, "_record_storyboard", side_effect=record_storyboard)
    mocker.patch.object(cli_module.subprocess, "run", side_effect=run_ffmpeg)

    with runner.isolated_filesystem():
        pathlib.Path("storyboard.yml").write_text("""
output: {output_filename}
url: https://example.com/
scenes:
- name: One
  do:
  - pause: 0.1
""".format(output_filename=output_filename).strip())
        result = runner.invoke(cli, ["video", "storyboard.yml", "--mp4"])

        assert result.exit_code == 0, result.output
        assert pathlib.Path(output_filename).read_bytes() == b"webm"
        assert pathlib.Path(mp4_filename).read_bytes() == b"mp4"
        assert events == [
            ("record", output_filename),
            (
                "ffmpeg",
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    output_filename,
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    mp4_filename,
                ],
                {"check": True, "capture_output": True, "text": True},
            ),
        ]
        assert f"MP4 written to '{mp4_filename}'" in result.output


def test_video_mp4_missing_ffmpeg_leaves_webm(mocker):
    runner = CliRunner()

    def record_storyboard(storyboard_config, **kwargs):
        pathlib.Path(storyboard_config.output).write_bytes(b"webm")

    mocker.patch.object(cli_module, "_record_storyboard", side_effect=record_storyboard)
    mocker.patch.object(
        cli_module.subprocess,
        "run",
        side_effect=FileNotFoundError("ffmpeg"),
    )

    with runner.isolated_filesystem():
        pathlib.Path("storyboard.yml").write_text("""
output: demo.webm
url: https://example.com/
scenes:
- name: One
  do:
  - pause: 0.1
""".strip())
        result = runner.invoke(cli, ["video", "storyboard.yml", "--mp4"])

        assert result.exit_code == 1
        assert pathlib.Path("demo.webm").read_bytes() == b"webm"
        assert not pathlib.Path("demo.mp4").exists()
        assert (
            "Error: WebM was created, but MP4 conversion failed: ffmpeg is not "
            "installed or not on PATH\n"
        ) in result.output


@pytest.mark.parametrize("fps", (25, 60))
def test_video_starts_screencast_after_initial_navigation(mocker, fps):
    events = []

    class FakeScreencast:
        def start(self, path, size, fps):
            events.append(("start", path, size, fps))

        def stop(self):
            events.append("stop")

    class FakePage:
        screencast = FakeScreencast()

        def __init__(self):
            self.closed = False

        def set_viewport_size(self, viewport):
            events.append(("viewport", viewport))

        def is_closed(self):
            return self.closed

        def close(self):
            events.append("page.close")
            self.closed = True

    class FakeContext:
        def __init__(self, page):
            self.page = page

        def new_page(self):
            return self.page

        def close(self):
            events.append("context.close")

    class FakeBrowser:
        def close(self):
            events.append("browser.close")

    class FakePlaywright:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb):
            pass

    fake_page = FakePage()
    fake_context = FakeContext(fake_page)
    fake_browser = FakeBrowser()
    browser_context = mocker.patch.object(
        cli_module,
        "_browser_context",
        return_value=(fake_context, fake_browser),
    )
    mocker.patch.object(cli_module, "sync_playwright", return_value=FakePlaywright())
    mocker.patch.object(
        cli_module,
        "_storyboard_goto",
        side_effect=lambda *args, **kwargs: events.append("goto"),
    )
    mocker.patch.object(
        cli_module,
        "_run_storyboard_scene",
        side_effect=lambda *args, **kwargs: events.append("scene"),
    )

    storyboard_config = SimpleNamespace(
        output="demo.webm",
        fps=fps,
        url="https://example.com/",
        sh=None,
        python=None,
        server=None,
        cursor=None,
        wait=None,
        wait_for=None,
        wait_for_url=None,
        javascript=None,
        scenes=[SimpleNamespace(name="Scene")],
        viewport_size=lambda: {"width": 640, "height": 360},
    )

    cli_module._record_storyboard(storyboard_config, silent=True)

    assert events[:4] == [
        ("viewport", {"width": 640, "height": 360}),
        "goto",
        ("start", "demo.webm", {"width": 640, "height": 360}, fps),
        "scene",
    ]
    assert "stop" in events
    assert browser_context.call_args.kwargs["viewport"] == {
        "width": 640,
        "height": 360,
    }


def test_video_runs_top_level_setup_before_server(mocker):
    events = []

    class FakeScreencast:
        def start(self, path, size, fps):
            events.append(("start", path, size, fps))

        def stop(self):
            events.append("stop")

    class FakePage:
        screencast = FakeScreencast()

        def __init__(self):
            self.closed = False

        def set_viewport_size(self, viewport):
            events.append(("viewport", viewport))

        def is_closed(self):
            return self.closed

        def close(self):
            events.append("page.close")
            self.closed = True

    class FakeContext:
        def __init__(self, page):
            self.page = page

        def new_page(self):
            return self.page

        def close(self):
            events.append("context.close")

    class FakeBrowser:
        def close(self):
            events.append("browser.close")

    class FakePlaywright:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb):
            pass

    class FakeServerProcess:
        pass

    mocker.patch.object(
        cli_module,
        "_stop_server",
        side_effect=lambda process: events.append("server.stop"),
    )

    fake_page = FakePage()
    fake_context = FakeContext(fake_page)
    fake_browser = FakeBrowser()
    mocker.patch.object(
        cli_module,
        "_browser_context",
        return_value=(fake_context, fake_browser),
    )
    mocker.patch.object(cli_module, "sync_playwright", return_value=FakePlaywright())
    mocker.patch.object(
        cli_module,
        "_run_sh_command",
        side_effect=lambda command: events.append(("sh", command)),
    )
    mocker.patch.object(
        cli_module,
        "_run_python_code",
        side_effect=lambda code: events.append(("python", code)),
    )
    mocker.patch.object(
        cli_module,
        "_start_server",
        side_effect=lambda server: (
            events.append(("server", server)) or (FakeServerProcess(), server)
        ),
    )
    mocker.patch.object(
        cli_module.time,
        "sleep",
        side_effect=lambda seconds: events.append(("sleep", seconds)),
    )
    mocker.patch.object(
        cli_module,
        "_run_storyboard_scene",
        side_effect=lambda *args, **kwargs: events.append("scene"),
    )

    storyboard_config = SimpleNamespace(
        output="demo.webm",
        fps=25,
        url=None,
        sh="setup shell",
        python="setup python",
        server="serve",
        cursor=None,
        wait=None,
        wait_for=None,
        wait_for_url=None,
        javascript=None,
        scenes=[SimpleNamespace(name="Scene")],
        viewport_size=lambda: {"width": 640, "height": 360},
    )

    cli_module._record_storyboard(storyboard_config, silent=True)

    assert events[:4] == [
        ("sh", "setup shell"),
        ("python", "setup python"),
        ("server", "serve"),
        ("sleep", 1),
    ]
    assert "scene" in events
    assert events[-1] == "server.stop"


def test_video_server_waits_for_readiness(mocker):
    # https://github.com/simonw/shot-scraper/issues/197
    events = []

    class FakeScreencast:
        def start(self, path, size, fps):
            events.append(("start", path, size, fps))

        def stop(self):
            events.append("stop")

    class FakePage:
        screencast = FakeScreencast()

        def __init__(self):
            self.closed = False

        def set_viewport_size(self, viewport):
            events.append(("viewport", viewport))

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

    class FakeContext:
        def __init__(self, page):
            self.page = page

        def new_page(self):
            return self.page

        def close(self):
            pass

    class FakeBrowser:
        def close(self):
            pass

    class FakePlaywright:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb):
            pass

    class FakeServerProcess:
        def poll(self):
            return None

    mocker.patch.object(
        cli_module,
        "_stop_server",
        side_effect=lambda process: events.append("server.stop"),
    )

    fake_context = FakeContext(FakePage())
    mocker.patch.object(
        cli_module,
        "_browser_context",
        return_value=(fake_context, FakeBrowser()),
    )
    mocker.patch.object(cli_module, "sync_playwright", return_value=FakePlaywright())
    mocker.patch.object(
        cli_module,
        "_start_server",
        side_effect=lambda server: (
            events.append(("server", server)) or (FakeServerProcess(), server)
        ),
    )
    mocker.patch.object(
        cli_module.time,
        "sleep",
        side_effect=lambda seconds: events.append(("sleep", seconds)),
    )
    mocker.patch.object(
        cli_module,
        "_wait_for_server",
        side_effect=lambda processes, url: events.append(("wait_for_server", url)),
    )
    mocker.patch.object(
        cli_module,
        "_storyboard_goto",
        side_effect=lambda *args, **kwargs: events.append("goto"),
    )
    mocker.patch.object(
        cli_module,
        "_run_storyboard_scene",
        side_effect=lambda *args, **kwargs: events.append("scene"),
    )

    storyboard_config = SimpleNamespace(
        output="demo.webm",
        fps=25,
        url="http://localhost:8123/",
        sh=None,
        python=None,
        server="serve",
        cursor=None,
        wait=None,
        wait_for=None,
        wait_for_url=None,
        javascript=None,
        scenes=[SimpleNamespace(name="Scene")],
        viewport_size=lambda: {"width": 640, "height": 360},
    )

    cli_module._record_storyboard(storyboard_config, silent=True)

    # Server readiness should be checked against the URL, before navigation,
    # instead of a fixed one second sleep
    assert ("sleep", 1) not in events
    server_index = events.index(("server", "serve"))
    wait_index = events.index(("wait_for_server", "http://localhost:8123/"))
    goto_index = events.index("goto")
    assert server_index < wait_index < goto_index


@pytest.mark.parametrize(
    "command,args,expected",
    [
        (
            "shot",
            ["--retina", "--scale-factor", 3],
            "Error: --retina and --scale-factor cannot be used together\n",
        ),
        (
            "multi",
            ["--retina", "--scale-factor", 3],
            "Error: --retina and --scale-factor cannot be used together\n",
        ),
        (
            "shot",
            ["--scale-factor", 0],
            "Error: --scale-factor must be positive\n",
        ),
        (
            "multi",
            ["--scale-factor", 0],
            "Error: --scale-factor must be positive\n",
        ),
        (
            "shot",
            ["--scale-factor", -3],
            "Error: --scale-factor must be positive\n",
        ),
        (
            "multi",
            ["--scale-factor", -3],
            "Error: --scale-factor must be positive\n",
        ),
    ],
)
def test_error_on_invalid_scale_factors(command, args, expected):
    runner = CliRunner()
    result = runner.invoke(cli, [command, "-"] + args)
    assert result.exit_code == 1
    assert result.output == expected


@pytest.mark.parametrize(
    "args,expect_zip",
    (
        ([], False),
        (["--zip"], True),
        (["--output", "output.har"], False),
        (["-o", "output.har"], False),
        (["--output", "output.har.zip"], True),
        (["-o", "output.har.zip"], True),
    ),
)
def test_har(http_server, args, expect_zip):
    runner = CliRunner()
    with runner.isolated_filesystem():
        # Should be no files
        here = pathlib.Path(".")
        assert list(here.glob("*.*")) == []
        result = runner.invoke(cli, ["har", http_server.base_url] + args)
        assert result.exit_code == 0
        # HAR file should have been created
        if expect_zip:
            files = here.glob("*.har.zip")
        else:
            files = here.glob("*.har")
        har_files = list(files)
        # Should have created exactly one .har file
        assert len(har_files) == 1
        if expect_zip:
            with zipfile.ZipFile(har_files[0]) as zip_file:
                file_list = zip_file.namelist()
                assert any(".html" in file for file in file_list)
                assert "har.har" in file_list
                with zip_file.open("har.har") as har_file:
                    har_content = json.loads(har_file.read())
        else:
            with open(har_files[0]) as har_file:
                har_content = json.load(har_file)
        # HAR should have expected shape
        assert "log" in har_content
        assert "entries" in har_content["log"]
        # Verify entries is a non-empty list
        assert isinstance(har_content["log"]["entries"], list)
        assert len(har_content["log"]["entries"]) > 0


@pytest.mark.parametrize(
    "args,expect_zip,record_shots",
    (
        (["--har"], False, True),
        (["--har-zip"], True, True),
        (["--har-file", "output.har"], False, True),
        (["--har-file", "output.har.zip"], True, True),
        # And one where we don't record the shots:
        (["--har"], False, False),
    ),
)
def test_multi_har(http_server, args, expect_zip, record_shots):
    runner = CliRunner()
    (http_server.base_dir / "two.html").write_text("<h1>Two</h1>")
    with runner.isolated_filesystem():
        pathlib.Path("shots.yml").write_text(
            f"- url: {http_server.base_url}/\n"
            + ("  output: index.png\n" if record_shots else "")
            + f"- url: {http_server.base_url}/two.html\n"
            + ("  output: two.png\n" if record_shots else "")
        )
        # Should be no files
        here = pathlib.Path(".")
        files = [str(p) for p in here.glob("*.*")]
        assert files == ["shots.yml"]
        result = runner.invoke(cli, ["multi", "shots.yml"] + args)
        assert result.exit_code == 0
        if record_shots:
            assert result.output.startswith("Screenshot of 'http://localhost")
        else:
            assert result.output.startswith("Skipping screenshot of 'http://localhost")
        assert "Wrote to HAR file:" in result.output
        assert (".har.zip" in result.output) == expect_zip
        # HAR file should have been created
        if expect_zip:
            files = here.glob("*.har.zip")
        else:
            files = here.glob("*.har")
        har_files = list(files)
        # Should have created exactly one .har file
        assert len(har_files) == 1
        assert bool(zipfile.is_zipfile(har_files[0])) == expect_zip
        shot_files = list(here.glob("*.png"))
        num_shots = len(shot_files)
        if record_shots:
            assert num_shots == 2
        else:
            assert num_shots == 0


@pytest.mark.parametrize(
    "args,expect_zip",
    (
        (["--extract"], False),
        (["-x"], False),
        (["--extract", "--zip"], True),
        (["-x", "-z"], True),
        (["--extract", "-o", "output.har"], False),
        (["-x", "-o", "output.har.zip"], True),
        (["--extract", "-o", "basepath"], False),  # base path without extension
        (["-x", "-z", "-o", "basepath"], True),  # base path with zip
    ),
)
def test_har_extract(http_server, args, expect_zip):
    """Test that --extract creates a directory with HAR resources."""
    runner = CliRunner()
    # Create additional files on the server with different content types
    (http_server.base_dir / "style.css").write_text("body { color: red; }")
    (http_server.base_dir / "script.js").write_text("console.log('hello');")
    # Create an HTML file that references the CSS and JS
    (http_server.base_dir / "page.html").write_text("""<!DOCTYPE html>
<html>
<head>
    <link rel="stylesheet" href="style.css">
    <script src="script.js"></script>
</head>
<body>Hello</body>
</html>""")
    with runner.isolated_filesystem():
        here = pathlib.Path(".")
        result = runner.invoke(cli, ["har", f"{http_server.base_url}/page.html"] + args)
        assert result.exit_code == 0, result.output

        # HAR file should have been created
        if expect_zip:
            har_files = list(here.glob("*.har.zip"))
        else:
            har_files = list(here.glob("*.har"))
        assert len(har_files) == 1
        har_file = har_files[0]

        # Extract directory should have been created
        if expect_zip:
            extract_dir_name = str(har_file.name).replace(".har.zip", "")
        else:
            extract_dir_name = str(har_file.name).replace(".har", "")
        extract_dir = here / extract_dir_name
        assert extract_dir.exists(), f"Extract directory {extract_dir} should exist"
        assert extract_dir.is_dir(), f"{extract_dir} should be a directory"

        # Should contain extracted files
        extracted_files = list(extract_dir.glob("*"))
        assert len(extracted_files) >= 1, "Should have extracted at least one file"

        # Check that at least the main HTML file was extracted
        html_files = list(extract_dir.glob("*.html"))
        assert len(html_files) >= 1, "Should have extracted at least one HTML file"


def test_har_extract_filenames(http_server):
    """Test that extracted files have correct names based on URLs."""
    runner = CliRunner()
    (http_server.base_dir / "api").mkdir()
    (http_server.base_dir / "api" / "data.json").write_text('{"key": "value"}')
    # Create an HTML page that loads the JSON
    (http_server.base_dir / "loader.html").write_text(
        '<html><script src="api/data.json"></script></html>'
    )
    with runner.isolated_filesystem():
        here = pathlib.Path(".")
        result = runner.invoke(
            cli,
            [
                "har",
                f"{http_server.base_url}/loader.html",
                "--extract",
                "-o",
                "test.har",
            ],
        )
        assert result.exit_code == 0, result.output

        extract_dir = here / "test"
        assert extract_dir.exists()

        extracted_files = list(extract_dir.glob("*"))
        assert len(extracted_files) >= 1
        # The /api/data.json file should be extracted with derived name
        file_names = [f.name for f in extracted_files]
        assert any(
            "api-data" in name for name in file_names
        ), f"Expected api-data in {file_names}"


def test_har_extract_content_type_extension(http_server):
    """Test that extracted files have correct extension based on content-type."""
    runner = CliRunner()
    # Create an HTML file that will be served with text/html content-type
    (http_server.base_dir / "test-page.html").write_text(
        "<html><body>Test page</body></html>"
    )
    with runner.isolated_filesystem():
        here = pathlib.Path(".")
        result = runner.invoke(
            cli,
            [
                "har",
                f"{http_server.base_url}/test-page.html",
                "--extract",
                "-o",
                "test.har",
            ],
        )
        assert result.exit_code == 0, result.output

        extract_dir = here / "test"
        assert extract_dir.exists()

        # The file should have .html extension based on content-type text/html
        html_files = list(extract_dir.glob("*.html"))
        assert (
            len(html_files) >= 1
        ), f"Should have .html file, got: {list(extract_dir.glob('*'))}"

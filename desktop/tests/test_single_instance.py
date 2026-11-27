import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import single_instance as si
from gavi_desktop.launcher import LaunchOptions, parse_arguments
from gavi_desktop.single_instance import MessageBuffer, OpenRequest, claim_or_forward
from PySide6.QtWidgets import QApplication

SOURCE = Path(__file__).resolve().parents[1] / "src"

CLIENT = r'''
import json, sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication
from gavi_desktop.single_instance import OpenRequest, claim_or_forward
app = QCoreApplication([])
options = json.loads(sys.argv[2])
request = OpenRequest(tuple(options["paths"]), options.get("new_window", False))
election = claim_or_forward(Path(sys.argv[1]), request, timeout_s=options.get("timeout_s", 5.0),
                            **options.get("forward", {}))
print("FORWARDED" if election.forwarded else "PRIMARY" if election.primary else "STANDALONE", flush=True)
if election.primary is not None:
    election.primary.close()
'''

RACER = r'''
import json, sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QTimer
from gavi_desktop.single_instance import OpenRequest, claim_or_forward
app = QCoreApplication([])
directory, path, expected = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
election = claim_or_forward(directory, OpenRequest((path,)), timeout_s=30)
if election.forwarded:
    print("FORWARDED", flush=True)
    sys.exit(0)
if election.primary is None:
    print("STANDALONE", flush=True)
    sys.exit(0)
received = [path]
def collect(batch):
    received.extend(p for request in batch for p in request.paths)
    if len(received) >= expected:
        app.quit()
election.primary.server.requested.connect(collect)
QTimer.singleShot(45000, app.quit)
if len(received) < expected:
    app.exec()
print("PRIMARY " + json.dumps(received), flush=True)
election.primary.close()
'''

HOLDER = r'''
import sys, time
from pathlib import Path
from PySide6.QtCore import QCoreApplication
from gavi_desktop.single_instance import OpenRequest, claim_or_forward
app = QCoreApplication([])
election = claim_or_forward(Path(sys.argv[1]), OpenRequest())
print("HELD" if election.primary else "NOT-HELD", flush=True)
time.sleep(60)
'''


def qapp():
    return QApplication.instance() or QApplication([])


def child_env():
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SOURCE), env.get("PYTHONPATH"))))
    return env


def pump(app, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)


def wait_until(app, predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        app.processEvents()
        time.sleep(0.01)


def run_client(app, directory, options, timeout=30.0):
    """Run a launcher process while this process keeps answering as the primary."""
    process = subprocess.Popen([sys.executable, "-c", CLIENT, str(directory), json.dumps(options)],
                               env=child_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + timeout
    while process.poll() is None:
        if time.monotonic() > deadline:
            process.kill()
            raise AssertionError("launcher did not finish")
        app.processEvents()
        time.sleep(0.01)
    out, err = process.communicate()
    assert process.returncode == 0, err
    return out.strip()


@pytest.fixture
def primary(tmp_path):
    qapp()
    directory = tmp_path / "runtime"
    election = claim_or_forward(directory, OpenRequest())
    assert election.primary is not None and not election.forwarded
    batches = []
    election.primary.server.requested.connect(batches.append)
    yield directory, election.primary, batches
    election.primary.close()


def test_launcher_arguments_separate_flags_from_paths():
    assert parse_arguments([]) == LaunchOptions()
    assert parse_arguments(["a.txt", "--new-window", "b.txt"]) == LaunchOptions(("a.txt", "b.txt"), True, False)
    assert parse_arguments(["--new-instance"]) == LaunchOptions((), False, True)
    assert parse_arguments(["--", "--new-window"]) == LaunchOptions(("--new-window",), False, False)


def test_open_request_round_trip_and_validation():
    request = OpenRequest(("C:\\a.txt", "한글.txt"), True)
    assert OpenRequest.from_message(request.to_message()) == request
    bad = [
        None, [], {"v": 2, "cmd": "open"}, {"v": 1, "cmd": "close"},
        {"v": 1, "cmd": "open", "paths": "a.txt"},
        {"v": 1, "cmd": "open", "paths": [1]},
        {"v": 1, "cmd": "open", "paths": [""]},
        {"v": 1, "cmd": "open", "paths": ["a\0b"]},
        {"v": 1, "cmd": "open", "paths": ["x" * (si.MAX_PATH_CHARS + 1)]},
        {"v": 1, "cmd": "open", "paths": ["a"] * (si.MAX_PATHS + 1)},
        {"v": 1, "cmd": "open", "paths": [], "new_window": 1},
    ]
    for message in bad:
        with pytest.raises(ValueError):
            OpenRequest.from_message(message)


def test_message_buffer_splits_stream_and_rejects_bad_frames():
    data = si.encode({"a": 1}) + si.encode({"b": "한"})
    buffer = MessageBuffer()
    assert buffer.feed(data[:3]) == []
    assert buffer.feed(data[3:7]) == []
    assert buffer.feed(data[7:]) == [{"a": 1}, {"b": "한"}]
    with pytest.raises(ValueError):
        MessageBuffer().feed(struct.pack(">I", si.MAX_MESSAGE_BYTES + 1))
    with pytest.raises(ValueError):
        MessageBuffer().feed(struct.pack(">I", 2) + b"\xff\xfe")
    with pytest.raises(ValueError):
        si.encode({"x": "a" * si.MAX_MESSAGE_BYTES})


def test_published_name_must_be_a_generated_name(tmp_path):
    path = tmp_path / "instance.name"
    name = "gaviEditor-" + "0" * 32
    assert si._publish_name(path, name)
    assert si._read_name(path) == name
    for text in ("", "other", "gaviEditor-xyz", "\\\\.\\pipe\\gaviEditor-" + "0" * 32):
        path.write_text(text, encoding="utf-8")
        assert si._read_name(path) is None
    assert si._read_name(tmp_path / "missing.name") is None


def test_launch_is_forwarded_to_primary(primary):
    directory, _primary, batches = primary
    app = qapp()
    path = str(Path(directory).parent / "a.txt")
    assert run_client(app, directory, {"paths": [path]}) == "FORWARDED"
    wait_until(app, lambda: batches)
    assert batches == [[OpenRequest((path,), False)]]
    assert run_client(app, directory, {"paths": [], "new_window": True}) == "FORWARDED"
    wait_until(app, lambda: len(batches) == 2)
    assert batches[1] == [OpenRequest((), True)]


def test_simultaneous_launches_elect_one_primary_and_open_each_file_once(tmp_path):
    directory = tmp_path / "runtime"
    paths = [str(tmp_path / f"file{index}.txt") for index in range(6)]
    processes = [subprocess.Popen([sys.executable, "-c", RACER, str(directory), path, str(len(paths))],
                                  env=child_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for path in paths]
    outputs = []
    for process in processes:
        out, err = process.communicate(timeout=90)
        assert process.returncode == 0, err
        outputs.append(out.strip())
    primaries = [out for out in outputs if out.startswith("PRIMARY ")]
    assert len(primaries) == 1, outputs
    assert outputs.count("FORWARDED") == len(paths) - 1, outputs
    assert sorted(json.loads(primaries[0].removeprefix("PRIMARY "))) == sorted(paths)


def test_unresponsive_primary_never_runs_an_abandoned_launch(primary):
    directory, _primary, batches = primary
    app = qapp()
    options = {"paths": [str(Path(directory).parent / "late.txt")], "timeout_s": 1.0,
               "forward": {"connect_timeout_ms": 500, "ready_timeout_ms": 500}}
    # This process does not run its event loop meanwhile, like a primary stuck in a long task.
    result = subprocess.run([sys.executable, "-c", CLIENT, str(directory), json.dumps(options)],
                            env=child_env(), capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "STANDALONE"
    pump(app, 1.0)  # the primary wakes up and sees the abandoned request
    assert batches == []


def test_closing_primary_refuses_launches_and_hands_over_after_release(primary):
    directory, instance, batches = primary
    app = qapp()
    instance.server.accepting = False
    options = {"paths": [str(Path(directory).parent / "a.txt")], "timeout_s": 1.0}
    assert run_client(app, directory, options) == "STANDALONE"
    pump(app, 0.3)
    assert batches == []
    instance.close()
    assert run_client(app, directory, options) == "PRIMARY"


def test_lock_of_killed_primary_is_taken_over(tmp_path):
    qapp()
    directory = tmp_path / "runtime"
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(directory)], env=child_env(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "HELD"
    finally:
        holder.kill()
        holder.communicate(timeout=30)
    started = time.monotonic()
    election = claim_or_forward(directory, OpenRequest(), timeout_s=5.0)
    try:
        assert election.primary is not None
        assert time.monotonic() - started < 4.0
    finally:
        if election.primary is not None:
            election.primary.close()

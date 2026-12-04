import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys


def copy_scripts(destination, backend_port, frontend_port):
    project = Path(__file__).resolve().parents[1]
    ports = {"8000": str(backend_port), "3000": str(frontend_port)}
    for name in ("start.sh", "restart.sh", "stop.sh", "scripts/local_services.sh"):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        source = (project / name).read_text(encoding="utf-8")
        target.write_bytes(re.sub(r"\b(?:3000|8000)\b", lambda match: ports[match[0]], source).encode("utf-8"))


def test_service_scripts_leave_foreign_listener_running(tmp_path):
    shell = shutil.which("sh")
    if shell is None:
        import pytest

        pytest.skip("requires a POSIX shell")

    with socket.socket() as backend, socket.socket() as foreign:
        backend.bind(("0.0.0.0", 0))
        foreign.bind(("0.0.0.0", 0))
        foreign.listen()
        backend_port = backend.getsockname()[1]
        foreign_port = foreign.getsockname()[1]
        backend.close()

        copy_scripts(tmp_path, backend_port, foreign_port)
        run_dir = tmp_path / "data/runtime"
        run_dir.mkdir(parents=True)
        (run_dir / "frontend.pid").write_text(str(os.getpid()), encoding="ascii")

        for script in ("start.sh", "restart.sh", "stop.sh"):
            result = subprocess.run([shell, script], cwd=tmp_path, capture_output=True, timeout=6)
            assert result.returncode == 1
            assert f"端口 {foreign_port} 已被占用" in result.stderr.decode()
            assert not (run_dir / "backend.pid").exists()
            with socket.create_connection(("127.0.0.1", foreign_port), timeout=2), foreign.accept()[0]:
                pass


def test_restart_and_stop_only_owned_services(tmp_path):
    if os.name != "posix":
        import pytest

        pytest.skip("requires POSIX process inspection")

    with socket.socket() as backend, socket.socket() as frontend:
        backend.bind(("0.0.0.0", 0))
        frontend.bind(("0.0.0.0", 0))
        ports = backend.getsockname()[1], frontend.getsockname()[1]
    copy_scripts(tmp_path, *ports)
    (tmp_path / "frontend").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    listener = """import socket, sys
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("0.0.0.0", int(sys.argv[sys.argv.index("--port") + 1])))
server.listen()
while True:
    server.accept()[0].close()
"""
    (tmp_path / "uvicorn.py").write_text(listener, encoding="utf-8")
    node = bin_dir / "node"
    node.write_text(f"#!{sys.executable}\n{listener}", encoding="utf-8")
    node.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    def run(script):
        result = subprocess.run(["sh", script], cwd=tmp_path, env=env, capture_output=True, timeout=22)
        assert result.returncode == 0, (result.stdout.decode(), result.stderr.decode())

    try:
        run("restart.sh")
        pids = [path.read_text() for path in sorted((tmp_path / "data/runtime").glob("*.pid"))]
        assert len(pids) == 2
        run("restart.sh")
        assert all(path.read_text() not in pids for path in (tmp_path / "data/runtime").glob("*.pid"))
    finally:
        run("stop.sh")
    for port in ports:
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0

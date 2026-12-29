"""Ephemeral test-only CA, pins and leaf identities. Never use a system trust store."""

import hashlib
import errno
import time
import json
import socket
import selectors
import sys
import ssl
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

from utils.remote_agent import AgentServer


def write(path, content):
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    path.chmod(0o600)


def pair(path):
    def openssl(*args):
        subprocess.run(
            ["openssl", *args], cwd=path, check=True, capture_output=True, timeout=10
        )

    openssl(
        "req",
        "-new",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:P-256",
        "-nodes",
        "-days",
        "1",
        "-subj",
        "/CN=Fixture authority",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-keyout",
        "issuer.key",
        "-out",
        "issuer.pem",
    )
    server, controller = path / "host", path / "controller"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        address, port = probe.getsockname()
    for side, role in ((server, "serverAuth"), (controller, "clientAuth")):
        side.mkdir(mode=0o700)
        write(side / "ca.pem", (path / "issuer.pem").read_text())
        write(
            path / "extensions",
            f"basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage={role}\nsubjectAltName=IP:127.0.0.1\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n",
        )
        openssl(
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-subj",
            f"/CN={role}",
            "-keyout",
            side / "key.pem",
            "-out",
            "leaf.csr",
        )
        openssl(
            "x509",
            "-req",
            "-in",
            "leaf.csr",
            "-CA",
            "issuer.pem",
            "-CAkey",
            "issuer.key",
            "-CAcreateserial",
            "-days",
            "1",
            "-extfile",
            "extensions",
            "-out",
            side / "cert.pem",
        )
        for name in ("key.pem", "cert.pem"):
            (side / name).chmod(0o600)
    for side, other in ((controller, server), (server, controller)):
        pin = hashlib.sha256(
            ssl.PEM_cert_to_DER_cert((other / "cert.pem").read_text())
        ).hexdigest()
        write(
            side / "peer.json",
            {
                "version": 1,
                "node": "test",
                "address": address,
                "port": port,
                "peer_sha256": pin,
            },
        )
    return server, controller


@contextmanager
def running(root, *, docker=None, retry_port=True):
    """Only a fresh fixture may reselect a port after a bind collision."""
    for attempt in range(5):
        try:
            server = AgentServer(root, docker=docker)
            break
        except OSError as exc:
            if not retry_port or exc.errno != errno.EADDRINUSE or attempt == 4:
                raise
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                for path in (
                    root / "peer.json",
                    root.parent / "controller" / "peer.json",
                ):
                    write(
                        path,
                        dict(json.loads(path.read_text()), port=probe.getsockname()[1]),
                    )
    with server:
        listener = threading.Thread(
            target=server.serve_forever, args=(0.035,), daemon=True
        )
        listener.start()
        try:
            yield server
        finally:
            server.shutdown()
            listener.join(timeout=4)
            if listener.is_alive():
                raise AssertionError("Agent listener did not terminate.")
            deadline = time.monotonic() + 5
            for _ in range(4):
                if not server.slots.acquire(
                    timeout=max(0, deadline - time.monotonic())
                ):
                    raise AssertionError("Agent request handler did not terminate.")


@contextmanager
def restarted(root):
    """Reuse only the on-disk fixture, never the first listener's interpreter."""
    child = subprocess.Popen(
        [sys.executable, "-B", "-m", "tests.agent_fixture", str(root)],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(child.stdout, selectors.EVENT_READ)
            if not ready.select(10) or child.stdout.read(1) != b"1":
                raise AssertionError("Replacement agent did not start.")
        yield
    finally:
        try:
            # EOF asks the fixture to drain every request and close the listener.
            child.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate(timeout=3)
            raise
        if child.returncode:
            raise AssertionError("Replacement agent exited unsuccessfully.")


if __name__ == "__main__":
    with running(Path(sys.argv[1]), retry_port=False):
        sys.stdout.buffer.write(b"1")
        sys.stdout.buffer.flush()
        sys.stdin.buffer.read(1)

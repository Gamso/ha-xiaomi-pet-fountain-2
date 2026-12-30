"""miIO protocol client, against a simulated device on a local UDP socket."""

from __future__ import annotations

from collections.abc import Callable, Generator
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.xiaomi_pet_fountain_2 import miio
from custom_components.xiaomi_pet_fountain_2.miio import MiioDevice, MiioDeviceError, MiioError

from .conftest import TOKEN

DEVICE_ID = 0x12345678
UPTIME = 4242
TIMEOUT = 0.5

# Request {"id": 1, "method": "miIO.info", "params": []} sent to the device
# above, as encoded by python-miio 0.5.12.
REFERENCE_PACKET = (
    "213100500000000012345678000010925648edfc515b2e99d983395458da4386"
    "cb8f9dbc82101cd12cbb0af7888df2b4505568f04a15f4e1a0683e73b9512265"
    "5431d810180fba5dcce79b9b39cfa1bb"
)


class UdpDevice:
    """A miIO device: checks the packets and answers with a handler."""

    def __init__(self) -> None:
        self.codec = MiioDevice("127.0.0.1", TOKEN, TIMEOUT)
        self.codec._device_id = DEVICE_ID
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.hellos = 0
        self.stamps: list[int] = []
        self.requests: list[dict[str, Any]] = []
        # Answers of a request: decoded ones are encoded, bytes are sent as is
        self.handler: Callable[[dict[str, Any]], list[Any]] = lambda request: [
            {"id": request["id"], "result": ["ok"]}
        ]
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while True:
            packet, address = self.sock.recvfrom(4096)
            if packet == b"stop":
                return
            if packet == miio.HELLO:
                self.hellos += 1
                header = miio.HEADER.pack(miio.MAGIC, 32, 0, DEVICE_ID, UPTIME)
                self.sock.sendto(header + b"\x00" * 16, address)
                continue
            try:
                request = self.codec._decode(packet)
            except MiioError:
                continue  # wrong token: a real device does not answer
            _, length, _, device_id, stamp = miio.HEADER.unpack_from(packet)
            assert (length, device_id) == (len(packet), DEVICE_ID)
            self.stamps.append(stamp)
            self.requests.append(request)
            for answer in self.handler(request):
                data = answer if isinstance(answer, bytes) else self.codec._encode(answer)
                self.sock.sendto(data, address)

    def close(self) -> None:
        """Stop the thread, then close the socket."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"stop", ("127.0.0.1", self.port))
        self.thread.join(5)
        self.sock.close()


@pytest.fixture
def device(socket_enabled: None) -> Generator[UdpDevice]:
    """A simulated device; the client sends to its port."""
    udp = UdpDevice()
    with patch.object(miio, "PORT", udp.port):
        yield udp
    udp.close()


@pytest.fixture
def client(device: UdpDevice) -> MiioDevice:
    """A client of the simulated device."""
    return MiioDevice("127.0.0.1", TOKEN, TIMEOUT)


def test_packet_matches_python_miio() -> None:
    """The packets are the ones of the reference implementation."""
    codec = MiioDevice("127.0.0.1", TOKEN, TIMEOUT)
    codec._device_id = DEVICE_ID
    codec._clock_offset = 0
    with patch.object(miio.time, "monotonic", return_value=UPTIME):
        packet = codec._encode({"id": 1, "method": "miIO.info", "params": []})
    assert packet.hex() == REFERENCE_PACKET
    assert codec._decode(packet) == {"id": 1, "method": "miIO.info", "params": []}


def test_send(device: UdpDevice, client: MiioDevice) -> None:
    """One handshake, then requests with the clock of the device and new ids."""
    params = [{"did": "é", "siid": 2, "piid": 4, "value": True}]
    assert client.send("set_properties", params) == ["ok"]
    assert client.send("miIO.info") == ["ok"]

    assert device.hellos == miio.HELLO_COUNT
    first, second = device.requests
    assert (first["method"], first["params"]) == ("set_properties", params)
    assert (second["method"], second["params"]) == ("miIO.info", [])
    assert first["id"] != second["id"]
    assert all(UPTIME <= stamp <= UPTIME + 5 for stamp in device.stamps)


def test_message_id_wraps(device: UdpDevice, client: MiioDevice) -> None:
    """Ids stay between 1 and MAX_ID."""
    client._id = miio.MAX_ID - 1
    client.send("miIO.info")
    client.send("miIO.info")
    assert [request["id"] for request in device.requests] == [miio.MAX_ID, 1]


def test_other_answers_are_ignored(device: UdpDevice, client: MiioDevice) -> None:
    """A late answer to another request is not taken for the expected one."""
    device.handler = lambda request: [
        {"id": request["id"] + 1, "result": "late"},
        {"id": request["id"], "result": "mine"},
    ]
    assert client.send("miIO.info") == "mine"


def test_lost_answer_is_retried(device: UdpDevice, client: MiioDevice) -> None:
    """No answer: new handshake, then the same command with a new id."""
    device.handler = lambda request: (
        [] if len(device.requests) == 1 else [{"id": request["id"], "result": 1}]
    )
    assert client.send("miIO.info", retry_count=1) == 1
    assert device.hellos == 2 * miio.HELLO_COUNT
    assert device.requests[0]["id"] != device.requests[1]["id"]


def test_device_errors(device: UdpDevice, client: MiioDevice) -> None:
    """Errors are raised with their code; only the transient ones are retried."""
    error = {"code": -9999, "message": "user ack timeout"}
    device.handler = lambda request: [{"id": request["id"], "error": error}]
    with pytest.raises(MiioDeviceError, match="user ack timeout") as exc:
        client.send("miIO.info", retry_count=1)
    assert exc.value.code == -9999
    assert len(device.requests) == 2

    device.requests.clear()
    error = {"code": -32601, "message": "Method not found."}
    with pytest.raises(MiioDeviceError, match="Method not found"):
        client.send("miIO.info", retry_count=1)
    assert len(device.requests) == 1


def test_wrong_token(device: UdpDevice) -> None:
    """The handshake works, the requests get no answer."""
    client = MiioDevice("127.0.0.1", "f" * 32, TIMEOUT)
    client.send_handshake()
    with pytest.raises(MiioError, match=r"No answer to miIO\.info"):
        client.send("miIO.info")


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (b"short", "Invalid checksum"),
        (b"\x00" * 64, "Invalid checksum"),
        ([1, 2], "Unexpected answer"),
        ({}, r"Unexpected answer to miIO\.info"),
    ],
)
def test_invalid_answers(device: UdpDevice, client: MiioDevice, answer: Any, message: str) -> None:
    """Anything that is not a valid answer raises MiioError."""
    device.handler = lambda request: [
        {"id": request["id"], **answer} if isinstance(answer, dict) else answer
    ]
    with pytest.raises(MiioError, match=message):
        client.send("miIO.info")


def test_invalid_json(device: UdpDevice, client: MiioDevice) -> None:
    """An answer that is not JSON raises MiioError."""
    with patch.object(miio.json, "dumps", return_value='{"id": 1, "resu'):
        packet = device.codec._encode({})
    device.handler = lambda request: [packet]
    with pytest.raises(MiioError, match="Invalid answer"):
        client.send("miIO.info")


def test_no_device(client: MiioDevice, device: UdpDevice) -> None:
    """Nothing answers on the address."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
        silent.bind(("127.0.0.1", 0))
        with (
            patch.object(miio, "PORT", silent.getsockname()[1]),
            pytest.raises(MiioError, match="No answer to the handshake"),
        ):
            client.send("miIO.info", retry_count=1)


def test_no_requirement() -> None:
    """The integration loads without python-miio nor click.

    Other custom integrations may upgrade click while this one is imported.
    """
    manifest = Path(miio.__file__).with_name("manifest.json")
    assert json.loads(manifest.read_text(encoding="utf-8"))["requirements"] == []
    code = (
        "import sys; sys.modules['miio'] = sys.modules['click'] = None; "
        "import custom_components.xiaomi_pet_fountain_2.config_flow"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).parents[1])

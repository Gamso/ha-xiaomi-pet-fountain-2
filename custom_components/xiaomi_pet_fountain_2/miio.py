"""Minimal miIO client: the local UDP protocol of the Xiaomi Wi-Fi devices.

The integration has no requirement on purpose. python-miio pulls a dozen
packages (click among them) that Home Assistant does not pin: after an update
of Home Assistant, another custom integration can upgrade them while this one
is being imported, which then fails until the next restart. This module only
needs cryptography, a pinned dependency of Home Assistant itself.

A packet is a 32-byte big-endian header, then the encrypted JSON payload:

    magic 0x2131 | length (2) | unknown (4) | device id (4) | stamp (4) | checksum (16)

The payload is encrypted with AES-128-CBC, with key = MD5(token) and
iv = MD5(key + token); the checksum is MD5(first 16 bytes + token + payload).
The stamp is the uptime of the device in seconds: it is read by a handshake
(a header filled with 0xff, answered without encryption) and must follow the
clock of the device in the requests.

Everything here is synchronous: run it in the executor.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import socket
import struct
import time
from typing import Any, Final

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

PORT: Final = 54321
MAGIC: Final = 0x2131
HEADER: Final = struct.Struct(">HHIII")
HEADER_SIZE: Final = 32  # HEADER, then the 16-byte checksum
HELLO: Final = struct.pack(">HH", MAGIC, HEADER_SIZE) + b"\xff" * 28
HELLO_COUNT: Final = 3  # UDP may lose packets: the handshake is sent several times
MAX_ID: Final = 9999
# Transient errors of the device (busy, no answer from its MCU): worth a retry.
RETRY_CODES: Final = (-30001, -9999)


class MiioError(Exception):
    """No valid answer from the device."""


class MiioDeviceError(MiioError):
    """The device answered with an error."""

    def __init__(self, error: Any) -> None:
        """Keep the code of the error, usually {"code": ..., "message": ...}."""
        super().__init__(f"The device answered with an error: {error}")
        self.code = error.get("code") if isinstance(error, dict) else None


class MiioDevice:
    """A device, by address and token. Not thread safe: one call at a time."""

    def __init__(self, host: str, token: str, timeout: float) -> None:
        """Create the client; no network traffic until the first call."""
        self._host = host
        self._timeout = timeout
        self._token = bytes.fromhex(token)
        key = hashlib.md5(self._token, usedforsecurity=False).digest()
        iv = hashlib.md5(key + self._token, usedforsecurity=False).digest()
        self._cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        self._id = random.randrange(MAX_ID)
        self._device_id = 0
        # Device clock minus time.monotonic(); None until a handshake succeeds.
        self._clock_offset: float | None = None

    def send_handshake(self) -> None:
        """Read the id and the clock of the device; works without a valid token."""
        self._clock_offset = None
        try:
            with self._connect() as sock:
                for _ in range(HELLO_COUNT):
                    sock.send(HELLO)
                packet = sock.recv(HEADER_SIZE)
        except OSError as err:
            raise MiioError(f"No answer to the handshake from {self._host}: {err}") from err
        if len(packet) < HEADER_SIZE:
            raise MiioError(f"Invalid answer to the handshake from {self._host}")
        magic, _, _, self._device_id, stamp = HEADER.unpack_from(packet)
        if magic != MAGIC:
            raise MiioError(f"{self._host} is not a miIO device")
        self._clock_offset = stamp - time.monotonic()

    def send(self, command: str, parameters: Any = None, retry_count: int = 0) -> Any:
        """Send a command and return its result.

        Without a valid answer, the command is sent again up to retry_count
        times after a new handshake (the device may have restarted).
        """
        attempts = retry_count + 1
        while True:
            attempts -= 1
            try:
                return self._request(command, parameters)
            except MiioError as err:
                self._clock_offset = None
                if attempts == 0 or (
                    isinstance(err, MiioDeviceError) and err.code not in RETRY_CODES
                ):
                    raise
                _LOGGER.debug("%s: %s failed, trying again: %s", self._host, command, err)

    def _connect(self) -> socket.socket:
        """Return a UDP socket that only exchanges packets with the device."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(self._timeout)
            sock.connect((self._host, PORT))
        except OSError:
            sock.close()
            raise
        return sock

    def _request(self, command: str, parameters: Any) -> Any:
        """Send a command once and wait for its answer."""
        if self._clock_offset is None:
            self.send_handshake()
        self._id = self._id % MAX_ID + 1
        request = {
            "id": self._id,
            "method": command,
            "params": [] if parameters is None else parameters,
        }
        _LOGGER.debug("%s >> %s", self._host, request)
        deadline = time.monotonic() + self._timeout
        try:
            with self._connect() as sock:
                sock.send(self._encode(request))
                while True:
                    sock.settimeout(max(deadline - time.monotonic(), 0.001))
                    answer = self._decode(sock.recv(65535))
                    if answer.get("id") == self._id:
                        break
                    _LOGGER.debug("%s: ignored unexpected answer %s", self._host, answer)
        except OSError as err:
            raise MiioError(f"No answer to {command} from {self._host}: {err}") from err
        _LOGGER.debug("%s << %s", self._host, answer)
        if error := answer.get("error"):
            raise MiioDeviceError(error)
        if "result" not in answer:
            raise MiioError(f"Unexpected answer to {command}: {answer}")
        return answer["result"]

    def _checksum(self, header: bytes, payload: bytes) -> bytes:
        return hashlib.md5(header + self._token + payload, usedforsecurity=False).digest()

    def _encode(self, request: dict[str, Any]) -> bytes:
        """Build the packet of a request."""
        padder = padding.PKCS7(algorithms.AES.block_size).padder()
        encryptor = self._cipher.encryptor()
        # The devices expect a null-terminated JSON
        plain = padder.update(json.dumps(request).encode() + b"\x00") + padder.finalize()
        payload = encryptor.update(plain) + encryptor.finalize()
        stamp = int(time.monotonic() + (self._clock_offset or 0)) & 0xFFFFFFFF
        header = HEADER.pack(MAGIC, HEADER_SIZE + len(payload), 0, self._device_id, stamp)
        return header + self._checksum(header, payload) + payload

    def _decode(self, packet: bytes) -> dict[str, Any]:
        """Check and decrypt the packet of an answer."""
        header = packet[: HEADER.size]
        payload = packet[HEADER_SIZE:]
        if packet[HEADER.size : HEADER_SIZE] != self._checksum(header, payload):
            raise MiioError(f"Invalid checksum from {self._host} (wrong token?)")
        unpadder = padding.PKCS7(algorithms.AES.block_size).unpadder()
        decryptor = self._cipher.decryptor()
        try:
            padded = decryptor.update(payload) + decryptor.finalize()
            plain = unpadder.update(padded) + unpadder.finalize()
            # Most firmwares end the JSON with a null byte too
            answer = json.loads(plain.rstrip(b"\x00"))
        except ValueError as err:
            raise MiioError(f"Invalid answer from {self._host}: {err}") from err
        if not isinstance(answer, dict):
            raise MiioError(f"Unexpected answer from {self._host}: {answer!r}")
        return answer

"""Who is asking the player page for something, and how much one line may send."""

from __future__ import annotations

import asyncio
import base64
import json
import time

import nacl.exceptions
import nacl.signing

from tools.lru_cache import BoundedLRU

# Bytes in FLOOD_SECONDS, each read counting for 100 more: a page sends a few hundred.
FLOOD_BYTES = 20_000
FLOOD_SECONDS = 5.0


class Signatures:
    """The member Discord's proxy says a request comes from.

    Optional ("proxy authentication", in the Activities settings of the application):
    without its three headers, or with wrong ones, nobody is named. A signature is good
    for twelve hours and anybody can send their own again: it says whom to count, never
    who may enter.
    """

    def __init__(self, *, clock=time.time):
        self._clock = clock
        self._known = BoundedLRU(1024)  # headers -> member id, end

    def member(self, headers, client_id, public_key) -> int | None:
        sent = tuple(
            headers.get(name, "")
            for name in (
                "X-Discord-Proxy-Payload", "X-Signature-Ed25519", "X-Signature-Timestamp"
            )
        )
        if not public_key or not all(sent):
            return None
        known = self._known.get(sent)
        if known is None:
            known = self._read(*sent, client_id, public_key)
            if known is None:
                return None
            self._known[sent] = known
        member, end = known
        return member if self._clock() < end else None

    @staticmethod
    def _read(payload, signature, stamp, client_id, public_key):
        try:
            signed = base64.b64decode(payload, validate=True)
            nacl.signing.VerifyKey(bytes.fromhex(public_key)).verify(
                signed, base64.b64decode(signature, validate=True)
            )
            told = json.loads(signed)
            if str(told["application_id"]) != client_id or str(told["created_at"]) != stamp:
                return None
            return int(told["user_id"]), float(told["expires_at"])
        except (
            nacl.exceptions.CryptoError, ValueError, TypeError, KeyError, RecursionError
        ):
            return None


class Meter(asyncio.Protocol):
    """Between a connection and aiohttp: cuts it when it sends too much.

    aiohttp reads frames that never make a whole message without telling anybody.
    """

    def __init__(self, protocol, transport, cut, *, clock=time.monotonic):
        self._protocol, self._transport, self._cut = protocol, transport, cut
        self._clock = clock
        self._since, self._read = clock(), 0

    def data_received(self, data):
        now = self._clock()
        if now - self._since > FLOOD_SECONDS:
            self._since, self._read = now, 0
        self._read += len(data) + 100
        if self._read > FLOOD_BYTES:
            if not self._transport.is_closing():
                self._cut()
                self._transport.abort()
            return
        self._protocol.data_received(data)

    def eof_received(self):
        return self._protocol.eof_received()

    def pause_writing(self):
        self._protocol.pause_writing()

    def resume_writing(self):
        self._protocol.resume_writing()

    def connection_lost(self, error):
        self._protocol.connection_lost(error)

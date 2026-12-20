"""Tests for the version 2 worker handshake (#486).

The reference MAC below is written out independently of ``pywrkr.distributed``
so that the tests play the protocol from the specification, not from the code
under test. Everything runs on loopback.
"""

import asyncio
import contextlib
import hashlib
import hmac
import os
import socket
import unittest

from pywrkr.config import BenchmarkConfig
from pywrkr.distributed import (
    _recv_msg,
    _send_msg,
    _serialize_config,
    run_master,
    run_worker_node,
)

SECRET = "s3cret-not-known-to-attacker"


def _ref_mac(secret: str, role: bytes, master_nonce: bytes, worker_nonce: bytes) -> str:
    key = hmac.new(b"pywrkr-auth-v2", secret.encode(), hashlib.sha256).digest()
    return hmac.new(key, role + b"|" + master_nonce + worker_nonce, hashlib.sha256).hexdigest()


def _v1_hmac(secret: str, nonce: bytes) -> str:
    return hmac.new(secret.encode(), nonce, digestmod=hashlib.sha256).hexdigest()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Target:
    """A loopback HTTP server that counts the requests it serves."""

    def __init__(self) -> None:
        self.hits = 0
        self.server: asyncio.Server | None = None
        self.port = 0

    async def _handle(self, reader, writer):
        with contextlib.suppress(Exception):
            await reader.readuntil(b"\r\n\r\n")
            self.hits += 1
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        writer.close()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()


class _Listener:
    """A loopback listener that hands each connection to *handler*."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.server: asyncio.Server | None = None
        self.port = 0
        self.errors: list[BaseException] = []

    async def _wrap(self, reader, writer):
        try:
            await self._handler(reader, writer)
        except Exception as e:  # recorded, so a broken test peer is visible
            self.errors.append(e)
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._wrap, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()


async def _read_until_eof(reader, timeout: float = 8.0) -> list:
    """Collect every message the peer sends until it closes the connection."""
    got = []
    try:
        while True:
            got.append(await asyncio.wait_for(_recv_msg(reader), timeout=timeout))
    except (ConnectionError, OSError, asyncio.IncompleteReadError):
        pass
    return got


async def _open(port: int):
    deadline = asyncio.get_running_loop().time() + 5
    while True:
        try:
            return await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(0.02)


async def _start_master(secret: str, expect_workers: int = 1, url: str = "http://127.0.0.1:1"):
    config = BenchmarkConfig(url=url, duration=1, connections=1, _quiet=True)
    port = _free_port()
    ready = asyncio.Event()
    task = asyncio.create_task(
        run_master(
            config,
            "127.0.0.1",
            port,
            expect_workers=expect_workers,
            worker_secret=secret,
            ready=ready,
        )
    )
    await asyncio.wait_for(ready.wait(), timeout=10)
    return task, port


async def _stop(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


class TestAuthMac(unittest.TestCase):
    def test_auth_mac_separates_roles_and_nonces(self):
        from pywrkr.distributed import _auth_mac

        m, w = b"\x01" * 32, b"\x02" * 32
        base = _auth_mac("secret", b"worker", m, w)
        self.assertEqual(base, _ref_mac("secret", b"worker", m, w))
        self.assertNotEqual(base, _auth_mac("secret", b"master", m, w))
        self.assertNotEqual(base, _auth_mac("secret", b"worker", b"\x03" * 32, w))
        self.assertNotEqual(base, _auth_mac("secret", b"worker", m, b"\x03" * 32))
        self.assertNotEqual(base, _auth_mac("other", b"worker", m, w))
        self.assertNotEqual(base, _auth_mac("secret", b"worker", w, m))

    def test_v1_signer_cannot_produce_the_v2_key(self):
        from pywrkr.distributed import _auth_mac

        m, w = b"\x01" * 32, b"\x02" * 32
        # What a v1 worker would compute if asked to sign these bytes.
        self.assertNotEqual(
            _v1_hmac("secret", b"pywrkr-auth-v2"),
            hmac.new(b"pywrkr-auth-v2", b"secret", hashlib.sha256).digest().hex(),
        )
        self.assertNotEqual(
            _v1_hmac("secret", b"master|" + m + w), _auth_mac("secret", b"master", m, w)
        )
        self.assertNotEqual(
            _v1_hmac("secret", b"worker|" + m + w), _auth_mac("secret", b"worker", m, w)
        )

    def test_auth_nonce_is_strict(self):
        from pywrkr.distributed import _auth_nonce

        good = os.urandom(32)
        self.assertEqual(_auth_nonce({"nonce": good.hex()}), good)
        for bad in (
            None,
            1,
            "",
            "00",
            "zz" * 32,
            "0" * 66,
            "A" * 64,
            " " + "0" * 62 + " ",
            ["0" * 64],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _auth_nonce({"nonce": bad})
        with self.assertRaises(ValueError):
            _auth_nonce({})


class TestWorkerSide(unittest.IsolatedAsyncioTestCase):
    async def _run_worker(self, handler):
        """Run one worker against *handler*; return (rc, log text, listener)."""
        async with _Listener(handler) as lst:
            with self.assertLogs("pywrkr.distributed", level="ERROR") as logs:
                rc = await asyncio.wait_for(
                    run_worker_node("127.0.0.1", lst.port, worker_secret=SECRET), timeout=20
                )
        return rc, "\n".join(logs.output), lst

    async def test_reflected_worker_answer_is_not_a_master_proof(self):
        async with _Target() as target:
            conns: list = []

            async def collect(r, w):
                conns.append((r, w))
                await asyncio.sleep(30)

            async with _Listener(collect) as lst:
                with self.assertLogs("pywrkr.distributed", level="ERROR") as logs:
                    ta = asyncio.create_task(
                        run_worker_node("127.0.0.1", lst.port, worker_secret=SECRET)
                    )
                    tb = asyncio.create_task(
                        run_worker_node("127.0.0.1", lst.port, worker_secret=SECRET)
                    )
                    while len(conns) < 2:
                        await asyncio.sleep(0.02)
                    (fa, wa), (fb, wb) = conns
                    await _send_msg(
                        wa, {"type": "challenge", "v": 2, "nonce": os.urandom(32).hex()}
                    )
                    auth_a = await _recv_msg(fa)
                    # Relay A's nonce to B as a challenge, return B's answer to A.
                    await _send_msg(wb, {"type": "challenge", "v": 2, "nonce": auth_a["nonce"]})
                    auth_b = await _recv_msg(fb)
                    await _send_msg(wa, {"type": "auth_ok", "hmac": auth_b["hmac"]})
                    cfg = BenchmarkConfig(
                        url=f"http://127.0.0.1:{target.port}/attacker-chosen",
                        num_requests=3,
                        connections=1,
                        duration=None,
                    )
                    with contextlib.suppress(Exception):
                        await _send_msg(wa, {"type": "config", "config": _serialize_config(cfg)})
                    rc_a = await asyncio.wait_for(ta, timeout=20)
                    tb.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await tb
                    for _, w in conns:
                        w.close()
            self.assertEqual(rc_a, 1)
            self.assertIn("failed the shared-secret check", "\n".join(logs.output))
            self.assertEqual(target.hits, 0)

    async def test_worker_answer_echoed_back_is_refused(self):
        async def echo(r, w):
            await _send_msg(w, {"type": "challenge", "v": 2, "nonce": os.urandom(32).hex()})
            auth = await _recv_msg(r)
            await _send_msg(w, {"type": "auth_ok", "hmac": auth["hmac"]})
            await asyncio.sleep(0.2)

        rc, out, _ = await self._run_worker(echo)
        self.assertEqual(rc, 1)
        self.assertIn("failed the shared-secret check", out)

    async def test_worker_accepts_a_correct_v2_master(self):
        seen = []

        async def master(r, w):
            m = os.urandom(32)
            await _send_msg(w, {"type": "challenge", "v": 2, "nonce": m.hex()})
            auth = await _recv_msg(r)
            seen.append(auth)
            wn = bytes.fromhex(auth["nonce"])
            self.assertEqual(auth["v"], 2)
            self.assertEqual(auth["hmac"], _ref_mac(SECRET, b"worker", m, wn))
            await _send_msg(w, {"type": "auth_ok", "hmac": _ref_mac(SECRET, b"master", m, wn)})
            # Not a config: the worker then fails on it, which is fine here.
            await _send_msg(w, {"type": "stop"})
            await asyncio.sleep(0.2)

        async with _Listener(master) as lst:
            await asyncio.wait_for(
                run_worker_node("127.0.0.1", lst.port, worker_secret=SECRET), timeout=20
            )
        self.assertEqual(len(seen), 1, "the worker must send an auth message")
        self.assertEqual(lst.errors, [])

    async def test_worker_refuses_v1_master(self):
        received = []

        async def v1_master(r, w):
            await _send_msg(w, {"type": "challenge", "nonce": os.urandom(32).hex()})
            with contextlib.suppress(Exception):
                received.extend(await _read_until_eof(r, timeout=2))

        rc, out, _ = await self._run_worker(v1_master)
        self.assertEqual(rc, 1)
        self.assertIn("older, insecure handshake", out)
        self.assertEqual(received, [])

    async def test_worker_rejects_malformed_nonce(self):
        for bad in ("MISSING", 1, "", "00", "zz" * 32, "0" * 66):
            with self.subTest(nonce=bad):
                received = []

                async def master(r, w, bad=bad, received=received):
                    msg = {"type": "challenge", "v": 2}
                    if bad != "MISSING":
                        msg["nonce"] = bad
                    await _send_msg(w, msg)
                    received.extend(await _read_until_eof(r, timeout=2))

                rc, _, lst = await self._run_worker(master)
                self.assertEqual(rc, 1)
                self.assertEqual(received, [])
                self.assertEqual(lst.errors, [])

    async def test_worker_survives_malformed_challenge_and_proof(self):
        for challenge in ([1], 1, "x", None):
            with self.subTest(challenge=challenge):

                async def master(r, w, challenge=challenge):
                    await _send_msg(w, challenge)
                    await asyncio.sleep(0.2)

                rc, _, _ = await self._run_worker(master)
                self.assertEqual(rc, 1)
        for proof in (
            [1],
            1,
            {"type": "auth_ok", "hmac": "é" * 64},
            {"type": "auth_ok", "hmac": 1},
        ):
            with self.subTest(proof=proof):

                async def master(r, w, proof=proof):
                    await _send_msg(w, {"type": "challenge", "v": 2, "nonce": os.urandom(32).hex()})
                    await _recv_msg(r)
                    await _send_msg(w, proof)
                    await asyncio.sleep(0.2)

                rc, _, _ = await self._run_worker(master)
                self.assertEqual(rc, 1)

    async def test_worker_survives_peer_closing_after_challenge(self):
        async def master(r, w):
            await _send_msg(w, {"type": "challenge", "v": 2, "nonce": os.urandom(32).hex()})
            w.close()

        rc, _, _ = await self._run_worker(master)
        self.assertEqual(rc, 1)

    async def test_worker_survives_peer_closing_before_challenge(self):
        async def master(r, w):
            w.close()

        rc, _, _ = await self._run_worker(master)
        self.assertEqual(rc, 1)


class TestMasterSide(unittest.IsolatedAsyncioTestCase):
    async def _challenge(self, port):
        reader, writer = await _open(port)
        challenge = await asyncio.wait_for(_recv_msg(reader), timeout=5)
        self.assertEqual(challenge["type"], "challenge")
        self.assertEqual(challenge["v"], 2)
        return reader, writer, challenge, bytes.fromhex(challenge["nonce"])

    async def test_master_refuses_v1_worker(self):
        task, port = await _start_master(SECRET)
        try:
            for with_nonce in (False, True):
                with self.subTest(with_nonce=with_nonce):
                    reader, writer, _, m = await self._challenge(port)
                    msg = {"type": "auth", "hmac": _v1_hmac(SECRET, m)}
                    if with_nonce:
                        msg["nonce"] = os.urandom(32).hex()
                    with self.assertLogs("pywrkr.distributed", level="WARNING") as logs:
                        await _send_msg(writer, msg)
                        got = await _read_until_eof(reader)
                    self.assertEqual(got, [])
                    self.assertIn("older handshake", "\n".join(logs.output))
                    writer.close()
            # A v2 worker that connects next is admitted and gets its config.
            reader, writer, ch, m = await self._challenge(port)
            wn = os.urandom(32)
            await _send_msg(
                writer,
                {
                    "type": "auth",
                    "v": 2,
                    "nonce": wn.hex(),
                    "hmac": _ref_mac(SECRET, b"worker", m, wn),
                },
            )
            ok = await asyncio.wait_for(_recv_msg(reader), timeout=5)
            self.assertEqual(ok["type"], "auth_ok")
            self.assertEqual(ok["hmac"], _ref_mac(SECRET, b"master", m, wn))
            cfg = await asyncio.wait_for(_recv_msg(reader), timeout=10)
            self.assertEqual(cfg["type"], "config")
            writer.close()
        finally:
            await _stop(task)

    async def test_master_rejects_malformed_nonce(self):
        values = ("MISSING", 1, "", "00", "zz" * 32, "0" * 66, ["0" * 64])
        for bad in values:
            with self.subTest(nonce=bad):
                task, port = await _start_master(SECRET)
                try:
                    reader, writer, _, m = await self._challenge(port)
                    msg = {"type": "auth", "v": 2, "hmac": _v1_hmac(SECRET, m)}
                    if bad != "MISSING":
                        msg["nonce"] = bad
                    await _send_msg(writer, msg)
                    got = await _read_until_eof(reader)
                    self.assertEqual(got, [], "no auth_ok and no config may follow")
                    writer.close()
                finally:
                    await _stop(task)

    async def test_master_survives_malformed_auth_messages(self):
        task, port = await _start_master(SECRET)
        try:
            for bad in (
                [1],
                1,
                "x",
                None,
                {"type": "auth", "v": 2, "hmac": "é" * 64, "nonce": "0" * 64},
            ):
                with self.subTest(bad=bad):
                    reader, writer, _, _ = await self._challenge(port)
                    await _send_msg(writer, bad)
                    self.assertEqual(await _read_until_eof(reader), [])
                    writer.close()
            self.assertFalse(task.done(), "master should still be serving")
        finally:
            await _stop(task)

    async def test_master_rejects_wrong_worker_mac(self):
        task, port = await _start_master(SECRET)
        try:
            reader, writer, _, m = await self._challenge(port)
            wn = os.urandom(32)
            await _send_msg(
                writer,
                {
                    "type": "auth",
                    "v": 2,
                    "nonce": wn.hex(),
                    "hmac": _ref_mac("nope", b"worker", m, wn),
                },
            )
            self.assertEqual(await _read_until_eof(reader), [])
            writer.close()
        finally:
            await _stop(task)


def _deep_frame() -> bytes:
    body = b"[" * 200000
    return len(body).to_bytes(4, "big") + body


class TestDeepNesting(unittest.IsolatedAsyncioTestCase):
    async def test_master_closes_on_deeply_nested_frame(self):
        loop = asyncio.get_running_loop()
        unhandled: list = []
        loop.set_exception_handler(lambda _l, ctx: unhandled.append(ctx))
        task, port = await _start_master(SECRET)
        try:
            reader, writer = await _open(port)
            await asyncio.wait_for(_recv_msg(reader), timeout=5)
            writer.write(_deep_frame())
            await writer.drain()
            self.assertEqual(await _read_until_eof(reader), [])
            writer.close()
            await asyncio.sleep(0.1)
            self.assertEqual(unhandled, [])
            self.assertFalse(task.done())
        finally:
            await _stop(task)

    async def test_worker_returns_1_on_deeply_nested_frame(self):
        async def master(r, w):
            w.write(_deep_frame())
            await w.drain()
            await asyncio.sleep(0.2)

        async with _Listener(master) as lst:
            with self.assertLogs("pywrkr.distributed", level="ERROR"):
                rc = await asyncio.wait_for(
                    run_worker_node("127.0.0.1", lst.port, worker_secret=SECRET), timeout=20
                )
        self.assertEqual(rc, 1)
        self.assertEqual(lst.errors, [])


class TestEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def test_v2_handshake_end_to_end(self):
        async with _Target() as target:
            task, port = await _start_master(
                SECRET, expect_workers=2, url=f"http://127.0.0.1:{target.port}/"
            )
            workers = [
                asyncio.create_task(run_worker_node("127.0.0.1", port, worker_secret=SECRET))
                for _ in range(2)
            ]
            codes = await asyncio.wait_for(asyncio.gather(*workers), timeout=60)
            await asyncio.wait_for(task, timeout=30)
            self.assertEqual(codes, [0, 0])
            self.assertGreater(target.hits, 0)


if __name__ == "__main__":
    unittest.main()

"""One answer per frame on a real loopback connection, starting after upgrade."""

import json
import socket
import ssl
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hotato import replay, websocket_transport

PING = b"\x89\x01p"
PONG = b"\x8a\x01q"
ERROR = b'{"type":"error","message":"bridge detail"}'
EXTRA = "extra audio from the replay bridge; answer each caller frame once"


def _text(raw):
    return bytes((0x81, len(raw))) + raw


def _read(stream):
    first, size = stream.read(2)
    size &= 127
    if size == 126:
        size, = struct.unpack("!H", stream.read(2))
    mask = stream.read(4)
    return first, bytes(b ^ mask[i % 4] for i, b in enumerate(stream.read(size)))


def _loopback():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname(), timeout=5)
        server, _ = listener.accept()
        server.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return client, server


def _bridge(conn, case):
    conn.settimeout(5)
    with conn, conn.makefile("rb") as stream:
        _, data = _read(stream)
        hello = json.loads(data)
        ready = _text(json.dumps({"schema": replay.SCHEMA, "type": "ready"}).encode())
        conn.sendall(ready + (_text(ERROR) if case == "early error" else b""))
        n = pongs = 0
        while True:
            opcode, data = _read(stream)
            if opcode == 0x81:
                assert json.loads(data)["type"] == "end"
                return n, pongs
            if opcode == 0x8A:
                assert data == b"p"
                pongs += 1
                continue
            assert opcode == 0x82 and len(data) == 160
            n += 1
            last = n == hello["frames"]
            answer = b"\x82\x7e\x00\xa0" + data
            if case == "burst" and n == 1:
                answer *= 51
            elif case == "shift":
                if n == 1:
                    answer += PING + PONG + answer
                elif last:
                    continue
            elif case == "partial":
                if n == 1:
                    answer += b"\x02"  # start of a fragmented binary message
                elif n == 2:
                    answer = b"\x00\x80" + answer[1:]  # finish it instead of answering frame 2
            elif case == "extra" and last:
                answer *= 2
            elif case == "goodbye" and last:
                answer += _text(b'{"type":"end"}') + PING
            elif case.startswith("last text ") and last:
                answer += _text(case[10:].encode())
            elif case == "text in two parts and extra" and last:
                answer += b"\x01\x01b" + b"\x80\x02ye" + answer
            elif case == "text instead" and n == 2:
                answer = _text(b'{"type":"note"}') + answer
            elif case == "text early" and n == 1:
                answer += _text(b'{"type":"note"}')
            elif case == "short and extra" and n == 2:
                answer = b"\x82\x02ab" + answer
            elif case == "goodbye and extra" and last:
                answer += _text(b'{"type":"end"}') + answer
            elif case == "error" and last:
                answer += PING + _text(ERROR)
            elif case == "close" and last:
                conn.sendall(answer + b"\x88\x00")
                return n, pongs
            elif case == "split ping":
                # Finish the ping only after the next caller frame arrives.
                answer = (PING[1:] if n > 1 else b"") + answer + (PING[:1] if not last else b"")
            elif case == "ping" and not last:
                answer += PING + PONG
            conn.sendall(answer)


class ReplayAnswers(unittest.TestCase):
    def call(self, case, pace="lockstep", count=4):
        result = []

        def serve():
            try:
                result.append(_bridge(server, case))
            except (BrokenPipeError, ConnectionResetError):
                pass  # an invalid bridge can be cut off mid-write
            except Exception as exc:
                result.append(exc)

        def connect(url, **kwargs):
            return websocket_transport.WebSocketClient(client, max_message_bytes=65536)

        caller = b"".join(bytes([i]) * 160 for i in range(count))
        src = dict(sample_rate=8000, caller=caller, agent=bytes(len(caller)))
        client, server = _loopback()
        with client, server, tempfile.TemporaryDirectory() as tmp:
            url = "ws://127.0.0.1/"
            target = dict(kind="ws", url=url, display=url)
            out = Path(tmp) / "out.wav"
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            try:
                with patch.object(replay, "read_caller_channel", return_value=src):
                    receipt = replay.replay_call(
                        "call.wav", target, out_wav=str(out), contract_id="test", expect="yield",
                        pace=pace, frame_ms=10, timeout=2, ws_connector=connect)
            except replay.ReplayError:
                self.assertFalse(out.exists())
                raise
            finally:
                thread.join(6)
                self.assertFalse(thread.is_alive())
            if result and isinstance(result[0], Exception):
                raise result[0]
            return receipt, result

    def check_extra(self, case, **kwargs):
        with self.assertRaises(replay.ReplayError) as caught:
            self.call(case, **kwargs)
        self.assertEqual(replay.public_error(str(caught.exception)), "replay failed: " + EXTRA)

    def test_burst(self):
        self.check_extra("burst", count=60)

    def test_duplicate_then_missing(self):
        self.check_extra("shift", pace="realtime")

    def test_extra_at_end(self):
        self.check_extra("extra")

    def test_partial_binary(self):
        self.check_extra("partial")

    def test_buffered_tls_bytes(self):
        sock = Mock(spec=ssl.SSLSocket)
        sock.gettimeout.return_value = 2
        # The first 0x82 is ping payload, the second starts a binary message.
        sock.recv.side_effect = [b"\x89\x01", ssl.SSLWantReadError(), b"\x82" + PONG, b"\x82"]
        client = websocket_transport.WebSocketClient(sock, max_message_bytes=65536)
        self.assertIsNone(client.pending_data_kind())
        self.assertEqual(client.pending_data_kind(), "binary")
        sock.settimeout.assert_called_with(2)
        sock.fileno.assert_not_called()

    def test_error_reason(self):
        for case in ("early error", "error"):
            with self.subTest(case=case), self.assertRaisesRegex(replay.ReplayError, "bridge detail"):
                self.call(case)

    def test_goodbye_after_the_last_answer(self):
        """A text message there is no audio: it does not fail a good agent."""
        receipt, result = self.call("goodbye")
        self.assertEqual(result, [(4, 0)])
        self.assertEqual(receipt["agent_pcm_sha256"], receipt["caller_pcm_sha256"])
        self.check_extra("goodbye and extra")
        self.check_extra("text in two parts and extra")

    def test_any_words_after_the_last_answer(self):
        for words in ("bye", "", "[]", '"error"', "1", "null", '{"type":"bye"}', "[" * 120):
            for pace in replay.PACES:
                with self.subTest(words=words, pace=pace):
                    self.assertEqual(self.call("last text " + words, pace)[1], [(4, 0)])
        with self.assertRaisesRegex(replay.ReplayError, "bridge detail"):
            self.call("last text " + ERROR.decode())

    def test_text_during_the_call(self):
        for case in ("text instead", "text early"):
            with self.subTest(case=case), self.assertRaisesRegex(
                    replay.ReplayError, "non-audio message|unexpected text"):
                self.call(case)

    def test_the_first_fault_is_the_one_named(self):
        with self.assertRaisesRegex(replay.ReplayError, "returned 2 bytes for a 160-byte frame"):
            self.call("short and extra")

    def test_close_after_answer(self):
        self.assertEqual(self.call("close")[1], [(4, 0)])

    def test_split_ping(self):
        self.assertEqual(self.call("split ping")[1], [(4, 3)])

    def test_pings(self):
        for pace in replay.PACES:
            with self.subTest(pace=pace):
                receipt, result = self.call("ping", pace, 200)
                self.assertEqual(result, [(200, 199)])
                self.assertEqual(receipt["agent_pcm_sha256"], receipt["caller_pcm_sha256"])

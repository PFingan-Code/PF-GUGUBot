"""Offline checks for official QQ gateway transitions and HTTP delivery."""

import json
import threading
import unittest
from unittest import mock

from gugubot.connector.open_qq_bot import OpenQQBotConnector, gateway
from gugubot.utils.types import ProcessedInfo


class TestOfficialGateway(unittest.TestCase):
    def setUp(self):
        self.gateway = gateway.Gateway(lambda: "ws://localhost", lambda: "test", mock.Mock())

    def test_handshake_timeouts_close_socket_and_retry(self):
        g = self.gateway
        sockets = []

        def make_app(url, **callbacks):
            ws = mock.Mock(keep_running=True)
            sockets.append(ws)
            closed = threading.Event()
            ws.close.side_effect = closed.set

            def run(**kwargs):
                if len(sockets) == 1:
                    g._hello.wait = mock.Mock(return_value=False)
                else:
                    g._hello.set()
                    g._ready.wait = mock.Mock(return_value=False)
                callbacks["on_open"](ws)
                self.assertTrue(closed.wait(2))

            ws.run_forever.side_effect = run
            return ws

        with mock.patch.object(gateway.websocket, "WebSocketApp", side_effect=make_app), \
                mock.patch.object(g._stop_event, "wait", side_effect=[False, True]):
            g.run()
        self.assertEqual(len(sockets), 2)
        for ws in sockets:
            ws.run_forever.assert_called_once_with(reconnect=0)
            ws.close.assert_called_once()

    def test_online_requires_current_ready_session(self):
        g = self.gateway
        g._thread = threading.current_thread()
        g.ws = mock.Mock(keep_running=True)
        self.assertFalse(g.connected)
        g._on_message(g.ws, json.dumps({"op": 0, "t": "RESUMED"}))
        self.assertTrue(g.connected)
        g._on_close(g.ws, 1001, "offline")
        self.assertFalse(g.connected)

    def test_previous_session_cannot_consume_ack_or_resume_after_stop(self):
        g = self.gateway
        old = mock.Mock(keep_running=True)
        g.ws = mock.Mock(keep_running=True)
        g._hello.set()
        g._ready.set()
        g._ack.set()
        cancelled = threading.Event()
        cancelled.set()
        g._heartbeat_loop(old, cancelled)
        old.send.assert_not_called()
        self.assertTrue(g._ack.is_set())
        g._ack.clear()
        g._on_message(old, '{"op": 11}')
        self.assertFalse(g._ack.is_set())
        g.stop()
        g._on_open(g.ws)
        self.assertFalse(g.ws.keep_running)


class TestOfficialDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cfg = mock.Mock()
        values = {"app_id": "app", "app_secret": "test"}
        cfg.get_keys.side_effect = lambda keys, default: values.get(keys[-1], default)
        self.conn = OpenQQBotConnector(mock.Mock(), cfg)
        self.conn.logger = mock.Mock()
        self.conn.api = mock.Mock()
        self.info = ProcessedInfo(
            processed_message=[{"type": "text", "data": {"text": "hello"}}],
            target={"A" * 32: "group", "B" * 32: "group"},
        )

    async def test_missing_credentials_skip_api(self):
        self.conn.app_secret = ""
        self.assertIs(await self.conn.send_message(self.info), False)
        self.conn.api.send_group_text.assert_not_called()
        self.conn._schedule_debug_reply("A" * 32, "reply", "id", True)
        self.conn.server.schedule_task.assert_not_called()

    async def test_one_failed_target_does_not_prevent_other_deliveries(self):
        send = self.conn.api.send_group_text
        send.side_effect = [RuntimeError("offline"), {"id": "ok"}]
        self.assertIs(await self.conn.send_message(self.info), False)
        self.assertEqual(send.call_count, 2)

    async def test_no_quota_is_reported_as_failure(self):
        self.conn.quota.allow_many = mock.Mock(return_value=False)
        self.assertIs(await self.conn.send_message(self.info), False)
        self.conn.api.send_group_text.assert_not_called()

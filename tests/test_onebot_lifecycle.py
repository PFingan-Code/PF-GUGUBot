"""OneBot connection and API response regressions, without a live gateway."""

import asyncio
import json
import unittest
from unittest.mock import Mock, patch

from gugubot.config import BasicConfig
from gugubot.connector.basic_connector import ConnectorSendError
from gugubot.connector.qq_connector import QQWebSocketConnector, WebSocketFactory
from gugubot.utils.types import ProcessedInfo


class Config(dict):
    get_keys = BasicConfig.get_keys


class TestOneBotLifecycle(unittest.IsolatedAsyncioTestCase):
    def build(self, **options):
        server = Mock()
        config = Config(connector={"QQ": {"source_name": "OneBot", **options}})
        client = QQWebSocketConnector(server, config)
        client.logger = server.logger
        return client

    async def test_renamed_disabled_connector(self):
        client = self.build(enable=False)
        with patch.object(WebSocketFactory, "create_client") as factory:
            await client.connect()
            factory.assert_not_called()

    async def test_legacy_private_message_toggle_does_not_grant_admin(self):
        client = self.build(permissions={"friend_is_admin": True})
        client.connector_manager = Mock()
        client.connector_manager.system_manager.config = client.config
        event = {
            "post_type": "message", "message_type": "private", "user_id": 123,
            "sender": {"nickname": "test", "user_id": 123}, "raw_message": "hello",
        }
        info = await client.parser.parse(json.dumps(event))
        self.assertFalse(info.is_admin)

    async def test_user_ids_and_group_ids_do_not_overlap(self):
        client = self.build(permissions={
            "admin_ids": [10], "admin_group_ids": [20], "group_ids": [30],
        })
        client.connector_manager = Mock()
        client.connector_manager.system_manager.config = client.config

        async def parse(user, group=None):
            return await client.parser.parse(json.dumps({
                "post_type": "message", "message_type": "group" if group else "private",
                "user_id": user, "group_id": group, "raw_message": "hello",
                "sender": {"nickname": "test", "user_id": user},
            }))

        self.assertIsNone(await parse(20))
        self.assertIsNone(await parse(42, 10))
        self.assertFalse((await parse(20, 30)).is_admin)
        self.assertTrue((await parse(10)).is_admin)
        self.assertTrue((await parse(42, 20)).is_admin)

    async def test_replace_stops_old_client_and_ignores_its_callbacks(self):
        client = self.build()
        old, new = Mock(), Mock()
        with patch.object(WebSocketFactory, "create_client", side_effect=[old, new]):
            await client.connect()
            await client.connect()
        old.disconnect.assert_called_once()
        self.assertIs(client.ws_client, new)
        self.assertEqual(new.connect.call_args.kwargs["ping_interval"], 0)
        client._on_open(old.ws)
        self.assertFalse(old.ws.keep_running)

        def respond(request):
            client._on_close(old.ws, 1000, "")
            client._on_ws_message(old.ws, json.dumps({"echo": request["echo"]}))
            client._on_ws_message(new.ws, json.dumps({"echo": request["echo"], "ok": True}))
            return True

        new.send.side_effect = respond
        self.assertTrue((await client.bot.get_msg(message_id=1))["ok"])

    async def test_ping_is_opt_in(self):
        for interval, timeout, expected in [(20, 5, (20, 5)), (5, 5, (0, 0)), (None, 1, (0, 0))]:
            client = self.build(connection={"ping_interval": interval, "ping_timeout": timeout})
            with patch.object(WebSocketFactory, "create_client") as factory:
                await client.connect()
                options = factory.return_value.connect.call_args.kwargs
                self.assertEqual((options["ping_interval"], options["ping_timeout"]), expected)

    async def test_cross_thread_echo_before_send_returns(self):
        client = self.build()
        client.ws_client = Mock()

        async def send(request):
            response = json.dumps({"echo": request["echo"], "status": "ok"})
            await asyncio.to_thread(client._on_ws_message, client.ws_client.ws, response)

        client.bot.send_message = send
        result = await asyncio.wait_for(client.bot.get_msg(message_id=2), 1)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(client.bot.pending_requests)

    async def test_timeout_cancellation_and_late_echo(self):
        client = self.build(connection={"max_wait_time": 0.01})
        client.ws_client = Mock()
        self.assertIsNone(await client.bot.get_msg(message_id=1))
        self.assertFalse(client.bot.pending_requests)
        request = client.ws_client.send.call_args.args[0]
        await client.on_message(json.dumps({"echo": request["echo"]}))
        self.assertFalse(client.bot.pending_requests)
        task = asyncio.create_task(client.bot.get_msg(message_id=2))
        await asyncio.sleep(0)
        self.assertTrue(client.bot.pending_requests)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(client.bot.pending_requests)

    async def test_close_and_disconnect_release_all_waiters(self):
        for intentional in (True, False):
            client = self.build()
            client.ws_client = Mock()
            requests = asyncio.gather(client.bot.get_msg(), client.bot.can_send_image())
            await asyncio.sleep(0)
            self.assertEqual(len(client.bot.pending_requests), 2)
            if intentional:
                await client.disconnect()
            else:
                await asyncio.to_thread(client._on_close, client.ws_client.ws, 1001, "")
            self.assertEqual(await asyncio.wait_for(requests, 1), [None, None])
            self.assertFalse(client.bot.pending_requests)

    async def test_unsent_query_returns_none_and_broadcast_reports_failure(self):
        client = self.build()
        client.ws_client = Mock()
        client.ws_client.send.return_value = False
        for connected in (True, False):
            client.ws_client.is_connected.return_value = connected
            self.assertIsNone(await asyncio.wait_for(client.bot.get_msg(), 1))
            self.assertFalse(client.bot.pending_requests)
            with self.assertRaises(ConnectorSendError):
                await client.send_message(ProcessedInfo(
                    processed_message=[{"type": "text", "data": {"text": "test"}}],
                    target={"123": "group"},
                ))

    async def test_renamed_qq_reply_has_no_source_prefix(self):
        client = self.build()
        client.ws_client = Mock()
        message = [{"type": "text", "data": {"text": "test"}}]
        await client.send_message(ProcessedInfo(
            processed_message=message, _source="OneBot", sender="A", target={"123": "private"}
        ))
        self.assertEqual(client.ws_client.send.call_args.args[0]["params"]["message"], message)

    async def test_one_failed_target_does_not_skip_the_next(self):
        client = self.build(max_message_length=0)
        client.ws_client = Mock()
        client.ws_client.send.side_effect = [False, True]
        with self.assertRaises(ConnectorSendError):
            await client.send_message(ProcessedInfo(
                processed_message=[{"type": "text", "data": {"text": "hello"}}],
                target={"123": "group", "456": "group"},
            ))
        self.assertEqual(client.ws_client.send.call_count, 2)

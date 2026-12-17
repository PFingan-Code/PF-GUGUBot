"""Registration, routing and Bridge lifecycle regressions."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from gugubot.config import BotConfig
from gugubot.connector import BridgeConnector, ConnectorManager, MCConnector
from gugubot.connector.basic_connector import ConnectorSendError
from gugubot.connector.test_connector import TestConnector as ConsoleConnector
from gugubot.utils.types import ProcessedInfo, Source
from gugubot.ws import WebSocketFactory


class TestConnectorManager(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.server = Mock()
        self.server.tr.return_value = "Bot"
        self.server.get_server_information.return_value.version = "1.21"
        self.config = BotConfig(Path(tmp.name) / "config.yml", default_content={
            "connector": {
                "minecraft": {"source_name": "Lobby", "enable_send": False},
                "minecraft_bridge": {"show_in_game": False},
                "open-qq-bot": {"source_name": "Official"},
            },
        })
        self.manager = ConnectorManager(self.server, self.config)
        self.systems = Mock()
        self.systems.get_system.return_value = None
        self.systems.broadcast_command = AsyncMock()
        self.manager.register_system_manager(self.systems)
        self.bridge = BridgeConnector(self.server, self.config)
        self.bridge.connector_manager = self.manager
        self.bridge.logger = self.server.logger

    async def test_minecraft_flags_and_remote_chat_filter(self):
        mc = MCConnector(self.server, self.config)
        self.assertEqual(mc.source, "Lobby")
        self.assertFalse(mc.enable_send)
        self.assertTrue(mc.enable_receive)
        self.assertFalse(ConsoleConnector(self.server, self.config).enable)
        await self.manager.register_connector(mc)
        self.manager.connectors.append(self.bridge)
        mc.builder = Mock()
        for name in ("Remote", "Official"):
            await mc.send_message(ProcessedInfo([], _source=Source([name, "Bridge"])))
        self.server.say.assert_called_once()
        self.assertEqual(mc.builder.build.call_args.kwargs["group_name"], "Official")

    async def test_exact_names_disabled_targets_and_partial_failure(self):
        sinks = {}
        for name in ("QQ", "QQ2", "QQ[1]", "Disabled"):
            sink = Mock(source=name, enable=name != "Disabled")
            sink.connect = AsyncMock()
            sink.send_message = AsyncMock(return_value=name != "QQ")
            await self.manager.register_connector(sink)
            sinks[name] = sink
        info = ProcessedInfo([])
        failures = await self.manager.broadcast_processed_info(
            info, include=["QQ", "QQ[1]", "Disabled"]
        )
        self.assertEqual(list(failures), ["QQ"])
        self.assertIsInstance(failures["QQ"], ConnectorSendError)
        sinks["QQ[1]"].send_message.assert_awaited_once_with(info)
        sinks["QQ2"].send_message.assert_not_awaited()
        await self.manager.broadcast_processed_info(info, exclude=["QQ", "QQ[1]"])
        sinks["QQ2"].send_message.assert_awaited_once_with(info)
        sinks["QQ"].send_message.assert_awaited_once()
        sinks["Disabled"].send_message.assert_not_awaited()

    async def test_failed_start_rolls_back_and_duplicates_are_rejected(self):
        self.bridge.connect = AsyncMock(side_effect=OSError("busy"))
        self.bridge.disconnect = AsyncMock()
        with self.assertRaises(OSError):
            await self.manager.register_connector(self.bridge)
        self.bridge.disconnect.assert_awaited_once()
        self.assertEqual(self.manager.connectors, [])
        self.bridge.connect.side_effect = None
        await self.manager.register_connector(self.bridge)
        with self.assertRaises(ValueError):
            await self.manager.register_connector(BridgeConnector(self.server, self.config))

    async def test_bridge_dispatch_and_peer_relay(self):
        ws = self.bridge.ws_server = Mock()
        sender = {"id": 1, "address": ("localhost", 1000)}
        peer = {"id": 2}
        ws.get_clients.return_value = [sender, peer]
        data = {"source": ["Remote"], "receiver": "Alex", "is_admin": True,
                "processed_message": [{"type": "text", "data": {"text": "hello"}}]}
        for content, subtype in (("hello", "group"), ("!!qq hello", "group"), ("secret", "private")):
            data["event_sub_type"] = subtype
            data["processed_message"][0]["data"]["text"] = content
            self.bridge._handle_server_message(sender, ws.server, json.dumps(data))
            await self.server.schedule_task.call_args.args[0]
        ws.send_message.assert_called_once()
        destination, envelope = ws.send_message.call_args.args
        self.assertEqual(destination, peer)
        self.assertFalse(envelope["is_admin"])
        self.assertEqual(self.systems.broadcast_command.await_count, 3)
        info = self.systems.broadcast_command.await_args.args[0]
        self.assertEqual(info.receiver, "Alex")
        self.assertEqual(info.source.to_list(), ["Remote", "Bridge"])
        self.assertFalse(info.is_admin)

    def test_bridge_ping_uses_valid_defaults_and_rejects_equal_timeout(self):
        self.assertEqual((self.bridge.ping_interval, self.bridge.ping_timeout), (5, 4))
        self.config["connector"]["minecraft_bridge"]["connection"] = {"ping_timeout": 5}
        bridge = BridgeConnector(self.server, self.config)
        self.assertEqual((bridge.ping_interval, bridge.ping_timeout), (0, 0))

    async def test_bridge_retry_is_unique_cancellable_and_reusable(self):
        self.bridge.is_main_server = False
        first, second = Mock(), Mock()
        with patch.object(WebSocketFactory, "create_bridge_client", side_effect=[first, second]):
            await self.bridge.connect()
            self.assertEqual(first.connect.call_args.kwargs["reconnect"], 0)
            self.bridge._on_client_close(first.ws, 1001, "restart")
            await asyncio.sleep(0)
            timer = self.bridge._retry
            self.assertIsNotNone(timer)
            self.bridge._on_client_close(first.ws, 1001, "restart")
            await asyncio.sleep(0)
            self.assertIs(timer, self.bridge._retry)
            self.bridge._handle_client_message(first.ws, '{"source":["Remote"]}')
            queued = self.server.schedule_task.call_args.args[0]
            await self.bridge.disconnect()
            self.assertTrue(timer.cancelled())
            await self.bridge.connect()
            await queued
            self.bridge._on_client_close(first.ws, 1001, "stale")
            await asyncio.sleep(0)
            self.assertIsNone(self.bridge._retry)
            self.assertIs(self.bridge.ws_client, second)
            await self.bridge.on_message('{"type":"server_shutdown"}')
            self.systems.broadcast_command.assert_not_awaited()
            await self.bridge.on_message({"source": ["Remote"]})
            self.systems.broadcast_command.assert_awaited_once()
            await self.bridge.disconnect()

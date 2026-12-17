"""Connector routing tests using real systems and in-memory message sinks."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from gugubot.config import BotConfig
from gugubot.connector import ConnectorManager
from gugubot.logic.plugins.cross_broadcast import CrossBroadcastSystem
from gugubot.logic.system import BoundSystem, EchoSystem, KeyWordSystem, SystemManager
from gugubot.utils.types import BroadcastInfo, Source


def text(value):
    return [{"type": "text", "data": {"text": value}}]


class TestConnectorPrivacy(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.server = Mock()
        self.server.get_data_folder.return_value = tmp.name
        self.server.tr.return_value = "Bot"
        self.config = BotConfig(Path(tmp.name) / "config.yml", default_content={
            "connector": {
                "QQ": {
                    "source_name": "OneBot",
                    "permissions": {"admin_group_ids": [10], "group_ids": [20]},
                },
                "open-qq-bot": {"source_name": "Official"},
            },
            "system": {"bound": {"enable": True, "whitelist_remove_with_leave": True}},
        })
        self.manager = ConnectorManager(self.server, self.config)
        self.systems = SystemManager(
            self.server, connector_manager=self.manager, config=self.config
        )
        self.manager.register_system_manager(self.systems)
        self.sinks = {}
        for name in ("OneBot", "Official", "Minecraft", "Bridge"):
            sink = SimpleNamespace(
                source=name, enable=True, enable_receive=True, enable_send=True,
                send_message=AsyncMock(),
            )
            self.sinks[name] = sink
            self.manager.connectors.append(sink)
        keywords = KeyWordSystem(self.server, self.config)
        self.systems.register_system(keywords)
        keywords["ping"] = text("pong")
        self.systems.register_system(CrossBroadcastSystem(self.config))
        self.systems.register_system(EchoSystem(config=self.config))

    async def dispatch(self, source, subtype, session, content):
        for sink in self.sinks.values():
            sink.send_message.reset_mock()
        await self.systems.broadcast_command(BroadcastInfo(
            event_type="message", event_sub_type=subtype, source_id=session,
            _source=Source(source), message=text(content), raw={}, sender_id="42",
        ))
        return {
            name: [call.args[0] for call in sink.send_message.await_args_list]
            for name, sink in self.sinks.items() if sink.send_message.await_count
        }

    async def test_private_and_admin_messages_stay_in_original_chat(self):
        for source, subtype, session in (
            ("OneBot", "private", "42"),
            ("OneBot", "group", "10"),
            ("Official", "private", "A" * 32),
        ):
            with self.subTest(source=source, subtype=subtype):
                self.assertEqual(await self.dispatch(source, subtype, session, "hi"), {})
                delivered = await self.dispatch(source, subtype, session, "ping")
                self.assertEqual(list(delivered), [source])
                reply, = delivered[source]
                self.assertEqual(reply.processed_message, text("pong"))
                self.assertEqual(reply.source_id, session)
                self.assertEqual(reply.target, {session if session.isdigit() else source: subtype})

    async def test_normal_group_and_direction_flags(self):
        self.sinks["Bridge"].enable_receive = False
        delivered = await self.dispatch("OneBot", "group", "20", "ping")
        self.assertNotIn("Bridge", delivered)
        self.assertEqual([m.processed_message for m in delivered["Minecraft"]],
                         [text("ping"), text("pong")])
        self.sinks["OneBot"].enable_send = False
        self.assertEqual(await self.dispatch("OneBot", "group", "20", "hi"), {})
        delivered = await self.dispatch("OneBot", "group", "20", "ping")
        self.assertEqual(list(delivered), ["OneBot"])
        self.assertEqual(delivered["OneBot"][0].processed_message, text("pong"))

    async def test_explicit_commands_can_still_forward(self):
        self.sinks["OneBot"].enable_send = False
        delivered = await self.dispatch("OneBot", "private", "42", "#mc hello")
        self.assertEqual(list(delivered), ["Minecraft"])
        self.assertEqual(delivered["Minecraft"][0].processed_message, text("hello"))
        delivered = await self.dispatch("Minecraft", "group", "", "!!qq hello")
        self.assertEqual(set(delivered), {"OneBot", "Official"})

    async def test_disabled_mc_does_not_redirect_command_to_other_chats(self):
        self.sinks["Minecraft"].enable = False
        self.assertEqual(await self.dispatch("OneBot", "group", "20", "#mc hello"), {})

    async def test_renamed_admin_lookup_only_queries_bound_accounts(self):
        bound = BoundSystem(self.server, self.config)
        self.systems.register_system(bound)
        player = bound.player_manager.add_player("Alex", "Alex")
        bot = self.sinks["OneBot"].bot = AsyncMock()
        bot.get_group_member_list.return_value = {"status": "ok", "data": [{"user_id": 42}]}
        self.assertFalse(await bound.player_manager.is_admin("Alex"))
        bot.get_group_member_list.assert_not_awaited()
        player.add_account("OneBot", "42")
        self.assertTrue(await bound.player_manager.is_admin("Alex"))
        bot.get_group_member_list.assert_awaited_once_with(group_id=10)

    async def test_renamed_onebot_quit_requires_complete_membership(self):
        bound = BoundSystem(self.server, self.config)
        self.systems.register_system(bound)
        bound.whitelist = Mock()
        player = bound.player_manager.add_player("Steve", "Steve")
        player.add_account("OneBot", "42")
        bot = self.sinks["OneBot"].bot = AsyncMock()
        notice = BroadcastInfo(
            event_type="notice", event_sub_type="group_decrease", message=[],
            raw={"user_id": 42, "group_id": 20}, _source=Source("OneBot"),
        )
        empty = {"status": "ok", "data": []}
        bot.get_group_member_list.side_effect = [empty, None]
        self.assertFalse(await bound.process_broadcast_info(notice))
        self.assertEqual(player.accounts, {"OneBot": ["42"]})
        bound.whitelist.remove_player.assert_not_called()
        bot.get_group_member_list.side_effect = [empty, empty]
        self.assertTrue(await bound.process_broadcast_info(notice))
        self.assertIsNone(bound.player_manager.get_player("Steve"))
        bound.whitelist.remove_player.assert_called_once_with("Steve")

    async def test_bulk_cleanup_preserves_other_platforms_and_incomplete_queries(self):
        bound = BoundSystem(self.server, self.config)
        self.systems.register_system(bound)
        bound.whitelist = Mock()
        player = bound.player_manager.add_player("Steve", "Steve")
        player.add_account("OneBot", "42")
        player.add_account("Official", "A" * 32)
        bot = self.sinks["OneBot"].bot = AsyncMock()
        command = BroadcastInfo(
            event_type="message", event_sub_type="group", message=[], raw={},
            source_id="10", _source=Source("OneBot"),
        )
        bot.get_group_member_list.return_value = {"status": "failed"}
        await bound._handle_remove_extra_bound(command)
        self.assertEqual(player.accounts["OneBot"], ["42"])
        bot.get_group_member_list.return_value = {"status": "ok", "data": []}
        await bound._handle_remove_extra_bound(command)
        self.assertEqual(player.accounts, {"Official": ["A" * 32]})
        bound.whitelist.remove_player.assert_not_called()

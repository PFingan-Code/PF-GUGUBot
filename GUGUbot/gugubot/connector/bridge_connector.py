"""Bridge connector implementation for cross-server communication between Minecraft servers."""

import asyncio
import json
import time
import traceback
from typing import Any, Dict, Optional

from gugubot.config import BotConfig
from gugubot.connector.basic_connector import BasicConnector, ConnectorSendError
from gugubot.utils.types import BroadcastInfo, ProcessedInfo, Source
from gugubot.ws import WebSocketFactory


class BridgeConnector(BasicConnector):
    """Bridge connector supporting both server and client modes.

    The operating mode is determined by the ``is_main_server`` config flag:

    * ``True`` -- start a WebSocket server and wait for other servers to
      connect.
    * ``False`` -- connect to the main server as a client.
    """

    def __init__(self, server, config: BotConfig):
        super().__init__(
            source="minecraft_bridge", server=server, config=config
        )
        self.source = source_name = config.get_keys(
            ["connector", "minecraft_bridge", "source_name"], "Bridge"
        )

        connector_basic_name = self.server.tr("gugubot.connector.name")
        self.log_prefix = f"[{connector_basic_name}{self.source}]"

        self._connect_count = 0
        self._client_id = f"{source_name}_{int(time.time() * 1000)}"
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._retry: Optional[asyncio.TimerHandle] = None

        self.is_main_server = config.get_keys(
            ["connector", "minecraft_bridge", "is_main_server"], True
        )

        self.reconnect = config.get_keys(
            ["connector", "minecraft_bridge", "connection", "reconnect"], 5
        )
        self.ping_interval, self.ping_timeout = self._websocket_ping(5, 4)
        self.use_ssl = config.get_keys(
            ["connector", "minecraft_bridge", "connection", "use_ssl"], False
        )
        self.verify = config.get_keys(
            ["connector", "minecraft_bridge", "connection", "verify"], True
        )
        self.ca_certs = config.get_keys(
            ["connector", "minecraft_bridge", "connection", "ca_certs"], None
        )
        self.extra_sslopt = config.get_keys(
            ["connector", "minecraft_bridge", "connection", "sslopt"], {}
        )

        self.show_in_game = config.get_keys(
            ["connector", "minecraft_bridge", "show_in_game"], True
        )

        self.ws_server = None
        self.ws_client = None

    async def connect(self) -> None:
        """Establish the bridge connection (server or client, per config)."""
        if not self.enable:
            return
        if self.ws_client or self.ws_server:
            await self.disconnect()
        self._loop = asyncio.get_running_loop()
        if self.is_main_server:
            self._start_server()
        else:
            self._connect_to_server()

    def _start_server(self) -> None:
        """Start the WebSocket bridge server in a daemon thread."""
        self.logger.info(f"{self.log_prefix} 正在启动桥接服务器")

        self.ws_server = WebSocketFactory.create_bridge_server(
            self.config,
            on_message=self._handle_server_message,
            on_client_connect=self._on_client_connect,
            on_client_disconnect=self._on_client_disconnect,
            logger=self.logger,
        )

        self.ws_server.start(daemon=True)

        self.logger.info(f"{self.log_prefix} 桥接服务器就绪 ~")

    def _connect_to_server(self) -> None:
        """Connect to the main bridge server as a client."""
        self._connect_count += 1

        if self._connect_count > 1:
            self.logger.info(
                f"{self.log_prefix} 正在重连桥接服务器 (第 {self._connect_count} 次连接)"
            )
        else:
            self.logger.info(f"{self.log_prefix} 正在连接到桥接服务器")

        self.ws_client = WebSocketFactory.create_bridge_client(
            self.config,
            on_message=self._handle_client_message,
            on_open=self._on_client_open,
            on_error=self._on_client_error,
            on_close=self._on_client_close,
            logger=self.logger,
        )

        self.ws_client.connect(
            # The MCDR loop owns retries, including clean remote closes.
            reconnect=0,
            ping_interval=self.ping_interval,
            ping_timeout=self.ping_timeout,
            use_ssl=self.use_ssl,
            verify=self.verify,
            ca_certs=self.ca_certs,
            extra_sslopt=self.extra_sslopt,
            thread_name=f"[GUGUBot]Bridge_{self._client_id}",
        )

    def _on_client_connect(self, client: Dict, _: Any) -> None:
        """Handle a new client connecting to the bridge server."""
        client_address = client.get("address") if client else "unknown"
        client_count = self.ws_server.get_client_count() if self.ws_server else 0
        self.logger.info(
            f"{self.log_prefix} 新客户端连接: {client_address} (总数: {client_count})"
        )

    def _on_client_disconnect(self, client: Dict, _: Any) -> None:
        """Handle a client disconnecting from the bridge server."""
        client_address = client.get("address") if client else "unknown"
        client_count = self.ws_server.get_client_count() if self.ws_server else 0
        self.logger.info(
            f"{self.log_prefix} 客户端断开: {client_address} (剩余: {client_count})"
        )

    def _is_current(self, ws: Any) -> bool:
        return self.ws_client is not None and self.ws_client.ws is ws

    def _on_client_open(self, ws: Any) -> None:
        if not self._is_current(ws):
            ws.keep_running = False
            return
        self.logger.info(f"{self.log_prefix} 连接成功 ~")

    def _on_client_error(self, ws: Any, error: Exception) -> None:
        if self._is_current(ws):
            self.logger.error(
                f"{self.log_prefix} 连接错误: {type(error).__name__} - {error}"
            )

    def _on_client_close(self, ws, code: int, reason: str) -> None:
        """Only the active socket may request a retry on the MCDR loop."""
        loop = self._loop
        if not self._is_current(ws) or loop is None or loop.is_closed():
            return
        self.logger.info(f"{self.log_prefix} 连接已断开 ({code}, {reason})")
        if self.reconnect > 0:
            loop.call_soon_threadsafe(self._schedule_reconnect, ws)

    def _schedule_reconnect(self, ws: Any) -> None:
        if not self._is_current(ws) or self._retry is not None:
            return
        self.logger.info(f"{self.log_prefix} 将在 {self.reconnect} 秒后重连...")
        self._retry = self._loop.call_later(self.reconnect, self._reconnect, ws)

    def _reconnect(self, ws: Any) -> None:
        self._retry = None
        if not self._is_current(ws):
            return
        try:
            self._connect_to_server()
        except Exception:
            self.logger.exception(f"{self.log_prefix} 重连失败")
            if self.ws_client:
                self._schedule_reconnect(self.ws_client.ws)

    def _handle_server_message(self, client: Dict, server: Any, message: str) -> None:
        """Move dispatch off the WebSocket handler thread."""
        if self.ws_server and self.ws_server.server is server:
            self.server.schedule_task(self._dispatch(message, client, server))

    def _is_qq_broadcast_command(self, message_data: Dict) -> bool:
        """判断桥接消息是否是子服发来的 !!qq 跨平台广播命令。

        Parameters
        ----------
        message_data : Dict
            桥接消息的原始数据。

        Returns
        -------
        bool
            消息第一个文本段是否以配置的 qq_command 前缀开头。
        """
        if not self.config.get_keys(["system", "cross_broadcast", "enable"], True):
            return False

        qq_cmd = self.config.get_keys(
            ["system", "cross_broadcast", "qq_command"], "!!qq"
        )

        for seg in message_data.get("processed_message", []) or []:
            if isinstance(seg, dict) and seg.get("type") == "text":
                text = (seg.get("data") or {}).get("text", "").strip()
                return text.startswith(qq_cmd)

        return False

    def _handle_client_message(self, ws: Any, message: str) -> None:
        if self._is_current(ws):
            self.server.schedule_task(self._dispatch(message, ws=ws))

    async def _dispatch(self, raw: Any, client=None, server=None, ws=None) -> None:
        """Decode a bridge envelope and relay peer traffic on the MCDR loop."""
        if not self.enable or (ws is not None and not self._is_current(ws)):
            return
        if client is not None and (not self.ws_server or self.ws_server.server is not server):
            return
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(data, dict) or data.get("type") == "server_shutdown":
                return
            if client is not None:
                # The main server resolves permissions before local dispatch or relay.
                data["is_admin"] = await self._is_admin(data.get("sender_id"))
                if not self.ws_server or self.ws_server.server is not server:
                    return
                if data.get("event_sub_type") != "private" and not self._is_qq_broadcast_command(data):
                    data["bridge_source"] = client.get("address", ["unknown"])[0]
                    for peer in self.ws_server.get_clients():
                        if peer["id"] != client["id"]:
                            self.ws_server.send_message(peer, data)
            await self._process_bridge_message(data)
        except Exception:
            self.logger.exception(f"{self.log_prefix} 消息处理失败")

    async def _process_bridge_message(self, message_data: Dict) -> None:
        """Reconstruct a ``BroadcastInfo`` from bridge data and dispatch it."""
        try:
            target = message_data.get("target", {}) or {}
            if target and self.source not in target and len(target) == 1:
                return

            source_data = message_data.get("source")
            source = Source.from_any(source_data)
            source.add(self.source)

            processed_info = BroadcastInfo(
                event_type="message",
                event_sub_type=message_data.get("event_sub_type", "group"),
                message=message_data.get("processed_message", []),
                sender=message_data.get("sender", "System"),
                sender_id=message_data.get("sender_id", None),
                receiver=message_data.get("receiver"),
                _source=source,
                source_id=message_data.get("source_id", ""),
                raw=message_data.get("raw", message_data),
                server=self.server,
                logger=self.logger,
                is_admin=(
                    message_data.get("is_admin")
                    if message_data.get("is_admin") is not None
                    else await self._is_admin(message_data.get("sender_id"))
                ),
                target=target,
            )

            await self.connector_manager.system_manager.broadcast_command(processed_info)

        except Exception as e:
            self.logger.error(
                f"{self.log_prefix} 处理桥接消息失败: {e}\n{traceback.format_exc()}"
            )

    async def send_message(self, processed_info: ProcessedInfo) -> None:
        """Serialize and send a message over the bridge."""
        if not self.enable:
            return

        # Serialize Source as a list for WebSocket transport
        source_list = processed_info.source.to_list() if processed_info.source else []

        message_data = {
            "sender": processed_info.sender
            or self.config.get_keys(
                ["connector", "minecraft_bridge", "source_name"], "System"
            ),
            "sender_id": processed_info.sender_id,
            "event_sub_type": processed_info.event_sub_type,
            "receiver": processed_info.receiver,
            "source": source_list,
            "source_id": processed_info.source_id,
            "raw": processed_info.raw,
            "processed_message": processed_info.processed_message,
            "target": processed_info.target,
            "is_admin": (
                await self._is_admin(processed_info.sender_id)
                if self.is_main_server
                else None
            ),
        }

        if self.is_main_server:
            if not self.ws_server or not self.ws_server.is_running():
                raise ConnectorSendError("桥接服务器未运行")
            if self.ws_server.get_client_count() and not self.ws_server.broadcast(message_data):
                raise ConnectorSendError("桥接广播失败")
        elif not self.ws_client or not self.ws_client.send(message_data):
            raise ConnectorSendError("未能发送到桥接主服")

    async def disconnect(self) -> None:
        """Stop this session without changing the configured enable flag."""
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        self._loop = None
        client, self.ws_client = self.ws_client, None
        server, self.ws_server = self.ws_server, None
        if client:
            await asyncio.to_thread(client.disconnect)
        if server and server.is_running():
            await asyncio.to_thread(server.stop)
        self.logger.info(f"{self.log_prefix} 已断开 ~")

    async def on_message(self, raw: Any) -> None:
        """Inject a decoded bridge envelope or JSON message."""
        await self._dispatch(raw)

    async def _is_admin(self, sender_id) -> bool:
        """Return whether *sender_id* is an admin."""
        bound_system = self.connector_manager.system_manager.get_system("bound")

        if not bound_system:
            return False

        player_manager = bound_system.player_manager
        return await player_manager.is_admin(sender_id)

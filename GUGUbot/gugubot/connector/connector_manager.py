"""
Manager for multiple connector instances.
Provides registration, removal, and message broadcasting across connectors.
"""

import asyncio
import logging
import traceback
from typing import Dict, List, Optional

from gugubot.config import BotConfig
from gugubot.connector.basic_connector import BasicConnector, ConnectorSendError
from gugubot.utils.types import ProcessedInfo


class ConnectorManager:
    """Manage multiple connector instances.

    Provides registration, removal, and message broadcasting across
    connectors.

    Attributes
    ----------
    connectors : list[BasicConnector]
        All connector instances currently managed.
    logger : logging.Logger
        Logger instance.
    """

    def __init__(
        self, server, bot_config: BotConfig, logger: Optional[logging.Logger] = None
    ) -> None:
        """Initialize the connector manager.

        Parameters
        ----------
        server : Any
            MCDR server instance.
        bot_config : BotConfig
            Bot configuration object.
        logger : logging.Logger, optional
            Logger instance.  Falls back to ``server.logger`` when omitted.
        """
        self.connectors: List[BasicConnector] = []

        self.server = server
        self.config = bot_config
        self.logger = logger or server.logger

        self.system_manager = None  # gugubot.logic.system.system_manager.SystemManager

    def register_system_manager(self, system_manager) -> None:
        """Register the system manager instance.

        Parameters
        ----------
        system_manager : SystemManager
            The system manager to register.
        """
        self.system_manager = system_manager

    def get_connector(self, source: str) -> Optional[BasicConnector]:
        """Look up a connector by its source identifier.

        Parameters
        ----------
        source : str
            Source identifier of the desired connector.

        Returns
        -------
        BasicConnector or None
            The matching connector, or ``None`` if not found.
        """
        for connector in self.connectors:
            if connector.source == source:
                return connector
        return None

    async def register_connector(self, connector: BasicConnector) -> None:
        """Register and connect a new connector.

        Parameters
        ----------
        connector : BasicConnector
            The connector instance to register.

        Raises
        ------
        ValueError
            If the connector is already registered.
        """
        if self.get_connector(connector.source) is not None:
            raise ValueError(f"连接器 {connector.source} 已经存在")

        connector.connector_manager = self
        connector.logger = self.logger
        connector.config = self.config
        self.connectors.append(connector)
        try:
            await connector.connect()
            self.logger.info(f"已注册连接器: {connector.source}")
        except Exception as e:
            self.connectors.remove(connector)
            try:
                await connector.disconnect()
            except Exception:
                self.logger.exception(f"清理连接器 {connector.source} 失败")
            error_msg = str(e) + "\n" + traceback.format_exc()
            self.logger.error(f"连接到 {connector.source} 失败: {error_msg}")
            raise

    async def remove_connector(self, connector: BasicConnector) -> None:
        """Disconnect and remove a connector.

        The connector is always removed from the internal list, even if
        disconnecting raises an exception.

        Parameters
        ----------
        connector : BasicConnector
            The connector instance to remove.

        Raises
        ------
        ValueError
            If the connector is not registered.
        """
        if connector not in self.connectors:
            raise ValueError(f"连接器 {connector.source} 不存在")

        try:
            await connector.disconnect()
            self.connectors.remove(connector)
            self.logger.info(f"已断开并移除连接器: {connector.source}")
        except Exception as e:
            error_msg = str(e) + "\n" + traceback.format_exc()
            self.logger.error(f"断开 {connector.source} 失败: {error_msg}")
            # Still remove from the list even if disconnect failed
            self.connectors.remove(connector)
            raise

    async def broadcast_processed_info(
        self,
        processed_info: ProcessedInfo,
        include: Optional[List[str]] = None,
        exclude: Optional[List[str]] = None,
    ) -> Dict[str, Exception]:
        """Broadcast a message to all (or a filtered subset of) connectors.

        Parameters
        ----------
        processed_info : ProcessedInfo
            The processed message to broadcast.
        include : list[str] or None, optional
            If given, only send to these exact source names.
        exclude : list[str] or None, optional
            If given, skip these exact source names.

        Returns
        -------
        dict[str, Exception]
            A mapping of connector source to the exception raised during
            sending, for every connector that failed.
        """
        failures: Dict[str, Exception] = {}
        tasks = []
        allowed = set(include) if include is not None else None
        excluded = set(exclude or ())
        to_connectors = [
            c for c in self.connectors
            if c.enable
            and (allowed is None or c.source in allowed)
            and c.source not in excluded
        ]
        self.logger.debug("广播消息到连接器: %s", [c.source for c in to_connectors])

        for connector in to_connectors:
            task = asyncio.create_task(self._safe_send(connector, processed_info))
            tasks.append((connector, task))

        for connector, task in tasks:
            try:
                await task
            except Exception as e:
                failures[connector.source] = e

        return failures

    async def _safe_send(
        self, connector: BasicConnector, processed_info: ProcessedInfo
    ) -> None:
        """Send a message to a single connector, logging errors.

        Parameters
        ----------
        connector : BasicConnector
            Target connector.
        processed_info : ProcessedInfo
            The processed message to send.

        Raises
        ------
        Exception
            Re-raised after logging if the send fails.
        """
        try:
            if await connector.send_message(processed_info) is False:
                raise ConnectorSendError(f"{connector.source} 未能投递全部消息")
        except ConnectorSendError as e:
            self.logger.warning(f"发送消息到 {connector.source} 失败: {e}")
            raise
        except Exception as e:
            error_msg = str(e) + "\n" + traceback.format_exc()
            self.logger.error(f"发送消息到 {connector.source} 失败: {error_msg}")
            raise

    async def disconnect_all(self) -> Dict[str, Exception]:
        """Disconnect and remove every registered connector.

        Returns
        -------
        dict[str, Exception]
            A mapping of connector source to the exception raised during
            disconnection, for every connector that failed.
        """
        failures: Dict[str, Exception] = {}
        tasks = []

        for connector in self.connectors[:]:  # iterate over a copy to avoid mutating the list
            task = asyncio.create_task(self.remove_connector(connector))
            tasks.append((connector, task))

        for connector, task in tasks:
            try:
                await task
            except Exception as e:
                error_msg = str(e) + "\n" + traceback.format_exc()
                self.logger.error(f"[gugubot]断开 {connector.source} 失败: {error_msg}")
                failures[connector.source] = e

        return failures

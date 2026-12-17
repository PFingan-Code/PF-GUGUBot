"""Abstract base connector class."""

from abc import ABC, abstractmethod
from typing import Any, Optional, Type

from gugubot.config import BotConfig
from gugubot.parser.basic_parser import BasicParser
from gugubot.utils.types import ProcessedInfo


class ConnectorSendError(RuntimeError):
    """A connector could not deliver a message to its intended destination."""


class BasicConnector(ABC):
    """Abstract base connector class.

    Attributes
    ----------
    config_key : str
        Stable section name under ``connector``.
    source : str
        Display name used by Source and message routing.
    builder : Any
        Object responsible for building outgoing messages from internal
        message objects into the raw format required by the source.
    server : Any
        Back-reference to the MCDR server instance.
    logger : Any
        Logger instance.  May be overridden by ``ConnectorManager`` during
        registration.
    """

    def __init__(
        self,
        source: str = "",
        parser: Optional[Type[BasicParser]] = None,
        builder: Any = None,
        server: Any = None,
        logger: Any = None,
        config: Optional[BotConfig] = None,
    ) -> None:
        if config is None:
            raise TypeError("A connector requires a BotConfig")
        self.config_key = source
        self.source = source
        self._parser_class: Optional[Type[BasicParser]] = parser
        self._parser_instance: Optional[BasicParser] = None
        self.builder: Any = builder
        self.server: Any = server
        self.connector_manager: Any = (
            None  # Will be set when registered to ConnectorManager
        )
        self.logger: Any = logger
        self.config = config
        self.enable: bool = self.config.get_keys(
            ["connector", self.config_key, "enable"], True
        )
        self.enable_receive: bool = self.config.get_keys(
            ["connector", self.config_key, "enable_receive"], self.enable
        )
        self.enable_send: bool = self.config.get_keys(
            ["connector", self.config_key, "enable_send"], self.enable
        )

    def _websocket_ping(self, interval: int, timeout: int) -> tuple[int, int]:
        """Validate before starting the listener, where a bad pair would kill the thread."""
        section = ["connector", self.config_key, "connection"]
        interval = self.config.get_keys([*section, "ping_interval"], interval)
        timeout = self.config.get_keys([*section, "ping_timeout"], timeout)
        if isinstance(interval, int) and isinstance(timeout, int):
            if interval == timeout == 0 or 0 <= timeout < interval:
                return interval, timeout
        self.server.logger.warning(f"[{self.source}] 心跳间隔或超时配置无效，已禁用心跳")
        return 0, 0

    @property
    def parser(self) -> Optional[BasicParser]:
        """Parser instance.

        This property returns the parser instance created from the parser
        class passed to ``__init__``.  The instance is lazily initialized
        on first access after this connector has been registered to a
        ``ConnectorManager``.
        """
        if (
            self._parser_instance is None
            and self._parser_class is not None
            and self.connector_manager is not None
            and self.connector_manager.system_manager is not None
        ):
            self._parser_instance = self._parser_class(self)
        return self._parser_instance

    @abstractmethod
    async def connect(self) -> None:
        """Establish the low-level connection. Implementations should override
        this method and perform asynchronous connection setup.
        """
        raise NotImplementedError

    @abstractmethod
    async def disconnect(self) -> None:
        """Tear down the low-level connection and release resources."""
        raise NotImplementedError

    @abstractmethod
    async def send_message(self, processed_info: ProcessedInfo) -> Optional[bool]:
        """Send a message through the connector.

        Parameters
        ----------
        processed_info : ProcessedInfo
            The message to be sent.  Implementations should use
            ``self.builder`` to transform the message if needed before
            sending.

        Notes
        -----
        Return False or raise ConnectorSendError on delivery failure.
        Existing connectors may return None on success or when skipped.
        """
        raise NotImplementedError

    @abstractmethod
    async def on_message(self, raw: Any) -> None:
        """Handle a raw incoming message.

        Typical responsibilities:

        * Use ``self.parser`` to convert *raw* into an internal message
          object.
        * Dispatch the parsed message to upper-layer handlers.

        Parameters
        ----------
        raw : Any
            The raw data received from the source.

        Notes
        -----
        Implementations may check ``self.enable`` and return early if
        disabled.
        """
        raise NotImplementedError

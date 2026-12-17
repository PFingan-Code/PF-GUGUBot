"""回声系统模块。

该模块提供了回声功能，可以将一个平台的消息转发到其他平台。
"""

from gugubot.config import BotConfig
from gugubot.logic.system.basic_system import BasicSystem
from gugubot.utils.types import BroadcastInfo


class EchoSystem(BasicSystem):
    """回声系统，负责消息的跨平台转发。

    将从一个平台收到的消息转发到其他已连接的平台。

    Attributes
    ----------
    name : str
        系统名称
    enable : bool
        系统是否启用
    """

    def __init__(self, enable: bool = True, config: BotConfig = None) -> None:
        """初始化回声系统。"""
        super().__init__(name="echo", enable=enable, config=config)

    def initialize(self) -> None:
        return

    async def process_broadcast_info(self, broadcast_info: BroadcastInfo) -> bool:
        """处理传入的消息。

        将收到的消息转发到除了源平台以外的其他平台。

        Parameters
        ----------
        broadcast_info : BroadcastInfo
            接收到的广播信息

        Returns
        -------
        bool
            是否成功处理了消息
        """
        # 先检查是否是开启/关闭命令
        if await self.handle_enable_disable(broadcast_info):
            return True

        if not self.enable:
            return False

        exclude_sources = self.automatic_forward_exclusions(broadcast_info)
        if exclude_sources is None:
            return False

        try:
            processed_info = self.create_processed_info(broadcast_info)
            await self.system_manager.connector_manager.broadcast_processed_info(
                processed_info, exclude=exclude_sources
            )

            return True

        except Exception as e:
            self.logger.error(f"Echo系统处理消息失败: {str(e)}", exc_info=True)
            return False

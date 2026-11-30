from __future__ import annotations

from collections.abc import Iterable

from app.adapters.base import AdapterError, BaseDriver


class AdapterRegistry:
    def __init__(self, drivers: Iterable[BaseDriver] = ()) -> None:
        self._drivers: dict[str, BaseDriver] = {}
        for driver in drivers:
            self.register(driver)

    def register(self, driver: BaseDriver) -> None:
        if driver.protocol in self._drivers:
            raise ValueError(f"驱动重复注册: {driver.protocol}")
        self._drivers[driver.protocol] = driver

    def get(self, protocol: str) -> BaseDriver:
        driver = self._drivers.get(protocol)
        if driver is None:
            raise AdapterError("connection_not_configured", f"未注册的协议: {protocol}")
        return driver

    def protocols(self) -> tuple[str, ...]:
        return tuple(sorted(self._drivers))


def build_default_registry(storage_dir: str) -> AdapterRegistry:
    """内置驱动注册；第三方驱动后续通过 entry_points 追加。"""
    from app.core.config import get_settings

    # 延迟导入：内置驱动模块按计划在后续任务落地，避免导入本模块时产生循环或缺失依赖。
    from app.adapters.file import FileDriver
    from app.adapters.rtsp import RtspDriver
    from app.adapters.simulated import SimulatedDriver

    settings = get_settings()
    return AdapterRegistry([
        RtspDriver(
            ffprobe_binary=settings.ffprobe_binary,
            ffmpeg_binary=settings.ffmpeg_binary,
        ),
        FileDriver(
            storage_dir=storage_dir,
            ffprobe_binary=settings.ffprobe_binary,
            ffmpeg_binary=settings.ffmpeg_binary,
        ),
        SimulatedDriver(),
    ])

"""设备通道：通过 ADB 连接 MuMu 模拟器，执行 shell 命令与截屏。"""
from __future__ import annotations

import subprocess
import time
from typing import Optional, Sequence, Tuple

import cv2
import numpy as np


class DeviceError(RuntimeError):
    """ADB 调用失败或设备不可用。"""


class Device:
    """一个 ADB 设备（一个 MuMu 实例）。"""

    def __init__(
        self,
        adb: str = "adb",
        serial: str = "127.0.0.1:16384",
        screenshot_retry: int = 2,
    ) -> None:
        """记录连接参数，不做任何 IO。

        使用场景：
        - CLI 模式由 `main.build_device` 构造，并按配置决定是否立即连接；
        - 监控界面为每台模拟器各构造一个实例（模拟器可能还未启动）。

        Args:
            adb: adb 可执行文件路径；`"adb"` 表示依赖系统 PATH。
            serial: 设备地址，带端口（如 `127.0.0.1:16384`）时连接前会先 adb connect。
            screenshot_retry: 截图失败重试次数，小于 1 时按 1 处理。

        Returns:
            None。
        """
        self.adb = adb
        self.serial = serial
        self.screenshot_retry = max(1, screenshot_retry)
        self._screen_size: Optional[Tuple[int, int]] = None

    # ---------- ADB 底层 ----------
    def _run(self, args: Sequence[str], timeout: float = 20.0) -> bytes:
        """执行一条 adb 命令并返回标准输出。

        使用场景：`shell` / `connect` / `is_online` / `screencap` 的统一出口，
        也是打包后排查"找不到 adb"问题的唯一错误来源。

        Args:
            args: 传给 adb 的参数（不含 adb 本身），如 ``["devices"]``。
            timeout: 单次命令超时秒数。

        Returns:
            bytes: 命令的标准输出。

        Raises:
            DeviceError: adb 不存在、执行超时或返回码非 0 时。
        """
        cmd = [self.adb] + list(args)
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        except FileNotFoundError:
            raise DeviceError(
                "找不到 adb：请检查 config.yaml 中的 device.adb，"
                "或把 MuMu 自带的 adb.exe 加入 PATH"
            )
        except subprocess.TimeoutExpired:
            raise DeviceError("adb 命令超时: %s" % " ".join(cmd))

        if proc.returncode != 0:
            detail = (
                proc.stderr.decode("utf-8", "ignore").strip()
                or proc.stdout.decode("utf-8", "ignore").strip()
            )
            raise DeviceError(
                "adb 执行失败(%s): %s\n%s" % (proc.returncode, " ".join(cmd), detail)
            )
        return proc.stdout

    def shell(self, command: str, timeout: float = 20.0) -> str:
        """执行一条 shell 命令并返回文本输出。"""
        output = self._run(["-s", self.serial, "shell", command], timeout)
        return output.decode("utf-8", "ignore").strip()

    # ---------- 连接 ----------
    def connect(self, timeout: float = 15.0) -> None:
        """连接并等待设备就绪。带端口的 serial 会先执行 adb connect。"""
        if ":" in self.serial:
            output = self._run(["connect", self.serial], timeout).decode("utf-8", "ignore")
            lowered = output.lower()
            if "failed" in lowered or "cannot" in lowered:
                raise DeviceError(
                    "连接失败: %s\n请确认 MuMu 已启动，并在设置中开启 ADB 调试"
                    % output.strip()
                )

        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.is_online():
                return
            time.sleep(0.5)
        raise DeviceError(
            "设备 %s 未上线：检查 MuMu 是否开机、ADB 调试是否开启" % self.serial
        )

    def is_online(self) -> bool:
        """判断设备当前是否在 `adb devices` 中处于 device 状态。

        使用场景：`connect` 的轮询等待、监控界面刷新在线/离线状态时调用。

        Returns:
            bool: 在线返回 True；adb 不可用或设备未列出时返回 False。
        """
        try:
            output = self._run(["devices"], timeout=8.0).decode("utf-8", "ignore")
        except DeviceError:
            return False

        for line in output.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[0] == self.serial:
                return parts[1] == "device"
        return False

    # ---------- 屏幕 ----------
    @property
    def screen_size(self) -> Tuple[int, int]:
        """模拟器当前分辨率 (宽, 高)，优先取 Override size。"""
        if self._screen_size is None:
            text = self.shell("wm size")
            size = None
            for token in text.replace("\r", " ").replace("\n", " ").split():
                if token[:1].isdigit() and "x" in token:
                    width, height = token.split("x", 1)
                    if width.isdigit() and height.isdigit():
                        size = (int(width), int(height))
            if size is None:
                raise DeviceError("无法解析分辨率: %r" % text)
            self._screen_size = size
        return self._screen_size

    def screencap(self) -> np.ndarray:
        """截取当前画面，返回 BGR 数组。失败会按配置重试。"""
        last_error: Optional[DeviceError] = None
        for _ in range(self.screenshot_retry):
            try:
                raw = self._run(
                    ["-s", self.serial, "exec-out", "screencap", "-p"], timeout=20
                )
                frame = cv2.imdecode(
                    np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR
                )
                if frame is not None:
                    return frame
                last_error = DeviceError("截图解码失败（返回数据不是有效 PNG）")
            except DeviceError as exc:
                last_error = exc
            time.sleep(0.3)
        raise last_error or DeviceError("截图失败")

    # ---------- 输入 ----------
    def tap(self, x: int, y: int) -> None:
        """点击屏幕上的绝对坐标。

        使用场景：`Actions.tap` 在模板匹配得到中心点后调用；监控界面画出的
        橙色落点就是这个坐标。

        Args:
            x: 横坐标像素。
            y: 纵坐标像素。

        Returns:
            None。

        Raises:
            DeviceError: adb 调用失败时由 `shell` 抛出。
        """
        self.shell("input tap %d %d" % (int(x), int(y)), timeout=10)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        """从起点滑动到终点。

        使用场景：`Actions.swipe_ratio` 把屏幕比例换算成像素后调用，用于列表
        翻页、下拉刷新等操作。

        Args:
            x1: 起点横坐标像素。
            y1: 起点纵坐标像素。
            x2: 终点横坐标像素。
            y2: 终点纵坐标像素。
            duration_ms: 滑动耗时（毫秒），太小会被游戏当成一次点击。

        Returns:
            None。

        Raises:
            DeviceError: adb 调用失败时由 `shell` 抛出。
        """
        self.shell(
            "input swipe %d %d %d %d %d"
            % (int(x1), int(y1), int(x2), int(y2), int(duration_ms)),
            timeout=15,
        )

    def back(self) -> None:
        """按一次系统返回键。

        使用场景：`Actions.back` 在关闭弹窗、退出子界面时调用；`Flow.back`
        可以连续调用多次。

        Returns:
            None。

        Raises:
            DeviceError: adb 调用失败时由 `shell` 抛出。
        """
        self.shell("input keyevent 4", timeout=10)

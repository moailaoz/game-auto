"""MuMu 多开管理：查询实例、解析 ADB 端口、启动指定实例。

使用场景：
- 监控界面"添加模拟器"时列出本机 MuMu 实例（序号、名称、ADB 端口、运行状态）；
- 每个模拟器面板的"启动模拟器"按钮通过 MuMuManager 启动对应实例；
- 由 `config.device.adb` 推导 MuMuManager.exe 路径，找不到时界面降级为
  手动填写 ADB 端口，不影响已有功能。

命令行依据（MuMu 12 / 15 通用）：
- `MuMuManager.exe info -v all`：输出 UTF-8 JSON，键为实例序号；
- `MuMuManager.exe control -v <序号> launch`：启动实例；
- 实例 ADB 端口位于 `vms/MuMuPlayer-<版本>-<序号>/configs/vm_config.json`
  的 `vm.nat.port_forward.adb.host_port`。
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

# Windows 下隐藏 MuMuManager 的控制台窗口；非 Windows 平台取 0 表示无特殊标志
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# MuMu 多开默认端口规则：实例 0 为 16384，之后每实例 +32
_DEFAULT_ADB_BASE = 16384
_DEFAULT_ADB_STEP = 32


class MumuError(RuntimeError):
    """MuMuManager 不可用、调用失败或返回内容无法解析。"""


@dataclass(frozen=True)
class MumuInstance:
    """一个 MuMu 实例的只读快照。

    使用场景：添加模拟器的下拉列表中展示；用 `serial` 直接拼出 ADB 地址。

    Attributes:
        index: MuMu 实例序号（多开管理器里的 0、1、2…）。
        name: MuMu 中该实例的名称，可能为空，此时界面会显示默认名。
        process_started: 模拟器进程是否已启动。
        android_started: Android 系统是否已启动完成。
        adb_port: 宿主机映射的 ADB 端口；实例从未启动过时按默认规则估算。
        port_estimated: adb_port 是否来自默认规则估算（配置里还没有端口）。
    """

    index: int
    name: str
    process_started: bool
    android_started: bool
    adb_port: Optional[int]
    port_estimated: bool = False

    @property
    def serial(self) -> Optional[str]:
        """该实例对应的 ADB serial。

        Returns:
            Optional[str]: 形如 `127.0.0.1:16384`；端口未知时为 None。
        """
        if self.adb_port is None:
            return None
        return "127.0.0.1:%d" % self.adb_port

    @property
    def running(self) -> bool:
        """实例是否已经处于运行状态。

        Returns:
            bool: 进程或 Android 任一已启动即为 True。
        """
        return bool(self.process_started or self.android_started)


class MumuManager:
    """MuMuManager.exe 的轻量封装。

    使用场景：
    - `MonitorApp` 启动时调用 `detect` 自动定位管理器；
    - 添加模拟器时调用 `info` 列出现有实例；
    - 面板的"启动模拟器"调用 `launch`；
    - 读配置的 `port_of` 用于把实例序号转换成 ADB serial。

    所有方法都是同步阻塞的（subprocess），调用方若在界面线程使用，
    必须放到后台线程，避免窗口卡死。
    """

    def __init__(self, manager_path: Path, root: Optional[Path] = None) -> None:
        """创建封装对象，不执行任何子进程。

        Args:
            manager_path: `MuMuManager.exe` 的完整路径。
            root: MuMu 安装根目录（含 `vms`、`nx_main`）；None 时按
                `manager_path` 反推为 `parent.parent`。

        Raises:
            None: 路径不存在也在构造时接受，由 `available` 判断。
        """
        self.manager_path = Path(manager_path)
        self.root = Path(root) if root else self.manager_path.parent.parent
        self.vms_dir = self.root / "vms"

    @classmethod
    def detect(cls, adb_path: Optional[str]) -> Optional["MumuManager"]:
        """按 ADB 路径自动定位 MuMuManager。

        使用场景：监控界面启动时调用一次；找到则启用"启动模拟器"能力，
        找不到则完全降级为手动配置，不影响画面监控。

        Args:
            adb_path: `config.device.adb` 的值，例如
                `D:/Program Files/Netease/MuMu/nx_device/15.0/shell/adb.exe`。

        Returns:
            Optional[MumuManager]: 找到可执行文件时返回实例，否则返回 None。
        """
        candidates: List[Path] = []
        if adb_path:
            adb = Path(adb_path)
            # 典型布局：<root>/nx_device/<版本>/shell/adb.exe → <root>/nx_main
            candidates.append(adb.parent.parent.parent.parent / "nx_main" / "MuMuManager.exe")
            candidates.append(adb.parent / "MuMuManager.exe")
        for base in ("C:/Program Files/Netease/MuMu", "D:/Program Files/Netease/MuMu"):
            candidates.append(Path(base) / "nx_main" / "MuMuManager.exe")
        for candidate in candidates:
            if candidate.is_file():
                return cls(candidate)
        return None

    @property
    def available(self) -> bool:
        """管理器文件是否存在且可调用。

        Returns:
            bool: 文件存在时为 True。
        """
        return self.manager_path.is_file()

    def _run(self, args: List[str], timeout: float) -> str:
        """执行一条 MuMuManager 命令并返回标准输出。

        使用场景：`info` / `launch` 的公共底层，统一处理编码、超时与错误码。

        Args:
            args: 传给管理器的参数列表，如 `["info", "-v", "all"]`。
            timeout: 子进程最长运行秒数。

        Returns:
            str: 标准输出（UTF-8 解码、已去除首尾空白）。

        Raises:
            MumuError: 管理器不存在、进程启动失败、超时或返回码非 0 时。
        """
        if not self.available:
            raise MumuError("未找到 MuMuManager: %s" % self.manager_path)
        try:
            proc = subprocess.run(
                [str(self.manager_path)] + args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise MumuError("调用 MuMuManager 失败: %s" % exc) from exc
        stdout = proc.stdout.decode("utf-8", "replace").strip()
        if proc.returncode != 0:
            detail = stdout or proc.stderr.decode("utf-8", "replace").strip()
            raise MumuError(
                "MuMuManager 返回码 %d: %s" % (proc.returncode, detail or "无输出")
            )
        return stdout

    def info(self) -> Dict[int, MumuInstance]:
        """查询本机全部 MuMu 实例。

        使用场景：添加模拟器对话框中列出实例；界面启动时按端口反查实例序号。

        Returns:
            Dict[int, MumuInstance]: 序号到实例快照的映射；没有实例时为空字典。

        Raises:
            MumuError: 管理器不可用、命令失败或输出不是合法 JSON 时。
        """
        raw = self._run(["info", "-v", "all"], timeout=25)
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise MumuError("无法解析 MuMu 实例列表: %s" % exc) from exc
        if not isinstance(data, dict):
            raise MumuError("MuMu 实例列表格式异常")

        instances: Dict[int, MumuInstance] = {}
        for key, item in data.items():
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("index", key))
            except (TypeError, ValueError):
                continue
            name = str(item.get("name") or "").strip() or ("实例 %d" % index)
            configured = self.configured_port(index)
            instances[index] = MumuInstance(
                index=index,
                name=name,
                process_started=bool(item.get("is_process_started")),
                android_started=bool(item.get("is_android_started")),
                adb_port=configured if configured is not None else self._estimate_port(index),
                port_estimated=configured is None,
            )
        return instances

    def instance(self, index: int) -> Optional[MumuInstance]:
        """查询单个实例。

        使用场景：需要确认实例名称或运行状态，而不想处理整张表时使用。

        Args:
            index: MuMu 实例序号。

        Returns:
            Optional[MumuInstance]: 存在时返回快照，否则 None。

        Raises:
            MumuError: 与 `info` 相同。
        """
        return self.info().get(int(index))

    def configured_port(self, index: int) -> Optional[int]:
        """仅从实例配置读取 ADB 端口，不做任何估算。

        使用场景：
        - `info` 判断端口是否已知（未知时用默认规则估算并标记）；
        - 模拟器启动后重新读取真实端口，校正先前的估算值。

        Args:
            index: MuMu 实例序号。

        Returns:
            Optional[int]: 配置文件中记录的端口；实例从未启动过、配置文件
            缺失或字段异常时返回 None。
        """
        for vm_dir in sorted(self.vms_dir.glob("MuMuPlayer-*")):
            if not vm_dir.name.endswith("-%d" % index):
                continue
            config_path = vm_dir / "configs" / "vm_config.json"
            try:
                data = json.loads(config_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            port = self._dig_port(data)
            if port is not None:
                return port
        return None

    def port_of(self, index: int) -> Optional[int]:
        """获取实例 ADB 端口，配置缺失时按 MuMu 默认规则估算。

        使用场景：添加模拟器、首次连接实例时把序号转换成端口；估算值可能
        与实际情况有差异，启动后可用 `configured_port` 校正。

        Args:
            index: MuMu 实例序号。

        Returns:
            Optional[int]: 配置中的端口，或 `16384 + 32 × 序号` 的估算值。
        """
        configured = self.configured_port(index)
        return configured if configured is not None else self._estimate_port(index)

    @staticmethod
    def _estimate_port(index: int) -> int:
        """按 MuMu 默认规则计算端口。

        使用场景：实例尚未创建完成（`vm_config.json` 还没有 `port_forward`
        字段）时，为界面提供一个可用的初始值。

        Args:
            index: MuMu 实例序号，非负整数。

        Returns:
            int: `16384 + 32 × index`；序号为负时按 0 处理。
        """
        return _DEFAULT_ADB_BASE + _DEFAULT_ADB_STEP * max(0, int(index))

    @staticmethod
    def _dig_port(data: object) -> Optional[int]:
        """从 vm_config.json 结构中取出 ADB 端口。

        Args:
            data: 已解析的 JSON 根对象。

        Returns:
            Optional[int]: `vm.nat.port_forward.adb.host_port` 的整数值，
            任一环节缺失或类型不符时返回 None。
        """
        if not isinstance(data, dict):
            return None
        vm = data.get("vm")
        if not isinstance(vm, dict):
            return None
        nat = vm.get("nat")
        if not isinstance(nat, dict):
            return None
        forward = nat.get("port_forward")
        if not isinstance(forward, dict):
            return None
        adb = forward.get("adb")
        if not isinstance(adb, dict):
            return None
        try:
            return int(adb.get("host_port"))
        except (TypeError, ValueError):
            return None

    def launch(self, index: int) -> None:
        """启动指定 MuMu 实例。

        使用场景：模拟器面板的"启动模拟器"按钮；调用方应放到后台线程，
        因为实例冷启动期间命令可能占用较长时间。

        Args:
            index: 要启动的 MuMu 实例序号。

        Returns:
            None。

        Raises:
            MumuError: 管理器不可用、实例序号非法或启动命令执行失败时。
        """
        self._run(["control", "-v", str(int(index)), "launch"], timeout=120)

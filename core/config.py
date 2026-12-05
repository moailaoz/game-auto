"""配置：把 config.yaml 解析成带默认值的对象，避免到处读裸字典。"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def is_frozen() -> bool:
    """当前是否运行在 PyInstaller 打包后的可执行文件里。

    使用场景：需要区分"源码运行"和"双击 exe 运行"时调用；两者决定配置、
    模板、日志与模拟器清单应该读写哪个目录。

    Returns:
        bool: 打包运行时为 True。
    """
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """返回可写根目录。

    使用场景：
    - 打包后读写 `config.yaml`、`emulators.json`、`logs/`、`assets/` 时；
    - 源码运行时它等于项目根目录，因此行为与打包前完全一致。

    Returns:
        Path: 打包运行时为 exe 所在目录，否则为项目根目录。
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return PROJECT_ROOT


def bundle_root() -> Path:
    """返回内置只读资源目录。

    使用场景：exe 旁边没有用户修改过的配置或模板时，回退到打包进 exe 的
    那份资源（PyInstaller 临时解包目录）。

    Returns:
        Path: 打包运行时为 `sys._MEIPASS`，否则为项目根目录。
    """
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return PROJECT_ROOT


def resolve_resource(relative: str) -> Path:
    """解析资源路径，优先使用 exe 旁边的外部文件。

    使用场景：
    - 读取配置、模板目录等既能内置又允许用户覆盖的资源；
    - 用户把新的模板图放进 `dist/assets/templates/...` 后无需重新打包。

    Args:
        relative: 相对路径（如 `assets/templates/tata`）；绝对路径原样返回。

    Returns:
        Path: 外部存在的路径优先，否则返回内置资源路径（两者可能都不存在，
        交给调用方给出友好提示）。
    """
    path = Path(relative)
    if path.is_absolute():
        return path
    external = app_root() / path
    if external.exists():
        return external.resolve()
    return (bundle_root() / path).resolve()


def default_config_path() -> Path:
    """返回默认配置文件路径。

    使用场景：CLI 未指定 `--config` 时使用；打包后优先读 exe 旁边的
    `config.yaml`，让用户可以直接用记事本改端口后重启程序。

    Returns:
        Path: 存在的配置文件路径；都不存在时返回 `app_root()/config.yaml`，
        由调用方报"找不到配置文件"。
    """
    return resolve_resource("config.yaml")


@dataclass
class DeviceConfig:
    adb: str = "adb"
    serial: str = "127.0.0.1:16384"
    connect_on_start: bool = True
    screen: Optional[Tuple[int, int]] = None
    screenshot_retry: int = 2


@dataclass
class VisionConfig:
    template_dir: str = "assets/templates/tata"
    threshold: float = 0.85
    poll_interval: float = 0.6


@dataclass
class ActionConfig:
    jitter: int = 2
    swipe_duration: int = 300
    tap_delay: float = 0.6


@dataclass
class MumuConfig:
    """MuMu 多开管理器配置。

    使用场景：监控界面需要列出/启动模拟器实例时读取；留空则按 adb 路径
    自动探测 MuMuManager.exe，探测失败只影响"启动模拟器"按钮。

    Attributes:
        manager: MuMuManager.exe 的路径；None 表示自动探测。
    """

    manager: Optional[str] = None


@dataclass
class Config:
    device: DeviceConfig
    vision: VisionConfig
    actions: ActionConfig
    log_dir: Path
    mumu: MumuConfig = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        """为可选字段补默认值。

        使用场景：允许调用方省略 `mumu` 参数，构造后总能直接访问
        `config.mumu.manager`。

        Returns:
            None。
        """
        if self.mumu is None:
            self.mumu = MumuConfig()

    @property
    def template_dir(self) -> Path:
        """模板图目录的绝对路径。

        使用场景：`Vision` 加载模板、`doctor`/`templates` 子命令检查模板时使用。

        Returns:
            Path: 打包运行且 exe 旁边存在 `assets/` 时优先用外部目录，
            否则用打包内置的模板目录。
        """
        return resolve_resource(self.vision.template_dir)

    @classmethod
    def load(cls, path: Path) -> "Config":
        """从 YAML 文件加载配置。

        使用场景：所有 CLI 子命令与监控界面启动时调用一次，后续层只依赖
        解析后的对象，不再直接读 YAML。

        Args:
            path: config.yaml 的路径。

        Returns:
            Config: 填充了默认值的配置对象。

        Raises:
            OSError: 文件不存在或不可读时。
            ValueError: YAML 顶层不是字典时。
        """
        path = Path(path)
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("config.yaml 顶层必须是字典: %s" % path)

        device_raw = raw.get("device") or {}
        screen = device_raw.get("screen")
        device = DeviceConfig(
            adb=str(device_raw.get("adb", "adb")),
            serial=str(device_raw.get("serial", "127.0.0.1:16384")),
            connect_on_start=bool(device_raw.get("connect_on_start", True)),
            screen=(int(screen[0]), int(screen[1])) if screen else None,
            screenshot_retry=int(device_raw.get("screenshot_retry", 2)),
        )

        vision_raw = raw.get("vision") or {}
        vision = VisionConfig(
            template_dir=str(vision_raw.get("template_dir", "assets/templates/tata")),
            threshold=float(vision_raw.get("threshold", 0.85)),
            poll_interval=float(vision_raw.get("poll_interval", 0.6)),
        )

        action_raw = raw.get("actions") or {}
        actions = ActionConfig(
            jitter=int(action_raw.get("jitter", 2)),
            swipe_duration=int(action_raw.get("swipe_duration", 300)),
            tap_delay=float(action_raw.get("tap_delay", 0.6)),
        )

        log_dir = Path(raw.get("log_dir", "logs"))
        if not log_dir.is_absolute():
            log_dir = app_root() / log_dir

        mumu_raw = raw.get("mumu") or {}
        manager = mumu_raw.get("manager") if isinstance(mumu_raw, dict) else None
        mumu = MumuConfig(manager=str(manager) if manager else None)

        return cls(
            device=device,
            vision=vision,
            actions=actions,
            log_dir=log_dir,
            mumu=mumu,
        )

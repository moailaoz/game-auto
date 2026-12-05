"""模拟器清单：界面里命名的多开实例，持久化到 emulators.json。

使用场景：
- 监控界面启动时读取清单，为每个模拟器创建一块实时画面；
- 添加/移除/重命名模拟器后写回文件，下次打开窗口自动恢复；
- 清单只保存"名称 + ADB serial + MuMu 实例序号"，模板与动作参数仍沿用
  `config.yaml`，因此多开共用同一套识别模板。

文件格式：:

    {
      "emulators": [
        {"name": "主号", "serial": "127.0.0.1:16384", "mumu_index": 0},
        {"name": "小号", "serial": "127.0.0.1:16416", "mumu_index": 1}
      ]
    }
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config

logger = logging.getLogger("game-auto.emulators")


@dataclass
class EmulatorEntry:
    """一台模拟器在界面中的配置。

    使用场景：作为标签页标题、设备连接地址与"启动模拟器"依据；
    由 `load_entries` 从磁盘读取，或在"添加模拟器"对话框里创建。

    Attributes:
        name: 用户自定义名称，显示在标签页与操作日志前缀里。
        serial: ADB serial，例如 `127.0.0.1:16384`。
        mumu_index: 绑定的 MuMu 实例序号；None 表示不通过界面启动。
    """

    name: str
    serial: str
    mumu_index: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        """转换成可 JSON 序列化的字典。

        使用场景：`save_entries` 写文件时逐条调用。

        Returns:
            Dict[str, Any]: 至少包含 name 与 serial，序号未知时省略。
        """
        data: Dict[str, Any] = {"name": self.name, "serial": self.serial}
        if self.mumu_index is not None:
            data["mumu_index"] = int(self.mumu_index)
        return data

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["EmulatorEntry"]:
        """从字典恢复一条记录。

        Args:
            raw: JSON 中的单条记录，期望是含 name/serial 的字典。

        Returns:
            Optional[EmulatorEntry]: 字段齐全时返回记录；缺失或类型不符返回
            None，由调用方跳过该条。
        """
        if not isinstance(raw, dict):
            return None
        name = str(raw.get("name") or "").strip()
        serial = str(raw.get("serial") or "").strip()
        if not name or not serial:
            return None
        index = raw.get("mumu_index")
        try:
            mumu_index: Optional[int] = int(index) if index is not None else None
        except (TypeError, ValueError):
            mumu_index = None
        return cls(name=name, serial=serial, mumu_index=mumu_index)


def load_entries(path: Path) -> List[EmulatorEntry]:
    """读取模拟器清单文件。

    使用场景：监控界面初始化时调用；文件不存在或损坏时返回空列表，
    由调用方决定是否用 `config.yaml` 里的设备生成默认项。

    Args:
        path: emulators.json 的路径。

    Returns:
        List[EmulatorEntry]: 按文件顺序读取的记录；重复 serial 只保留第一条。

    Raises:
        None: 读取/解析失败只记录警告，不阻断界面启动。
    """
    path = Path(path)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("读取模拟器清单失败 %s: %s", path, exc)
        return []
    records = data.get("emulators") if isinstance(data, dict) else None
    if not isinstance(records, list):
        logger.warning("模拟器清单格式异常，已忽略: %s", path)
        return []

    entries: List[EmulatorEntry] = []
    seen = set()
    for raw in records:
        entry = EmulatorEntry.from_dict(raw)
        if entry is None:
            logger.warning("跳过无效模拟器记录: %r", raw)
            continue
        if entry.serial in seen:
            logger.warning("跳过重复 ADB serial: %s", entry.serial)
            continue
        seen.add(entry.serial)
        entries.append(entry)
    return entries


def save_entries(path: Path, entries: List[EmulatorEntry]) -> bool:
    """把模拟器清单写入磁盘。

    使用场景：添加、移除、重命名模拟器后立即保存，保证下次打开一致。

    Args:
        path: emulators.json 的路径，父目录不存在时自动创建。
        entries: 当前界面中的模拟器列表。

    Returns:
        bool: 写入成功返回 True；IO 失败返回 False 并记录错误日志。

    Raises:
        None: 写文件异常统一转成返回值，界面不必因此中断。
    """
    path = Path(path)
    payload = {"emulators": [entry.to_dict() for entry in entries]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return True
    except OSError as exc:
        logger.error("保存模拟器清单失败 %s: %s", path, exc)
        return False


def seed_entry(config: Config) -> EmulatorEntry:
    """在没有清单文件时生成一条默认记录。

    使用场景：首次运行监控界面时，用 `config.yaml` 里的默认设备作为第一台
    模拟器，避免出现空白窗口。

    Args:
        config: 已加载的配置对象，使用其中的 `device.serial`。

    Returns:
        EmulatorEntry: 名称为"默认设备"、serial 取自配置的记录。
    """
    return EmulatorEntry(name="默认设备", serial=config.device.serial)

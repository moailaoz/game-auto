"""日志：控制台 + 按天文件，并提供失败截图存档。"""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

from . import imageio

LOGGER_NAME = "game-auto"


def setup_logger(log_dir: Path, level: int = logging.INFO) -> logging.Logger:
    """创建控制台 + 按天文件的项目日志器。

    使用场景：
    - 所有 CLI 子命令与监控界面启动时调用一次；
    - 打包成窗口程序时没有标准输出（`sys.stdout` 为 None），此时自动跳过
      控制台处理器，只写文件，避免 logging 在 emit 阶段报错。

    Args:
        log_dir: 日志目录；不存在会自动创建。
        level: 日志级别，默认 INFO。

    Returns:
        logging.Logger: 名为 `game-auto` 的日志器，已清空旧处理器。

    Raises:
        OSError: 日志目录无法创建或文件无法打开时。
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"
    )

    if sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(formatter)
        logger.addHandler(console)

    file_handler = logging.FileHandler(
        log_dir / ("%s.log" % datetime.now().strftime("%Y%m%d")), encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


def save_frame(frame: np.ndarray, log_dir: Path, tag: str) -> Path:
    """保存一帧画面到 `logs/failures`，方便回看失败现场。

    使用场景：`Flow.save_failure` 在"找不到入口/界面不对"时调用；打包后
    日志目录位于 exe 旁边，截图同样落在那里。

    Args:
        frame: BGR 画面数组。
        log_dir: 日志根目录，函数会在其下创建 `failures/`。
        tag: 文件名标签，通常写失败原因。

    Returns:
        Path: 保存后的图片路径。

    Raises:
        OSError: 目录无法创建或文件写入失败时。
    """
    name = "%s_%s.png" % (datetime.now().strftime("%Y%m%d-%H%M%S"), tag)
    return imageio.imwrite(Path(log_dir) / "failures" / name, frame)

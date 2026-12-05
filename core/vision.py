"""模板匹配：在截图中定位 assets/templates 下的按钮、图标、界面特征。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

from . import imageio


class TemplateMissing(FileNotFoundError):
    """模板图不存在或无法读取。"""


@dataclass
class Match:
    """一次匹配结果，center 是模板中心点（可直接点击）。"""

    name: str
    score: float
    center: Tuple[int, int]
    box: Tuple[int, int, int, int]  # x, y, w, h

    @property
    def x(self) -> int:
        """命中目标的横坐标（像素）。

        使用场景：监控界面绘制识别框与点击落点、任务里按坐标微调时使用。

        Returns:
            int: 模板中心点的 x 坐标。
        """
        return self.center[0]

    @property
    def y(self) -> int:
        """命中目标的纵坐标（像素）。

        使用场景：监控界面绘制识别框与点击落点、任务里按坐标微调时使用。

        Returns:
            int: 模板中心点的 y 坐标。
        """
        return self.center[1]


class Vision:
    def __init__(self, template_dir: Path, threshold: float = 0.85) -> None:
        """记录模板目录与默认阈值，不读取任何图片。

        使用场景：`main.build_flow` 在装配流程时构造；模板图在首次匹配时
        才懒加载并缓存，因此换模板后调用 `clear_cache` 即可生效。

        Args:
            template_dir: 模板图目录，PNG 文件名即模板名。
            threshold: 默认匹配阈值 0~1，越大越严格。

        Returns:
            None。
        """
        self.template_dir = Path(template_dir)
        self.threshold = threshold
        self._cache: Dict[str, np.ndarray] = {}

    # ---------- 模板 ----------
    def path_of(self, name: str) -> Path:
        """把模板名解析成 PNG 文件路径（自动补 `.png`）。

        使用场景：`has` / `_template` 读文件前调用；`TemplateMissing` 的报错
        信息也用它拼出缺失路径。

        Args:
            name: 模板名，带或不带 `.png` 后缀。

        Returns:
            Path: 模板目录下的完整路径（不保证文件存在）。
        """
        filename = name if name.lower().endswith(".png") else name + ".png"
        return self.template_dir / filename

    def has(self, name: str) -> bool:
        """判断模板图是否存在于模板目录。

        使用场景：任务里做可选步骤判断（存在才点），以及 `doctor` /
        `templates` 子命令检查模板是否齐全。

        Args:
            name: 模板名。

        Returns:
            bool: 文件存在返回 True。
        """
        return self.path_of(name).exists()

    def _template(self, name: str) -> np.ndarray:
        """读取模板图并缓存到内存。

        使用场景：`find` / `find_all` 每次匹配前调用；同一模板只读一次磁盘，
        适合监控界面每秒多次识别的场景。

        Args:
            name: 模板名。

        Returns:
            np.ndarray: BGR 模板图。

        Raises:
            TemplateMissing: 模板文件不存在或无法解码（非 PNG）时。
        """
        if name not in self._cache:
            path = self.path_of(name)
            if not path.exists():
                raise TemplateMissing(
                    "缺少模板图: %s\n运行 `python main.py capture` 截图后裁剪并放到该目录"
                    % path
                )
            image = imageio.imread(path)
            if image is None:
                raise TemplateMissing("模板图无法读取（需要 PNG）: %s" % path)
            self._cache[name] = image
        return self._cache[name]

    def clear_cache(self) -> None:
        """换过模板图后调用，避免用到旧文件。"""
        self._cache.clear()

    # ---------- 匹配 ----------
    def find(
        self, frame: np.ndarray, name: str, threshold: Optional[float] = None
    ) -> Optional[Match]:
        """在画面中查找单个模板，返回最高分的命中。

        使用场景：`Flow.wait` / `click` / `click_if_exists` 的底层识别；只适用
        于画面里唯一的元素，多个相同元素请用 `find_all`。

        Args:
            frame: BGR 画面（`FrameSource.grab` 或 `Device.screencap` 的返回值）。
            name: 模板名。
            threshold: 本次使用的阈值；None 时用构造时的默认值。

        Returns:
            Optional[Match]: 分数达标返回 Match（含中心点与识别框），否则 None。

        Raises:
            TemplateMissing: 模板图缺失或损坏时。
        """
        template = self._template(name)
        top, left = template.shape[:2]
        height, width = frame.shape[:2]
        if top > height or left > width:
            return None

        result = cv2.matchTemplate(frame, template, cv2.TM_CCOEFF_NORMED)
        _, score, _, location = cv2.minMaxLoc(result)
        limit = self.threshold if threshold is None else threshold
        if score < limit:
            return None

        x, y = location
        return Match(
            name=name,
            score=float(score),
            center=(x + left // 2, y + top // 2),
            box=(x, y, left, top),
        )

    def find_all(
        self,
        frame: np.ndarray,
        name: str,
        threshold: Optional[float] = None,
        min_gap: float = 40.0,
    ) -> List[Match]:
        """找出画面中所有同名目标（列表项、多个相同按钮）。"""
        template = self._template(name)
        top, left = template.shape[:2]
        height, width = frame.shape[:2]
        if top > height or left > width:
            return []

        result = cv2.matchTemplate(frame, template, cv2.TM_CCOEFF_NORMED)
        limit = self.threshold if threshold is None else threshold
        ys, xs = np.where(result >= limit)

        candidates = sorted(
            ((float(result[y, x]), int(x), int(y)) for y, x in zip(ys, xs)),
            reverse=True,
        )

        matches: List[Match] = []
        for score, x, y in candidates:
            cx, cy = x + left // 2, y + top // 2
            if all(
                ((cx - match.center[0]) ** 2 + (cy - match.center[1]) ** 2) ** 0.5
                >= min_gap
                for match in matches
            ):
                matches.append(
                    Match(
                        name=name,
                        score=score,
                        center=(cx, cy),
                        box=(x, y, left, top),
                    )
                )
        return matches

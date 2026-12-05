"""多开监控界面：每个模拟器一块实时画面，可命名、启动与单独跑任务。

用法：
    python main.py monitor

功能：
- 顶部"添加模拟器"从 MuMu 多开实例中选择，并给每台模拟器起自己的名字；
- 每台模拟器一个标签页：实时镜像画面、识别框、点击/滑动落点、当前操作与日志；
- 每台模拟器可单独"启动模拟器"（调用 MuMuManager）、"开始任务"、"停止"；
- 名称与 ADB 端口保存在 `emulators.json`，下次打开自动恢复。

设计说明：
- Tkinter 控件只在主线程操作：任务线程与截屏线程只向队列投递事件，由
  主线程的 `_tick` 统一消费；
- 画面只读 `FrameSource` 缓存，界面线程绝不直接调用 adb；
- 每一台模拟器拥有独立 logger（`game-auto.device.<serial>`）并带名称前缀，
  因此多开运行时控制台、文件日志与各自面板的日志不会串台。
"""
from __future__ import annotations

import base64
import logging
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from core.config import Config, app_root
from core.device import Device
from core.emulators import EmulatorEntry, load_entries, save_entries, seed_entry
from core.flow import Flow, FlowStopped
from core.frames import FrameSource
from core.monitor import (
    KIND_MATCH,
    KIND_STEP,
    KIND_SWIPE,
    KIND_TAP,
    Event,
    Monitor,
)
from core.mumu import MumuError, MumuInstance, MumuManager

QUEUE_TICK_MS = 50          # 界面消费事件队列的间隔（毫秒）
RENDER_MIN_INTERVAL = 0.12  # 两次重绘的最小间隔（秒），约 8 帧/秒上限
MATCH_TTL = 1.5             # 识别框保留时间（秒）
ACTION_TTL = 2.0            # 点击/滑动标记保留时间（秒）
LOG_MAX_LINES = 300         # 单个面板日志区保留的最大行数
ONLINE_WINDOW = 2.0         # 超过该时间没有新帧即视为离线（秒）
VISIBLE_INTERVAL = 0.2      # 当前标签页的截屏间隔（秒）
HIDDEN_INTERVAL = 1.0       # 非当前标签页的截屏间隔（秒），降低多开时的 adb 压力

# 画面标线颜色（OpenCV 使用 BGR 顺序）
COLOR_MATCH = (86, 220, 126)
COLOR_ACTION = (60, 180, 255)

BG_DARK = "#0f141a"
BG_PANEL = "#16202b"
BG_OP = "#1b2632"
FG_TEXT = "#e8f2fb"
FG_MUTED = "#9fb3c8"


class PrefixedLogger(logging.LoggerAdapter):
    """给日志消息加上模拟器名称前缀。

    使用场景：多开时任务日志会写进同一个终端和日志文件，前缀用于区分是哪
    台模拟器；每个面板把本类实例交给 `Flow`，面板日志区同样带前缀。
    """

    def process(self, msg: Any, kwargs: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """在消息前插入 `[名称]`。

        使用场景：logging 在真正输出前自动调用，无需手工处理。

        Args:
            msg: 原始日志消息，通常是字符串或惰性格式串。
            kwargs: logging 的关键字参数，原样返回。

        Returns:
            Tuple[str, Dict[str, Any]]: 加前缀后的消息与原始参数。
        """
        return "[%s] %s" % (self.extra.get("emu", "-"), msg), kwargs


class QueueLogHandler(logging.Handler):
    """把 logging 记录转投到界面线程队列。

    使用场景：面板挂到自己的设备 logger 上后，任务线程打印的步骤、警告、
    错误都会出现在对应标签页的日志区。
    """

    def __init__(self, sink: "queue.Queue") -> None:
        """创建处理器。

        Args:
            sink: 面板事件队列，元素为 ("log", (levelname, text))。
        """
        super().__init__()
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        """格式化一条日志并放入队列。

        使用场景：logger 在任意线程写日志时由 logging 模块自动回调。

        Args:
            record: 日志记录。

        Returns:
            None。

        Raises:
            None: 队列失效（面板已关闭）时静默丢弃。
        """
        try:
            self.sink.put(("log", (record.levelname, self.format(record))))
        except Exception:  # noqa: BLE001 - 退出阶段队列可能已失效
            return


class EmulatorPanel:
    """一台模拟器的完整监控面板。

    使用场景：由 `MonitorApp` 在启动或"添加模拟器"时创建；每台模拟器独立
    拥有截屏线程、事件总线、日志处理器与任务线程。
    """

    def __init__(self, app: "MonitorApp", entry: EmulatorEntry, device: Any) -> None:
        """创建面板并搭建界面。

        Args:
            app: 所属的 `MonitorApp`，用于保存清单、更新标签标题与切换标签页。
            entry: 该模拟器的名称、serial 与 MuMu 实例序号。
            device: 设备通道（真实 `Device` 或测试替身），需提供 `screencap`
                等方法；面板只把它交给 FrameSource 与 Flow。

        Raises:
            tk.TclError: 创建 Tk 控件失败时（通常是图形环境不可用）。
        """
        self.app = app
        self.entry = entry
        self.device = device
        self.closed = False
        self.online = False

        self.events: "queue.Queue" = queue.Queue()
        self.monitor = Monitor()
        self.monitor.subscribe(self._forward_event)
        self.frame_source = FrameSource(device, interval=0.2)

        key = entry.serial.replace(":", "_").replace(".", "_")
        self.base_logger = logging.getLogger("game-auto.device.%s" % key)
        self.logger = PrefixedLogger(self.base_logger, {"emu": entry.name})

        self.stop_event: Optional[threading.Event] = None
        self.task_thread: Optional[threading.Thread] = None
        self.visible: Optional[bool] = None
        self._render_count = 0
        self._fps = 0.0
        self._fps_at = time.time()
        self._frame_at = 0.0
        self._rendered_at = 0.0
        self._photo: Optional[tk.PhotoImage] = None
        self._image_id: Optional[int] = None
        self._render_error_shown = False
        self._match: Optional[Tuple[str, float, Tuple[int, int, int, int], float]] = None
        self._actions: List[
            Tuple[str, Tuple[int, int], Optional[Tuple[int, int]], float]
        ] = []

        self.frame = tk.Frame(app.notebook, bg=BG_DARK)
        self._build_ui()

        self.log_handler = QueueLogHandler(self.events)
        self.log_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
        )
        self.base_logger.addHandler(self.log_handler)

    # ---------- 界面搭建 ----------
    def _build_ui(self) -> None:
        """搭建面板内的工具栏、画面区、当前操作区与日志区。

        使用场景：仅在构造时调用一次。

        Returns:
            None。
        """
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=3, minsize=220)
        self.frame.rowconfigure(3, weight=1, minsize=100)

        self.status_var = tk.StringVar(value="● 离线")
        self.device_var = tk.StringVar(value=self.entry.serial)
        self.size_var = tk.StringVar(value="分辨率 -")
        self.fps_var = tk.StringVar(value="0.0 fps")
        self.op_var = tk.StringVar(value="监控中：未运行任务")
        self.detail_var = tk.StringVar(value="等待模拟器连接…")

        self._build_toolbar()
        self.canvas = tk.Canvas(self.frame, bg="#080b0e", highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky="nsew")
        self.canvas.bind("<Configure>", self._on_canvas_resize)
        self._hint_id = self.canvas.create_text(
            0,
            0,
            text="等待模拟器画面…",
            fill="#5f7183",
            font=("Microsoft YaHei", 12),
        )

        op_frame = tk.Frame(self.frame, bg=BG_OP, padx=12, pady=6)
        op_frame.grid(row=2, column=0, sticky="ew")
        tk.Label(
            op_frame,
            text="当前操作",
            fg="#7f93a8",
            bg=BG_OP,
            font=("Microsoft YaHei", 9),
        ).pack(anchor="w")
        tk.Label(
            op_frame,
            textvariable=self.op_var,
            fg=FG_TEXT,
            bg=BG_OP,
            font=("Microsoft YaHei", 13, "bold"),
            anchor="w",
            justify="left",
            wraplength=1000,
        ).pack(fill="x")

        log_frame = tk.Frame(self.frame, bg=BG_DARK, padx=8, pady=4)
        log_frame.grid(row=3, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_frame,
            height=6,
            bg="#0b0f13",
            fg="#b9c7d6",
            insertbackground="#b9c7d6",
            relief="flat",
            wrap="word",
            font=("Consolas", 9),
            state="disabled",
        )
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        for level, color in (
            ("INFO", "#b9c7d6"),
            ("DEBUG", "#6b7d8f"),
            ("WARNING", "#f0b85f"),
            ("ERROR", "#ff7b72"),
        ):
            self.log_text.tag_configure(level, foreground=color)

        tk.Label(
            self.frame,
            textvariable=self.detail_var,
            anchor="w",
            fg="#6b7d8f",
            bg=BG_DARK,
            padx=10,
            pady=3,
            wraplength=1040,
            justify="left",
        ).grid(row=4, column=0, sticky="ew")

    def _build_toolbar(self) -> None:
        """创建面板顶部状态与操作按钮。

        使用场景：`_build_ui` 调用；按钮可用性随任务状态与是否绑定 MuMu 实例变化。

        Returns:
            None。
        """
        bar = tk.Frame(self.frame, bg=BG_PANEL, padx=10, pady=6)
        bar.grid(row=0, column=0, sticky="ew")

        self.status_label = tk.Label(
            bar,
            textvariable=self.status_var,
            fg="#ff7b72",
            bg=BG_PANEL,
            font=("Microsoft YaHei", 10, "bold"),
        )
        self.status_label.pack(side="left")
        for var in (self.device_var, self.size_var, self.fps_var):
            tk.Label(
                bar,
                textvariable=var,
                fg=FG_MUTED,
                bg=BG_PANEL,
                font=("Microsoft YaHei", 9),
            ).pack(side="left", padx=(12, 0))

        ttk.Button(bar, text="移除", command=self.request_remove).pack(
            side="right", padx=(4, 0)
        )
        ttk.Button(bar, text="改名", command=self.rename).pack(
            side="right", padx=(4, 0)
        )
        self.stop_btn = ttk.Button(
            bar, text="停止", command=self.stop_task, state="disabled"
        )
        self.stop_btn.pack(side="right", padx=(4, 0))
        self.start_btn = ttk.Button(bar, text="开始任务", command=self.start_task)
        self.start_btn.pack(side="right", padx=(4, 0))
        self.launch_btn: Optional[ttk.Button] = None
        if self.app.manager is not None and self.entry.mumu_index is not None:
            self.launch_btn = ttk.Button(
                bar,
                text="启动模拟器",
                command=self.launch_emulator,
            )
            self.launch_btn.pack(side="right", padx=(4, 0))

    # ---------- 任务控制 ----------
    def start_task(self) -> None:
        """启动下拉框中选中的任务（按本面板的设备与日志执行）。

        使用场景：用户点击面板内"开始任务"时由 Tk 主线程调用。

        Returns:
            None。
        """
        if self.task_thread is not None and self.task_thread.is_alive():
            return
        name = self.app.task_var.get()
        module = self.app.tasks.get(name)
        if module is None:
            self.logger.error("未知任务: %s", name)
            return

        self.stop_event = threading.Event()
        try:
            flow = self.app.flow_factory(
                self.device,
                self.logger,
                monitor=self.monitor,
                frame_source=self.frame_source,
                stop_event=self.stop_event,
            )
        except Exception as exc:  # noqa: BLE001 - 初始化失败要回到界面
            self.logger.error("初始化任务失败: %s", exc)
            self.stop_event = None
            return

        self.op_var.set("准备执行任务：%s" % name)
        self._set_running(True)
        self.task_thread = threading.Thread(
            target=self._run_task,
            args=(module, flow, name),
            name="task-%s" % self.entry.name,
            daemon=True,
        )
        self.task_thread.start()

    def stop_task(self) -> None:
        """请求停止当前任务。

        使用场景：用户点击面板内"停止"。停止是协作式的，只会让等待循环尽快
        退出，不会强杀正在执行的 adb 命令。

        Returns:
            None。
        """
        if self.stop_event is not None and not self.stop_event.is_set():
            self.stop_event.set()
            self.logger.warning("已请求停止：当前步骤结束后退出")
        self.stop_btn.configure(state="disabled")

    def _run_task(self, module: Any, flow: Flow, name: str) -> None:
        """任务线程入口：执行任务并处理停止/异常。

        使用场景：由 `start_task` 在后台线程中调用，不能直接操作 Tk 控件。

        Args:
            module: 任务模块，需提供 `run(flow)`。
            flow: 已注入本面板监控、画面与停止信号的流程对象。
            name: 任务名，仅用于日志。

        Returns:
            None。
        """
        try:
            self.logger.info("开始执行任务: %s", name)
            module.run(flow)
        except FlowStopped:
            self.logger.warning("任务 %s 已停止", name)
        except Exception as exc:  # noqa: BLE001 - 任务异常统一展示
            self.logger.error("任务 %s 失败: %s", name, exc)
        finally:
            self.logger.info("任务 %s 结束", name)
            self.events.put(("task_done", None))

    def _set_running(self, running: bool) -> None:
        """切换"开始/停止"按钮的可用状态。

        Args:
            running: 本面板任务是否正在执行。

        Returns:
            None。
        """
        self.start_btn.configure(state="disabled" if running else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")

    # ---------- 模拟器管理 ----------
    def launch_emulator(self) -> None:
        """请求启动本面板绑定的 MuMu 实例。

        使用场景：模拟器尚未启动时点击"启动模拟器"；实际调用在后台线程完成，
        面板通过事件队列恢复按钮状态。

        Returns:
            None。
        """
        index = self.entry.mumu_index
        manager = self.app.manager
        if manager is None or index is None:
            self.logger.warning("当前模拟器没有绑定 MuMu 实例，无法自动启动")
            return
        if self.launch_btn is not None:
            self.launch_btn.configure(state="disabled")
        self.detail_var.set("正在启动 MuMu 实例 %d…" % index)
        threading.Thread(
            target=self._launch_worker,
            args=(manager, index),
            name="launch-%d" % index,
            daemon=True,
        ).start()

    def _launch_worker(self, manager: MumuManager, index: int) -> None:
        """后台执行 MuMu 启动命令。

        使用场景：`launch_emulator` 的线程体，避免启动期间界面无响应。

        Args:
            manager: 已探测到的 MuMu 管理器。
            index: 要启动的实例序号。

        Returns:
            None。
        """
        launched = False
        try:
            manager.launch(index)
            launched = True
            self.logger.info("已发送启动命令（实例 %d），等待 adb 连接…", index)
        except MumuError as exc:
            self.logger.error("启动模拟器失败: %s", exc)
        port = self._wait_configured_port(manager, index) if launched else None
        self.events.put(("launch_done", port))

    @staticmethod
    def _wait_configured_port(manager: Any, index: int) -> Optional[int]:
        """启动后轮询实例配置里的真实 ADB 端口。

        使用场景：从未启动过的实例只有默认端口估算值，MuMu 在实例启动后
        才会写入真实端口；这里最多等 5 秒用于校正界面里的 serial。

        Args:
            manager: MuMu 管理器；测试替身可能没有 `configured_port`。
            index: 刚启动的实例序号。

        Returns:
            Optional[int]: 读到的真实端口；5 秒内未写入或管理器不支持时为 None。
        """
        reader = getattr(manager, "configured_port", None)
        if reader is None:
            return None
        for _ in range(5):
            port = reader(index)
            if port:
                return port
            time.sleep(1.0)
        return None

    def _on_launch_done(self, port: Optional[int]) -> None:
        """处理启动命令结束：恢复按钮并按需要校正端口。

        使用场景：`_drain_events` 收到 ("launch_done", port) 时调用。

        Args:
            port: 启动后读到的真实端口；None 表示暂时读不到。

        Returns:
            None。
        """
        if self.launch_btn is not None:
            self.launch_btn.configure(state="normal")
        index = self.entry.mumu_index
        if port is None or index is None:
            return
        new_serial = "127.0.0.1:%d" % port
        estimate = "127.0.0.1:%d" % (16384 + 32 * index)
        if self.entry.serial != estimate or new_serial == self.entry.serial:
            return
        self.entry.serial = new_serial
        if hasattr(self.device, "serial"):
            self.device.serial = new_serial
        self.device_var.set(new_serial)
        self.app.save_entries()
        self.logger.warning("已按实例配置校正端口: %s" % new_serial)

    def rename(self) -> None:
        """修改本面板模拟器的显示名称并保存。

        使用场景：用户点击"改名"；名称只影响界面、日志前缀与清单文件，
        不会改动 MuMu 里的实例名。

        Returns:
            None。
        """
        new_name = simpledialog.askstring(
            "重命名模拟器",
            "名称：",
            initialvalue=self.entry.name,
            parent=self.app.root,
        )
        if new_name is None:
            return
        new_name = new_name.strip()
        if not new_name:
            messagebox.showwarning("名称不能为空", "请输入一个名称", parent=self.app.root)
            return
        self.entry.name = new_name
        self.logger.extra["emu"] = new_name
        self.app.refresh_tab_title(self)
        self.app.save_entries()
        self.logger.info("已重命名为 %s", new_name)

    def request_remove(self) -> None:
        """确认后从界面移除本模拟器。

        使用场景：用户点击"移除"；只删除本地清单条目，不会关闭 MuMu 实例，
        也不会卸载游戏。

        Returns:
            None。
        """
        if not messagebox.askyesno(
            "移除模拟器",
            "确定要从监控台移除“%s”吗？\n（不会关闭 MuMu 实例）" % self.entry.name,
            parent=self.app.root,
        ):
            return
        self.app.remove_panel(self)

    # ---------- 事件与刷新 ----------
    def set_visible(self, visible: bool) -> None:
        """按标签页是否可见调整截屏频率。

        使用场景：`MonitorApp._tick` 每次切换标签页后调用；可见面板保持流畅，
        后台面板降低截屏频率，避免多开时把 adb 压满。

        Args:
            visible: True 表示当前面板正显示在窗口里。

        Returns:
            None。
        """
        self.frame_source.set_interval(
            VISIBLE_INTERVAL if visible else HIDDEN_INTERVAL
        )

    def _forward_event(self, event: Event) -> None:
        """把监控事件转投到本面板队列（可能在任务线程中被调用）。

        Args:
            event: `core.monitor` 事件。

        Returns:
            None。
        """
        if self.closed:
            return
        self.events.put(("event", event))

    def tick(self) -> None:
        """面板的定时刷新：消费队列、刷新状态、按需重绘画面。

        使用场景：由 `MonitorApp._tick` 每 50ms 依次调用所有面板。

        Returns:
            None。
        """
        if self.closed:
            return
        self._drain_events()
        self._refresh_status()
        self._render_if_needed()

    def _drain_events(self) -> None:
        """一次性处理本面板事件队列中的消息。

        使用场景：`tick` 每次调度时调用，避免主线程长时间阻塞。

        Returns:
            None。
        """
        for _ in range(200):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                return
            if kind == "log":
                level, text = payload
                self._append_log(level, text)
            elif kind == "event":
                self._apply_event(payload)
            elif kind == "task_done":
                self._on_task_done()
            elif kind == "launch_done":
                self._on_launch_done(payload)

    def _append_log(self, level: str, text: str) -> None:
        """向本面板日志区追加一行并自动滚动。

        Args:
            level: 日志级别名，用于着色。
            text: 已格式化的日志文本。

        Returns:
            None。
        """
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n", level)
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > LOG_MAX_LINES:
            self.log_text.delete("1.0", "%d.0" % (line_count - LOG_MAX_LINES))
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _apply_event(self, event: Event) -> None:
        """把事件反映到"当前操作"文字与画面标记上。

        Args:
            event: `core.monitor` 事件。

        Returns:
            None。
        """
        now = time.time()
        if event.kind == KIND_STEP:
            self.op_var.set(event.text)
        elif event.kind == KIND_MATCH and event.box is not None:
            self._match = (event.text, event.score, event.box, now)
        elif event.kind in (KIND_TAP, KIND_SWIPE) and event.point is not None:
            self._actions.append((event.kind, event.point, event.end_point, now))

    def _on_task_done(self) -> None:
        """任务线程结束后的界面收尾。

        使用场景：收到 ("task_done", None) 队列消息时由 `_drain_events` 调用。

        Returns:
            None。
        """
        self.task_thread = None
        self.stop_event = None
        self._set_running(False)
        self.op_var.set("监控中：任务已结束")

    def _refresh_status(self) -> None:
        """刷新连接状态、分辨率与帧率。

        使用场景：`tick` 每次调度时调用。

        Returns:
            None。
        """
        frame, at, error = self.frame_source.snapshot()
        now = time.time()
        self.online = bool(at > 0 and now - at <= ONLINE_WINDOW and error is None)
        if self.online:
            self.status_var.set("● 在线")
            self.status_label.configure(fg="#7cf08a")
            self.detail_var.set("设备 %s 已连接，画面实时同步中" % self.entry.serial)
        elif at > 0 and now - at > ONLINE_WINDOW:
            self.status_var.set("● 连接异常")
            self.status_label.configure(fg="#f0b85f")
            self.detail_var.set(error or "画面已停止更新，正在重连…")
        else:
            self.status_var.set("● 离线")
            self.status_label.configure(fg="#ff7b72")
            self.detail_var.set(error or "模拟器未运行或未开启 ADB 调试")

        if frame is not None:
            height, width = frame.shape[:2]
            self.size_var.set("分辨率 %dx%d" % (width, height))
        if now - self._fps_at >= 1.0:
            self._fps = self._render_count / (now - self._fps_at)
            self._render_count = 0
            self._fps_at = now
            self.fps_var.set("%.1f fps" % self._fps)

    def _render_if_needed(self) -> None:
        """有新帧且达到刷新间隔时重绘画面。

        使用场景：`tick` 每次调度时调用；标签页不可见时画布尺寸为 1x1，
        `_render` 会直接返回，因此天然不浪费渲染开销。

        Returns:
            None。
        """
        frame, at, _ = self.frame_source.snapshot()
        if frame is None or at == self._frame_at:
            return
        now = time.time()
        if now - self._rendered_at < RENDER_MIN_INTERVAL:
            return
        self._frame_at = at
        self._rendered_at = now
        self._render(frame)

    def _render(self, frame: np.ndarray) -> None:
        """把一帧画面缩放后显示到本面板画布。

        使用场景：`_render_if_needed` 与窗口尺寸变化时调用。

        Args:
            frame: 设备原始画面。函数内部会 `copy()`，不会修改共享缓存。

        Returns:
            None。
        """
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        if width < 10 or height < 10:
            return

        image = frame.copy()
        self._draw_overlays(image)
        frame_h, frame_w = image.shape[:2]
        scale = min(width / float(frame_w), height / float(frame_h))
        size = (max(1, int(frame_w * scale)), max(1, int(frame_h * scale)))
        interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
        resized = cv2.resize(image, size, interpolation=interpolation)

        ok, buffer = cv2.imencode(".png", resized)
        if not ok:
            return
        data = base64.b64encode(buffer.tobytes()).decode("ascii")
        try:
            photo = tk.PhotoImage(data=data)
        except tk.TclError as exc:
            if not self._render_error_shown:
                self._render_error_shown = True
                self.logger.error("图片显示失败（需要 Tk 8.6 及以上）: %s", exc)
            return

        center = (width // 2, height // 2)
        if self._image_id is None:
            self._image_id = self.canvas.create_image(center[0], center[1], image=photo)
        else:
            self.canvas.itemconfigure(self._image_id, image=photo)
            self.canvas.coords(self._image_id, center[0], center[1])
        self._photo = photo  # 必须保留引用，否则 Tk 会把图片回收成空白
        self.canvas.itemconfigure(self._hint_id, state="hidden")
        self._render_count += 1

    def _draw_overlays(self, image: np.ndarray) -> None:
        """在画面上绘制识别框与最近的动作标记。

        使用场景：`_render` 显示前调用，让用户看到本模拟器此刻在点什么。

        Args:
            image: 已拷贝的画面，会被就地修改。

        Returns:
            None。
        """
        now = time.time()
        if self._match is not None and now - self._match[3] <= MATCH_TTL:
            name, score, box, _ = self._match
            x, y, w, h = box
            cv2.rectangle(image, (x, y), (x + w, y + h), COLOR_MATCH, 2)
            cv2.putText(
                image,
                "%s %.2f" % (name, score),
                (x, max(14, y - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                COLOR_MATCH,
                1,
                cv2.LINE_AA,
            )

        self._actions = [item for item in self._actions if now - item[3] <= ACTION_TTL]
        for kind, point, end_point, _ in self._actions:
            if kind == KIND_TAP:
                cv2.circle(image, point, 16, COLOR_ACTION, 2)
                cv2.line(
                    image,
                    (point[0] - 8, point[1]),
                    (point[0] + 8, point[1]),
                    COLOR_ACTION,
                    1,
                )
                cv2.line(
                    image,
                    (point[0], point[1] - 8),
                    (point[0], point[1] + 8),
                    COLOR_ACTION,
                    1,
                )
            elif kind == KIND_SWIPE and end_point is not None:
                cv2.arrowedLine(
                    image, point, end_point, COLOR_ACTION, 2, tipLength=0.08
                )

    def _on_canvas_resize(self, event: Any) -> None:
        """窗口尺寸变化后重新居中提示文字并按新尺寸重绘。

        Args:
            event: Tk 的 `<Configure>` 事件，包含新的宽高。

        Returns:
            None。
        """
        self.canvas.coords(self._hint_id, event.width // 2, event.height // 2)
        if self._image_id is not None:
            self.canvas.coords(self._image_id, event.width // 2, event.height // 2)
        frame, _, _ = self.frame_source.snapshot()
        if frame is not None:
            self._render(frame)

    # ---------- 生命周期 ----------
    def close(self) -> None:
        """停止本面板的任务与截屏线程并移除日志处理器。

        使用场景：移除模拟器或关闭整个窗口时调用；方法可重复调用。

        Returns:
            None。
        """
        if self.closed:
            return
        self.closed = True
        if self.stop_event is not None:
            self.stop_event.set()
        self.frame_source.stop()
        try:
            self.base_logger.removeHandler(self.log_handler)
        except Exception:  # noqa: BLE001 - 退出阶段不关心失败
            pass
        if self.frame.winfo_exists():
            self.frame.destroy()


class AddEmulatorDialog:
    """"添加模拟器"模态对话框。

    使用场景：用户点击顶部"添加模拟器"；可从未启动的 MuMu 实例中选择，
    自动带出名称与 ADB 端口，也可完全手动填写端口。
    """

    def __init__(self, app: "MonitorApp") -> None:
        """构建对话框控件并加载实例列表。

        Args:
            app: 所属监控窗口，用于父窗口、管理器与已有 serial 集合。

        Raises:
            tk.TclError: 创建 Toplevel 失败时。
        """
        self.app = app
        self.manager = app.manager
        self.result: Optional[EmulatorEntry] = None
        self._instances: Dict[str, MumuInstance] = {}

        self.root = tk.Toplevel(app.root)
        self.root.title("添加模拟器")
        self.root.transient(app.root)
        self.root.resizable(False, False)
        self.root.configure(bg=BG_DARK)

        self.name_var = tk.StringVar(value="模拟器 %d" % (len(app.panels) + 1))
        self.serial_var = tk.StringVar(value="")
        self.instance_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="")

        self._build_widgets()
        self._load_instances()

    def _build_widgets(self) -> None:
        """创建名称、实例、端口输入框与按钮。

        使用场景：构造对话框时调用一次。

        Returns:
            None。
        """
        body = tk.Frame(self.root, bg=BG_DARK, padx=16, pady=14)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="名称",
            fg=FG_MUTED,
            bg=BG_DARK,
            font=("Microsoft YaHei", 9),
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))
        ttk.Entry(body, textvariable=self.name_var, width=42).grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, 10)
        )

        tk.Label(
            body,
            text="MuMu 实例",
            fg=FG_MUTED,
            bg=BG_DARK,
            font=("Microsoft YaHei", 9),
        ).grid(row=2, column=0, sticky="w", pady=(0, 4))
        self.instance_box = ttk.Combobox(
            body,
            textvariable=self.instance_var,
            state="readonly",
            width=38,
        )
        self.instance_box.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        self.instance_box.bind("<<ComboboxSelected>>", self._on_instance_selected)
        ttk.Button(body, text="刷新", command=self._load_instances).grid(
            row=3, column=1, sticky="e", padx=(8, 0), pady=(0, 10)
        )

        tk.Label(
            body,
            text="ADB 端口（选择实例后自动填写，也可手动修改）",
            fg=FG_MUTED,
            bg=BG_DARK,
            font=("Microsoft YaHei", 9),
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(0, 4))
        ttk.Entry(body, textvariable=self.serial_var, width=42).grid(
            row=5, column=0, columnspan=2, sticky="ew", pady=(0, 8)
        )

        tk.Label(
            body,
            textvariable=self.status_var,
            fg=FG_MUTED,
            bg=BG_DARK,
            font=("Microsoft YaHei", 8),
            wraplength=360,
            justify="left",
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(0, 12))

        buttons = tk.Frame(body, bg=BG_DARK)
        buttons.grid(row=7, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="取消", command=self._cancel).pack(side="right")
        ttk.Button(buttons, text="确定", command=self._confirm).pack(
            side="right", padx=(0, 8)
        )

        body.columnconfigure(0, weight=1)
        self.root.grab_set()
        self.root.protocol("WM_DELETE_WINDOW", self._cancel)

    def _load_instances(self) -> None:
        """读取 MuMu 实例并填充下拉框。

        使用场景：对话框打开时自动调用，用户也可点"刷新"重新读取。

        Returns:
            None。
        """
        if self.manager is None or not self.manager.available:
            self.instance_box.configure(state="disabled", values=[])
            self.status_var.set(
                "未找到 MuMuManager，请手动填写 ADB 端口（如 127.0.0.1:16384）。"
            )
            if not self.serial_var.get():
                self.serial_var.set(self.app.config.device.serial)
            return
        self.status_var.set("正在读取 MuMu 实例…")
        self.root.update_idletasks()
        try:
            instances = self.manager.info()
        except MumuError as exc:
            self.instance_box.configure(values=[])
            self.status_var.set("读取实例失败：%s；可手动填写端口。" % exc)
            return

        self._instances = {}
        labels: List[str] = []
        for index in sorted(instances):
            inst = instances[index]
            state = "运行中" if inst.running else "已关闭"
            if inst.adb_port is None:
                port_text = "端口未知"
            elif inst.port_estimated:
                port_text = "%d（默认端口估算）" % inst.adb_port
            else:
                port_text = str(inst.adb_port)
            label = "%d · %s · %s · %s" % (index, inst.name, state, port_text)
            labels.append(label)
            self._instances[label] = inst

        self.instance_box.configure(values=labels, state="readonly")
        if labels:
            self.instance_box.current(0)
            self._on_instance_selected()
            self.status_var.set(
                "共 %d 个实例；未启动过的实例端口按默认规则估算，启动后会自动校正。"
                % len(labels)
            )
        else:
            self.status_var.set("MuMu 中还没有实例，请先在多开器中创建。")

    def _on_instance_selected(self, event: Any = None) -> None:
        """选择实例后自动填写名称与 ADB 端口。

        Args:
            event: Tk 的 `<<ComboboxSelected>>` 事件；手动调用时可省略。

        Returns:
            None。
        """
        inst = self._instances.get(self.instance_var.get())
        if inst is None:
            return
        self.name_var.set(inst.name)
        if inst.serial:
            self.serial_var.set(inst.serial)
        else:
            self.serial_var.set("")

    def _confirm(self) -> None:
        """校验输入并关闭对话框。

        使用场景：用户点击"确定"；名称或端口为空、端口重复时留在对话框内提示。

        Returns:
            None。
        """
        name = self.name_var.get().strip()
        serial = self.serial_var.get().strip()
        if not name:
            messagebox.showwarning("缺少名称", "请给这台模拟器起个名字", parent=self.root)
            return
        if not serial:
            messagebox.showwarning(
                "缺少端口", "请填写 ADB 端口，如 127.0.0.1:16384", parent=self.root
            )
            return
        if serial in self.app.serials():
            messagebox.showwarning(
                "端口重复", "该 ADB 端口已经在监控台里了：%s" % serial, parent=self.root
            )
            return
        inst = self._instances.get(self.instance_var.get())
        self.result = EmulatorEntry(
            name=name,
            serial=serial,
            mumu_index=inst.index if inst is not None else None,
        )
        self.root.destroy()

    def _cancel(self) -> None:
        """关闭对话框且不添加任何模拟器。

        使用场景：用户点击"取消"或关闭窗口。

        Returns:
            None。
        """
        self.result = None
        self.root.destroy()

    def show(self) -> Optional[EmulatorEntry]:
        """阻塞等待用户完成对话框。

        使用场景：`MonitorApp.add_emulator` 调用。

        Returns:
            Optional[EmulatorEntry]: 确认后返回新记录；取消时返回 None。
        """
        self.root.wait_window()
        return self.result


class MonitorApp:
    """多开监控主窗口。

    使用场景：
    - `main.py monitor` 构造本类并调用 `run`；
    - 需要同时观察多台 MuMu、分别命名并各自跑任务时使用。
    """

    def __init__(
        self,
        config: Config,
        logger: logging.Logger,
        tasks: Dict[str, Any],
        flow_factory: Callable[..., Flow],
        device_factory: Optional[Callable[[str], Any]] = None,
        manager: Optional[MumuManager] = None,
        store_path: Optional[Path] = None,
    ) -> None:
        """装配主窗口、模拟器清单与 MuMu 管理器。

        Args:
            config: 已加载的配置，提供 adb 路径、端口默认值与模板参数。
            logger: 主日志器；面板各自使用带名称前缀的子 logger。
            tasks: 任务名到任务模块的映射，模块需提供 `run(flow)`。
            flow_factory: 创建 `Flow` 的工厂，签名为
                `(device, logger, *, monitor, frame_source, stop_event)`。
            device_factory: 可选，`serial -> Device` 的工厂；测试时可注入替身。
            manager: 可选，MuMu 管理器；None 时按配置自动探测。
            store_path: 可选，清单文件路径；默认项目根目录 `emulators.json`。

        Raises:
            tk.TclError: 当前环境无法创建 Tk 窗口时。
        """
        self.config = config
        self.logger = logger
        self.tasks = tasks
        self.flow_factory = flow_factory
        self.store_path = Path(store_path) if store_path else app_root() / "emulators.json"
        self.manager = manager if manager is not None else self._detect_manager()

        self.device_factory = device_factory or self._default_device
        self.panels: List[EmulatorPanel] = []

        self.root = tk.Tk()
        self.root.title("game-auto 多开监控台")
        self.root.geometry("1180x900")
        self.root.minsize(820, 640)
        self.root.configure(bg=BG_DARK)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        self._build_ui()

        entries = load_entries(self.store_path)
        if not entries:
            entries = [seed_entry(config)]
            index = self._index_for_serial(entries[0].serial)
            if index is not None:
                entries[0].mumu_index = index
        for entry in entries:
            self._add_panel(entry)
        if not self.panels:
            self.logger.warning("没有可用的模拟器配置，请点击“添加模拟器”")

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(QUEUE_TICK_MS, self._tick)

    # ---------- 依赖探测 ----------
    def _detect_manager(self) -> Optional[MumuManager]:
        """按配置定位 MuMu 管理器。

        使用场景：构造时未显式注入管理器则调用；探测失败返回 None 并记录，
        界面仍可用，只是不显示"启动模拟器"按钮。

        Returns:
            Optional[MumuManager]: 找到时返回实例，否则 None。
        """
        configured = getattr(self.config.mumu, "manager", None)
        if configured:
            path = Path(configured)
            if path.is_file():
                return MumuManager(path)
            self.logger.warning("配置的 MuMuManager 不存在: %s", path)
        manager = MumuManager.detect(self.config.device.adb)
        if manager is None:
            self.logger.warning(
                "未找到 MuMuManager，可手动填写端口；如需界面启动模拟器请配置 mumu.manager"
            )
        return manager

    def _default_device(self, serial: str) -> Device:
        """按配置创建一个设备通道。

        使用场景：未注入 `device_factory` 时的默认实现。

        Args:
            serial: 该模拟器的 ADB 地址。

        Returns:
            Device: 尚未连接的设备对象，由 FrameSource 负责重连。
        """
        return Device(
            adb=self.config.device.adb,
            serial=serial,
            screenshot_retry=self.config.device.screenshot_retry,
        )

    def _index_for_serial(self, serial: str) -> Optional[int]:
        """根据 ADB serial 反查 MuMu 实例序号。

        使用场景：首次用 config.yaml 里的默认设备生成清单时，尽量补上实例
        序号，让"启动模拟器"按钮可用。

        Args:
            serial: 形如 `127.0.0.1:16384` 的地址。

        Returns:
            Optional[int]: 匹配的实例序号；管理器不可用或没有匹配时返回 None。
        """
        if self.manager is None or not self.manager.available:
            return None
        try:
            instances = self.manager.info()
        except MumuError as exc:
            self.logger.warning("读取 MuMu 实例失败: %s", exc)
            return None
        for inst in instances.values():
            if inst.serial == serial:
                return inst.index
        return None

    # ---------- 界面搭建 ----------
    def _build_ui(self) -> None:
        """创建顶部工具栏、标签页容器与底部提示。

        使用场景：构造时调用一次。

        Returns:
            None。
        """
        bar = tk.Frame(self.root, bg=BG_PANEL, padx=10, pady=8)
        bar.grid(row=0, column=0, sticky="ew")

        tk.Label(
            bar,
            text="多开监控台",
            fg=FG_TEXT,
            bg=BG_PANEL,
            font=("Microsoft YaHei", 11, "bold"),
        ).pack(side="left")
        self.summary_var = tk.StringVar(value="已配置 0 台")
        tk.Label(
            bar,
            textvariable=self.summary_var,
            fg=FG_MUTED,
            bg=BG_PANEL,
            font=("Microsoft YaHei", 9),
        ).pack(side="left", padx=(12, 0))

        ttk.Button(bar, text="添加模拟器", command=self.add_emulator).pack(side="right")
        self.launch_all_btn = ttk.Button(
            bar, text="全部启动", command=self.launch_all
        )
        self.launch_all_btn.pack(side="right", padx=(0, 6))
        if self.manager is None:
            self.launch_all_btn.configure(state="disabled")
        tk.Label(
            bar,
            text="任务",
            fg=FG_MUTED,
            bg=BG_PANEL,
            font=("Microsoft YaHei", 9),
        ).pack(side="right", padx=(14, 4))
        self.task_var = tk.StringVar(
            value=sorted(self.tasks)[0] if self.tasks else ""
        )
        self.task_box = ttk.Combobox(
            bar,
            textvariable=self.task_var,
            values=sorted(self.tasks),
            state="readonly",
            width=10,
        )
        self.task_box.pack(side="right")

        self.mumu_var = tk.StringVar(
            value="MuMuManager: 已识别" if self.manager else "MuMuManager: 未找到"
        )
        tk.Label(
            bar,
            textvariable=self.mumu_var,
            fg="#7cf08a" if self.manager else "#f0b85f",
            bg=BG_PANEL,
            font=("Microsoft YaHei", 9),
        ).pack(side="left", padx=(14, 0))

        self.notebook = ttk.Notebook(self.root)
        self.notebook.grid(row=1, column=0, sticky="nsew", padx=8, pady=(8, 0))

        tk.Label(
            self.root,
            text="名称与端口保存在 emulators.json；识别模板与动作参数仍使用 config.yaml",
            anchor="w",
            fg="#6b7d8f",
            bg=BG_DARK,
            padx=10,
            pady=4,
        ).grid(row=2, column=0, sticky="ew")

    # ---------- 模拟器增删改 ----------
    def add_emulator(self) -> None:
        """打开对话框并添加一台模拟器。

        使用场景：用户点击顶部"添加模拟器"。

        Returns:
            None。
        """
        entry = AddEmulatorDialog(self).show()
        if entry is None:
            return
        panel = self._add_panel(entry)
        self.notebook.select(panel.frame)
        self.save_entries()
        self.logger.info("已添加模拟器 %s (%s)", entry.name, entry.serial)

    def _add_panel(self, entry: EmulatorEntry) -> EmulatorPanel:
        """为一台模拟器创建面板并加入标签页。

        使用场景：启动时遍历清单、以及"添加模拟器"确认后调用。

        Args:
            entry: 模拟器记录。

        Returns:
            EmulatorPanel: 新建的面板。

        Raises:
            None: 设备构造异常会向上抛给调用方（启动阶段会中断界面）。
        """
        device = self.device_factory(entry.serial)
        panel = EmulatorPanel(self, entry, device)
        self.panels.append(panel)
        self.notebook.add(panel.frame, text=entry.name)
        return panel

    def launch_all(self) -> None:
        """依次启动所有已绑定 MuMu 实例的模拟器。

        使用场景：用户点击顶部"全部启动"，一次拉起多开中的全部实例；未绑定
        MuMu 实例的面板会跳过并记录日志，已在运行实例的启动命令是无害的。

        Returns:
            None。
        """
        targets = [
            panel
            for panel in self.panels
            if panel.entry.mumu_index is not None
        ]
        if not targets:
            self.logger.warning("没有绑定 MuMu 实例的模拟器，无法自动启动")
            return
        for panel in targets:
            panel.launch_emulator()
        self.logger.info("已请求启动 %d 台模拟器", len(targets))

    def remove_panel(self, panel: EmulatorPanel) -> None:
        """移除一台模拟器的面板并保存清单。

        使用场景：面板内"移除"确认后调用。

        Args:
            panel: 待移除的面板，必须属于当前窗口。

        Returns:
            None。
        """
        if panel not in self.panels:
            return
        self.panels.remove(panel)
        self.notebook.forget(panel.frame)
        panel.close()
        self.save_entries()
        self.logger.info("已移除模拟器 %s", panel.entry.name)

    def refresh_tab_title(self, panel: EmulatorPanel) -> None:
        """把面板的当前名称同步到标签页标题。

        使用场景：面板改名后调用。

        Args:
            panel: 已存在于标签页中的面板。

        Returns:
            None。
        """
        if panel.frame.winfo_exists() and str(panel.frame) in self.notebook.tabs():
            self.notebook.tab(panel.frame, text=panel.entry.name)

    def save_entries(self) -> None:
        """把当前面板列表写回清单文件。

        使用场景：添加、移除、重命名后立即调用。

        Returns:
            None。
        """
        save_entries(self.store_path, [panel.entry for panel in self.panels])

    def serials(self) -> List[str]:
        """列出当前已配置的 ADB 地址。

        使用场景：添加模拟器时校验端口是否重复。

        Returns:
            List[str]: 所有面板的 serial。
        """
        return [panel.entry.serial for panel in self.panels]

    # ---------- 主循环 ----------
    def _tick(self) -> None:
        """主窗口定时任务：驱动所有面板刷新并更新汇总信息。

        使用场景：由 Tk 的 `after` 每 50ms 调度一次，直到窗口关闭。

        Returns:
            None。
        """
        for panel in list(self.panels):
            panel.tick()
        selected = self.notebook.select()
        for panel in self.panels:
            visible = str(panel.frame) == selected
            if visible != panel.visible:
                panel.visible = visible
                panel.set_visible(visible)
        online = sum(1 for panel in self.panels if panel.online)
        self.summary_var.set(
            "已配置 %d 台 · 在线 %d 台" % (len(self.panels), online)
        )
        self.root.after(QUEUE_TICK_MS, self._tick)

    def run(self) -> int:
        """启动所有面板的截屏线程并进入 Tk 主循环。

        使用场景：`main.py monitor` 命令的最后一步。

        Returns:
            int: 正常关闭返回 0。
        """
        for panel in self.panels:
            panel.frame_source.start()
        try:
            self.root.mainloop()
        finally:
            self._cleanup()
        return 0

    def _on_close(self) -> None:
        """窗口关闭按钮的回调：清理资源后销毁窗口。

        使用场景：用户点击关闭按钮或 Alt+F4 时由 Tk 调用。

        Returns:
            None。
        """
        self._cleanup()
        self.root.destroy()

    def _cleanup(self) -> None:
        """停止所有任务与截屏线程（可重复调用）。

        使用场景：`run` 退出时与 `_on_close` 中各调用一次，保证不残留 adb 进程。

        Returns:
            None。
        """
        for panel in list(self.panels):
            panel.close()

"""打包脚本：把多开监控界面打成 Windows 可执行文件。

用法：
    python build.py                 # 单文件 exe，产物在 dist/
    python build.py --onedir        # 目录版（启动更快，便于排查）
    python build.py --keep-build    # 保留 build/ 中间文件

产物说明：
- `dist/game-auto-monitor.exe`（单文件）或 `dist/game-auto-monitor/`（目录版）；
- 打包脚本会额外把 `config.yaml` 与 `assets/` 复制到产物目录旁边：
  用户可以直接改配置、往模板目录里放 PNG，不必重新打包；
- 程序优先读取 exe 旁边的配置与模板，找不到才回退到内置的那份。

依赖：PyInstaller（脚本会自动用 pip 安装缺失的依赖）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent
ENTRY_SCRIPT = "main.py"
APP_NAME = "game-auto-monitor"
HIDDEN_IMPORTS = ["monitor_gui"]
# 打包进 exe 的资源：源路径 → 包内目标目录
BUNDLED_DATA = [("config.yaml", "."), ("assets", "assets")]


def bundle_pyinstaller_args(
    onefile: bool,
    name: str,
    console: bool = False,
) -> List[str]:
    """生成 PyInstaller 的命令行参数。

    使用场景：`main` 调用并交给 `subprocess.run`；集中放置参数，便于以后
    增加图标、版本信息或排除模块。

    Args:
        onefile: True 生成单文件 exe；False 生成目录版。
        name: 产物名称（不含扩展名）。
        console: True 保留控制台窗口，便于查看崩溃堆栈；默认 False（纯 GUI）。

    Returns:
        List[str]: 传给 `python -m PyInstaller` 的参数列表（不含解释器与模块名）。
    """
    args = [
        "--noconfirm",
        "--clean",
        "--console" if console else "--windowed",
        "--name",
        name,
        "--distpath",
        str(PROJECT_ROOT / "dist"),
        "--workpath",
        str(PROJECT_ROOT / "build"),
        "--specpath",
        str(PROJECT_ROOT / "build"),
    ]
    args.append("--onefile" if onefile else "--onedir")
    for module in HIDDEN_IMPORTS:
        args.extend(["--hidden-import", module])
    # tasks 下的新任务模块目前是静态导入，这里仍显式收集，避免以后改成动态
    args.extend(["--collect-submodules", "tasks"])
    for source, target in BUNDLED_DATA:
        # source 必须用绝对路径：PyInstaller 以 --specpath 为基准解析相对路径
        absolute = PROJECT_ROOT / source
        args.extend(["--add-data", "%s%s%s" % (absolute, os.pathsep, target)])
    args.append(ENTRY_SCRIPT)
    return args


def ensure_pyinstaller() -> bool:
    """确认当前解释器可以使用 PyInstaller。

    使用场景：打包开始前的环境检查；缺失时自动安装一次，避免用户手动执行
    pip 命令。

    Returns:
        bool: 可用（或安装成功）返回 True；安装失败返回 False。
    """
    try:
        import PyInstaller  # noqa: F401
        return True
    except ImportError:
        print("[build] 未检测到 PyInstaller，正在安装…")
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "pyinstaller"],
        cwd=str(PROJECT_ROOT),
    )
    if result.returncode != 0:
        print("[build] PyInstaller 安装失败，请手动执行:")
        print("        python -m pip install pyinstaller")
        return False
    return True


def run_pyinstaller(args: Sequence[str]) -> bool:
    """调用 PyInstaller 执行打包。

    使用场景：`main` 在环境检查通过后调用一次。

    Args:
        args: `bundle_pyinstaller_args` 生成的参数列表。

    Returns:
        bool: 返回码为 0 表示打包成功。

    Raises:
        None: 子进程启动失败或打包失败统一返回 False 并打印提示。
    """
    command = [sys.executable, "-m", "PyInstaller"] + list(args)
    print("[build] 执行: %s" % " ".join(command))
    try:
        result = subprocess.run(command, cwd=str(PROJECT_ROOT))
    except OSError as exc:
        print("[build] 无法启动 PyInstaller: %s" % exc)
        return False
    if result.returncode != 0:
        print("[build] 打包失败，返回码 %d" % result.returncode)
        return False
    return True


def copy_missing_file(source: Path, target: Path, overwrite: bool = False) -> bool:
    """按需复制单个文件，默认不覆盖用户已修改的文件。

    使用场景：把 `config.yaml` 放到 exe 旁边；已经存在时保留用户改过的版本。

    Args:
        source: 源文件路径。
        target: 目标文件路径。
        overwrite: True 时无条件覆盖。

    Returns:
        bool: 实际写入返回 True，跳过或失败返回 False。
    """
    if not source.is_file():
        return False
    if target.exists() and not overwrite:
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        return True
    except OSError as exc:
        print("[build] 复制失败 %s → %s: %s" % (source, target, exc))
        return False


def copy_missing_tree(source: Path, target: Path) -> int:
    """复制目录，只补齐目标中缺失的文件。

    使用场景：把 `assets/`（模板图、图片）放到 exe 旁边；用户已经往里放的
    新模板不会被旧的空目录覆盖。

    Args:
        source: 源目录。
        target: 目标目录，不存在时自动创建。

    Returns:
        int: 实际复制的文件数量。
    """
    copied = 0
    if not source.is_dir():
        return copied
    for item in source.rglob("*"):
        if not item.is_file():
            continue
        destination = target / item.relative_to(source)
        if copy_missing_file(item, destination):
            copied += 1
    return copied


def output_dir(onefile: bool, name: str) -> Path:
    """计算打包产物所在目录。

    使用场景：打包成功后复制配置/模板、打印产物路径。

    Args:
        onefile: 是否为单文件模式。
        name: 产物名称。

    Returns:
        Path: 单文件模式为 `dist/`，目录版为 `dist/<name>/`。
    """
    dist = PROJECT_ROOT / "dist"
    return dist if onefile else dist / name


def executable_path(onefile: bool, name: str) -> Path:
    """计算可执行文件的完整路径。

    使用场景：打包成功后向用户展示"双击哪个文件"。

    Args:
        onefile: 是否为单文件模式。
        name: 产物名称。

    Returns:
        Path: 单文件为 `dist/<name>.exe`，目录版为 `dist/<name>/<name>.exe`。
    """
    suffix = ".exe" if os.name == "nt" else ""
    if onefile:
        return PROJECT_ROOT / "dist" / (name + suffix)
    return output_dir(False, name) / (name + suffix)


def stage_side_files(target: Path, overwrite_config: bool) -> None:
    """把配置与资源复制到产物目录，方便用户直接修改。

    使用场景：打包成功后由 `main` 调用；`config.yaml` 默认保留已有版本，
    `assets/` 只补齐缺失文件。

    Args:
        target: 产物所在目录。
        overwrite_config: True 时用仓库里的 config.yaml 覆盖已有配置。

    Returns:
        None。
    """
    config_written = copy_missing_file(
        PROJECT_ROOT / "config.yaml", target / "config.yaml", overwrite_config
    )
    if config_written:
        print("[build] 已复制 config.yaml")
    copied = copy_missing_tree(PROJECT_ROOT / "assets", target / "assets")
    if copied:
        print("[build] 已补齐 assets/ 下 %d 个资源文件" % copied)


def clean_work_dir() -> None:
    """删除 PyInstaller 的 build/ 中间目录。

    使用场景：打包成功后清理；加 `--keep-build` 可保留用于排查问题。

    Returns:
        None。
    """
    work = PROJECT_ROOT / "build"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
        print("[build] 已清理中间目录 build/")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """解析打包脚本自身的命令行参数。

    使用场景：`main` 入口解析；也便于测试时传入参数。

    Args:
        argv: 参数列表；None 表示读取 `sys.argv`。

    Returns:
        argparse.Namespace: 含 `onedir`、`keep_build`、`overwrite_config`、
        `console`、`name`。
    """
    parser = argparse.ArgumentParser(description="打包 game-auto 多开监控界面")
    parser.add_argument(
        "--onedir",
        action="store_true",
        help="生成目录版而非单文件 exe（启动更快，便于排查）",
    )
    parser.add_argument(
        "--keep-build",
        action="store_true",
        help="保留 build/ 中间文件，便于定位打包问题",
    )
    parser.add_argument(
        "--overwrite-config",
        action="store_true",
        help="用仓库中的 config.yaml 覆盖产物目录里的旧配置",
    )
    parser.add_argument(
        "--console",
        action="store_true",
        help="保留控制台窗口（窗口版崩溃时看不到堆栈，排查时用它）",
    )
    parser.add_argument(
        "--name",
        default=APP_NAME,
        help="产物名称，默认 %s" % APP_NAME,
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """打包入口：检查环境 → 调用 PyInstaller → 复制配置与资源 → 打印产物路径。

    使用场景：`python build.py`；CI 或发布流程里也可以用返回码判断是否成功。

    Args:
        argv: 参数列表；None 表示读取 `sys.argv`。

    Returns:
        int: 0 打包成功；1 环境或打包失败。

    Raises:
        None: 打包失败通过返回码与打印信息体现。
    """
    args = parse_args(argv)
    if not (PROJECT_ROOT / ENTRY_SCRIPT).is_file():
        print("[build] 找不到入口脚本 %s，请在项目根目录执行" % ENTRY_SCRIPT)
        return 1
    if not ensure_pyinstaller():
        return 1

    onefile = not args.onedir
    pyinstaller_args = bundle_pyinstaller_args(onefile, args.name, args.console)
    if not run_pyinstaller(pyinstaller_args):
        return 1

    exe = executable_path(onefile, args.name)
    if not exe.is_file():
        print("[build] 打包结束但未找到产物: %s" % exe)
        return 1

    stage_side_files(output_dir(onefile, args.name), args.overwrite_config)
    if not args.keep_build:
        clean_work_dir()

    print("[build] 打包完成: %s" % exe)
    print("[build] 双击即可打开多开监控台；配置与模板在 exe 同目录，可随时修改")
    return 0


if __name__ == "__main__":
    sys.exit(main())

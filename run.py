import ctypes
import sys


def _enable_dpi_awareness() -> None:
    """必须在创建 Tk 之前执行：与 scrcpy 的窗口坐标保持一致。"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:  # noqa: BLE001 - 老系统回退
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass


_enable_dpi_awareness()

from app.main import main  # noqa: E402 - DPI 设置必须先于 tkinter

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:  # 打包成无控制台 exe 时把异常留到 crash.log
        import traceback
        from pathlib import Path

        try:
            Path(sys.executable).resolve().parent.joinpath("crash.log").write_text(
                traceback.format_exc(), encoding="utf-8"
            )
        except OSError:
            pass
        raise

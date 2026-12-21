"""任务完成提示音：本地合成一段轻柔的两音铃声，只响一次。"""

from __future__ import annotations

import io
import math
import struct
import threading
import time
import wave

_lock = threading.Lock()
_last_played = 0.0
_wav_cache: bytes | None = None


def _make_chime() -> bytes:
    """合成 A5 + C#6 的柔和铃声，带淡入和指数衰减，约 0.75 秒。"""
    rate = 44100
    duration = 0.75
    notes = ((880.0, 0.0, 0.55), (1108.73, 0.10, 0.60))
    frames = bytearray()
    for index in range(int(rate * duration)):
        t = index / rate
        sample = 0.0
        for freq, start, length in notes:
            local = t - start
            if 0.0 <= local < length:
                attack = min(1.0, local / 0.012)
                decay = math.exp(-5.5 * local / length)
                sample += attack * decay * (
                    math.sin(2 * math.pi * freq * local)
                    + 0.22 * math.sin(2 * math.pi * freq * 2 * local)
                )
        value = max(-1.0, min(1.0, sample * 0.22))
        frames += struct.pack("<h", int(value * 32767))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


def _chime() -> bytes:
    global _wav_cache
    if _wav_cache is None:
        _wav_cache = _make_chime()
    return _wav_cache


def play_task_chime(min_interval: float = 1.5) -> None:
    """播放一次任务完成提示音；短时间内重复触发只响一次。"""
    global _last_played
    try:
        import winsound
    except ImportError:  # 非 Windows 环境直接跳过
        return
    with _lock:
        now = time.monotonic()
        if now - _last_played < min_interval:
            return
        _last_played = now
    data = _chime()

    def worker() -> None:
        try:
            # 不能用 SND_ASYNC + SND_MEMORY，放到后台线程里同步播完即止
            winsound.PlaySound(data, winsound.SND_MEMORY)
        except RuntimeError:
            pass

    threading.Thread(target=worker, daemon=True).start()

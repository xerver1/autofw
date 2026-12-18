"""本地 JSON 存储和有界日志读取。保持旧文件名、格式和目录布局。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time


@contextmanager
def locked(path):
    """同一文件的不同线程及进程必须在读、改、写整个期间持有此锁。"""
    target = Path(path)
    target.parent.mkdir(exist_ok=True, parents=True)
    # 锁定独立的文件，数据文件的原子替换不会更换锁的 inode。
    with open(str(target) + ".lock", "a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield  # 关闭句柄自动释放，即使进程异常退出也不会遗留互斥状态


def atomic_json(path, data):
    target = Path(path)
    target.parent.mkdir(exist_ok=True, parents=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.03 * (2 ** attempt))
    finally:
        Path(tmp).unlink(missing_ok=True)


def tail(path, n=12, limit=512 * 1024):
    """从末尾读至最后 n 行。异常长行最多返回 limit 字节并提示截断。"""
    if n <= 0:
        return []
    try:
        with open(path, "rb") as stream:
            pos = stream.seek(0, os.SEEK_END)
            chunks, lines = [], 0
            while pos and limit and lines <= n:
                size = min(pos, limit, 8192)
                pos -= size
                stream.seek(pos)
                block = stream.read(size)
                chunks.append(block)
                lines += block.count(b"\n")
                limit -= size
    except OSError:
        return []
    result = b"".join(reversed(chunks)).splitlines()
    if pos and len(result) <= n and result:
        result[0] = "…".encode() + result[0]
    return [line.decode("utf-8", "replace").rstrip() for line in result[-n:]]

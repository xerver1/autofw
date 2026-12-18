"""图形流水线的任务边界断点。仅显式续跑时读取，不改变旧适配器断点。"""
import hashlib
import json
from pathlib import Path

from .storage import atomic_json


def fingerprint(config, files):
    """分块读取原始脚本，连同版本、元数据和执行顺序一起比对。"""
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode())
    for filename in files:
        path = Path(filename)
        part = hashlib.sha256()
        digest.update(str(path).encode())
        try:
            with path.open("rb") as src:
                for chunk in iter(lambda: src.read(128 * 1024), b""):
                    part.update(chunk)
        except FileNotFoundError:
            digest.update(b"missing")
        else:
            digest.update(part.digest())
    return digest.hexdigest()


class FlowResume:
    def __init__(self, path, signature, resume):
        self.path = Path(path)
        self.signature = signature
        self.done = set()
        if resume:
            try:
                with self.path.open(encoding="utf-8") as src:
                    saved = json.load(src)
                if saved["signature"] != signature:
                    raise ValueError("配置或脚本已改变，请从头启动")
                self.done = set(saved["done"])
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"无法继续上次运行，请从头启动。{exc}") from exc
        self.save()

    def save(self):
        atomic_json(self.path, {"signature": self.signature, "done": sorted(self.done)})

    def complete(self, key):
        self.done.add(key)
        self.save()

    def finish(self, total):
        if len(self.done) == total:
            self.path.unlink(missing_ok=True)

"""start.bat 使用的依赖检查。仅在安装成功且关键模块能导入后记录指纹。"""
import hashlib
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def check(root, record=False):
    requirements = (root / "requirements.txt").read_bytes()
    marker = root / ".venv" / ".autofw-deps"
    stamp = hashlib.sha256(sys.version.encode() + requirements).hexdigest()
    if not record and (not marker.is_file() or marker.read_bytes() != stamp.encode()):
        return False
    import cv2
    import numpy
    import PIL.Image
    import rapidocr_onnxruntime
    if record:
        marker.write_bytes(stamp.encode())
    return True


if __name__ == "__main__":
    sys.exit(0 if check(ROOT, "--record" in sys.argv[1:]) else 1)

"""从根目录运行 python tests/verify.py。运行服务端测试时优先使用项目虚拟环境。"""
from pathlib import Path
import os
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
venv = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
python = str(venv) if venv.exists() else sys.executable


def run(*command):
    print("+", *command, flush=True)
    subprocess.run(command, cwd=ROOT, check=True)


if __name__ == "__main__":
    run(python, "-m", "pip", "check")
    run(python, "-m", "compileall", "-q", "core", "gui", "adapters", "tests", "main.py")
    run(python, "-m", "unittest", "discover", "-s", "tests", "-v")
    for suite in sorted((ROOT / "gui").glob("test_*.js")):
        run("node", str(suite))
    for suite in ("test_console", "test_editor", "test_tools"):
        run(sys.executable, "-u", "gui/" + suite + ".py")
    print("全部检查通过")

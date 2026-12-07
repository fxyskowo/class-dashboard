"""开机自启动 / 双击启动入口（.pyw 用 pythonw.exe 运行，不弹控制台）。

把工作目录切到项目根目录后，以包方式运行 app.main，避免相对导入失败。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(_ROOT)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from app.main import main  # noqa: E402

if __name__ == "__main__":
    main()

"""PyInstaller 入口（避免直接以 qum/__main__.py 作入口导致相对导入失败）。"""
from qum.app import main

if __name__ == "__main__":
    raise SystemExit(main())

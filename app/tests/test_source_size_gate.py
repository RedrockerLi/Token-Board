"""源码门禁（scripts/check_source_size.py）必须保持全绿。

该门禁同时作为 CTest 用例 ``source_size`` 运行；此处在 pytest 套件中直接执行，
确保 Python 测试入口同样守住源码规模与静默异常检查。
"""

from __future__ import annotations

import subprocess
import sys
import unittest

from app.tests.support import PROJECT_ROOT


class SourceSizeGateTest(unittest.TestCase):
    def test_source_size_gate_is_green(self) -> None:
        script = PROJECT_ROOT / "scripts" / "check_source_size.py"
        result = subprocess.run(
            [sys.executable, str(script), str(PROJECT_ROOT)],
            capture_output=True, text=True)
        self.assertEqual(
            result.returncode, 0,
            "source_size gate failed:\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")
        self.assertNotIn("silent except/pass", result.stderr)


if __name__ == "__main__":
    unittest.main()

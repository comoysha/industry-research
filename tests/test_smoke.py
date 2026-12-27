"""冒烟测试：确认包可正常导入且版本号非空。"""

import unittest

import industry_research


class SmokeTest(unittest.TestCase):
    def test_version_present(self) -> None:
        self.assertTrue(isinstance(industry_research.__version__, str))
        self.assertTrue(industry_research.__version__.strip())


if __name__ == "__main__":
    unittest.main()

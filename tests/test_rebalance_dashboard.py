"""Smoke-test both allocation policies through the Streamlit review entry."""

from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


@unittest.skipUnless(find_spec("streamlit"), "workbench extra required")
class RebalanceDashboardTests(unittest.TestCase):
    def test_demo_produces_reviewable_draft_and_downloads(self):
        from streamlit.testing.v1 import AppTest

        from atlaspm import rebalance_dashboard
        from atlaspm.rebalance_workbench import RunStore

        for policy in ("等权", "Quant 优化"):
            with self.subTest(policy=policy), TemporaryDirectory() as directory:
                store = RunStore(Path(directory) / "workbench.sqlite3")
                with patch.object(rebalance_dashboard, "RunStore", return_value=store):
                    app = AppTest.from_string(
                        "from atlaspm.rebalance_dashboard import main\nmain()",
                        default_timeout=30,
                    ).run()
                    self.assertFalse(app.exception, [error.message for error in app.exception])
                    selector = next(item for item in app.selectbox if item.label == "目标仓位计算")
                    selector.set_value(policy)
                    submit = next(item for item in app.button if item.label == "运行调仓演练")
                    submit.click().run()

                self.assertFalse(app.exception, [error.message for error in app.exception])
                self.assertTrue(app.dataframe)
                self.assertIn("下载 JSON 报告", [item.proto.label for item in app.get("download_button")])
                report = store.get(app.session_state["active_run"])
                self.assertIsNotNone(report)
                self.assertEqual(report["mode"], "demo")

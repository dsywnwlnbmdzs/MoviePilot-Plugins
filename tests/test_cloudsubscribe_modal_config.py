"""Regression guards for the MP v3 detail-modal and sidebar configuration routes."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "frontend/cloudsubscribe/src/components"


class ModalConfigTests(unittest.TestCase):
    def test_detail_popup_owns_its_configuration_navigation(self):
        page = (ROOT / "Page.vue").read_text(encoding="utf-8")
        self.assertIn('@click="openConfig"', page)
        self.assertNotIn("@click=\"emit('switch')\"", page)
        self.assertIn('v-model="configVisible"', page)
        self.assertIn(':is="configComponent"', page)
        self.assertIn('import("./Config.vue")', page)
        self.assertIn('pluginApi.platform.form(props.pluginId || "CloudSubscribe")', page)
        self.assertIn(':plugin-id="pluginId"', page)
        self.assertIn('@close="configVisible = false"', page)
        self.assertIn('notify("加载插件配置失败', page)

    def test_sidebar_retains_its_existing_configuration_route(self):
        page = (ROOT / "AppPage.vue").read_text(encoding="utf-8")
        self.assertIn('@click="openConfig"', page)
        self.assertIn('v-model="configVisible"', page)
        self.assertIn('import("./Config.vue")', page)
        self.assertIn('pluginApi.platform.form(props.pluginId)', page)


if __name__ == "__main__":
    unittest.main()

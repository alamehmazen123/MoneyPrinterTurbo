import sys
import unittest
from pathlib import Path

from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))


ROOT_DIR = Path(__file__).parent.parent.parent
WEBUI_MAIN = ROOT_DIR / "webui" / "Main.py"


class TestWebuiCombinedVideoSource(unittest.TestCase):
    """"Combine Pexels & Local" video source option (plan Part B). Uses AppTest to actually
    run webui/Main.py's script, same mechanism as test_webui_bgm.py/test_webui_logo.py —
    more reliable than driving the portal-rendered BaseWeb selectbox via browser automation."""

    def _widget_by_key(self, elements, key_prefix):
        widget = next(
            (
                item
                for item in elements
                if str(getattr(item, "key", "")) == key_prefix
                or str(getattr(item, "key", "")).startswith(f"{key_prefix}_")
            ),
            None,
        )
        self.assertIsNotNone(widget, f"widget not found: {key_prefix}")
        return widget

    def _open_app(self):
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=30)
        app.session_state["ui_language"] = "en"
        app.run()
        return app

    def _video_source_select(self, app):
        return self._widget_by_key(app.selectbox, "video_source_select")

    def test_combined_source_is_a_selectable_option(self):
        app = self._open_app()
        self._video_source_select(app).set_value("pexels_and_local").run()

        self.assertEqual([str(item.value) for item in app.exception], [])
        self.assertEqual(self._video_source_select(app).value, "pexels_and_local")

    def test_selecting_combined_source_reveals_local_uploader_and_caption(self):
        app = self._open_app()
        self._video_source_select(app).set_value("pexels_and_local").run()

        uploader = next(
            (
                item
                for item in app.file_uploader
                if str(getattr(item, "key", "")).startswith(
                    "local_video_materials_uploader"
                )
            ),
            None,
        )
        self.assertIsNotNone(uploader, "local uploader should render for combined source")
        self.assertTrue(
            any("Pexels" in c.value and "remaining" in c.value for c in app.caption)
        )

    def test_plain_local_source_does_not_show_combined_caption(self):
        """The combined-source explanatory caption must only show for "pexels_and_local", not
        for plain "local" — the two modes have different upload requirements (optional vs
        required)."""
        app = self._open_app()
        self._video_source_select(app).set_value("local").run()

        uploader = next(
            (
                item
                for item in app.file_uploader
                if str(getattr(item, "key", "")).startswith(
                    "local_video_materials_uploader"
                )
            ),
            None,
        )
        self.assertIsNotNone(uploader)
        self.assertFalse(
            any("remaining length" in c.value for c in app.caption)
        )

    def test_pexels_pixabay_coverr_sources_still_hide_the_uploader(self):
        for source in ("pexels", "pixabay", "coverr"):
            with self.subTest(source=source):
                app = self._open_app()
                self._video_source_select(app).set_value(source).run()

                uploader = next(
                    (
                        item
                        for item in app.file_uploader
                        if str(getattr(item, "key", "")).startswith(
                            "local_video_materials_uploader"
                        )
                    ),
                    None,
                )
                self.assertIsNone(uploader)


if __name__ == "__main__":
    unittest.main()

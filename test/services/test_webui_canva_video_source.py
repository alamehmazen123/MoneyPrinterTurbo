import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.services import canva as canva_service


ROOT_DIR = Path(__file__).parent.parent.parent
WEBUI_MAIN = ROOT_DIR / "webui" / "Main.py"


class TestWebuiCanvaVideoSource(unittest.TestCase):
    """The four Canva-involving video_source options (canva / canva_and_local /
    canva_and_pexels / canva_pexels_and_local). Uses AppTest, same mechanism as
    test_webui_video_source.py — and always mocks canva_service.is_connected so behavior
    doesn't depend on whether *this machine* happens to have a real Canva account connected."""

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

    def _local_uploader(self, app):
        return next(
            (
                item
                for item in app.file_uploader
                if str(getattr(item, "key", "")).startswith(
                    "local_video_materials_uploader"
                )
            ),
            None,
        )

    def test_all_four_canva_sources_are_selectable_without_error(self):
        for source in (
            "canva",
            "canva_and_local",
            "canva_and_pexels",
            "canva_pexels_and_local",
        ):
            with self.subTest(source=source):
                with patch.object(canva_service, "is_connected", return_value=True):
                    app = self._open_app()
                    self._video_source_select(app).set_value(source).run()

                self.assertEqual([str(item.value) for item in app.exception], [])
                self.assertEqual(self._video_source_select(app).value, source)

    def test_not_connected_shows_warning_instead_of_help_caption(self):
        with patch.object(canva_service, "is_connected", return_value=False):
            app = self._open_app()
            self._video_source_select(app).set_value("canva").run()

        self.assertTrue(any("Canva" in w.value for w in app.warning))
        self.assertFalse(any("Ken-Burns" in c.value for c in app.caption))

    def test_connected_shows_help_caption_instead_of_warning(self):
        with patch.object(canva_service, "is_connected", return_value=True):
            app = self._open_app()
            self._video_source_select(app).set_value("canva").run()

        self.assertFalse(any("Canva" in w.value for w in app.warning))
        self.assertTrue(any("Ken-Burns" in c.value for c in app.caption))

    def test_local_only_combos_show_the_uploader(self):
        for source in ("canva_and_local", "canva_pexels_and_local"):
            with self.subTest(source=source):
                with patch.object(canva_service, "is_connected", return_value=True):
                    app = self._open_app()
                    self._video_source_select(app).set_value(source).run()

                self.assertIsNotNone(self._local_uploader(app))

    def test_pure_canva_and_canva_pexels_hide_the_uploader(self):
        for source in ("canva", "canva_and_pexels"):
            with self.subTest(source=source):
                with patch.object(canva_service, "is_connected", return_value=True):
                    app = self._open_app()
                    self._video_source_select(app).set_value(source).run()

                self.assertIsNone(self._local_uploader(app))


if __name__ == "__main__":
    unittest.main()

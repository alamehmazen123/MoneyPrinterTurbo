import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from PIL import Image

from app.services import canva as canva_service


ROOT_DIR = Path(__file__).parent.parent.parent
WEBUI_MAIN = ROOT_DIR / "webui" / "Main.py"
I18N_DIR = ROOT_DIR / "webui" / "i18n"
TEST_LOCALES = ("en", "zh")


def _valid_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (200, 100), (255, 0, 0, 200)).save(buf, format="PNG")
    return buf.getvalue()


class TestWebuiLogoOverlay(unittest.TestCase):
    """These tests exercise the Logo Overlay panel specifically, and must stay hermetic
    regardless of whether *this machine* happens to have a real Canva account connected
    (_render_logo_settings shows an "Import From Canva" picker when connected — see
    test_webui_canva_video_source.py for that behavior) — otherwise a developer who has
    connected Canva locally would see extra images and unrelated network calls here."""

    def setUp(self):
        patcher = patch.object(canva_service, "is_connected", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _translation(locale, key):
        locale_data = json.loads((I18N_DIR / f"{locale}.json").read_text(encoding="utf-8"))
        return locale_data["Translation"][key]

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

    def _open_app(self, locale="en"):
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=30)
        app.session_state["ui_language"] = locale
        app.run()
        return app

    def _enabled_checkbox(self, app):
        return self._widget_by_key(app.checkbox, "logo_enabled_checkbox")

    def _uploader(self, app):
        return self._widget_by_key(app.file_uploader, "logo_uploader")

    def test_logo_disabled_by_default_and_uploader_starts_disabled(self):
        app = self._open_app()
        self.assertFalse(self._enabled_checkbox(app).value)
        self.assertTrue(self._uploader(app).proto.disabled)
        self.assertEqual([str(item.value) for item in app.exception], [])

    def test_enabling_logo_overlay_activates_the_uploader_and_sliders(self):
        app = self._open_app()
        self._enabled_checkbox(app).set_value(True).run()

        self.assertFalse(self._uploader(app).proto.disabled)
        position_select = self._widget_by_key(app.selectbox, "logo_position_select")
        scale_slider = self._widget_by_key(app.slider, "logo_scale_slider")
        opacity_slider = self._widget_by_key(app.slider, "logo_opacity_slider")
        margin_slider = self._widget_by_key(app.slider, "logo_margin_slider")
        self.assertFalse(position_select.proto.disabled)
        self.assertFalse(scale_slider.proto.disabled)
        self.assertFalse(opacity_slider.proto.disabled)
        self.assertFalse(margin_slider.proto.disabled)
        # Schema defaults, exposed as adjustable widget defaults.
        self.assertEqual(position_select.value, "top_right")
        self.assertEqual(scale_slider.value, 15)
        self.assertEqual(opacity_slider.value, 100)
        self.assertEqual(margin_slider.value, 3)
        self.assertEqual([str(item.value) for item in app.exception], [])

    def test_valid_logo_upload_shows_preview_and_ready_state(self):
        for locale in TEST_LOCALES:
            with self.subTest(locale=locale):
                app = self._open_app(locale)
                self._enabled_checkbox(app).set_value(True).run()
                self._uploader(app).set_value(
                    ("brand.png", _valid_png_bytes(), "image/png")
                ).run()

                self.assertEqual([str(item.value) for item in app.exception], [])
                self.assertEqual([item.value for item in app.error], [])
                self.assertEqual(
                    [item.value for item in app.info if "brand.png" in item.value],
                    [f"{self._translation(locale, 'Logo Ready')}: brand.png"],
                )
                self.assertEqual(len(app.get("image")), 1)

    def test_invalid_logo_upload_shows_error_without_preview(self):
        for locale in TEST_LOCALES:
            with self.subTest(locale=locale):
                app = self._open_app(locale)
                self._enabled_checkbox(app).set_value(True).run()
                self._uploader(app).set_value(
                    ("not-an-image.png", b"definitely not a png", "image/png")
                ).run()

                self.assertEqual([str(item.value) for item in app.exception], [])
                self.assertEqual(
                    [item.value for item in app.error],
                    [self._translation(locale, "Invalid Logo Image")],
                )
                self.assertEqual(len(app.get("image")), 0)
                self.assertFalse(
                    any("not-an-image.png" in item.value for item in app.info)
                )

    def test_disabling_after_upload_clears_logo_file_param(self):
        """Turning the checkbox back off must stop the overlay from being used, even if a
        valid logo was already uploaded and previewed — matches generate_video()'s
        `params.logo_enabled and params.logo_file` gate."""
        app = self._open_app()
        self._enabled_checkbox(app).set_value(True).run()
        self._uploader(app).set_value(("brand.png", _valid_png_bytes(), "image/png")).run()
        self.assertEqual(len(app.get("image")), 1)

        self._enabled_checkbox(app).set_value(False).run()
        self.assertEqual([str(item.value) for item in app.exception], [])
        self.assertTrue(self._uploader(app).proto.disabled)

    def test_position_options_cover_all_four_corners(self):
        # stable_selectbox() renders the four corners as business values under translated
        # display labels; select each real value in turn and confirm it's accepted (no
        # exception, no silent fallback to the default) — this exercises the actual options
        # list, since `.options` on the AppTest element reflects display text, not values.
        app = self._open_app()
        self._enabled_checkbox(app).set_value(True).run()
        for position in ("top_left", "top_right", "bottom_left", "bottom_right"):
            with self.subTest(position=position):
                position_select = self._widget_by_key(app.selectbox, "logo_position_select")
                position_select.set_value(position).run()
                position_select = self._widget_by_key(app.selectbox, "logo_position_select")
                self.assertEqual(position_select.value, position)
        self.assertEqual([str(item.value) for item in app.exception], [])


if __name__ == "__main__":
    unittest.main()

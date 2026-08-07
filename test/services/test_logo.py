import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import UUID
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from PIL import Image

from app.services import logo


def _png_bytes(size=(64, 32), color=(255, 0, 0, 128)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _UnseekableUpload(io.BytesIO):
    def seek(self, *args, **kwargs):
        raise OSError("stream is not seekable")


class _TextUpload(io.BytesIO):
    def read(self, *args, **kwargs):
        return "not binary"


class TestLogoService(unittest.TestCase):
    def test_sanitize_upload_filename_strips_directory_components(self):
        self.assertEqual(
            logo.sanitize_upload_filename("../../my logo.png"), "my logo.png"
        )
        self.assertEqual(
            logo.sanitize_upload_filename("windows\\path\\brand.PNG"), "brand.PNG"
        )

    def test_sanitize_upload_filename_accepts_common_image_formats(self):
        for extension in logo.SUPPORTED_LOGO_EXTENSIONS:
            filename = f"logo{extension.upper()}"
            with self.subTest(filename=filename):
                self.assertEqual(logo.sanitize_upload_filename(filename), filename)

    def test_sanitize_upload_filename_rejects_invalid_names_and_extensions(self):
        for filename in (
            "",
            "   ",
            ".",
            "..",
            "logo.mp4",
            "logo.png\x00",
            "CON.png",
            "lpt1.jpg",
            "bad:name.png",
            "bad?.webp",
            ".logo-upload-pending.png",
            "logo.png.",
        ):
            with self.subTest(filename=filename):
                with self.assertRaises(logo.LogoUploadError):
                    logo.sanitize_upload_filename(filename)

    def test_validate_logo_upload_checks_image_without_persisting_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = io.BytesIO(_png_bytes())
            with patch.object(logo, "uploaded_logo_dir", return_value=temp_dir):
                validated_name = logo.validate_logo_upload("preview.png", source)

            self.assertEqual(validated_name, "preview.png")
            self.assertEqual(os.listdir(temp_dir), [])

    def test_save_logo_upload_uses_atomic_storage_directory_write(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = io.BytesIO(_png_bytes())
            with (
                patch.object(logo, "uploaded_logo_dir", return_value=temp_dir),
                patch.object(
                    logo,
                    "uuid4",
                    return_value=UUID("4fca18fc-e734-4f3a-a824-777a40d45c8c"),
                ),
            ):
                saved_path = logo.save_logo_upload("brand.png", source)

            self.assertEqual(
                saved_path,
                os.path.join(temp_dir, "4fca18fce7344f3aa824777a40d45c8c.png"),
            )
            self.assertTrue(os.path.exists(saved_path))
            self.assertEqual(
                [name for name in os.listdir(temp_dir) if name.startswith(".logo-upload-")],
                [],
            )
            self.assertEqual(source.tell(), 0)

    def test_staging_rejects_empty_unseekable_and_non_binary_uploads(self):
        invalid_sources = (
            (io.BytesIO(b""), "logo file is empty"),
            (_UnseekableUpload(b"image"), "not seekable"),
            (_TextUpload(b"image"), "must be binary"),
        )
        for source, expected_error in invalid_sources:
            with self.subTest(expected_error=expected_error):
                with tempfile.TemporaryDirectory() as temp_dir:
                    with patch.object(logo, "uploaded_logo_dir", return_value=temp_dir):
                        with self.assertRaisesRegex(logo.LogoUploadError, expected_error):
                            logo.save_logo_upload("invalid.png", source)
                    self.assertEqual(os.listdir(temp_dir), [])
            self.assertEqual(source.tell(), 0)

    def test_validate_logo_upload_rejects_non_image_and_cleans_temp_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(logo, "uploaded_logo_dir", return_value=temp_dir):
                with self.assertRaises(logo.LogoUploadError):
                    logo.validate_logo_upload("invalid.png", io.BytesIO(b"not-an-image"))

            self.assertEqual(os.listdir(temp_dir), [])

    def test_save_logo_upload_rejects_oversized_file_and_cleans_temp_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(logo, "uploaded_logo_dir", return_value=temp_dir),
                patch.object(logo, "MAX_LOGO_UPLOAD_BYTES", 4),
            ):
                with self.assertRaises(logo.LogoUploadError):
                    logo.save_logo_upload("large.png", io.BytesIO(b"12345"))

            self.assertEqual(os.listdir(temp_dir), [])

    def test_save_logo_upload_rejects_invalid_image_before_replacing_target(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target_bytes = _png_bytes()
            with (
                patch.object(logo, "uploaded_logo_dir", return_value=temp_dir),
                patch.object(
                    logo,
                    "uuid4",
                    return_value=UUID("4fca18fc-e734-4f3a-a824-777a40d45c8c"),
                ),
            ):
                existing_path = logo.save_logo_upload("brand.png", io.BytesIO(target_bytes))

            with (
                patch.object(logo, "uploaded_logo_dir", return_value=temp_dir),
                patch.object(
                    logo,
                    "_validate_image",
                    side_effect=logo.LogoUploadError("invalid image"),
                ),
                patch.object(
                    logo,
                    "uuid4",
                    return_value=UUID("4fca18fc-e734-4f3a-a824-777a40d45c8c"),
                ),
            ):
                with self.assertRaises(logo.LogoUploadError):
                    logo.save_logo_upload("brand.png", io.BytesIO(b"broken-file"))

            # Validation failure happens before the atomic replace — the previously saved
            # (unrelated, immutable UUID-keyed) file must be untouched.
            self.assertEqual(Path(existing_path).read_bytes(), target_bytes)

    def test_same_original_filename_creates_immutable_storage_keys(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            generated_uuids = [
                UUID("11111111-1111-4111-8111-111111111111"),
                UUID("22222222-2222-4222-8222-222222222222"),
            ]
            with (
                patch.object(logo, "uploaded_logo_dir", return_value=temp_dir),
                patch.object(logo, "uuid4", side_effect=generated_uuids),
            ):
                first_path = logo.save_logo_upload("shared.png", io.BytesIO(_png_bytes()))
                second_path = logo.save_logo_upload(
                    "shared.png", io.BytesIO(_png_bytes(color=(0, 255, 0, 255)))
                )

            self.assertNotEqual(first_path, second_path)
            self.assertTrue(os.path.exists(first_path))
            self.assertTrue(os.path.exists(second_path))

    def test_save_normalizes_extension_and_maps_storage_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(logo, "uploaded_logo_dir", return_value=temp_dir),
                patch.object(
                    logo,
                    "uuid4",
                    return_value=UUID("4fca18fc-e734-4f3a-a824-777a40d45c8c"),
                ),
            ):
                saved_path = logo.save_logo_upload("UPPER.WEBP", io.BytesIO(_png_bytes()))
            # PIL happily encodes a PNG payload regardless of the claimed extension; this test
            # only checks filename normalization, not format transcoding.
            self.assertTrue(saved_path.endswith(".webp"))

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(logo, "uploaded_logo_dir", return_value=temp_dir),
                patch.object(logo.os, "replace", side_effect=OSError("disk full")),
            ):
                with self.assertRaises(logo.LogoServiceError):
                    logo.save_logo_upload("brand.png", io.BytesIO(_png_bytes()))
            self.assertEqual(os.listdir(temp_dir), [])

    def test_resolve_and_list_reflect_uploaded_directory_contents(self):
        with tempfile.TemporaryDirectory() as uploaded_dir:
            Path(uploaded_dir, "a-brand.png").write_bytes(_png_bytes())
            Path(uploaded_dir, "b-brand.webp").write_bytes(_png_bytes())
            Path(uploaded_dir, ".logo-upload-pending.png").write_bytes(_png_bytes())
            Path(uploaded_dir, "not-a-logo.txt").write_bytes(b"ignore me")

            with patch.object(logo, "uploaded_logo_dir", return_value=uploaded_dir):
                resolved = logo.resolve_logo_file(
                    os.path.join(uploaded_dir, "a-brand.png")
                )
                listed = logo.list_logo_files()

            self.assertEqual(
                resolved, os.path.realpath(os.path.join(uploaded_dir, "a-brand.png"))
            )
            self.assertEqual(
                [os.path.basename(file_path) for file_path in listed],
                ["a-brand.png", "b-brand.webp"],
            )

    def test_resolve_logo_file_rejects_path_outside_uploaded_directory(self):
        with (
            tempfile.TemporaryDirectory() as uploaded_dir,
            tempfile.TemporaryDirectory() as outside_dir,
        ):
            outside_file = Path(outside_dir, "escape.png")
            outside_file.write_bytes(_png_bytes())

            with patch.object(logo, "uploaded_logo_dir", return_value=uploaded_dir):
                with self.assertRaises(ValueError):
                    logo.resolve_logo_file(str(outside_file))


if __name__ == "__main__":
    unittest.main()

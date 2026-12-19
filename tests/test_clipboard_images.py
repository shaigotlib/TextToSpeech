"""Image extraction from a copied selection: HTML (Word/Outlook temp files, data: URIs), RTF \\pict,
ordering, caps, and the guarantee that remote (http/https/UNC) images are never fetched."""

import base64
import os
import shutil
import tempfile
import unittest
from unittest import mock

import win32con

from src import clipboard_images as ci
from src.clipboard_images import ImagePart, TextPart, build_parts
from src.image_utils import (
    MAX_LONG_EDGE,
    bmp_to_png,
    dib_to_bmp,
    image_size,
    make_image,
    prepare_for_upload,
    sniff_format,
)
from src.text_capturer import CLIPBOARD_SENTINEL, TextCapturer
from tests.image_fixtures import cf_html, dib_bytes, png_bytes, rtf_with_pictures
from tests.test_clipboard_backup import CF_DIB, CF_HTML, CF_PNG, CF_RTF, FakeClipboard, utf16z


def data_uri(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()


def kinds(parts):
    return [("text", p.text) if isinstance(p, TextPart) else ("image", p.image.source if p.image else p.reason, p.alt)
            for p in parts]


class TempDirMixin:
    def make_tmp(self):
        d = tempfile.mkdtemp(prefix="tts_img_")
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def write(self, d, name, data):
        path = os.path.join(d, name)
        with open(path, "wb") as f:
            f.write(data)
        return "file:///" + path.replace("\\", "/")


class TestImageUtils(unittest.TestCase):
    def test_sniff_and_size(self):
        png = png_bytes(300, 120)
        self.assertEqual(sniff_format(png), "png")
        self.assertEqual(image_size(png), (300, 120))
        bmp = dib_to_bmp(dib_bytes(90, 70))
        self.assertEqual(sniff_format(bmp), "bmp")
        self.assertEqual(image_size(bmp), (90, 70))
        gif = b"GIF89a" + (500).to_bytes(2, "little") + (40).to_bytes(2, "little") + b"\x00" * 10
        self.assertEqual(image_size(gif), (500, 40))
        # Minimal JPEG header with an SOF0 segment.
        jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" \
               b"\xff\xc0\x00\x11\x08\x01\x2c\x02\x58\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01"
        self.assertEqual(sniff_format(jpeg), "jpeg")
        self.assertEqual(image_size(jpeg), (600, 300))

    def test_dib_to_png_round_trip(self):
        png = bmp_to_png(dib_to_bmp(dib_bytes(80, 66)))
        self.assertEqual(image_size(png), (80, 66))
        try:
            from PIL import Image
        except ImportError:
            return
        import io

        with Image.open(io.BytesIO(png)) as im:
            self.assertEqual(im.getpixel((5, 5))[:3], (200, 20, 10))  # BGR in the DIB -> RGB

    def test_too_small(self):
        self.assertTrue(make_image(png_bytes(63, 200), "x").too_small)
        self.assertTrue(make_image(png_bytes(200, 40), "x").too_small)
        self.assertFalse(make_image(png_bytes(64, 64), "x").too_small)

    def test_prepare_for_upload_downscales_to_1568(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow not installed")
        big = make_image(png_bytes(3000, 1000), "x")
        media, data = prepare_for_upload(big)
        self.assertEqual(media, "image/png")
        self.assertEqual(max(image_size(data)), MAX_LONG_EDGE)
        small = make_image(png_bytes(800, 400), "x")
        self.assertEqual(prepare_for_upload(small), ("image/png", small.data))  # unchanged
        bmp = make_image(dib_to_bmp(dib_bytes(100, 100)), "clipboard")
        self.assertEqual(prepare_for_upload(bmp)[0], "image/png")

    def test_prepare_for_upload_without_pillow(self):
        with mock.patch.dict("sys.modules", {"PIL": None}):
            small = make_image(png_bytes(200, 100), "x")
            self.assertEqual(prepare_for_upload(small), ("image/png", small.data))
            media, data = prepare_for_upload(make_image(dib_to_bmp(dib_bytes(100, 90)), "clipboard"))
            self.assertEqual((media, image_size(data)), ("image/png", (100, 90)))
            self.assertIsNone(prepare_for_upload(make_image(b"\x01\x00\x00\x00" + b"\x00" * 36 + b" EMF" + b"\x00" * 40, "rtf")))


class TestHtmlExtraction(TempDirMixin, unittest.TestCase):
    def test_word_temp_files_and_data_uris_in_order(self):
        d = self.make_tmp()
        src1 = self.write(d, "clip_image001.png", png_bytes(600, 300, 1))
        html = cf_html(
            "<p class=MsoNormal>See the flow below:</p>"
            "<!--[if gte vml 1]><v:imagedata src=\"" + src1 + "\" o:title=\"\"/><![endif]-->"
            f"<![if !vml]><img width=602 height=301 src=\"{src1}\" alt=\"Flowchart\"><![endif]>"
            "<p class=MsoNormal>Then save.</p>"
            f"<p><img src=\"{data_uri(png_bytes(200, 100, 2))}\"> Done.</p>"
            "<style>p {color: red}</style>"
        )
        parts = build_parts("See the flow below: Then save. Done.", html, None)
        self.assertEqual(
            kinds(parts),
            [("text", "See the flow below:"), ("image", "html-file", "Flowchart"), ("text", "Then save."),
             ("image", "data-uri", ""), ("text", "Done.")],
        )
        self.assertEqual((parts[1].image.width, parts[1].image.height), (600, 300))

    def test_remote_images_are_never_fetched(self):
        html = cf_html(
            '<p>The system has three layers.</p><img src="https://example.com/arch.png" alt="Architecture diagram">'
            '<img src="http://example.com/logo.png" width=16 height=16><p>Requests enter through the gateway.</p>'
        )
        with mock.patch("builtins.open", side_effect=AssertionError("no file or URL may be opened")), \
                mock.patch("socket.create_connection", side_effect=AssertionError("no network")), \
                mock.patch("socket.getaddrinfo", side_effect=AssertionError("no network")):
            parts = build_parts("x", html, None)
        self.assertEqual(
            kinds(parts),
            [("text", "The system has three layers."), ("image", "remote", "Architecture diagram"),
             ("text", "Requests enter through the gateway.")],
        )  # the 16x16 remote icon is skipped

    def test_unc_and_host_file_urls_are_not_opened(self):
        for src in ("file://server/share/a.png", "file:////server/share/a.png", "file:///\\\\server\\a.png"):
            with self.subTest(src=src):
                self.assertIsNone(ci.local_path_from_file_url(src))
                with mock.patch("builtins.open", side_effect=AssertionError("network share opened")):
                    parts = build_parts("t", cf_html(f'<p>t</p><img src="{src}">'), None)
                self.assertEqual(kinds(parts)[1], ("image", "missing", ""))

    def test_missing_temp_file_falls_back_to_rtf_picture(self):
        d = self.make_tmp()
        present = self.write(d, "clip_image001.png", png_bytes(300, 200, 1))
        missing = "file:///" + os.path.join(d, "clip_image003.png").replace("\\", "/")
        rtf_png = png_bytes(400, 250, 9)
        html = cf_html(f'<p>A</p><img src="{missing}"><p>B</p><img src="{present}"><p>C</p>')
        rtf = rtf_with_pictures(("png", rtf_png))
        parts = build_parts("A B C", html, rtf)
        self.assertEqual([k[:2] for k in kinds(parts)],
                         [("text", "A"), ("image", "rtf"), ("text", "B"), ("image", "html-file"), ("text", "C")])
        self.assertEqual(parts[1].image.data, rtf_png)

    def test_caps_five_images_and_skip_icons(self):
        imgs = "".join(f'<p>t{i}</p><img src="{data_uri(png_bytes(120, 90, i))}">' for i in range(7))
        icon = f'<img src="{data_uri(png_bytes(32, 32, 99))}">'
        parts = build_parts("x", cf_html(icon + imgs), None)
        images = [p for p in parts if isinstance(p, ImagePart)]
        self.assertEqual(len(images), 7)  # the 32x32 icon is gone
        self.assertEqual(sum(p.image is not None for p in images), 5)
        self.assertEqual([p.reason for p in images[5:]], ["cap", "cap"])

    def test_no_images_means_plain_text_path(self):
        self.assertIsNone(build_parts("Hello", cf_html("<p>Hello</p>"), b"{\\rtf1 Hello}"))
        self.assertIsNone(build_parts("Hello", None, None))
        only_icon = cf_html(f'<p>Hi</p><img src="{data_uri(png_bytes(16, 16))}">')
        self.assertIsNone(build_parts("Hi", only_icon, None))


class TestRtfExtraction(unittest.TestCase):
    def test_pictures_in_order_and_nonshppict_ignored(self):
        a, b = png_bytes(100, 100, 1), png_bytes(120, 100, 2)
        pics = ci.rtf_pictures(rtf_with_pictures(("png", a), ("emf", b"\x01" * 50), ("png", b)))
        self.assertEqual([k for k, _ in pics], ["png", "emf", "png"])
        self.assertEqual(pics[0][1], a)
        self.assertIsNone(pics[1][1])
        self.assertEqual(pics[2][1], b)

    def test_rtf_only_source_reads_images_after_the_text(self):
        parts = build_parts("WordPad text", None, rtf_with_pictures(("png", png_bytes(100, 100)), ("emf", b"\x01")))
        self.assertEqual(kinds(parts), [("text", "WordPad text"), ("image", "rtf", ""), ("image", "unsupported", "")])


class TestCapturerImages(TempDirMixin, unittest.TestCase):
    def capture(self, copied, before=None):
        cb = FakeClipboard(before or {CF_UNICODETEXT_KEY: utf16z("previous")})
        cap = TextCapturer(clipboard_api=cb)

        def fake_copy(combo=None):
            cb.data = dict(copied)

        with mock.patch.object(cap, "send_copy_keys", side_effect=fake_copy), \
                mock.patch.object(cap, "release_hotkey_keys"), \
                mock.patch.object(cap, "get_foreground_process_name", return_value="WINWORD.EXE"), \
                mock.patch.object(cap, "get_foreground_window_info", return_value=(1, "OpusApp", "")):
            text = cap.get_selected_text(timeout_ms=300)
        return cap, cb, text

    def test_selection_with_images_exposes_ordered_parts_and_restores_clipboard(self):
        html = cf_html(f'<p>Before</p><img src="{data_uri(png_bytes(200, 100))}" alt="Chart"><p>After</p>')
        cap, cb, text = self.capture({CF_UNICODETEXT_KEY: utf16z("Before After"), CF_HTML: html})
        self.assertEqual(text, "Before After")
        self.assertEqual(kinds(cap.last_image_parts),
                         [("text", "Before"), ("image", "data-uri", "Chart"), ("text", "After")])
        self.assertEqual(cb.data, {CF_UNICODETEXT_KEY: utf16z("previous")})

    def test_plain_text_selection_has_no_image_parts(self):
        cap, _, text = self.capture({CF_UNICODETEXT_KEY: utf16z("Just text"), CF_HTML: cf_html("<p>Just text</p>")})
        self.assertEqual(text, "Just text")
        self.assertIsNone(cap.last_image_parts)

    def test_image_only_copy_without_text(self):
        cap, _, text = self.capture({CF_PNG: png_bytes(300, 200), CF_DIB: dib_bytes(300, 200)})
        self.assertEqual(text, "")
        self.assertEqual(len(cap.last_image_parts), 1)
        self.assertEqual(cap.last_image_parts[0].image.fmt, "png")

    def test_clipboard_image_is_read_without_writing(self):
        for data, fmt in (({CF_PNG: png_bytes(300, 200), CF_DIB: dib_bytes(300, 200)}, "png"),
                          ({CF_DIB: dib_bytes(120, 80)}, "bmp"),
                          ({CF_HTML: cf_html(f'<img src="{data_uri(png_bytes(90, 90))}">')}, "png")):
            with self.subTest(fmt=fmt):
                cb = FakeClipboard(data)
                cb.empty = mock.Mock(side_effect=AssertionError("Ctrl+Alt+I must not write the clipboard"))
                cb.set_bytes = mock.Mock(side_effect=AssertionError("Ctrl+Alt+I must not write the clipboard"))
                img = TextCapturer(clipboard_api=cb).get_clipboard_image()
                self.assertEqual(img.fmt, fmt)
                self.assertEqual(cb.data, data)
        self.assertIsNone(TextCapturer(clipboard_api=FakeClipboard({CF_UNICODETEXT_KEY: utf16z("t")})).get_clipboard_image())
        self.assertNotEqual(CLIPBOARD_SENTINEL, "")


CF_UNICODETEXT_KEY = win32con.CF_UNICODETEXT


if __name__ == "__main__":
    unittest.main()

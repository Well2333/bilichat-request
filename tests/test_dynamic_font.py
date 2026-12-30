"""离线运行: PYTHONPATH=src python -m unittest discover -s tests"""

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.async_api import async_playwright

from bilichat_request.functions.render import dynamic_font
from bilichat_request.model.config import Config


class DynamicFontConfigTests(unittest.TestCase):
    def test_font_config(self):
        assert Config().dynamic_font == ""
        for key in ("dynamic_font", "bilichat_dynamic_font"):
            assert Config.model_validate({key: "我的字体.ttf"}).dynamic_font == "我的字体.ttf"

    def test_local_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "font"
            directory.mkdir()
            other = Path(tmp) / "outside.ttf"
            other.touch()
            for name in ("../outside.ttf", str(other), r"..\outside.ttf", "https://example.org/x.ttf", "missing.ttf"):
                assert dynamic_font._local_font(directory, name) is None
            for name in ("字体.TTF", "test.woff", "test.woff2", "test.otf"):
                (directory / name).touch()
                assert dynamic_font._local_font(directory, name) == directory / name
            (directory / "other.txt").touch()
            assert dynamic_font._local_font(directory, "other.txt") is None
            try:
                (directory / "link.ttf").symlink_to(other)
            except (NotImplementedError, OSError):
                return  # 部分系统不允许创建符号链接
            assert dynamic_font._local_font(directory, "link.ttf") is None


class DynamicFontBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        pw = await async_playwright().start()
        self.addAsyncCleanup(pw.stop)
        chrome = shutil.which("chromium") or pw.chromium.executable_path
        if not await asyncio.to_thread(Path(chrome).is_file):
            self.skipTest("需要先运行 playwright install chromium")
        browser = await pw.chromium.launch(executable_path=chrome)
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page()
        await self.page.route("**/*", lambda route: route.abort())
        await self.page.set_content('<div style="font: 30px serif"><span>iiiiiiiiiiiiii</span></div><p>outside</p>')
        self.card = await self.page.query_selector("div")
        self.text = self.page.locator("span")

    async def test_local_font_changes_text_width_before_screenshot(self):
        font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
        if not await asyncio.to_thread(font.is_file):
            self.skipTest("需要本地 DejaVu Sans Mono 字体")
        name = "测试 ' 字体.ttf"
        shutil.copyfile(font, self.directory / name)
        before = await self.text.bounding_box()
        await dynamic_font.apply_dynamic_font(self.page, self.card, self.directory, name)
        after = await self.text.bounding_box()
        assert before["width"] != after["width"]
        assert await self.page.evaluate('document.fonts.check("30px BiliChatDynamic")')
        assert "BiliChatDynamic" not in await self.page.locator("p").evaluate("el => getComputedStyle(el).fontFamily")
        assert await self.page.screenshot()

    async def test_unavailable_font_keeps_page_font(self):
        (self.directory / "bad.ttf").write_bytes(b"broken")
        for name in ("", "missing.ttf", "bad.ttf"):
            await dynamic_font.apply_dynamic_font(self.page, self.card, self.directory, name)
            assert await self.text.evaluate("el => getComputedStyle(el).fontFamily") == "serif"

    async def test_timeout_does_not_apply_late_font(self):
        (self.directory / "stuck.ttf").touch()
        await self.page.evaluate(
            "() => { FontFace.prototype.load = () => new Promise(resolve => window.release = resolve) }"
        )
        with patch.object(dynamic_font, "FONT_TIMEOUT_MS", 30):
            await asyncio.wait_for(
                dynamic_font.apply_dynamic_font(self.page, self.card, self.directory, "stuck.ttf"), timeout=1
            )
        await self.page.evaluate("window.release(true)")
        assert await self.text.evaluate("el => getComputedStyle(el).fontFamily") == "serif"
        assert await self.page.evaluate("document.fonts.size") == 0
        assert await self.page.screenshot()

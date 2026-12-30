"""离线运行: PYTHONPATH=src python -m unittest discover -s tests"""

import asyncio
import shutil
import tempfile
import unittest
from base64 import b64encode
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, Mock, patch

from playwright.async_api import async_playwright

from bilichat_request import config as settings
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


class FontRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_main_frame_font_requests_are_served(self):
        for resource, origin, parent in (
            ("fetch", "https://example.org", None),
            ("xhr", "https://example.org", None),
            ("font", "https://other.example.org", None),
            ("font", "https://example.org", Mock()),
        ):
            with self.subTest(resource=resource, origin=origin, parent=parent):
                route = Mock(abort=AsyncMock(), fulfill=AsyncMock())
                route.request.method = "GET"
                route.request.resource_type = resource
                route.request.headers = {"origin": origin}
                route.request.frame.url = "https://example.org/card"
                route.request.frame.parent_frame = parent
                await dynamic_font._serve_font(route, Path("example.ttf"))
                route.abort.assert_awaited_once()
                route.fulfill.assert_not_awaited()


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
        assert await self.page.evaluate("""() => [...document.fonts].some(
            f => f.family === "BiliChatDynamic" && f.status === "loaded")""")
        assert "BiliChatDynamic" in await self.text.evaluate("el => getComputedStyle(el).fontFamily")
        # 用同一文件独立渲染参照，不把任意宽度变化当成成功。
        actual, expected = await self.text.evaluate(
            """async (el, data) => {
            const ref = new FontFace("Reference", Uint8Array.from(atob(data), c => c.charCodeAt(0)));
            document.fonts.add(await ref.load());
            const width = () => el.getBoundingClientRect().width;
            const actual = width();
            const previous = el.style.fontFamily;
            try {
                el.style.fontFamily = "Reference";
                el.getBoundingClientRect();
                await document.fonts.ready;
                return [actual, width()];
            } finally {
                el.style.fontFamily = previous;
            }
        }""",
            b64encode(font.read_bytes()).decode(),
        )
        self.assertEqual(actual, expected)
        assert "BiliChatDynamic" not in await self.page.locator("p").evaluate("el => getComputedStyle(el).fontFamily")
        assert await self.page.screenshot()

    async def test_new_config_and_legacy_font(self):
        font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
        if not font.is_file():
            self.skipTest("需要本地 DejaVu Sans Mono 字体")
        directory = self.directory / "font"
        directory.mkdir()
        shutil.copyfile(font, directory / "example.ttf")
        self.addCleanup(settings.set_config, settings.config)
        settings.set_config(Config(data_path=str(self.directory), dynamic_font="example.ttf"))
        await dynamic_font.register_page_fonts(self.page)
        await self.page.evaluate("""async () => {
            const face = new FontFace("Legacy", 'url("https://fonts.bbot/?name=example.ttf")');
            document.fonts.add(await face.load());
        }""")
        await dynamic_font.prepare_card(self.page, self.card, monotonic() + 10)
        assert await self.page.evaluate("[...document.fonts].map(f => f.family).sort()") == [
            "BiliChatDynamic",
            "Legacy",
        ]

    async def test_card_waits_for_layout(self):
        await self.page.evaluate("""() => {
            Object.defineProperty(document.fonts, 'ready', {value: new Promise(resolve => {
                window.finishLayout = () => { document.querySelector("div").style.height = "150px"; resolve(); };
            })});
        }""")
        task = asyncio.create_task(dynamic_font.prepare_card(self.page, self.card, monotonic() + 5))
        await asyncio.sleep(0.1)
        assert not task.done()
        await self.page.evaluate("finishLayout()")
        await asyncio.wait_for(task, 2)
        assert (await self.card.bounding_box())["height"] == 150

    async def test_short_budget_preserves_capture_time(self):
        self.addCleanup(settings.set_config, settings.config)
        settings.set_config(Config(dynamic_font="example.ttf"))
        with patch.object(dynamic_font, "apply_dynamic_font") as apply:
            await dynamic_font.prepare_card(self.page, self.card, monotonic() + 1)
            apply.assert_not_awaited()
            await dynamic_font.prepare_card(self.page, self.card, monotonic() + 3)
            assert 0 < apply.await_args.args[-1] <= 1000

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

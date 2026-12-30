from pathlib import Path

from loguru import logger
from playwright.async_api import ElementHandle, Page, Route

# 完整的中文字体可能超过 16 MiB, 需为 Playwright 传输和浏览器解码留出时间。
FONT_TIMEOUT_MS = 15_000
_FONT_URL = "https://fonts.bbot/dynamic"


def _local_font(directory: Path, name: str) -> Path | None:
    if any(char in name for char in ("/", "\\", ":", "\0")):
        return None
    path = directory / name
    if path.suffix.lower() not in {".ttf", ".otf", ".woff", ".woff2"}:
        return None
    if path.is_symlink() or not path.is_file():
        return None
    return path


async def apply_dynamic_font(page: Page, card: ElementHandle, directory: Path, name: str) -> None:
    if not name:
        return
    try:
        path = _local_font(directory, name)
    except OSError:
        path = None
    if path is None:
        logger.warning("动态截图字体文件不可用, 保留网页字体")
        return

    # 只在当前页面提供已选定的本地文件, 不从页面请求中读取文件名。
    async def serve_font(route: Route) -> None:
        try:
            await route.fulfill(path=path, headers={"Access-Control-Allow-Origin": "*"})
        except OSError:
            await route.abort()

    await page.route(_FONT_URL, serve_font)
    try:
        # 加载成功后再注册字体, 避免超时后页面重新排版导致截图被裁切。
        loaded = await card.evaluate(
            """async (card, [url, timeout]) => {
                let timer;
                try {
                    const face = new FontFace("BiliChatDynamic", 'url("' + url + '")');
                    const expired = new Promise(resolve => {
                        timer = setTimeout(() => resolve(false), timeout);
                    });
                    if (!await Promise.race([face.load(), expired])) return false;
                    document.fonts.add(face);
                    card.style.fontFamily = 'BiliChatDynamic, ' + getComputedStyle(card).fontFamily;
                    return true;
                } catch {
                    return false;
                } finally {
                    clearTimeout(timer);
                }
            }""",
            [_FONT_URL, FONT_TIMEOUT_MS],
        )
        if not loaded:
            logger.warning("动态截图字体加载失败或超时, 保留网页字体")
    finally:
        await page.unroute(_FONT_URL, serve_font)

import re
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from loguru import logger
from playwright.async_api import ElementHandle, Page, Route

from bilichat_request import config as settings

# 完整的中文字体可能超过 16 MiB, 需为 Playwright 传输和浏览器解码留出时间。
FONT_TIMEOUT_MS = 15_000
# 给布局和截图保留时间，不让可选字体耗尽整个请求预算。
_CAPTURE_RESERVE = 2.0


def _local_font(directory: Path, name: str) -> Path | None:
    if any(char in name for char in ("/", "\\", ":", "\0")):
        return None
    path = directory / name
    if path.suffix.lower() not in {".ttf", ".otf", ".woff", ".woff2"}:
        return None
    if path.is_symlink() or not path.is_file():
        return None
    return path


async def _serve_font(route: Route, path: Path | None) -> None:
    # 只响应浏览器的字体加载，不向 fetch / XHR 提供本地文件。
    request = route.request
    if path is None or request.resource_type != "font" or request.method != "GET":
        await route.abort()
        return
    frame = request.frame
    source = urlsplit(frame.url)
    origin = f"{source.scheme}://{source.netloc}" if source.netloc else "null"
    if frame.parent_frame is not None or request.headers.get("origin") != origin:
        await route.abort()
        return
    try:
        await route.fulfill(path=path, headers={"Access-Control-Allow-Origin": origin, "Cache-Control": "no-store"})
    except OSError:
        await route.abort()


async def register_page_fonts(page: Page) -> None:
    directory = Path(settings.config.data_path) / "font"

    async def legacy_font(route: Route) -> None:
        name = parse_qs(urlsplit(route.request.url).query).get("name", [""])[0]
        try:
            path = _local_font(directory, name)
        except OSError:
            path = None
        await _serve_font(route, path)

    await page.route(re.compile(r"^https://fonts\.bbot/"), legacy_font)


async def prepare_card(page: Page, card: ElementHandle, deadline: float) -> None:
    config = settings.config
    remaining_ms = int((deadline - monotonic() - _CAPTURE_RESERVE) * 1000)
    if config.dynamic_font and remaining_ms > 0:
        await apply_dynamic_font(page, card, Path(config.data_path) / "font", config.dynamic_font, remaining_ms)
    # 强制触发布局后再等当前页面的字体，避免截图时才发生换行。
    await card.evaluate("async el => { el.getBoundingClientRect(); await document.fonts.ready; }")


async def apply_dynamic_font(
    page: Page, card: ElementHandle, directory: Path, name: str, budget_ms: int | None = None
) -> None:
    if not name:
        return
    try:
        path = _local_font(directory, name)
    except OSError:
        path = None
    if path is None:
        logger.warning("动态截图字体文件不可用, 保留网页字体")
        return

    url = f"https://fonts.bbot/dynamic/{uuid4().hex}"

    async def serve_font(route: Route) -> None:
        await _serve_font(route, path)

    await page.route(url, serve_font)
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
            [url, min(FONT_TIMEOUT_MS, budget_ms) if budget_ms is not None else FONT_TIMEOUT_MS],
        )
        if not loaded:
            logger.warning("动态截图字体加载失败或超时, 保留网页字体")
    finally:
        await page.unroute(url, serve_font)

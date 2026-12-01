"""Выдача Авито через настоящий браузер.

Простые HTTP-клиенты Авито режет: 429 «проблема с IP», 439 «проверка безопасности», мобильный
API — 403 (проверено 22.10.2026). Браузер проходит его JS-проверку сам и хранит куки в профиле.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re

from app.browser import (
    Blocked,
    BrowserContext,
    LayoutChanged,
    NotFound,
    Page,
    PlaywrightTimeout,
)
from app.logic import Listing

log = logging.getLogger(__name__)

BLOCK_MARKS = (
    "доступ ограничен",
    "проблема с ip",
    "проверка безопасности",
    "подозрительная активность",
    "слишком много запросов",
    "подтвердите, что вы не робот",
    "captcha",
)
GONE_MARK = "Такой страницы не существует"
NOTHING_MARK = "ничего не найдено"
# Пустую выдачу Авито показывает блоком выдачи без карточек и без счётчика, а вместо объявлений —
# подборкой «Похожие объявления рядом и в других городах» (28.11.2026, запрос без совпадений)
EMPTY_MARKS = (NOTHING_MARK, "похожие объявления рядом")
# Только сама выдача: под ней Авито добавляет «Вас может заинтересовать» — объявления из других городов,
# по другим ценам, запчасти (22.10.2026, «macbook pro 2017» до 20 000 ₽: своих 5, чужих 18)
SERP = '[data-marker="catalog-serp"]'
CARD = f'{SERP} [data-marker="item"]'
COUNT = '[data-marker="page-title/count"]'
ITEM_TITLE = '[data-marker="item-view/title-info"]'
ITEM_DESCRIPTION = (
    '[data-marker="item-view/item-description"], [itemprop="description"]'
)
CARDS_TIMEOUT = (
    10_000  # сколько ждать карточки: без ожидания медленная выдача выглядит пустой
)
# Блокировку «проблема с IP» Авито выдаёт на тот же адрес и снимает сам после перезагрузки страницы:
# 28.11.2026 — со второй-третьей попытки, а без повторов поиск вставал на час паузы впустую
BLOCK_TRIES = 3
BLOCK_PAUSE = (2.5, 4.0)  # пауза между перезагрузками, с
# Пока картинка не догрузилась, Авито подставляет в src заглушку — свой SVG из /static/. Telegram такое
# фото по ссылке не скачивает («failed to get HTTP URL content»), карточка уходит без фото и с ошибкой в
# логе (29.11.2026, 4 карточки из 6 в выдаче). Заглушку не отдаём вовсе: настоящие фото — на *.img.avito.st
STOCK_PHOTO = re.compile(
    r"^https?://[^/]*avito\.(?:ru|st)/static/|\.svg(?:[?#]|$)", re.IGNORECASE
)

# Карточки выдачи → поля. Селекторов по несколько: вёрстка Авито меняется
_EXTRACT = """
cards => cards.map(card => {
  const pick = (...sel) => { for (const s of sel) { const el = card.querySelector(s); if (el) return el; } return null; };
  const text = el => (el ? (el.innerText || el.textContent || '').trim() : '');
  const link = pick('[data-marker="item-title"]', 'a[itemprop="url"]');
  const price = pick('[itemprop="price"]');
  const img = pick('img');
  const date = pick('[data-marker="item-date"]');
  const place = pick('[data-marker="item-location"]', '[class*="geo-root"]', '[class*="geo-address"]');
  // Самый крупный вариант фото из srcset: currentSrc — миниатюра карточки
  const sizes = img ? (img.getAttribute('srcset') || '').split(',').map(s => {
    const parts = s.trim().split(/\\s+/);
    const width = Number((parts[1] || '').replace(/w$/, '')) || 0;
    return {url: parts[0], width};
  }).filter(x => x.url).sort((a, b) => a.width - b.width) : [];
  const src = sizes.length ? sizes[sizes.length - 1].url : (img ? (img.currentSrc || img.src || '') : '');
  // Продавец: ссылка на профиль /brands/<id> с именем; у части карточек блока продавца нет вовсе
  const seller = pick('a[href*="/brands/"]', 'a[href*="/user/"]', '[data-marker^="seller-"] a');
  // Начало описания: у абзаца нет маркера, а классы — хэши, поэтому это самый длинный абзац
  // вне названия, цены, места, даты и продавца
  const href = seller ? (seller.getAttribute('href') || '') : '';
  const sellerId = href.match(/[/]brands[/]([^/?#]+)/)?.[1] || href.match(/[/]user[/]([^/?#]+)/)?.[1] ||
    href.match(/[?&]sellerId=([^&#]+)/)?.[1] || null;
  const own = '[data-marker="item-title"], [data-marker="item-price"], [data-marker="item-location"], ' +
    '[data-marker="item-date"], a[href*="/brands/"], a[href*="/user/"], [data-marker^="seller-"], ' +
    '[data-marker*="delivery"], [data-marker*="installment"], [data-marker*="params"]';
  const snippet = [...card.querySelectorAll('p')].filter(p => !p.closest(own)).map(text)
    .sort((a, b) => b.length - a.length)[0] || '';
  return {
    id: card.getAttribute('data-item-id'),
    // Видимое название: в атрибуте title Авито дописывает город («… в Москве»)
    title: link ? ((link.textContent || '').trim() || link.getAttribute('title') || '') : '',
    url: link ? link.href : '',
    price: price ? price.getAttribute('content') : null,
    image: src.startsWith('http') ? src : null,
    date: date ? text(date) : null,
    // Расстояние с улицей и метро — разные строки: «2,5 км · Ул. Арбат · Смоленская»
    place: place ? text(place).split('\\n').map(s => s.trim()).filter(Boolean).join(' · ') : null,
    snippet: snippet.length ? snippet : null,
    reserved: [...card.querySelectorAll('[class*="Badge"]')].some(el => text(el).includes('Забронировано')),
    seller: seller ? text(seller.querySelector('p') || seller) : null,
    sellerId: sellerId,
  };
})
"""


def _photo(url) -> str | None:
    """Ссылка на настоящее фото объявления. Заглушку ленивой загрузки Telegram скачать не сможет."""
    url = url if isinstance(url, str) else ""
    if not url.startswith("http") or STOCK_PHOTO.search(url):
        return None
    return url


def _to_listing(raw: dict) -> Listing | None:
    if not raw.get("id") or not raw.get("url") or not raw.get("title"):
        return None
    price = raw.get("price")
    try:
        parsed_price = int(price) if price is not None else None
    except (TypeError, ValueError):
        parsed_price = None
    if parsed_price is not None and parsed_price <= 0:
        parsed_price = None
    return Listing(
        id=str(raw["id"]),
        title=str(raw["title"])[:200],
        url=str(raw["url"]).split("?")[0],
        price=parsed_price,
        image=_photo(raw.get("image")),
        place=raw.get("place"),
        date=raw.get("date"),
        snippet=" ".join((raw.get("snippet") or "").split()) or None,
        reserved=bool(raw.get("reserved")),
        seller=(raw.get("seller") or "")[:100] or None,
        seller_id=(raw.get("sellerId") or "")[:64] or None,
    )


async def _page_text(page: Page) -> tuple[str, str, str]:
    """Собрать признаки страницы для классификации без чувствительных данных."""
    title = " ".join((await page.title()).split()).casefold()
    url = (page.url or "").casefold()
    try:
        body = " ".join((await page.inner_text("body")).split()).casefold()
    except Exception:
        body = ""
    return title, url, body


def _blocked(title: str, url: str, body: str) -> bool:
    return any(mark in title or mark in body for mark in BLOCK_MARKS) or any(
        mark in url for mark in ("/blocked", "/captcha", "firewall", "challenge")
    )


def _is_empty(body: str) -> bool:
    """Выдача открылась, а объявлений в ней нет — так Авито показывает запрос без совпадений."""
    return any(mark in body.casefold() for mark in EMPTY_MARKS)


async def _empty(page: Page) -> bool:
    _, _, body = await _page_text(page)
    return _is_empty(body)


async def _wait_cards(page: Page) -> None:
    """Дождаться карточек в выдаче; пустая выдача — не повод ждать, а пустая вёрстка — повод перезагрузить.

    Изредка Авито отдаёт блок выдачи без единой карточки, без счётчика и без признаков блокировки
    (29.11.2026: одна загрузка из десяти, на перезагрузке та же ссылка приходит обычной выдачей).
    Повторяем, как при блокировке, — иначе поиск зря записывает себе «Не проверилось».
    """
    for attempt in range(BLOCK_TRIES):
        try:
            await page.wait_for_selector(CARD, timeout=CARDS_TIMEOUT)
            return
        except PlaywrightTimeout:
            pass
        if await _empty(page) or attempt + 1 >= BLOCK_TRIES:
            return
        await asyncio.sleep(random.uniform(*BLOCK_PAUSE))
        try:
            log.info(
                "в выдаче %s нет карточек — перезагрузка %d/%d",
                page.url,
                attempt + 2,
                BLOCK_TRIES,
            )
            await page.reload(wait_until="domcontentloaded", timeout=60_000)
        except PlaywrightTimeout:
            return


async def _open(page: Page, url: str, ready: str) -> None:
    """Открыть страницу Авито и классифицировать блокировку, удаление и смену DOM.

    Блокировку перепроверяем перезагрузкой: «проблема с IP» и «проверка безопасности» держатся
    не всегда — после перезагрузки та же страница открывается сама (проверено 28.11.2026).
    """
    for attempt in range(BLOCK_TRIES):
        resp = await (
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            if not attempt
            else page.reload(wait_until="domcontentloaded", timeout=60_000)
        )
        status = resp.status if resp is not None else None
        if status == 404:
            raise NotFound(GONE_MARK)
        try:
            await page.wait_for_selector(ready, timeout=30_000)
            return
        except PlaywrightTimeout:
            pass
        title, current_url, body = await _page_text(page)
        if _blocked(title, current_url, body) or status in (403, 429, 439):
            if attempt + 1 < BLOCK_TRIES:
                # Пишем каждую попытку: по логу должно быть видно, что бот не сдался сразу, а перезагружал
                log.info(
                    "Авито ответил %s на %s — перезагрузка %d/%d",
                    status or title or current_url,
                    url,
                    attempt + 2,
                    BLOCK_TRIES,
                )
                await asyncio.sleep(random.uniform(*BLOCK_PAUSE))
                continue
            log.info(
                "Авито держит %s на %s после %d заходов — пауза",
                status or title or current_url,
                url,
                BLOCK_TRIES,
            )
            raise Blocked(
                f"HTTP {status}" if status else (title or current_url)
            ) from None
        if GONE_MARK.casefold() in body:
            raise NotFound(GONE_MARK) from None
        if _is_empty(body):
            raise LayoutChanged("пустая выдача без селектора") from None
        raise LayoutChanged(f"на странице нет {ready}, заголовок «{title}»") from None


class Avito:
    site = "avito"
    has_descriptions = (
        True  # начало описания — в выдаче, целиком — на странице объявления
    )
    resellers = True  # магазины выдают себя за частников: много объявлений одного продавца в выдаче

    def __init__(self, ctx: BrowserContext) -> None:
        self._ctx = ctx

    async def search(self, url: str) -> tuple[str, int | None, list[Listing]]:
        """Первая страница выдачи: заголовок поиска, сколько всего объявлений (счётчик Авито) и объявления."""
        page = await self._ctx.new_page()
        try:
            try:
                await _open(page, url, SERP)
            except LayoutChanged:
                # Пустую выдачу Авито может показать и без блока выдачи — это не поломка
                if not await _empty(page):
                    raise
            await _wait_cards(page)
            raw = await page.eval_on_selector_all(CARD, _EXTRACT)
            heading, count = await page.evaluate(
                f"""() => [document.querySelector('h1')?.textContent?.trim() || document.title,
                           document.querySelector('{COUNT}')?.textContent || '']"""
            )
            # Ни карточек (даже после перезагрузок), ни признаков пустой выдачи — вёрстка поменялась
            # либо страница пришла пустой оболочкой: это «Не проверилось», а не «объявлений нет»
            if not raw and not await _empty(page):
                raise LayoutChanged("в выдаче нет карточек объявлений")
        finally:
            await page.close()
        listings = [item for item in map(_to_listing, raw) if item]
        listings = list({item.id: item for item in reversed(listings)}.values())
        if raw and not listings:
            raise LayoutChanged("карточки есть, а ссылок и названий в них нет")
        digits = re.sub(r"\D", "", count)
        return heading, int(digits) if digits else None, listings

    async def description(self, url: str) -> str:
        """Полное описание со страницы объявления: в выдаче только его начало. Пусто — описания нет
        или объявление уже удалили."""
        page = await self._ctx.new_page()
        try:
            try:
                await _open(page, url, f"{ITEM_DESCRIPTION}, {ITEM_TITLE}")
            except NotFound:
                return ""
            el = await page.query_selector(ITEM_DESCRIPTION)
            return " ".join((await el.inner_text()).split()) if el else ""
        finally:
            await page.close()

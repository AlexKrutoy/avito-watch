"""Регрессии чистой части парсера Авито без браузера и сети."""

import pytest

pytest.importorskip("patchright")

from app.avito import (
    BLOCK_MARKS,
    BLOCK_TRIES,
    CARD,
    Avito,
    _blocked,
    _is_empty,
    _open,
    _to_listing,
)  # noqa: E402


def raw(**overrides):
    value = {
        "id": "123456789",
        "url": "https://www.avito.ru/moskva/item_123456789?from=share",
        "title": "MacBook Pro",
        "price": "45000",
        "snippet": "Состояние хорошее, есть торг",
        "seller": "Продавец",
        "sellerId": "u123",
    }
    value.update(overrides)
    return value


def test_to_listing_normalizes_core_fields():
    item = _to_listing(raw())
    assert item is not None
    assert item.id == "123456789"
    assert item.url.endswith("item_123456789")
    assert item.price == 45000
    assert item.snippet == "Состояние хорошее, есть торг"
    assert item.seller_id == "u123"


def _item(**overrides):
    item = _to_listing(raw(**overrides))
    assert item is not None
    return item


def test_to_listing_treats_non_positive_price_as_unknown():
    assert _item(price="0").price is None
    assert _item(price="-1").price is None
    assert _item(price="договорная").price is None


def test_to_listing_rejects_incomplete_card():
    assert _to_listing(raw(id=None)) is None
    assert _to_listing(raw(url="")) is None
    assert _to_listing(raw(title="")) is None


def test_to_listing_accepts_short_description_snippet():
    item = _to_listing(raw(snippet="Торг уместен"))
    assert item is not None and item.snippet == "Торг уместен"


def test_to_listing_drops_lazy_photo_placeholder():
    """Заглушку ленивой загрузки Telegram по ссылке не скачивает — фото не отдаём совсем."""
    stock = "https://www.avito.ru/static/buyer-pages-mfe/assets/d32eed07192acbb3.svg"
    real = (
        "https://40.img.avito.st/image/1/1.CnemxLaApp7oblyVvvReQ5RkpJoUc6KeFBTHmhSfrWQZZ6KE6G5"
        "clRA.WMnmfBF8RKPu69SrGWDWPungXRQJyYCM4U1EWYIepiE"
    )
    assert _item(image=stock).image is None
    assert _item(image=stock + "?v=2").image is None
    assert _item(image="https://www.avito.st/static/blank.svg").image is None
    assert _item(image="https://example.com/logo.svg").image is None
    assert _item(image="").image is None
    assert _item(image=None).image is None
    assert _item(image=real).image == real


def test_block_detection_catches_known_signals_but_not_normal_layout():
    assert all(_blocked("", "", signal) for signal in BLOCK_MARKS)
    assert _blocked("", "https://www.avito.ru/blocked", "")
    assert not _blocked(
        "iphone 15", "https://www.avito.ru/moskva/telefony", "объявления не найдены"
    )


class _Response:
    def __init__(self, status):
        self.status = status


class _FakePage:
    """Страница Авито: первый заход — goto, дальше reload, и у каждого захода своё состояние."""

    def __init__(
        self,
        status=None,
        title="",
        url="https://www.avito.ru/search",
        body="",
        timeout=True,
        cards=None,
        head=None,
        after=None,
    ):
        self.response = _Response(status) if status is not None else None
        self.visits = [
            {
                "title": title,
                "url": url,
                "body": body,
                "timeout": timeout,
                "cards": cards or [],
                "head": head or ["Заголовок поиска", ""],
            }
        ]
        self.visits += after or []  # состояние после перезагрузок: список словарей
        self.reloads = 0

    @property
    def _visit(self):
        return self.visits[min(self.reloads, len(self.visits) - 1)]

    @property
    def url(self):
        return self._visit["url"]

    async def goto(self, *args, **kwargs):
        return self.response

    async def reload(self, *args, **kwargs):
        self.reloads += 1
        return self.response

    async def wait_for_selector(self, selector, *args, **kwargs):
        from app.browser import PlaywrightTimeout

        if selector == CARD and not self._visit.get("cards"):
            # Карточек в выдаче нет: настоящий Авито в этом случае ждёт до CARDS_TIMEOUT и не находит
            raise PlaywrightTimeout("cards timeout")
        if self._visit["timeout"]:
            raise PlaywrightTimeout("selector timeout")

    async def eval_on_selector_all(self, *args, **kwargs):
        return self._visit["cards"]

    async def evaluate(self, *args, **kwargs):
        return list(self._visit["head"])

    async def query_selector(self, *args, **kwargs):
        return None

    async def close(self):
        return None

    async def title(self):
        return self._visit["title"]

    async def inner_text(self, selector):
        return self._visit["body"]


class _FakeContext:
    def __init__(self, page):
        self._page = page

    async def new_page(self):
        return self._page


@pytest.fixture(autouse=True)
def instant_reloads(monkeypatch):
    """Пауза между перезагрузками не нужна: тесты не должны ждать секунды."""
    from app import avito

    monkeypatch.setattr(avito, "BLOCK_PAUSE", (0, 0))


def test_open_maps_http_404_to_not_found():
    import asyncio
    from app.browser import NotFound

    with pytest.raises(NotFound, match="Такой страницы не существует"):
        asyncio.run(_open(_FakePage(status=404), "https://www.avito.ru/x", "main"))


@pytest.mark.parametrize(
    "url",
    [
        "https://www.avito.ru/blocked",
        "https://www.avito.ru/captcha",
        "https://avito.ru/firewall",
        "https://avito.ru/challenge",
    ],
)
def test_open_detects_block_by_url(url):
    import asyncio
    from app.browser import Blocked

    with pytest.raises(Blocked):
        asyncio.run(_open(_FakePage(url=url), url, "main"))


def test_open_empty_search_is_case_insensitive():
    import asyncio
    from app.browser import LayoutChanged

    with pytest.raises(LayoutChanged, match="пустая выдача"):
        asyncio.run(
            _open(_FakePage(body="НИЧЕГО НЕ НАЙДЕНО"), "https://www.avito.ru/x", "main")
        )


@pytest.mark.parametrize("status", [403, 429, 439])
def test_open_classifies_http_block_status(status):
    import asyncio
    from app.browser import Blocked

    with pytest.raises(Blocked, match=f"HTTP {status}"):
        asyncio.run(_open(_FakePage(status=status), "https://www.avito.ru/x", "main"))


def test_open_does_not_mistake_layout_change_for_block():
    from app.browser import LayoutChanged
    import asyncio

    with pytest.raises(LayoutChanged, match="на странице нет main"):
        asyncio.run(
            _open(
                _FakePage(title="Поиск", body="Результаты"),
                "https://www.avito.ru/x",
                "main",
            )
        )


def test_open_detects_block_and_empty_search():
    from app.browser import Blocked, LayoutChanged
    import asyncio

    with pytest.raises(Blocked):
        asyncio.run(
            _open(
                _FakePage(title="Проверка безопасности"),
                "https://www.avito.ru/x",
                "main",
            )
        )
    with pytest.raises(LayoutChanged, match="пустая выдача"):
        asyncio.run(
            _open(_FakePage(body="ничего не найдено"), "https://www.avito.ru/x", "main")
        )

    item = _to_listing(raw(id=123, title=456, price=7000))
    assert item is not None
    assert item.id == "123"
    assert item.title == "456"
    assert item.price == 7000


@pytest.mark.parametrize(
    "body",
    [
        "Zzz | Похожие объявления рядом и в других городах | Щиток тормозного диска",
        "Похожие объявления рядом и в других городах",
        "ничего не найдено",
    ],
)
def test_is_empty_recognizes_empty_search(body):
    """Запрос без совпадений Авито отдаёт подборкой «Похожие объявления рядом», а не сообщением."""
    assert _is_empty(body)


def test_is_empty_does_not_fire_on_normal_serp():
    assert not _is_empty("сортировка · фильтры · macbook air 13 m5 16/512 · 104 990 ₽")


def test_open_retries_reload_and_lets_flaky_block_lift():
    """Блок «проблема с IP» Авито снимает сам: перезагрузка той же страницы открывается."""
    import asyncio

    page = _FakePage(
        title="Доступ ограничен: проблема с IP",
        body="Страница не загрузилась из-за проблем с IP. Отключите VPN",
        after=[
            {"title": "Ноутбук macbook", "timeout": False, "body": "macbook air 13"}
        ],
    )
    asyncio.run(
        _open(page, "https://www.avito.ru/sankt-peterburg/noutbuki?q=macbook", "main")
    )
    assert page.reloads == 1


def test_open_gives_up_on_persistent_block():
    import asyncio
    from app.browser import Blocked

    page = _FakePage(title="Доступ ограничен: проверка безопасности")
    with pytest.raises(Blocked, match="проверка безопасности"):
        asyncio.run(_open(page, "https://www.avito.ru/x", "main"))
    assert (
        page.reloads == BLOCK_TRIES - 1
    )  # перепробовали все попытки и только потом сдались


def test_reload_attempts_are_visible_in_the_log(caplog):
    """«А он вообще пробовал перезагружать?» — вопрос про 429 должен закрываться логом, а не чтением кода."""
    import asyncio
    import logging
    from app.browser import Blocked

    page = _FakePage(status=429)
    with caplog.at_level(logging.INFO), pytest.raises(Blocked, match="HTTP 429"):
        asyncio.run(_open(page, "https://www.avito.ru/x", "main"))
    assert [
        r.getMessage() for r in caplog.records if "перезагрузка" in r.getMessage()
    ] == [
        f"Авито ответил 429 на https://www.avito.ru/x — перезагрузка 2/{BLOCK_TRIES}",
        f"Авито ответил 429 на https://www.avito.ru/x — перезагрузка 3/{BLOCK_TRIES}",
    ]
    assert [r.getMessage() for r in caplog.records if "держит" in r.getMessage()] == [
        f"Авито держит 429 на https://www.avito.ru/x после {BLOCK_TRIES} заходов — пауза",
    ]
    assert page.reloads == BLOCK_TRIES - 1


def test_reloads_of_a_serp_without_cards_are_visible_in_the_log(caplog):
    """Пустая оболочка выдачи — тоже перезагрузка: её должно быть видно в логе по той же причине."""
    import logging
    from app.browser import LayoutChanged

    page = _FakePage(timeout=False, body="Сортировка · Фильтры")
    with caplog.at_level(logging.INFO), pytest.raises(LayoutChanged):
        _search(page)
    assert [
        r.getMessage() for r in caplog.records if "нет карточек" in r.getMessage()
    ] == [
        f"в выдаче {page.url} нет карточек — перезагрузка 2/{BLOCK_TRIES}",
        f"в выдаче {page.url} нет карточек — перезагрузка 3/{BLOCK_TRIES}",
    ]


def _search(page):
    import asyncio

    return asyncio.run(Avito(_FakeContext(page)).search(page.url))


def test_search_reloads_when_serp_comes_without_cards():
    """29.11.2026: загрузка из десяти пришла блоком выдачи без карточек и без счётчика — перезагрузка отдала выдачу."""
    card = {
        "id": "8505470159",
        "title": "Macbook Air 13 M5",
        "price": "104990",
        "url": "https://www.avito.ru/sankt-peterburg/noutbuki/macbook_air_13_8505470159",
        "seller": "PlayShop",
    }
    page = _FakePage(
        timeout=False,
        body="Сортировка · Фильтры",
        after=[
            {
                "timeout": False,
                "body": "Сортировка · Фильтры",
                "head": ["Ноутбук macbook", "5 449"],
                "cards": [card],
            }
        ],
    )
    heading, total, listings = _search(page)
    assert (
        page.reloads == 1
    )  # пустая оболочка — повод перезагрузить, а не записать поиску «Не проверилось»
    assert (heading, total, [i.id for i in listings]) == (
        "Ноутбук macbook",
        5449,
        ["8505470159"],
    )


def test_search_reads_first_page_of_serp():
    page = _FakePage(
        timeout=False,
        head=["Ноутбук macbook, макбук", "5 375"],
        cards=[
            {
                "id": "8244594015",
                "title": "Macbook Air 13/15 M5 все модели",
                "url": "https://www.avito.ru/sankt-peterburg/noutbuki/macbook_air_1315_m5_vse_modeli_8244594015",
                "price": "107900",
                "snippet": "Maсbоok Air 13/15 M5 вcе модели",
                "seller": "SOTOViK",
                "sellerId": "sotovik",
            }
        ],
    )
    heading, total, listings = _search(page)
    assert heading == "Ноутбук macbook, макбук"
    assert total == 5375
    assert [i.id for i in listings] == ["8244594015"] and listings[0].price == 107900
    assert page.reloads == 0  # карточки на месте — перезагружать нечего


def test_search_returns_empty_listing_for_empty_search():
    """Пустая выдача — не поломка вёрстки: поиск без совпадений иначе каждый раз «Не проверилось»."""
    page = _FakePage(
        timeout=False,
        head=["Zzzqqqxxx_nonexistent_987654321", ""],
        body="Zzzqqqxxx | Похожие объявления рядом и в других городах | Щиток тормозного диска",
    )
    assert _search(page) == ("Zzzqqqxxx_nonexistent_987654321", None, [])
    assert (
        page.reloads == 0
    )  # пустая выдача видна сразу — перезагрузками её незачем перепроверять


def test_search_keeps_layout_failure_when_serp_has_no_cards_and_no_empty_page():
    from app.browser import LayoutChanged

    page = _FakePage(timeout=False, body="Сортировка · Фильтры")
    with pytest.raises(LayoutChanged, match="нет карточек"):
        _search(page)
    assert (
        page.reloads == BLOCK_TRIES - 1
    )  # пустая оболочка перепроверена перезагрузками и только потом сдалась

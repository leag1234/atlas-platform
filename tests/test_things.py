"""Real things shown as cards built by code (owner 2026-12-22): invented pages only."""

from __future__ import annotations

import asyncio
import json
import unittest

from services.orchestrator.things import (
    ShowThings,
    page_thing,
    presented_things,
    show_things,
)


def page(*blocks: object, meta: str = "") -> bytes:
    scripts = "".join(
        f'<script type="application/ld+json">{json.dumps(block)}</script>'
        for block in blocks
    )
    return f"<html><head>{meta}{scripts}</head><body>x</body></html>".encode()


class PageThing(unittest.TestCase):
    def test_product_data_gives_name_image_and_price(self) -> None:
        body = page(
            {
                "@context": "https://schema.org",
                "@type": "Product",
                "name": "Vesta Wool Vest",
                "image": ["/media/vesta-front.jpg", "/media/vesta-back.jpg"],
                "offers": {
                    "@type": "Offer",
                    "price": "89.00",
                    "priceCurrency": "EUR",
                    "availability": "https://schema.org/InStock",
                },
            }
        )
        thing = page_thing(body, "https://shop.example/p/vesta")
        assert thing is not None
        self.assertEqual(thing["name"], "Vesta Wool Vest")
        self.assertEqual(thing["image"], "https://shop.example/media/vesta-front.jpg")
        self.assertEqual((thing["price"], thing["currency"]), ("89.00", "EUR"))
        self.assertEqual(thing["availability"], "InStock")
        self.assertEqual(thing["product"], "yes")

    def test_product_inside_a_graph_with_an_aggregate_offer(self) -> None:
        body = page(
            {
                "@graph": [
                    {"@type": "WebPage", "name": "Shop"},
                    {
                        "@type": ["Product"],
                        "name": "Ridgeline Lamp",
                        "image": {
                            "@type": "ImageObject",
                            "url": "https://cdn.example/r.png",
                        },
                        "offers": {
                            "@type": "AggregateOffer",
                            "lowPrice": 54,
                            "priceCurrency": "GBP",
                        },
                    },
                ]
            }
        )
        thing = page_thing(body, "https://lamps.example/ridgeline")
        assert thing is not None
        self.assertEqual(thing["image"], "https://cdn.example/r.png")
        self.assertEqual((thing["price"], thing["currency"]), ("54", "GBP"))

    def test_declared_main_image_when_no_product_data(self) -> None:
        meta = (
            '<meta property="og:title" content="Harbour Tote">'
            '<meta property="og:image" content="/img/harbour.jpg">'
        )
        thing = page_thing(page(meta=meta), "https://bags.example/harbour")
        self.assertEqual(
            thing,
            {
                "product": "",
                "name": "Harbour Tote",
                "image": "https://bags.example/img/harbour.jpg",
            },
        )

    def test_a_page_with_nothing_declared_gives_nothing(self) -> None:
        self.assertIsNone(
            page_thing(b"<html><body>Plain article</body></html>", "https://a.example")
        )
        self.assertIsNone(page_thing(page("{not json"), "https://a.example"))


class ShowCards(unittest.TestCase):
    def run_cards(
        self, pages: dict[str, dict[str, str]], pictures: dict[str, bytes]
    ) -> dict[str, object]:
        stored: list[bytes] = []

        async def read(url: str) -> dict[str, str] | None:
            return pages.get(url)

        async def picture(url: str) -> tuple[str, bytes]:
            if url not in pictures:
                raise ValueError("refused")
            return url, pictures[url]

        def keep(png: bytes) -> str:
            stored.append(png)
            return f"https://atlas.example/images/{len(stored):032d}"

        request = ShowThings.model_validate(
            {
                "things": [
                    {
                        "name": "Vesta Wool Vest",
                        "page_url": "https://shop.example/vesta",
                    },
                    {
                        "name": "Ridgeline Lamp",
                        "page_url": "https://lamps.example/ridgeline",
                    },
                    {
                        "name": "Harbour Tote",
                        "page_url": "https://bags.example/harbour",
                    },
                    {"name": "Vesta again", "page_url": "https://shop.example/vesta"},
                ]
            }
        )
        return dict(
            asyncio.run(show_things(request, read, picture, lambda raw: raw, keep))
        )

    def test_cards_follow_the_order_with_price_link_and_stored_picture(self) -> None:
        result = self.run_cards(
            {
                "https://shop.example/vesta": {
                    "name": "x",
                    "product": "yes",
                    "image": "https://cdn.example/v.jpg",
                    "price": "89.00",
                    "currency": "EUR",
                },
                "https://lamps.example/ridgeline": {
                    "name": "y",
                    "product": "yes",
                    "image": "https://cdn.example/r.jpg",
                },
                "https://bags.example/harbour": {
                    "name": "z",
                    "product": "yes",
                    "image": "https://cdn.example/v.jpg",
                },
            },
            {
                "https://cdn.example/v.jpg": b"same",
                "https://cdn.example/r.jpg": b"lamp",
            },
        )
        cards = str(result["cards"])
        self.assertLess(cards.index("Vesta Wool Vest"), cards.index("Ridgeline Lamp"))
        self.assertIn(
            "**1. Vesta Wool Vest** · 89.00 EUR · https://shop.example/vesta", cards
        )
        self.assertIn("![Vesta Wool Vest](https://atlas.example/images/", cards)
        # The same picture is shown once; the same page once.
        self.assertEqual(result["shown"], 2)
        self.assertNotIn("Vesta again", cards)
        self.assertEqual(result["without_picture"], ["Harbour Tote"])
        self.assertNotIn("cdn.example", cards)

    def test_a_thing_whose_page_declares_no_picture_keeps_its_card(self) -> None:
        result = self.run_cards({}, {})
        self.assertIn(
            "**2. Ridgeline Lamp** · https://lamps.example/ridgeline",
            str(result["cards"]),
        )
        self.assertEqual(result["shown"], 0)


class WithoutOwnPage(unittest.TestCase):
    def run_cards(self, found: list[tuple[str, str]], shows: bool) -> dict[str, object]:
        async def read(url: str) -> dict[str, str] | None:
            raise AssertionError("no page to read")

        async def picture(url: str) -> tuple[str, bytes]:
            return url, b"img-" + url.encode()

        async def search(name: str) -> list[tuple[str, str]]:
            return found

        async def verify(name: str, png: bytes) -> bool:
            return shows

        request = ShowThings.model_validate(
            {"things": [{"name": "Orla Pour-Over Kettle"}]}
        )
        return dict(
            asyncio.run(
                show_things(
                    request,
                    read,
                    picture,
                    lambda raw: raw,
                    lambda png: "https://atlas.example/images/" + "0" * 32,
                    search,
                    verify,
                )
            )
        )

    def test_the_page_of_the_checked_picture_becomes_the_link(self) -> None:
        result = self.run_cards(
            [("https://cdn.example/o.jpg", "https://kettles.example/orla")], True
        )
        self.assertIn(
            "**1. Orla Pour-Over Kettle** · https://kettles.example/orla",
            str(result["cards"]),
        )
        self.assertEqual(result["shown"], 1)

    def test_a_page_read_that_is_not_a_product_is_not_the_link(self) -> None:
        async def read(url: str) -> dict[str, str] | None:
            return {"name": "Best kettles", "image": "https://cdn.example/g.jpg"}

        async def picture(url: str) -> tuple[str, bytes]:
            return url, url.encode()

        async def search(name: str) -> list[tuple[str, str]]:
            return [("https://cdn.example/o.jpg", "https://kettles.example/orla")]

        async def verify(name: str, png: bytes) -> bool:
            return True

        request = ShowThings.model_validate(
            {
                "things": [
                    {
                        "name": "Orla Pour-Over Kettle",
                        "page_url": "https://guides.example/best",
                    }
                ]
            }
        )
        cards = asyncio.run(
            show_things(
                request,
                read,
                picture,
                lambda raw: raw,
                lambda png: "https://atlas.example/images/" + "0" * 32,
                search,
                verify,
            )
        )["cards"]
        self.assertIn("· https://kettles.example/orla", str(cards))
        self.assertNotIn("guides.example", str(cards))

    def test_no_page_and_no_checked_picture_gives_no_card(self) -> None:
        result = self.run_cards(
            [("https://cdn.example/x.jpg", "https://other.example/x")], False
        )
        self.assertEqual(result["cards"], "")
        self.assertEqual(result["without_picture"], ["Orla Pour-Over Kettle"])


PAGES = {
    "https://shop.example/vesta": "Vesta Wool Vest | Shop",
    "https://news.example/best": "The 10 best vests of the year",
}


def presented(reply: object) -> list[tuple[str, str]]:
    from unittest.mock import AsyncMock, patch

    side = reply if isinstance(reply, BaseException) else None
    value = None if side else {"text": reply}
    with patch(
        "services.orchestrator.request_router._gateway",
        AsyncMock(return_value=value, side_effect=side),
    ):
        things = asyncio.run(
            presented_things(
                "warm vests", "1. Vesta Wool Vest 2. Fjell Vest", "", PAGES
            )
        )
    return [(thing.name, thing.page_url) for thing in things]


class PresentedThings(unittest.TestCase):
    def test_each_thing_once_in_order_with_its_own_page_when_known(self) -> None:
        reply = json.dumps(
            {
                "things": [
                    {"name": "Vesta Wool Vest", "page": 1},
                    {"name": "Fjell  Vest", "page": 0},
                    {"name": "vesta wool vest", "page": 2},
                    {"name": "Odd", "page": 9},
                    {"name": "", "page": 1},
                ]
            }
        )
        self.assertEqual(
            presented("```json\n" + reply + "\n```"),
            [
                ("Vesta Wool Vest", "https://shop.example/vesta"),
                ("Fjell Vest", ""),
                ("Odd", ""),
            ],
        )

    def test_a_failed_or_unreadable_call_lists_none(self) -> None:
        self.assertEqual(presented(TimeoutError()), [])
        self.assertEqual(presented("not json"), [])
        self.assertEqual(presented('{"things": "x"}'), [])

    def test_the_prompt_carries_the_request_answers_and_pages(self) -> None:
        from unittest.mock import AsyncMock, patch

        reply = AsyncMock(return_value={"text": '{"things": []}'})
        with patch("services.orchestrator.request_router._gateway", reply):
            asyncio.run(presented_things("warm vests", "latest", "earlier", PAGES))
        prompt = reply.call_args.args[0]["messages"][0]["content"]
        for part in ("warm vests", "latest", "earlier", "1. Vesta Wool Vest | Shop"):
            self.assertIn(part, prompt)

    def test_no_answer_asks_nothing(self) -> None:
        self.assertEqual(asyncio.run(presented_things("x", " ", "", PAGES)), [])


class CategoryPage(unittest.TestCase):
    def test_a_category_page_with_a_price_is_not_a_product(self) -> None:
        meta = (
            '<meta property="og:type" content="website">'
            '<meta property="og:title" content="Backpacks 21 to 40 litres">'
            '<meta property="og:image" content="/img/range.jpg">'
            '<meta property="product:price:amount" content="199">'
        )
        thing = page_thing(page(meta=meta), "https://outdoor.example/backpacks")
        assert thing is not None
        self.assertEqual(thing["product"], "")

    def test_a_declared_product_page_is_one(self) -> None:
        meta = (
            '<meta property="og:type" content="product">'
            '<meta property="og:title" content="Trail Pack 30">'
            '<meta property="og:image" content="/img/tp30.jpg">'
        )
        thing = page_thing(page(meta=meta), "https://outdoor.example/tp30")
        assert thing is not None
        self.assertEqual(thing["product"], "yes")


if __name__ == "__main__":
    unittest.main()

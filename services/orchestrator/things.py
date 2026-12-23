"""Real things shown as cards built by code: image, name, price, link (owner 2026-12-22).

The person asked to see the products an answer recommends. Web image search returned
pictures unrelated to them, duplicated, laid out by the model in any order. Here each
thing comes from its own page: the page's structured product data (schema.org
Product, published for search engines) or its declared main image, read when the page
was fetched. The image is downloaded into Atlas's store, so the person's browser never
loads it from the shop; the same picture is never shown twice; the cards follow the
order the answer gives and are written by code, the same way every time. A thing whose
page declares no image keeps its card without a picture.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from pydantic import BaseModel, ConfigDict, Field

from services.orchestrator.loop import Message

MAX_THINGS = 8


class Thing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=200)
    page_url: str = Field(min_length=8, max_length=2000)


class ShowThings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    things: list[Thing] = Field(min_length=1, max_length=MAX_THINGS)


DESCRIPTION = (
    "Show the real things your answer names (products, places, works) as cards built "
    "by the code: the image published on each thing's own page, its name, its price "
    "and availability when the page states them, and the link. Pass each thing with "
    "the page you read about it (web_fetch), in your answer's order. The cards are "
    "added under your answer: do not write image links yourself, and do not repeat "
    "the prices the cards show."
)


class _PageData(HTMLParser):
    """The page's JSON-LD blocks and its meta properties, nothing else."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.meta: dict[str, str] = {}
        self._in_ld = False
        self._ld: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value or "" for key, value in attrs}
        if tag == "script" and values.get("type", "").lower() == "application/ld+json":
            self._in_ld, self._ld = True, []
        elif tag == "meta":
            key = (values.get("property") or values.get("name") or "").lower()
            if key and "content" in values and key not in self.meta:
                self.meta[key] = values["content"]

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_ld:
            self.blocks.append("".join(self._ld))
            self._in_ld = False

    def handle_data(self, data: str) -> None:
        if self._in_ld:
            self._ld.append(data)


def _nodes(value: Any) -> list[dict[str, Any]]:
    """Every JSON-LD object, through lists and @graph."""
    found: list[dict[str, Any]] = []
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            found.append(item)
            stack.extend(
                item.get("@graph", []) if isinstance(item.get("@graph"), list) else []
            )
    return found


def _is_product(node: dict[str, Any]) -> bool:
    kind = node.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return any(str(k).rsplit("/", 1)[-1] in ("Product", "ProductGroup") for k in kinds)


def _image(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value:
        return _image(value[0])
    if isinstance(value, dict):
        return str(value.get("url") or value.get("contentUrl") or "")
    return ""


def _offer(value: Any) -> dict[str, str]:
    offers = value if isinstance(value, list) else [value]
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        price = offer.get("price", offer.get("lowPrice"))
        currency = offer.get("priceCurrency", "")
        if price not in (None, ""):
            availability = str(offer.get("availability", "")).rsplit("/", 1)[-1]
            return {
                "price": str(price),
                "currency": str(currency),
                "availability": availability,
            }
    return {}


def page_thing(body: bytes, url: str) -> dict[str, str] | None:
    """What a page states about the thing it presents: name, image, price, currency."""
    parser = _PageData()
    try:
        parser.feed(body[:2_000_000].decode("utf-8", "replace"))
    except (ValueError, AssertionError):
        return None
    for block in parser.blocks:
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for node in _nodes(data):
            if _is_product(node):
                image = _image(node.get("image"))
                thing = {
                    "product": "yes",
                    "name": str(node.get("name") or ""),
                    "image": urljoin(url, image) if image else "",
                    **_offer(node.get("offers")),
                }
                if thing["name"] or thing["image"]:
                    return thing
    image = parser.meta.get("og:image") or parser.meta.get("twitter:image") or ""
    if not image:
        return None
    thing = {
        "product": "yes"
        if parser.meta.get("og:type", "").lower().startswith("product")
        else "",
        "name": parser.meta.get("og:title", ""),
        "image": urljoin(url, image),
    }
    price = parser.meta.get("product:price:amount") or parser.meta.get(
        "og:price:amount"
    )
    if price:
        # A price alone does not make a product page: category pages show one too
        # (staging 349: "Backpacks 21 to 40 litres · 199 MAD").
        thing["price"] = price
        thing["currency"] = (
            parser.meta.get("product:price:currency")
            or parser.meta.get("og:price:currency")
            or ""
        )
    return thing


def _price(thing: dict[str, str]) -> str:
    price, currency = thing.get("price", ""), thing.get("currency", "")
    if not price:
        return ""
    return f"{price} {currency}".strip()


Fetch = Callable[[str], Awaitable[tuple[str, bytes]]]
FetchImage = Callable[[str], Awaitable[tuple[str, bytes]]]


Search = Callable[[str], Awaitable[list[tuple[str, str]]]]
Verify = Callable[[str, bytes], Awaitable[bool]]


def chosen(
    pages: list[tuple[str, dict[str, str]]], limit: int = 6
) -> ShowThings | None:
    """The things to show: product pages (schema.org Product, a price or og:type
    product) with a name, in the order given; one card per page and per name, so an
    article, a category page or the same product sold twice never gets its own."""
    things: list[Thing] = []
    names: set[str] = set()
    for url, data in pages:
        name = " ".join((data.get("name") or "").split())
        if data.get("product") != "yes" or not name or name.casefold() in names:
            continue
        names.add(name.casefold())
        things.append(Thing(name=name[:200], page_url=url))
    things = things[:limit]
    return ShowThings(things=things) if things else None


async def show_things(
    request: ShowThings,
    page: Callable[[str], Awaitable[dict[str, str] | None]],
    fetch_image: FetchImage,
    normalize: Callable[[bytes], bytes],
    store_png: Callable[[bytes], str],
    search: Search | None = None,
    verify: Verify | None = None,
) -> Message:
    """Cards for the things, in order; stored copies of their own pages' images.

    Many shops refuse automated readers: when the page gives no picture, an image
    search on the thing's name is tried, pictures from the thing's own site first,
    and a picture found that way is kept only if a vision model confirms that it
    shows the thing.
    """
    cards: list[str] = []
    images: list[Message] = []
    seen_pages: set[str] = set()
    seen_images: set[str] = set()
    missing: list[str] = []
    for number, item in enumerate(request.things, 1):
        if item.page_url in seen_pages:
            continue
        seen_pages.add(item.page_url)
        thing = await page(item.page_url) or {}
        reference = ""
        tries: list[tuple[str, bool]] = []
        if thing.get("image"):
            tries.append((thing["image"], False))
        if search is not None and verify is not None:
            try:
                found = await search(item.name)
            except Exception:  # noqa: BLE001 - a refused search (quota, cap) gives no picture
                found = []
            host = urlsplit(item.page_url).hostname or ""
            same_site = [
                url for url, page_url in found if urlsplit(page_url).hostname == host
            ]
            others = [
                url for url, page_url in found if urlsplit(page_url).hostname != host
            ]
            tries.extend((url, True) for url in (same_site + others)[:4])
        for source, needs_check in tries:
            try:
                fetched, raw = await fetch_image(source)
                png = normalize(raw)
            except (ValueError, aiohttp.ClientError, TimeoutError):
                continue
            digest = hashlib.sha256(png).hexdigest()
            if digest in seen_images:
                continue
            if needs_check and verify is not None and not await verify(item.name, png):
                continue
            seen_images.add(digest)
            reference = store_png(png)
            images.append(
                {
                    "reference": reference,
                    "kind": "web_image",
                    "fetched_url": fetched,
                    "credit_url": item.page_url,
                }
            )
            break
        if not reference:
            missing.append(item.name)
        price = _price(thing)
        lines = [
            f"**{number}. {item.name}**"
            + (f" · {price}" if price else "")
            + f" · {item.page_url}"
        ]
        if reference:
            lines.append(f"![{item.name}]({reference})")
        cards.append("\n\n".join(lines))
    return {
        "cards": "\n\n".join(cards),
        "images": images,
        "shown": len(images),
        "without_picture": missing,
        "note": "The cards are added under your answer by the code.",
    }


async def image_shows(name: str, png: bytes, timeout: float) -> bool:
    """One short vision question: does this picture show that thing? Only a yes keeps it."""
    import base64
    import os

    from packages.ports import atlas_ports
    from services.orchestrator.model import GatewayModel

    data = "data:image/png;base64," + base64.b64encode(png).decode()
    try:
        reply = await GatewayModel.post(
            os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway")).rstrip(
                "/"
            )
            + "/vision/complete",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Does this picture show this thing itself: "
                                + name
                                + "? Answer with one word: yes or no.",
                            },
                            {"type": "image_url", "image_url": {"url": data}},
                        ],
                    }
                ],
                "timeout": timeout,
                "lang": "en",
                "max_tokens": 8,
            },
            timeout,
        )
    except Exception:  # noqa: BLE001 - no answer keeps the picture out
        return False
    words = str(reply.get("text", "")).strip().casefold().split()
    return bool(words) and words[0].strip(".!,;:") == "yes"


async def product_pages(titles: dict[str, str], timeout: float = 8.0) -> set[str]:
    """Which of these pages each present one specific product, by their titles.

    Shops often refuse automated readers, and a search engine's page content carries
    no product data: then one short call on the router models reads the titles of
    the pages the answer cites and names the product pages among them. Articles,
    rankings, category pages and home pages are not products. A failed call keeps none.
    """
    import asyncio

    from services.orchestrator import request_router

    if not titles:
        return set()
    listing = "\n".join(f"{n}. {title}" for n, title in enumerate(titles.values(), 1))
    payload = request_router.payload(listing, [], seconds=timeout)
    payload["messages"] = [
        {
            "role": "user",
            "content": "Here are the titles of web pages. Which ones are the page of "
            "one specific product someone can buy (one model, sold by a shop or a "
            "maker)? Rankings, articles, comparisons, category or search pages and "
            "home pages are not. Reply with JSON only: "
            '{"products": [the numbers of the product pages]}\n\n' + listing,
        }
    ]
    payload["max_tokens"] = 80
    try:
        async with asyncio.timeout(timeout):
            reply = await request_router._gateway(payload, timeout)
        value = json.loads(str(reply.get("text") or ""))
    except Exception:  # noqa: BLE001 - no answer keeps no page
        return set()
    numbers = value.get("products") if isinstance(value, dict) else None
    if not isinstance(numbers, list):
        return set()
    urls = list(titles)
    return {
        urls[n - 1]
        for n in numbers
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(urls)
    }


async def matching_things(
    request: str, names: dict[str, str], timeout: float = 8.0
) -> set[str]:
    """Which of these things are what the person asked to see.

    A page can be a real product page and still unrelated to the request (a
    television and a water bottle beside the teapots asked for, production
    2026-12-23). One short call on the router models reads the request and the
    names, and keeps the matching ones. A failed call keeps none.
    """
    import asyncio

    from services.orchestrator import request_router

    if not names:
        return set()
    listing = "\n".join(f"{n}. {name}" for n, name in enumerate(names.values(), 1))
    payload = request_router.payload(request, [], seconds=timeout)
    payload["messages"] = [
        {
            "role": "user",
            "content": "What the person asked for:\n"
            + request[-1500:]
            + "\n\nThings found on the web:\n"
            + listing
            + "\n\nWhich of these things are what the person is looking for (the "
            "same kind of thing, not an accessory, not something else)? Reply "
            'with JSON only: {"matching": [their numbers]}',
        }
    ]
    payload["max_tokens"] = 80
    try:
        async with asyncio.timeout(timeout):
            reply = await request_router._gateway(payload, timeout)
        value = json.loads(str(reply.get("text") or ""))
    except Exception:  # noqa: BLE001 - no answer keeps none
        return set()
    numbers = value.get("matching") if isinstance(value, dict) else None
    if not isinstance(numbers, list):
        return set()
    urls = list(names)
    return {
        urls[n - 1]
        for n in numbers
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(urls)
    }

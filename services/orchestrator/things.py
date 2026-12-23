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
    # Empty when no page of the thing itself is known: its picture is then
    # searched for, and the page it was found on becomes the card's link.
    page_url: str = Field(default="", max_length=2000)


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
# A picture found: the address it was fetched from, its bytes, the page it is on.
Found = tuple[str, bytes, str]
# The longest one thing's page and picture may take.
THING_SECONDS = 25.0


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
    import asyncio

    things: list[Thing] = []
    seen_pages: set[str] = set()
    for item in request.things:
        if item.page_url and item.page_url in seen_pages:
            continue
        seen_pages.add(item.page_url)
        things.append(item)

    async def picture(url: str) -> tuple[str, bytes] | None:
        try:
            fetched, raw = await fetch_image(url)
            return fetched, normalize(raw)
        except (ValueError, aiohttp.ClientError, TimeoutError):
            return None

    async def looked_up(item: Thing) -> tuple[dict[str, str], str, list[Found]]:
        """The thing's page data, its link and its picture, if one is found."""
        thing = (await page(item.page_url) if item.page_url else None) or {}
        link = item.page_url
        if thing and thing.get("product") != "yes":
            # A page read that is not one product (a ranking, a category) is
            # not this thing's own page: its picture is searched for instead.
            thing, link = {}, ""
        if thing.get("image") and (got := await picture(thing["image"])):
            return thing, link, [(got[0], got[1], link)]
        if search is None or verify is None:
            return thing, link, []
        try:
            found = await search(item.name)
        except Exception:  # noqa: BLE001 - a refused search (quota, cap) gives no picture
            found = []
        host = urlsplit(link).hostname or ""
        same_site = [
            pair for pair in found if host and urlsplit(pair[1]).hostname == host
        ]
        others = [pair for pair in found if pair not in same_site]
        for url, credit in (same_site + others)[:4]:
            got = await picture(url)
            if got is not None and await verify(item.name, got[1]):
                return thing, link, [(got[0], got[1], credit)]
        return thing, link, []

    async def bounded(item: Thing) -> tuple[dict[str, str], str, list[Found]]:
        # The things are looked up at the same time; a slow one loses its
        # picture, never the others' (staging 356: up to six things to show).
        try:
            return await asyncio.wait_for(looked_up(item), THING_SECONDS)
        except TimeoutError:
            return {}, item.page_url, []

    results = await asyncio.gather(*(bounded(item) for item in things))
    cards: list[str] = []
    images: list[Message] = []
    seen_images: set[str] = set()
    missing: list[str] = []
    for item, (thing, link, pictures) in zip(things, results, strict=True):
        reference = ""
        for fetched, png, credit in pictures:
            digest = hashlib.sha256(png).hexdigest()
            if digest in seen_images:
                continue
            seen_images.add(digest)
            reference = store_png(png)
            link = link or credit
            images.append(
                {
                    "reference": reference,
                    "kind": "web_image",
                    "fetched_url": fetched,
                    "credit_url": link,
                }
            )
        if not reference:
            missing.append(item.name)
            if not link:
                # Neither a page nor a picture: nothing to show.
                continue
        price = _price(thing)
        lines = [
            f"**{len(cards) + 1}. {item.name}**"
            + (f" · {price}" if price else "")
            + f" · {link}"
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


def _json_reply(text: str) -> object:
    text = text.strip().removeprefix("```json").removeprefix("```")
    return json.loads(text.removesuffix("```").strip())


async def presented_things(
    asked: str,
    answer: str,
    previous: str,
    pages: dict[str, str],
    timeout: float = 10.0,
) -> list[Thing]:
    """The real things the answer presents that the person asked to see.

    Cards used to follow the pages the answer cited. An answer that cited a
    ranking, a category page or nothing at all showed no card although it named
    the things, and the same model sold by two shops got two cards (staging 356,
    3 of 5 "show me" turns). One call on the router models reads the request, the
    answers and the pages known in the conversation. It lists the things
    themselves, in the answer's order, once each, with each one's own page when
    one is known. A failed call lists none.
    """
    import asyncio

    from services.orchestrator import request_router

    if not (answer.strip() or previous.strip()):
        return []
    urls = list(pages)[:40]
    listing = "\n".join(
        f"{n}. {pages[url][:120]} <{url[:200]}>" for n, url in enumerate(urls, 1)
    )
    content = (
        "What the person is looking for:\n"
        + asked[-1500:]
        + "\n\nThe assistant's previous answer:\n"
        + (previous[-4000:] or "(none)")
        + "\n\nThe assistant's latest answer:\n"
        + answer[-4000:]
        + "\n\nWeb pages known in this conversation:\n"
        + (listing or "(none)")
        + "\n\nList the distinct real things (specific products, places or works) "
        "that the latest answer presents, or, if it presents none, that the previous "
        "answer presents. Keep only those of the kind the person is looking for (not "
        "an accessory, not something else). Keep the answer's order, at most "
        f"{MAX_THINGS}, one entry per thing even when several pages show it. For "
        "each, give its name as the answer writes it, and the number of the known "
        "page that is that one thing's own page (its product or official page, not "
        "a ranking, a category, a search page or another thing's page), or 0 if "
        'none is. Reply with JSON only: {"things": [{"name": "...", "page": 0}]}'
    )
    payload = request_router.payload(asked[-1500:], [], seconds=timeout)
    payload["messages"] = [{"role": "user", "content": content}]
    payload["max_tokens"] = 500
    try:
        async with asyncio.timeout(timeout):
            reply = await request_router._gateway(payload, timeout)
        value = _json_reply(str(reply.get("text") or ""))
    except Exception:  # noqa: BLE001 - no answer lists no thing
        return []
    rows = value.get("things") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        return []
    things: list[Thing] = []
    names: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = " ".join(str(row.get("name") or "").split())[:200]
        number = row.get("page")
        if not name or name.casefold() in names:
            continue
        names.add(name.casefold())
        url = (
            urls[number - 1]
            if isinstance(number, int)
            and not isinstance(number, bool)
            and 1 <= number <= len(urls)
            else ""
        )
        things.append(Thing(name=name, page_url=url))
    return things[:MAX_THINGS]

"""Audit the Mindbox catalog and build a YML feed for three advertising categories."""

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from itertools import zip_longest
from pathlib import Path
import re
from urllib.parse import urlsplit

import aiohttp
from lxml import etree
from PIL import Image, ImageFile


CATEGORIES = {"105", "389", "117"}
ANOMALY = "00-04298797"
MAX_XML_BYTES = 90_000_000  # GitHub's per-file limit is stricter than Direct's 512 MB.
MAX_IMAGE_BYTES = 10_000_000
IMAGE_PREFIX_BYTES = 65_536
IMAGE_CONNECTIONS = 20
IMAGE_FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}
MASKED_CODE = re.compile(r"(?<![\w.-])[\w.-]*\*{2,}[\w*.-]*(?![\w.-])")
MASKED_SHORT_SUFFIX = re.compile(r"(?<=\s)\d\*\d$")
BATTERY_OTHER = re.compile(
    r"мотоцик|мотоаккум|\bмото\b|скутер|квадроцикл|снегоход|грузов|тягач|спецтех|"
    r"трактор|лодоч|промышлен|\bибп\b", re.I
)
BATTERY_PASSENGER = re.compile(r"легков", re.I)
PRICE = re.compile(r"\d+(?:\.\d{1,2})?")


def rubles(value):
    value = str(value).strip()
    if not PRICE.fullmatch(value):
        return None
    return Decimal(value)


def clean_name(value):
    value = MASKED_SHORT_SUFFIX.sub("", MASKED_CODE.sub("", value.strip()).rstrip())
    value = re.sub(r"(?:\s*/){2,}", " /", value)
    return " ".join(value.split()).rstrip(" ,;–—/")


def site_url(value, *, picture=False):
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port is not None:
            return False
    except ValueError:
        return False
    if picture:
        return host == "autorus.ru" or host.endswith(".autorus.ru")
    return host in {"www.autorus.ru", "autorus.ru"}


async def check_image(session, url):
    if not site_url(url, picture=True):
        return "image_host"
    headers = {"Accept": "image/*", "Range": f"bytes=0-{IMAGE_PREFIX_BYTES - 1}"}
    for attempt in range(2):
        try:
            async with session.get(url, headers=headers, allow_redirects=False) as response:
                if response.status >= 500 or response.status in {403, 429}:
                    raise OSError(f"Image host returned HTTP {response.status}")
                if response.status not in {200, 206}:
                    return "image_http"
                if not response.content_type.startswith("image/"):
                    return "image_format"
                if response.status == 206:
                    content_range = re.fullmatch(r"bytes 0-\d+/(\d+)", response.headers.get("Content-Range", ""))
                    length = int(content_range[1]) if content_range else None
                else:
                    length = response.content_length
                if length is None or length > MAX_IMAGE_BYTES:
                    return "image_size"
                prefix = await response.content.readexactly(min(length, IMAGE_PREFIX_BYTES))
            parser = ImageFile.Parser()
            parser.feed(prefix)
            if parser.image is None or parser.image.format not in IMAGE_FORMATS:
                return "image_format"
            width, height = parser.image.size
            if min(width, height) < 450:
                return f"image_dimensions_{width}x{height}"
            return None
        except (aiohttp.ClientError, asyncio.IncompleteReadError, TimeoutError, OSError):
            if attempt == 0:
                await asyncio.sleep(0.5)
            else:
                return "image_service_error"
        except (ValueError, Image.DecompressionBombError):
            return "image_format"


def original_picture(url):
    parsed = urlsplit(url)
    if parsed.hostname == "image-optimizer.autorus.ru":
        match = re.fullmatch(
            r"/photos/pvj/([0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f-]{36}\.(?:jpe?g|png|webp|gif))",
            parsed.path, re.I,
        )
        if match:
            return f"https://photos.autorus.ru/upload/{match[1]}"
    return url


async def usable_picture(session, url, placeholders):
    if url in placeholders:
        return url, "placeholder_picture"
    if not site_url(url, picture=True):
        return url, "image_host"
    original = original_picture(url)
    original_error = None
    if original != url and original not in placeholders:
        original_error = await check_image(session, original)
        if not original_error:
            return original, None
    reason = await check_image(session, url)
    if reason and original_error == "image_service_error":
        reason = original_error
    return url, reason


def parse_source(path, selected):
    counts = {category: Counter() for category in sorted(CATEGORIES)}
    candidates = {}
    seen = set()
    duplicates = set()
    category_rows = {}
    placeholders = Counter()
    anomaly = None
    source_date = None
    found_offers = False

    parser = etree.iterparse(
        str(path), events=("start", "end"), tag=("yml_catalog", "category", "offers", "offer"),
        load_dtd=False, no_network=True, resolve_entities=False,
    )
    for event, elem in parser:
        if event == "start":
            if elem.tag == "yml_catalog":
                source_date = elem.get("date")
            if elem.tag == "offers" and elem.getparent().tag == "shop":
                found_offers = True
            continue
        if elem.tag == "category" and elem.getparent().tag == "categories":
            if elem.get("id") in CATEGORIES:
                category_rows[elem.get("id")] = ((elem.text or "").strip(), elem.get("url", ""))
        if elem.tag != "offer" or elem.getparent().tag != "offers":
            continue

        offer_id = elem.get("id", "")
        if offer_id in seen:
            duplicates.add(offer_id)
        seen.add(offer_id)
        category = elem.findtext("categoryId", "").strip()
        if category in CATEGORIES:
            stat = counts[category]
            stat["offers"] += 1
            if offer_id in selected:
                stat["preselected"] += 1
            available = elem.get("available") == "true"
            if available:
                stat["available"] += 1
            price = rubles(elem.findtext("price", ""))
            if not available and price == 0:
                stat["unavailable_zero_price"] += 1
            name = elem.findtext("name", "").strip()
            if "*" in name:
                stat["masked_name"] += 1
            params = {p.get("name"): (p.text or "").strip() for p in elem.findall("param")}
            pictures = [p.text.strip() for p in elem.findall("picture") if p.text and p.text.strip()]
            no_image = params.get("noImage", "").casefold() == "true"
            if available and no_image:
                stat["available_no_image"] += 1
            if no_image:
                placeholders.update(pictures)
            other_battery = category == "117" and BATTERY_OTHER.search(" ".join([name, *params.values()]))
            unknown_battery = category == "117" and not other_battery and not BATTERY_PASSENGER.search(
                params.get("akbNaznacheniye", "") or name
            )
            if available and other_battery:
                stat["available_battery_other"] += 1
            if available and unknown_battery:
                stat["available_battery_unconfirmed"] += 1
            if offer_id == ANOMALY:
                anomaly = {"name": name, "price": str(price), "available": available,
                           "url": elem.findtext("url"), "params": params}
            if available and price is not None and price > 0 and not other_battery and not unknown_battery and offer_id:
                candidates[offer_id] = {
                    "category": category, "price": price, "url": elem.findtext("url", "").strip(),
                    "name": name, "vendor": elem.findtext("vendor", "").strip(),
                    "vendor_code": elem.findtext("vendorCode", "").strip(),
                    "pictures": pictures, "no_image": no_image, "params": params,
                }
        elem.clear()
        while elem.getprevious() is not None:
            del elem.getparent()[0]

    if not found_offers or set(category_rows) != CATEGORIES or not source_date:
        raise ValueError("Expected complete Mindbox YML with categories 105, 389 and 117")
    for offer_id in duplicates:
        item = candidates.pop(offer_id, None)
        if item:
            counts[item["category"]]["rejected_duplicate_id"] += 1
    return candidates, placeholders, category_rows, {
        "source_date": source_date, "distinct_ids": len(seen), "duplicate_ids": len(duplicates),
        "categories": counts, "anomaly": anomaly, "placeholder_urls": placeholders.most_common(10),
    }


async def check_pictures(urls, placeholders):
    connector = aiohttp.TCPConnector(limit=IMAGE_CONNECTIONS, limit_per_host=IMAGE_CONNECTIONS)
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=15)
    async with aiohttp.ClientSession(connector=connector, timeout=timeout, trust_env=True,
                                     auto_decompress=False) as session:
        results = {}
        # Bound queued work and report progress for long first builds.
        for start in range(0, len(urls), 200):
            batch = urls[start:start + 200]
            replies = await asyncio.gather(*(usable_picture(session, url, placeholders) for url in batch))
            results.update(zip(batch, replies))
            if len(urls) > 200 and (len(results) % 1000 == 0 or len(results) == len(urls)):
                print(f"Checked {len(results)}/{len(urls)} image URLs", flush=True)
        return results


def build_xml(candidates, placeholders, names, report, output, now):
    counts = report["categories"]
    accepted = []
    for offer_id, item in candidates.items():
        stat = counts[item["category"]]
        name = clean_name(item["name"])
        if offer_id == ANOMALY:
            stat["excluded_known_price_volume_anomaly"] += 1
        elif not name or "**" in name:
            stat["unresolved_masked_name"] += 1
        elif not site_url(item["url"]):
            stat["invalid_product_url"] += 1
        elif item["no_image"] or not item["pictures"]:
            stat["missing_real_picture"] += 1
        else:
            accepted.append((offer_id, item, name))

    photos_by_category = {category: {} for category in sorted(CATEGORIES)}
    for _, item, _ in accepted:
        photos_by_category[item["category"]].update(dict.fromkeys(item["pictures"]))
    photos = list(dict.fromkeys(
        url for group in zip_longest(*photos_by_category.values()) for url in group if url
    ))
    pictures = asyncio.run(check_pictures(photos, placeholders))
    transient = sum(reason == "image_service_error" for _, reason in pictures.values())
    report["image_urls_checked"] = len(pictures)
    report["image_service_errors"] = transient

    catalog = etree.Element("yml_catalog", date=report["source_date"])
    shop = etree.SubElement(catalog, "shop")
    for tag, value in (("name", "АВТОРУСЬ"), ("company", "АВТОРУСЬ"), ("url", "https://www.autorus.ru")):
        etree.SubElement(shop, tag).text = value
    etree.SubElement(etree.SubElement(shop, "currencies"), "currency", id="RUB", rate="1")
    categories = etree.SubElement(shop, "categories")
    for category, (name, _) in sorted(names.items()):
        etree.SubElement(categories, "category", id=category).text = name
    offers = etree.SubElement(shop, "offers")
    category_pictures = {}
    for offer_id, item, name in sorted(accepted):
        stat = counts[item["category"]]
        results = [pictures[url] for url in item["pictures"]]
        picture = next((url for url, reason in results if reason is None), None)
        if not picture:
            stat[results[0][1]] += 1
            continue
        code = item["vendor_code"]
        if "*" in code:
            code = ""
        category = item["category"]
        if site_url(names[category][1]):
            category_pictures.setdefault(category, picture)
        offer = etree.SubElement(offers, "offer", id=offer_id, available="true")
        for tag, value in (
            ("name", name), ("url", item["url"]), ("price", format(item["price"], "f")),
            ("currencyId", "RUB"), ("categoryId", item["category"]), ("picture", picture),
            ("vendor", item["vendor"]), ("vendorCode", code),
        ):
            if value:
                etree.SubElement(offer, tag).text = value
        for key, value in item["params"].items():
            if key and value and key not in {"createdAt", "noImage", "arusSalePoints", "arusPrivateLabel"}:
                etree.SubElement(offer, "param", name=key).text = value
        if category in category_pictures:
            etree.SubElement(offer, "collectionId").text = category
        stat["published"] += 1

    report["published"] = len(offers)
    if any(not counts[category]["published"] for category in CATEGORIES):
        report["error"] = "At least one category has no offers with an acceptable image"
        return False
    if category_pictures:
        collections = etree.SubElement(shop, "collections")
        for category, picture in sorted(category_pictures.items()):
            name, url = names[category]
            collection = etree.SubElement(collections, "collection", id=category)
            etree.SubElement(collection, "url").text = url
            etree.SubElement(collection, "picture").text = picture
            etree.SubElement(collection, "name").text = name

    source_date = datetime.fromisoformat(report["source_date"])
    if source_date.tzinfo is None or not now - timedelta(hours=48) <= source_date <= now:
        raise ValueError("Mindbox snapshot is expired or has an invalid timestamp")
    expires = (source_date + timedelta(hours=48)).astimezone(timezone.utc)
    report["expires_at"] = expires.isoformat()
    catalog.addprevious(etree.Comment(f" autorus-feed expires={expires.isoformat()} "))
    xml = etree.tostring(etree.ElementTree(catalog), encoding="UTF-8", xml_declaration=True,
                         pretty_print=True)
    if len(xml) > MAX_XML_BYTES:
        raise ValueError(f"Feed exceeds publication limit: {len(xml)} bytes")
    etree.fromstring(xml)
    report["xml_bytes"] = len(xml)
    temp = output.with_suffix(".tmp")
    temp.write_bytes(xml)
    temp.replace(output)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--report", type=Path, default=Path("audit.json"))
    parser.add_argument("--output", type=Path, default=Path("feed.xml"))
    args = parser.parse_args()
    selected_path = Path(__file__).resolve().parents[1] / "src/selected-ids.json"
    selected = set(json.loads(selected_path.read_text(encoding="utf-8")))
    candidates, placeholders, categories, report = parse_source(args.source, selected)
    built = build_xml(candidates, placeholders, categories, report, args.output, datetime.now(timezone.utc))
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"published": report.get("published", 0), "xml_bytes": report.get("xml_bytes"),
                      "audit": str(args.report)}, ensure_ascii=False))
    if not built:
        raise SystemExit(report.get("error", "No offers passed the feed and image checks."))


if __name__ == "__main__":
    main()

"""Audit the Mindbox catalog and build a YML feed from verified site data."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from lxml import etree
from PIL import Image


CATEGORIES = {"105", "389", "117"}
ANOMALY = "00-04298797"
MAX_XML_BYTES = 90_000_000  # GitHub's per-file limit is stricter than Direct's 512 MB.
MAX_IMAGE_BYTES = 10_000_000
IMAGE_FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}
MASKED_SUFFIX = re.compile(r"(?:^|\s)[\w./-]*\*+[\w*./-]*\s*$")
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
    return MASKED_SUFFIX.sub("", value.strip()).rstrip(" ,;–—").strip()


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


class ImageRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not site_url(newurl, picture=True):
            raise ValueError("unexpected image host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_image(url):
    if not site_url(url, picture=True):
        return None, "image_host"
    try:
        request = Request(url, headers={"Accept": "image/*"})
        with build_opener(ImageRedirect()).open(request, timeout=15) as response:
            if response.status != 200 or not response.headers.get_content_type().startswith("image/"):
                return None, "image_http"
            data = response.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            return None, "image_size"
        with Image.open(BytesIO(data)) as picture:
            size = picture.size
            if picture.format not in IMAGE_FORMATS:
                return None, "image_format"
            if min(size) < 450:
                return None, f"image_dimensions_{size[0]}x{size[1]}"
            picture.verify()
        with Image.open(BytesIO(data)) as picture:
            picture.load()
        return sha256(data).hexdigest(), None
    except (OSError, ValueError, Image.DecompressionBombError):
        return None, "image_unavailable"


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


def verified_picture(url):
    if not site_url(url, picture=True):
        return url, None, "image_host"
    original = original_picture(url)
    if original != url:
        digest, reason = check_image(original)
        if not reason:
            return original, digest, None
    digest, reason = check_image(url)
    return url, digest, reason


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
            if available and other_battery:
                stat["available_battery_other"] += 1
            if offer_id == ANOMALY:
                anomaly = {"name": name, "price": str(price), "available": available,
                           "url": elem.findtext("url"), "params": params}
            if available and price is not None and price > 0 and not other_battery and offer_id:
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


def audit_samples(candidates, preselected, report):
    samples = {}
    for category in sorted(CATEGORIES):
        matches = [(offer_id, item) for offer_id, item in candidates.items()
                   if offer_id in preselected and item["category"] == category and
                   item["pictures"] and not item["no_image"]]
        samples.update(matches[:3])
    with ThreadPoolExecutor(max_workers=4) as executor:
        checks = executor.map(check_image, [item["pictures"][0] for item in samples.values()])
        originals = executor.map(verified_picture, [item["pictures"][0] for item in samples.values()])
        report["image_samples"] = [
            {"id": offer_id, "category": item["category"], "url": item["pictures"][0],
             "result": reason or "dimensions_and_format_pass", "original_url": original,
             "original_result": original_reason or "dimensions_and_format_pass"}
            for (offer_id, item), (_, reason), (original, _, original_reason)
            in zip(samples.items(), checks, originals)
        ]


def verified_fields(item, record, now, placeholders):
    if not isinstance(record, dict):
        return None, "no_site_evidence"
    if record.get("available") is not True:
        return None, "site_unavailable"
    if record.get("category") != item["category"]:
        return None, "category_mismatch"
    try:
        checked = datetime.fromisoformat(record.get("checked_at", ""))
    except (TypeError, ValueError):
        return None, "invalid_check_date"
    if checked.tzinfo is None or not now - timedelta(hours=24) <= checked <= now:
        return None, "site_evidence_expired"
    if record.get("currency") not in {"RUB", "RUR"} or rubles(record.get("price")) != item["price"]:
        return None, "price_or_currency_mismatch"
    url = record.get("url")
    if not isinstance(url, str) or not site_url(url) or url != item["url"]:
        return None, "product_url_mismatch"
    name = record.get("name")
    code = record.get("vendor_code")
    photo = record.get("picture")
    if not photo and not item["no_image"] and item["pictures"]:
        photo = item["pictures"][0]
    if not all(isinstance(value, str) and value.strip() for value in (name, code, photo)):
        return None, "missing_product_fields"
    name = clean_name(name)
    if not name or "*" in name or "*" in code:
        return None, "unresolved_masked_name"
    if item["vendor"] and item["vendor"].casefold() not in name.casefold():
        return None, "missing_brand"
    if item["category"] == "117":
        use = str(record.get("vehicle_type", ""))
        if BATTERY_OTHER.search(f"{name} {use}") or not BATTERY_PASSENGER.search(use):
            return None, "battery_type"
    if photo in placeholders or (item["no_image"] and photo in item["pictures"]):
        return None, "placeholder_picture"
    return (name, code.strip(), photo, checked), None


def build_xml(candidates, placeholders, names, report, evidence, output, now):
    counts = report["categories"]
    accepted = []
    for offer_id, item in candidates.items():
        stat = counts[item["category"]]
        if offer_id == ANOMALY:
            stat["excluded_known_price_volume_anomaly"] += 1
            continue
        fields, reason = verified_fields(item, evidence.get(offer_id), now, placeholders)
        if reason:
            stat[reason] += 1
        else:
            accepted.append((offer_id, item, fields))

    photos = list(dict.fromkeys(fields[2] for _, _, fields in accepted))
    placeholder_hashes = set()
    with ThreadPoolExecutor(max_workers=4) as executor:
        pictures = dict(zip(photos, executor.map(verified_picture, photos)))
        for digest, reason in executor.map(check_image, placeholders):
            if not reason:
                placeholder_hashes.add(digest)

    catalog = etree.Element("yml_catalog", date=report["source_date"])
    shop = etree.SubElement(catalog, "shop")
    for tag, value in (("name", "АВТОРУСЬ"), ("company", "АВТОРУСЬ"), ("url", "https://www.autorus.ru")):
        etree.SubElement(shop, tag).text = value
    etree.SubElement(etree.SubElement(shop, "currencies"), "currency", id="RUB", rate="1")
    categories = etree.SubElement(shop, "categories")
    for category, (name, _) in sorted(names.items()):
        etree.SubElement(categories, "category", id=category).text = name
    offers = etree.SubElement(shop, "offers")
    verified_until = []
    category_pictures = {}
    for offer_id, item, (name, code, picture, checked) in sorted(accepted):
        stat = counts[item["category"]]
        picture, digest, reason = pictures[picture]
        if reason or picture in placeholders or digest in placeholder_hashes:
            stat[reason or "placeholder_picture_hash"] += 1
            continue
        category = item["category"]
        if site_url(names[category][1]):
            category_pictures.setdefault(category, picture)
        offer = etree.SubElement(offers, "offer", id=offer_id, available="true")
        for tag, value in (
            ("name", name), ("url", item["url"]), ("price", format(item["price"], "f")),
            ("currencyId", "RUB"), ("categoryId", item["category"]), ("picture", picture),
            ("vendor", item["vendor"]), ("vendorCode", code), ("custom_label_0", "checked"),
        ):
            if value:
                etree.SubElement(offer, tag).text = value
        for key, value in item["params"].items():
            if key and value and key not in {"createdAt", "noImage", "arusSalePoints", "arusPrivateLabel"}:
                etree.SubElement(offer, "param", name=key).text = value
        if category in category_pictures:
            etree.SubElement(offer, "collectionId").text = category
        stat["checked"] += 1
        verified_until.append(checked + timedelta(hours=24))

    report["checked"] = len(offers)
    if not len(offers):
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
    expires = min(source_date + timedelta(hours=48), *verified_until).astimezone(timezone.utc)
    report["expires_at"] = expires.isoformat()
    catalog.addprevious(etree.Comment(f" verified-feed expires={expires.isoformat()} "))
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
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--report", type=Path, default=Path("audit.json"))
    parser.add_argument("--output", type=Path, default=Path("feed.xml"))
    parser.add_argument("--sample-images", action="store_true")
    args = parser.parse_args()
    selected_path = Path(__file__).resolve().parents[1] / "src/selected-ids.json"
    selected = set(json.loads(selected_path.read_text(encoding="utf-8")))
    candidates, placeholders, categories, report = parse_source(args.source, selected)
    if args.sample_images:
        audit_samples(candidates, selected, report)
    if args.evidence:
        evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        if not isinstance(evidence, dict):
            raise ValueError("Evidence must be an object keyed by offer ID")
        built = build_xml(candidates, placeholders, categories, report, evidence,
                          args.output, datetime.now(timezone.utc))
    else:
        built = False
        report["checked"] = 0
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"checked": report["checked"], "xml_bytes": report.get("xml_bytes"),
                      "audit": str(args.report)}, ensure_ascii=False))
    if args.evidence and not built:
        raise SystemExit("No offers passed site and image verification. Feed was not published.")


if __name__ == "__main__":
    main()

"""Read-only, first-party sources for the opt-in local research harness."""

import asyncio
import hashlib
import json
import os
import re
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Literal, NamedTuple
from urllib.parse import urljoin, urlsplit

import httpx
from agent_framework import tool
from lxml import etree, html

from . import feasibility, grounding, learn, topics
from .runtime import now
from .workspace import Table, build_blocks, valid


class Reference(NamedTuple):
    publisher: str
    title: str
    url: str
    columns: tuple[str, ...] = ()


REFERENCES = {
    "interconnect-rates": Reference("Azure pricing", "Multicloud Interconnect circuit pricing and transfer terms",
        "https://azure.microsoft.com/en-us/pricing/details/multicloud-interconnect/", ("Bandwidth", "Zone", "Tier", "Rate")),
    "aws-interconnect-regions": Reference("AWS documentation", "AWS Interconnect provider and region pairs",
        "https://docs.aws.amazon.com/interconnect/latest/userguide/region-availability.html", ("AWS region", "Connected region")),
    "aws-interconnect": Reference("AWS documentation", "AWS Interconnect attachments, latency and monitoring",
        "https://docs.aws.amazon.com/interconnect/latest/userguide/what-is-interconnect.html"),
    "aws-direct-connect": Reference("AWS documentation", "AWS Direct Connect public and private connections",
        "https://docs.aws.amazon.com/directconnect/latest/UserGuide/Welcome.html"),
    "aws-vpn": Reference("AWS documentation", "AWS Site-to-Site VPN concepts and charges",
        "https://docs.aws.amazon.com/vpn/latest/s2svpn/VPC_VPN.html"),
}

DIRECTORIES = {"Azure pricing": "https://azure.microsoft.com/en-us/pricing/",
               "AWS documentation": "https://docs.aws.amazon.com/"}


def publisher_link(publisher, base, href):
    try:
        target = urlsplit(urljoin(base, href))
    except ValueError:
        return ""
    root = DIRECTORIES.get(publisher)
    if not root or target.scheme != "https" or target.netloc != urlsplit(root).netloc or target.query:
        return ""
    pattern = (r"/en-us/pricing/details/(?:[a-z0-9-]+/){1,3}" if publisher == "Azure pricing" else
               r"/[A-Za-z0-9_-]+/(?:latest/(?:[A-Za-z0-9_-]+/){1,3}[A-Za-z0-9_-]+\.html)?")
    if not re.fullmatch(pattern, target.path):
        return ""
    return target._replace(fragment="").geturl()


async def web_content(client, url):
    async with client.stream("GET", url) as response:
        if response.status_code != 200 or response.headers.get("content-type", "").split(";", 1)[0] != "text/html":
            return None
        content = bytearray()
        async for chunk in response.aiter_bytes():
            if len(content) + len(chunk) > 1_500_000:
                return None
            content.extend(chunk)
        return bytes(content) or None


def related_links(publisher, base, content, focus):
    root = html.fromstring(content, parser=html.HTMLParser(no_network=True, encoding="utf-8"))
    found = {}
    ignored = {"azure", "aws", "pricing", "documentation", "amazon", "the", "and", "for", "with"}

    def terms(value):
        return {word.removesuffix("s") for word in re.findall(r"[a-z0-9]{2,}", value.lower())} - ignored

    wanted = terms(focus)
    for anchor in root.xpath("//a[@href]")[:3000]:
        url = publisher_link(publisher, base, anchor.get("href"))
        if not url or url == base or url in found:
            continue
        title = text(anchor)[:160] or urlsplit(url).path.strip("/").split("/")[-1]
        score = len(wanted & terms(title + " " + urlsplit(url).path))
        if score:
            found[url] = (score, Reference(publisher, title, url))
    return [entry for _, entry in sorted(found.values(), key=lambda pair: -pair[0])]


async def browse(publisher, focus, *, transport=None, limit=3):
    if publisher not in DIRECTORIES or not 1 <= limit <= 3:
        return []
    root = DIRECTORIES[publisher]
    async with asyncio.timeout(16), httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        index = await web_content(client, root)
        if not index:
            return []
        visited = {root}
        queue = related_links(publisher, root, index, focus)[:6]
        results = []
        while queue and len(visited) < 7 and len(results) < limit:
            entry = queue.pop(0)
            if entry.url in visited:
                continue
            visited.add(entry.url)
            content = await web_content(client, entry.url)
            if not content:
                continue
            if publisher == "AWS documentation":
                links = related_links(publisher, entry.url, content, focus)
                queue[:0] = [link for link in links if link.url.endswith(".html") and link.url not in visited][:3]
                if not entry.url.endswith(".html"):
                    continue
            page = extract(entry, content, focus)
            if page:
                results.append(page)
        return results


def text(node):
    return " ".join(node.text_content().split())


def monthly_rates(root):
    """Read USD monthly cells from the page's embedded data, never its placeholder price text."""
    document = text(root).lower()
    if "us dollars" not in document or "per month" not in document:
        return []
    rates = {}
    for table in root.xpath("//table[.//*[@data-amount]]"):
        headings = [text(cell) for cell in table.xpath(".//thead/tr/th")]
        if not headings or headings[0].casefold() != "circuit bandwidth":
            continue
        for row in table.xpath("./tbody/tr"):
            cells = row.xpath("./td|./th")
            if len(cells) != len(headings) or not re.fullmatch(r"\d+(?:\.\d+)? [GM]bps", text(cells[0])):
                continue
            bandwidth = text(cells[0])
            for heading, cell in zip(headings[1:], cells[1:]):
                tier = re.fullmatch(r"([\w -]+) price per month", heading, re.I)
                amounts = cell.xpath(".//@data-amount")
                if not tier or len(amounts) != 1:
                    continue
                try:
                    values = json.loads(amounts[0], parse_float=Decimal)["regional"]
                    for area, amount in values.items():
                        if not re.fullmatch(r"zone[1-9]", area) or not isinstance(amount, (Decimal, int)):
                            continue
                        value = Decimal(str(amount))
                        if value.is_finite() and 0 < value < 1_000_000_000:
                            key = (bandwidth, area, tier[1])
                            if key in rates and rates[key] != value:
                                return []
                            rates[key] = value
                except (KeyError, AttributeError, ValueError, TypeError, InvalidOperation):
                    continue
    return [f"{bandwidth} | Zone {area[-1]} | {tier} | USD {value:f} per month"
            for (bandwidth, area, tier), value in rates.items()]


def extract(reference, content, focus):
    root = html.fromstring(content, parser=html.HTMLParser(no_network=True, encoding="utf-8"))
    for node in root.xpath("//script|//style|//noscript|//nav|//footer|//form"):
        node.drop_tree()
    entries = {}
    if reference.publisher == "Azure pricing":
        rows = monthly_rates(root)
        entries = {row: row.split(" | ") for row in rows}
        terms = [text(node) for node in root.xpath("//p") if re.search(
            r"\b(?:monthly price|price estimates|per month|pricing zone|per-GB|additional charges)\b", text(node), re.I)]
        lines = [*terms, *rows]
        if not rows:
            lines.extend(text(node) for node in root.xpath("//main//p|//main//li")
                         if not node.xpath(".//*[@data-amount]") and "$-" not in text(node))
    else:
        lines = [text(node) for node in root.xpath("//*[@id='main-col-body']//p")]
        if reference.columns:
            for entry in root.xpath("//*[@id='main-col-body']//li/p"):
                row = text(entry)
                cells = re.split(r" [-\u2013\u2014] ", row)
                if len(cells) == len(reference.columns) and all(cells):
                    entries[row] = cells
    candidates = list(dict.fromkeys(line for line in lines if 10 <= len(line) <= 1100))
    words = set(re.findall(r"[a-z0-9]+", focus.lower()))
    candidates.sort(key=lambda line: -len(words.intersection(re.findall(r"[a-z0-9]+", line.lower()))))
    quotes = []
    remaining = 5200
    for line in candidates:
        if len(line) <= remaining:
            quotes.append(line)
            remaining -= len(line) + 2
    if not quotes:
        return None
    return dict(title=reference.title, url=reference.url, owner=reference.publisher, kind=reference.publisher,
                date=now()[:10], quotes=quotes, body="\n\n".join(quotes),
                entries={quote: entries[quote] for quote in quotes if quote in entries})


def cited_tables(pages, findings):
    cited = {(row["source"], row["quote"]) for row in findings}
    tables = []
    for key, page in pages.items():
        if not page.get("entries"):
            continue
        reference = next((entry for entry in REFERENCES.values() if entry.url == page["url"]), None)
        if not reference or not reference.columns:
            continue
        rows = [cells for quote, cells in page["entries"].items() if (key, quote) in cited]
        table = Table(type="table", title=f"{reference.title} [{key}]", columns=list(reference.columns), rows=rows)
        if len(rows) > 1 and valid(table):
            tables.append(table)
    return build_blocks(tables[:3], [])


async def read(source, focus, *, transport=None):
    reference = REFERENCES.get(source)
    if not reference:
        return None
    async with asyncio.timeout(12), httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        content = await web_content(client, reference.url)
        if not content:
            return None
        try:
            return extract(reference, content, focus)
        except (etree.ParserError, ValueError):
            return None


async def retail(meter, location, *, transport=None):
    if meter not in feasibility.METERS:
        return None
    async with asyncio.timeout(14), httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        region = await feasibility.region_code(client, location)
        if not region:
            return None
        line = await feasibility.estimate(client, region, meter, 1, None)
    if line["status"] != "usage required":
        return None
    quotes = [f"{line['productName']} | {line['skuName']} | {line['meterName']} | {region} | Consumption | "
              f"USD {tier['rate']} per {line['unit']} from {tier['start']} units | effective {line['effective']}"
              for tier in line["tiers"]]
    entry = dict(product=line["productName"], sku=line["skuName"], meter=line["meterName"], region=region,
                 unit=line["unit"], tiers=line["tiers"], quotes=quotes)
    return dict(title=line["meterName"], url=line["url"], owner="Azure retail", kind="Azure retail",
                date=now()[:10], body="\n\n".join(quotes), quotes=quotes, entries={quotes[0]: entry})


def retail_services(index):
    names = {*index.values(), *topics.COLLECTIONS, *(meter.service for meter in feasibility.METERS.values()),
             "Azure Kubernetes Service", "Azure Cosmos DB", "SQL Database", "Virtual Machines", "Azure Firewall",
             "Bandwidth", "Azure DNS", "Virtual Network", "VPN Gateway", "Application Gateway", "Azure Front Door Service"}
    return {label.casefold(): label for name in names for label in (name, name.removeprefix("Azure "))
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9 -]{1,79}", label)}


def meter_rows(data, service, region, focus, *, entries=None):
    if not isinstance(data, dict) or data.get("NextPageLink") or not isinstance(data.get("Items"), list):
        return []
    groups, ambiguous = {}, set()
    for entry in data["Items"]:
        if not isinstance(entry, dict) or any(entry.get(key) != value for key, value in (
                ("serviceName", service), ("armRegionName", region), ("currencyCode", "USD"), ("type", "Consumption"))):
            continue
        if entry.get("isPrimaryMeterRegion") is not True or entry.get("reservationTerm"):
            continue
        fields = tuple(entry.get(key) for key in ("productName", "skuName", "meterName", "unitOfMeasure", "meterId"))
        if not all(isinstance(value, str) and 1 <= len(value) <= 140 and not re.search(r"[\r\n|]", value) for value in fields):
            continue
        product, sku, meter, unit, identifier = fields
        arm = entry.get("armSkuName") or "-"
        if not isinstance(arm, str) or len(arm) > 120 or re.search(r"[\r\n|]", arm):
            continue
        shape = (product, sku, arm, meter, unit)
        description = " ".join(shape).casefold()
        if any(label in description and label not in focus.casefold() for label in ("spot", "windows", "low priority", "dev/test")):
            continue
        try:
            effective = date.fromisoformat(entry["effectiveStartDate"][:10])
            if effective.isoformat() > now()[:10]:
                continue
            start, rate = (Decimal(str(entry[key])) for key in ("tierMinimumUnits", "retailPrice"))
            if not all(value.is_finite() and 0 <= value < 10 ** 12 and value.as_tuple().exponent >= -16
                       for value in (start, rate)):
                raise ValueError
        except (InvalidOperation, ValueError, KeyError, TypeError):
            ambiguous.add(shape)
            continue
        identity, applied, tiers = groups.setdefault(shape, (identifier, effective, {}))
        if identity != identifier or effective != applied or start in tiers:
            ambiguous.add(shape)
        tiers[start] = rate
    wanted = set(re.findall(r"[a-z0-9]+", focus.casefold()))
    ranked = sorted(groups, key=lambda shape: (-len(wanted.intersection(re.findall(r"[a-z0-9]+", " ".join(shape).casefold()))), shape))
    rows = []
    for shape in ranked:
        identifier, effective, tiers = groups[shape]
        if shape in ambiguous or 0 not in tiers or not any(tiers.values()):
            continue
        product, sku, arm, meter, unit = shape
        row = (f"{product} | {sku} | ARM {arm} | {meter} | {region} | Consumption | {identifier} | effective {effective}" +
               "".join(f" | USD {rate:f} per {unit} from {start:f} units" for start, rate in sorted(tiers.items())))
        if len(row) <= 1100 and sum(map(len, rows)) + len(row) + 2 * len(rows) <= 5100:
            rows.append(row)
            if entries is not None:
                entries[row] = dict(product=product, sku=sku, meter=meter, region=region, unit=unit,
                                    tiers=[dict(start=str(start), rate=str(rate)) for start, rate in sorted(tiers.items())])
        if len(rows) == 12:
            break
    return rows


async def discover_prices(service, location, focus, *, transport=None):
    names = retail_services(await topics.catalog())
    service = names.get(service.casefold())
    if not service:
        return None
    async with asyncio.timeout(14), httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        region = await feasibility.region_code(client, location)
        if not region:
            return None
        filters = f"serviceName eq '{service}' and armRegionName eq '{region}' and priceType eq 'Consumption'"
        params = {"$filter": filters, "currencyCode": "'USD'", "meterRegion": "'primary'", "api-version": "2023-01-01-preview"}
        async with client.stream("GET", feasibility.PRICES, params=params) as response:
            response.raise_for_status()
            if not response.headers.get("content-type", "").startswith("application/json"):
                return None
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > 1_500_000:
                    return None
                content.extend(chunk)
        entries = {}
        rows = meter_rows(json.loads(content, parse_float=Decimal), service, region, focus, entries=entries)
        if not rows:
            return None
        return dict(title=f"{service} / {region} / candidate meters", url=str(response.request.url), kind="Azure retail",
                    date=now()[:10], body="\n\n".join(rows), quotes=rows, entries=entries)


async def billing_guides(query, menu):
    if "access tiers" in query and query.startswith(("Azure Blob Storage ", "Azure Storage ", "Azure Data Lake Storage ")):
        return (topics.Article("Access tiers for blob data", learn.BLOB_TIERS_ARTICLE),)
    if "pricing" not in query:
        return ()
    roots = {root for name, root in topics.collections().items() if f" {name} " in f" {query} "}
    represented = {root for root in roots if any(page.url.startswith(f"{topics.BASE}{root}/") for page in menu.values())}
    extra = sorted(roots - represented)[:2]
    candidates = list(menu.values())
    if extra:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            for entries in await asyncio.gather(*(topics.collection(client, root) for root in extra)):
                candidates.extend(entries)
    costs = [page for page in candidates if re.search(r"\b(?:costs?|pricing|billing)\b", page.url.rsplit("/", 1)[-1])]
    return tuple(topics.shortlist(tuple(costs), "plan manage cost billing pricing " + query, 3))


AZURE_DIRECTORY = topics.BASE + "azure/"
AZURE_PRODUCTS = "https://azure.microsoft.com/en-us/products/"
_directory = (0, {})


def directory_products(content):
    root = html.fromstring(content, parser=html.HTMLParser(no_network=True))
    labels = {}
    for anchor in root.xpath("//main//a[@href]")[:2500]:
        label = " ".join(anchor.text_content().split())
        target = anchor.get("href")
        if not re.fullmatch(r"(?:Azure|Microsoft) [A-Za-z][A-Za-z0-9 -]{1,69}", label):
            continue
        if not re.fullmatch(r"(?:(?:https://learn\.microsoft\.com)?/(?:en-us/)?azure/)?(?:[a-z0-9-]+/){1,3}", target):
            continue
        url = urljoin(AZURE_DIRECTORY, target)
        path = urlsplit(url).path.removeprefix("/en-us/").lstrip("/").rstrip("/")
        if path.startswith("azure/"):
            labels.setdefault(label, set()).add(path)
    return {label: next(iter(paths)) for label, paths in labels.items() if len(paths) == 1}


def product_labels(content):
    """Use only Azure product headings independently matched by a canonical product link."""
    root = html.fromstring(content, parser=html.HTMLParser(no_network=True, encoding="utf-8"))
    labels = {}
    for heading in root.xpath("//main//h3")[:1000]:
        label = " ".join(heading.text_content().split())
        if not re.fullmatch(r"Azure [A-Za-z][A-Za-z0-9 ]{1,69}", label):
            continue
        slug = label.removeprefix("Azure ").lower().replace(" ", "-")
        if AZURE_PRODUCTS + slug + "/" in heading.getparent().xpath(".//a/@href"):
            labels[label] = "azure/" + slug
    return labels


async def product_directory():
    global _directory
    expires, cached = _directory
    if expires <= monotonic():
        async def load(url, parse):
            try:
                async with asyncio.timeout(4):
                    content = await web_content(client, url)
                return parse(content) if content else {}
            except (ValueError, etree.ParserError, httpx.HTTPError, TimeoutError):
                return {}

        async with httpx.AsyncClient(follow_redirects=False) as client:
            primary, extra = await asyncio.gather(load(AZURE_DIRECTORY, directory_products),
                                                  load(AZURE_PRODUCTS, product_labels))
        _directory = monotonic() + (3600 if primary and extra else 60), extra | primary or cached
    return _directory[1]


async def documentation_catalog():
    reviewed = {name.casefold(): name for name in topics.COLLECTIONS if name.startswith("Azure ")}
    training, directory = await asyncio.gather(topics.catalog(), product_directory())
    names = reviewed | training
    for name in directory:
        names.setdefault(name.casefold(), name)
        short = name.removeprefix("Azure ")
        if len(short.split()) > 1:
            names.setdefault(short.casefold(), name)
    return names


async def documentation_menu(query, focus):
    menu = await topics.choices(query, focus)
    paths = _directory[1]
    product = max((name for name in paths if (query + " ").startswith(name + " ")), key=len, default=None)
    if not product or any(page.url.startswith(f"{topics.BASE}{paths[product]}/") for page in menu.values()):
        return menu
    async with httpx.AsyncClient(follow_redirects=False) as client:
        entries = await topics.collection(client, paths[product], directory=paths)
    if not entries:
        return menu
    selected = dict.fromkeys([*topics.shortlist(entries, focus), *menu.values()])
    return {f"T{index}": entry for index, entry in enumerate(list(selected)[:60], 1)}


def feature_pages(menu, query, focus):
    def words(value):
        return [re.sub(r"(?<=.{4})at(?:ion|ing|ed|e)$", "at", word.removesuffix("s"))
                for word in re.findall(r"[a-z][a-z0-9]{2,}", value.casefold()) if word not in {"the", "for", "and"}]

    def pairs(tokens):
        return [tuple(sorted(pair)) for pair in zip(tokens, tokens[1:]) if relevant.intersection(pair)]

    tokens = words(focus)
    if (expanded := topics.split_identifiers(focus, menu.values())) != focus:
        tokens.extend(words(expanded))
    common = {"with", "from", "what", "when", "your", "which", "using", "that", "also", "must", "only", "does",
              "have", "will", "need", "about", "should", "azure", "microsoft"}
    relevant = set(tokens) - set(words(query)) - common
    mentions = Counter(tokens)
    phrases = Counter(pairs(tokens))
    labels = {page: (words(page.title), words(page.url.rsplit("/", 1)[-1])) for page in menu.values()}
    words_by_page = {page: set(title + slug + words(page.section)) for page, (title, slug) in labels.items()}
    frequency = Counter(word for page_words in words_by_page.values() for word in page_words)
    selected = {}
    covered = {}
    for article, (title, slug) in labels.items():
        matched = relevant & words_by_page[article]
        adjacent = set(pairs(title) + pairs(slug)) & phrases.keys()
        if adjacent or len(matched) >= 2 or any(len(word) >= 9 or frequency[word] <= 2 for word in matched):
            covered[article] = adjacent
            selected[article] = (sum(phrases[pair] for pair in adjacent),
                                 sum(min(mentions[word], 3) for word in matched.intersection(title + slug)),
                                 sum(1 / frequency[word] for word in sorted(matched)))
    ranked = sorted(selected, key=selected.get, reverse=True)
    if len(ranked) < 3:
        return tuple(ranked)
    first = ranked[0]
    second = next((page for page in ranked[1:] if covered[page] - covered[first]), ranked[1])
    return first, second


def concept_guide(menu, focus):
    def words(value):
        return {term.removesuffix("s") for term in re.findall(r"[a-z]{4,}", value.casefold())} - {
            "azure", "microsoft", "about", "with", "from", "that", "your", "this", "what", "which", "when"}

    wanted = words(focus)
    candidates = {}
    for page in menu.values():
        slug = page.url.rsplit("/", 1)[-1]
        if not slug.startswith(("about-", "concept-", "concepts-")) and page.section.casefold() != "concepts":
            continue
        terms = words(page.title + " " + slug)
        overlap = wanted & terms
        if overlap:
            candidates[page] = len(overlap) / len(terms)
    return tuple(sorted(candidates, key=candidates.get, reverse=True)[:1])


def operation_guide(pages, focus):
    def terms(text):
        return {word.removesuffix("s") for word in re.findall(r"[a-z]{3,}", text.casefold())} - {
            "api", "azure", "get", "for", "the", "and", "with", "rest", "list", "service", "resource"}

    requested = terms(focus)
    known = {page["url"] for page in pages.values()}
    candidates = {}
    for page in pages.values():
        if page.get("kind") != "Microsoft Learn" or not page["url"].startswith(topics.BASE + "azure/"):
            continue
        for text in page.get("passages", {}).values():
            for match in re.finditer(r"\]\(([^\s()]{1,512})\)", text):
                link = match[1]
                if not link.startswith(("/rest/api/", "/en-us/rest/api/", topics.BASE + "rest/api/")):
                    continue
                target = urlsplit(urljoin(topics.BASE, link))
                if target.query or not re.fullmatch(r"/(?:en-us/)?rest/api/(?:[a-z0-9-]+/){1,4}[a-z0-9-]+", target.path):
                    continue
                url = learn.article_url(target.geturl())
                if not url or url in known:
                    continue
                title = target.path.rsplit("/", 1)[-1].replace("-", " ")
                overlap = requested & terms(title)
                if len(overlap) >= 2 or any(len(word) >= 8 for word in overlap):
                    candidates[url] = topics.Article(title, url, "REST API")
    return tuple(topics.shortlist(tuple(candidates.values()), focus, 1))


def research_allowed():
    return os.getenv("FDE_LEARN", "1") == "1" and os.getenv("FDE_RESEARCH_V2", "1") == "1"


def allowed_mcp():
    if not research_allowed():
        return ()
    configured = os.getenv("FDE_RESEARCH_MCP", ",".join(learn.DOC_TOOLS))
    return tuple(sorted(learn.DOC_TOOLS.keys() & {name.strip() for name in configured.split(",")}))


class EvidenceBook:
    def __init__(self, state, progress, *, max_tools, max_pages, lookup=learn.lookup, fetch=read, rates=retail,
                 paginated=False):
        self.state = state
        self.pages = state.setdefault("pages", {})
        self.completed = state.setdefault("completed", {})
        self.progress = progress
        self.max_tools = max_tools
        self.max_pages = max_pages
        self.paginated = paginated
        self.lookup = lookup
        self.fetch = fetch
        self.rates = rates
        self.lock = asyncio.Lock()
        self.mcp = ()
        self._articles = {}
        self.product_hint = ""
        self._selections = {}

    async def discover(self):
        allowed = allowed_mcp()
        advertised = await learn.public_tools(allowed) if set(allowed) == learn.DOC_TOOLS.keys() else ()
        self.mcp = tuple(sorted(set(advertised).intersection(allowed_mcp())))
        if self.state.get("mcp") and not set(self.state["mcp"]).issubset(self.mcp):
            raise ValueError("Previously authorized documentation tools unavailable.")
        self.state["mcp"] = list(self.mcp)
        self.progress("Learn MCP: " + (", ".join(self.mcp) if self.can_consult() else "not available"))

    def can_consult(self):
        return set(self.mcp).intersection(allowed_mcp()) == learn.DOC_TOOLS.keys()

    def tools(self, *, learn_only=False):
        if not research_allowed():
            return []
        tools = [tool(self.consult_learn, description=(
            "Search Microsoft Learn MCP for current product support, limitations, service docs and regional tables. "
            "Give a focused English service and feature search, never identifiers, customer text or URLs. "
            "Separate unrelated services. Leave article empty for discovery. If a retrieved article is relevant "
            "but the rule is missing, set article to its MS ID and search to a short section or feature phrase "
            "to reread that article locally. Results contain the only valid MS passage IDs."))] if self.can_consult() else []
        if not learn_only:
            catalog = "; ".join(f"{key}: {spec.title}" for key, spec in REFERENCES.items())
            tools.append(tool(self.read_official, description=(
                "Read an official article or published pricing table by source ID. Use the product's rate table "
                f"when available. Available IDs: {catalog}. No URLs.")))
            meters = "; ".join(f"{key}: {spec.name}" for key, spec in feasibility.METERS.items())
            tools.append(tool(self.retail_price, description=(
                "Verify a public Azure retail meter for a specified region. Supply only a listed meter ID and Azure "
                f"region. No private pricing or subscription access. Supported meters: {meters}.")))
            tools.append(tool(self.search_official, description=(
                "Discover first-party pages beyond the fixed list. Choose 'Microsoft Learn' for official Markdown "
                "documentation, 'Azure pricing' for product billing terms, or 'AWS documentation' for AWS guides. "
                "Specify a short product and feature topic, never a URL. Use this if a source is missing.")))
            tools.append(tool(self.find_meters, description=(
                "Find up to twelve matching public USD consumption meters beyond the fixed list. Give the Azure "
                "retail service name (for example Storage, VPN Gateway, Azure Firewall) and a public Azure region. "
                "Never pick among ambiguous products or assume these are all fees. Ask for missing SKU or usage.")))
        return tools

    def packet(self, keys=None, *, cached=False):
        result = {key: {field: self.pages[key][field] for field in ("kind", "title", "date", "passages")}
                  for key in (self.pages if keys is None else keys)}
        docs = {key: page for key, page in result.items() if key.startswith("MS")}
        if self.paginated:
            for page in docs.values():
                page["passages"] = page["passages"].copy()
        elif docs:
            visible = grounding.evidence_window(docs, set(), 4500 if cached else 9000)
            for key, page in docs.items():
                original = page["passages"]
                page["passages"] = {ref: text for ref, text in original.items() if ref in visible}
                if len(page["passages"]) < len(original):
                    page["section_lookup"] = key
        return result

    def add_page(self, page, microsoft):
        url = learn.article_url(page["url"]) if microsoft else page["url"]
        if not url:
            return None
        if not microsoft:
            kind = page["kind"]
            if kind == "Azure retail":
                if not url.startswith(feasibility.PRICES + "?"):
                    return None
            elif publisher_link(kind, DIRECTORIES.get(kind, ""), url) != url:
                return None
        for key, existing in self.pages.items():
            if existing["url"] == url:
                return key
        if len(self.pages) >= self.max_pages:
            return None
        prefix = "MS" if microsoft else "EXT"
        key = prefix + str(1 + sum(name.startswith(prefix) for name in self.pages))
        quotes = learn.cited_passages(key, page)
        if not quotes or len(page["body"]) > 5200:
            return None
        self.pages[key] = dict(id=key, title=page["title"][:240], url=url, date=page["date"], passages=quotes,
                               kind="Microsoft Learn" if microsoft else page["kind"], via=page.get("via", ""))
        if not microsoft and page.get("entries"):
            self.pages[key]["entries"] = page["entries"]
        return key

    async def finish_pending(self, *, learn_only):
        pending = self.state.get("pending_lookup")
        if not pending:
            return
        if "search" in pending:
            await self.consult_learn(pending["search"])
        elif not learn_only and "publisher" in pending:
            await self.search_official(pending["publisher"], pending["topic"])
        elif not learn_only and "service" in pending:
            await self.find_meters(pending["service"], pending["location"])
        elif not learn_only and "source" in pending:
            await self.read_official(pending["source"])
        elif not learn_only and "meter" in pending:
            await self.retail_price(pending["meter"], pending["location"])
        self.state.pop("pending_lookup", None)

    def source_allowance(self):
        """Share remaining pages across the current charged lookup and future lookups."""
        available = self.max_pages - len(self.pages)
        if not self.paginated:
            return available
        future = self.max_tools - self.state["tool_calls"]
        return (available + future) // (future + 1)

    async def collect(self, key, label, retrieve, pending, *, microsoft=False, reuse=None, refocus=None):
        async with self.lock:
            if not research_allowed() or ("search" in pending and not self.can_consult()):
                return {"notice": "Research is disabled or not authorized."}
            if key in self.completed:
                if key in self._selections:
                    return self._selections[key]
                return self.packet(self.completed[key], cached=True)
            if reuse and (keys := reuse()):
                return self.packet(keys, cached=True)
            if self.state.get("tool_calls", 0) >= self.max_tools or len(self.pages) >= self.max_pages:
                return {"notice": "Source budget reached. Answer from verified material; mark remaining gaps."}
            self.state["tool_calls"] = self.state.get("tool_calls", 0) + 1
            self.state["pending_lookup"] = pending
            allowance = self.source_allowance()
            self.progress(label)
            try:
                results = await retrieve()
            except (ValueError, etree.ParserError, httpx.HTTPError, TimeoutError, ExceptionGroup):
                results = []
            if not research_allowed() or ("search" in pending and not self.can_consult()):
                return {"notice": "Research permission changed. No results released."}
            keys = []
            for page in results:
                if page and (ref := self.add_page(page, microsoft)) and ref not in keys:
                    keys.append(ref)
                    if len(keys) == allowance:
                        break
            result = self.packet(keys)
            if self.paginated and microsoft and refocus:
                result = self.refocus_article(keys, *refocus) | result
            if result:
                self.completed[key] = list(result)
                if self.paginated:
                    self._selections[key] = result
            self.state.pop("pending_lookup", None)
            self.progress(f"{label}: {len(result)} sources")
            return result or {"notice": "No verified data here. Try another relevant source or label the gap."}

    async def initial_lookup(self):
        if (not self.can_consult() or self.pages or self.state.get("tool_calls")
                or self.state.get("pending_lookup") or self.state.get("gaps")):
            return
        question = self.state["question"]
        if not re.search(r"\bAzure\b", question, re.I) or re.search(
                r"\b(?:AWS|Amazon|GCP|Google|Oracle|prices?|pricing|costs?|billing|charges?)\b", question, re.I):
            return
        index = await documentation_catalog()
        names = topics.services(question, index)
        if len(names) != 1 or names[0].casefold() not in question.casefold():
            return
        query = learn.public_query(question, index)
        if (query + " ").startswith(names[0] + " "):
            await self.consult_learn(query)

    def keep_article(self, url, text):
        available = max(512_000, self.max_pages * 200_000) - sum(map(len, self._articles.values()))
        if (research_allowed() and url and learn.article_url(url) == url and len(text) <= min(512_000, available)
            and len(self._articles) < self.max_pages and url not in self._articles):
            self._articles[url] = text

    def retain_passages(self, article, quotes, text):
        existing = self.pages[article]["passages"]
        known = {value: key for key, value in existing.items()}
        remaining = (3600 * self.max_tools if self.paginated else 7200) - sum(map(len, known))
        selected = {}
        for value in quotes.values():
            if value not in known and value in text and len(value) <= remaining:
                ref = f"{article}:P{len(existing) + 1}"
                known[value] = ref
                existing[ref] = value
                remaining -= len(value)
            if value in known:
                selected[known[value]] = value
        return selected

    def refocus_article(self, fresh, focus, targets):
        known = {page["url"]: ref for ref, page in self.pages.items()
                 if ref.startswith("MS") and ref not in fresh and page["url"] in self._articles}
        words = set(re.findall(r"\b[a-z][a-z0-9]{7,79}\b", focus.casefold()))
        wanted = set(topics.split_identifiers(focus).casefold().split())
        exact = {}
        for url, ref in known.items():
            title = self.pages[ref]["title"].casefold()
            named = any(key in words for key, _ in topics.title_compounds(title))
            if named or (words and any(learn.named_settings(self._articles[url], words))):
                matches = wanted.intersection(re.findall(r"[a-z0-9]+", title))
                exact[url] = (named, len(matches), url in targets)
        preferred = sorted(exact, key=exact.get, reverse=True)
        for url in dict.fromkeys([*preferred, *targets]):
            if url not in known:
                continue
            article = known[url]
            original = list(self.pages[article]["passages"])
            selected = self.section_passages(article, focus)
            if selected and (url in exact or not fresh or list(selected) != original):
                document = self.packet([article])[article]
                return {article: dict(document, passages=selected)}
        return {}

    def section_passages(self, article, search):
        text = self._articles[self.pages[article]["url"]]
        if self.paginated:
            text = learn.section_text(text, search)
        body = learn.local_selector(search, [], operation_rules=True)(text, search)
        if not body:
            return {}
        quotes = learn.cited_passages(article, learn.article_content(text, body))
        return self.retain_passages(article, quotes, text)

    async def reread(self, article, search):
        async with self.lock:
            page = self.pages.get(article)
            if not self.can_consult() or not page or page.get("kind") != "Microsoft Learn":
                return {"notice": "Choose a retrieved Learn article ID."}
            text = self._articles.get(page["url"])
            if not text:
                return {"notice": "The original article is not in this session. Use saved passages or search another guide."}
            if self.state.get("tool_calls", 0) >= self.max_tools:
                return {"notice": "Source budget reached. Use verified evidence or state the gap."}
            self.state["tool_calls"] = self.state.get("tool_calls", 0) + 1
            selected = self.section_passages(article, search)
            if not selected:
                return {"notice": "No matching passage in this article."}
            self.progress("Local section check: " + article)
            return {article: dict(title=page["title"], passages=selected)}

    async def resolve_topic(self, search, index):
        query = learn.public_query("Azure " + search, index)
        if not self.paginated:
            return query
        missing = set(re.findall(r"[a-z]{3,}", topics.split_identifiers(search).casefold())) - set(query.casefold().split())
        if query and len(missing) < 2:
            return query
        known = topics.collections() | _directory[1]
        paths = [page["url"] for key, page in self.pages.items() if key.startswith("MS")]
        products = [name for name, root in known.items() if any(url.startswith(f"{topics.BASE}{root}/") for url in paths)]
        base = query or "Azure"
        for hint in dict.fromkeys([self.product_hint, *products[-2:]]):
            if not hint:
                continue
            menu = await documentation_menu(hint, search)
            matches = [(topics.title_query(base, search, {key: page}), page) for key, page in menu.items()]
            if not matches:
                continue
            phrase, page = max(matches, key=lambda item: (len(item[0]), -len(item[1].title)))
            if phrase == base or (query and len(phrase.removeprefix(base).split()) < 2):
                continue
            owners = [name for name, root in known.items() if page.url.startswith(f"{topics.BASE}{root}/")]
            if owners:
                owner = max(owners, key=lambda name: (len(known[name]), name in hint, len(name)))
                return learn.public_query(f"Azure {owner} {search}", index) or phrase
            return phrase
        return query

    async def consult_learn(self, search: str, article: str = ""):
        if not self.can_consult():
            return {"notice": "Learn MCP is not authorized or unavailable."}
        if article:
            return await self.reread(article, search[:200])
        index = await documentation_catalog()
        query = await self.resolve_topic(search[:200], index)
        if not query:
            return {"notice": "No public terms recognized. Use a full product name and feature."}
        queries = learn.search_queries(query, index)
        focus = search[:200] + " " + self.state["question"]
        implementation = re.search(r"\b(CLI|PowerShell|SDK|REST|API|Python|Java|JavaScript|TypeScript|Bicep|Terraform)\b|\.NET\b|C#", focus, re.I)
        menu = await documentation_menu(" ".join(queries), focus)
        features = feature_pages(menu, query, focus)
        concepts = concept_guide(menu, focus) if not implementation else ()
        guides = operation_guide(self.pages, focus)
        targets = tuple(dict.fromkeys((*features, *concepts)))
        if self.paginated:
            query = topics.title_query(query, search[:200], menu)
        titles = [" ".join(re.findall(r"[A-Za-z0-9-]+", (page.section + " " if page.title == "Overview" else "") + page.title))[:100]
                  for page in targets]
        targeted = [f"{learn.product_name(query, index) or 'Azure'} {title}" for title in titles if title]
        needs_limits = bool({"limits", "quotas"}.intersection(query.casefold().split()))
        if self.paginated and needs_limits:
            targeted.insert(0, learn.LIMITS_QUERY)
        outbound = tuple(dict.fromkeys([query, *targeted, *queries]))[:5]

        def reuse():
            if guides or not targets or not set(outbound).issubset(self.state.get("queries", [])):
                return ()
            known = {page["url"]: ref for ref, page in self.pages.items() if ref.startswith("MS")}
            if all(page.url in known for page in targets):
                return [known[page.url] for page in targets]
            return ()

        async def retrieve():
            prior = tuple(page["url"] for ref, page in self.pages.items() if ref.startswith("MS"))
            billing = await billing_guides(query, menu)
            reference = topics.reference_pages(menu, query)
            candidates = (*guides, *billing[:1], *features[:1], *concepts, *reference, *features[1:], *billing[1:])
            if needs_limits:
                limits = [page for page in reference if re.search(r"\b(?:limits?|quotas?)\b", page.url.rsplit("/", 1)[-1])]
                candidates = (*limits, *candidates)
            priority = tuple(dict.fromkeys(page for page in candidates if page.url not in prior))[:3]
            if self.paginated:
                preferred = (*guides, *billing[:1], *concepts, *priority)
                if needs_limits:
                    preferred = tuple(page for page in preferred if re.search(r"\b(?:limits?|quotas?)\b", page.title, re.I))
                priority = tuple(page for page in preferred if page.url not in prior)[:1]
            self.state.setdefault("queries", []).extend(outbound)
            pages = await self.lookup(*outbound, priority=priority, exclude=prior, recover_missing=True,
                                      authorized=allowed_mcp, prefer_guides=not implementation, on_read=self.keep_article,
                                      max_articles=len(prior) + self.source_allowance(),
                                      select=learn.local_selector(self.state["question"], [search[:200]], operation_rules=True))
            if self.paginated and needs_limits:
                return sorted(pages, key=lambda page: not re.search(r"\b(?:limits?|quotas?)\b", page["title"], re.I))
            return pages

        key = "learn:" + query + "".join("|" + url for url in sorted(page.url for page in (*targets, *guides)))
        revisit = [page.url for page in targets]
        if self.paginated:
            key += "|focus:" + hashlib.sha256(" ".join(focus.casefold().split()).encode()).hexdigest()
            if learn.LIMITS_QUERY in outbound:
                revisit.insert(0, learn.LIMITS_ARTICLE)
        return await self.collect(key, "Learn: " + query[:100], retrieve, dict(search=query), microsoft=True,
                                  reuse=None if self.paginated else reuse, refocus=(search[:200], revisit))

    async def search_official(self, publisher: Literal["Microsoft Learn", "Azure pricing", "AWS documentation"], topic: str):
        microsoft = publisher == "Microsoft Learn"
        if (not microsoft and publisher not in DIRECTORIES) or not research_allowed():
            return {"notice": "Official source unavailable."}
        focus = topic[:180] + " " + self.state["question"]
        query = await self.resolve_topic(topic[:180], await documentation_catalog()) if microsoft else publisher
        if not query:
            return {"notice": "Use a public product name."}
        revisit = []

        async def retrieve():
            allowance = min(3, self.source_allowance())
            if not microsoft:
                return await browse(publisher, focus, limit=allowance)
            menu = await documentation_menu(query, focus)
            features = feature_pages(menu, query, focus)
            revisit.extend(page.url for page in features)
            articles = tuple(dict.fromkeys((*features, *topics.reference_pages(menu, query), *menu.values())))
            exclude = tuple(page["url"] for page in self.pages.values() if page["kind"] == "Microsoft Learn")
            priority = tuple(page for page in articles if page.url not in exclude)
            if self.paginated:
                priority = priority[:1]
            public = topics.title_query(query, topic[:180], menu) if self.paginated else query
            self.state.setdefault("queries", []).append(public)
            async with asyncio.timeout(15), httpx.AsyncClient(follow_redirects=False) as client:
                return await learn.markdown_pages(client, public, priority,
                                                  learn.local_selector(focus, [], operation_rules=True), exclude,
                                                  max_articles=len(exclude) + allowance, on_read=self.keep_article)

        topic_id = hashlib.sha256(focus.casefold().encode()).hexdigest()
        return await self.collect("web:" + publisher + ":" + topic_id, "Official web: " + query[:100], retrieve,
                                  dict(publisher=publisher, topic=query), microsoft=microsoft, refocus=(topic[:180], revisit))

    async def read_official(self, source: str):
        reference = REFERENCES.get(source)
        if not reference:
            return {"notice": "Choose a source ID from the tool description."}

        async def retrieve():
            return [await self.fetch(source, self.state["question"])]

        return await self.collect("official:" + source, reference.title, retrieve, dict(source=source))

    async def find_meters(self, service: str, location: str):
        if not research_allowed():
            return {"notice": "Research is disabled."}
        name = retail_services(await topics.catalog()).get(service.casefold())
        if not name or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 ]{2,39}", location):
            return {"notice": "Choose a published Azure service name and Azure region."}

        async def retrieve():
            return [await discover_prices(name, location, self.state["question"])]

        return await self.collect(f"meters:{name}:{location.lower().replace(' ', '')}", "Azure retail: " + name,
                                  retrieve, dict(service=name, location=location))

    async def retail_price(self, meter: str, location: str):
        if meter not in feasibility.METERS or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 ]{2,39}", location):
            return {"notice": "Use a supported meter ID and a public Azure region name."}

        async def retrieve():
            return [await self.rates(meter, location)]

        return await self.collect(f"retail:{meter}:{location.lower().replace(' ', '')}",
                                  "Retail: " + feasibility.METERS[meter].name, retrieve, dict(meter=meter, location=location))
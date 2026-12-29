"""Public document choices from approved Learn collections and Microsoft's Azure product catalog."""

import asyncio
import math
import re
from collections import Counter
from dataclasses import dataclass
from time import monotonic

import httpx


COLLECTIONS = {
    "Azure Data Lake Storage": "azure/storage/blobs", "Azure Blob Storage": "azure/storage/blobs",
    "Azure Storage": "azure/storage/blobs", "Azure Files": "azure/storage/files",
    "Azure Queue Storage": "azure/storage/queues",
    "Azure SQL": "azure/azure-sql", "Azure PostgreSQL": "azure/postgresql", "Azure Cosmos DB": "azure/cosmos-db",
    "Azure Service Bus": "azure/service-bus-messaging", "Azure Event Hubs": "azure/event-hubs",
    "Azure App Service": "azure/app-service", "Azure Functions": "azure/azure-functions",
    "Azure Container Apps": "azure/container-apps", "Azure Kubernetes Service": "azure/aks",
    "Azure Virtual Machines": "azure/virtual-machines", "Azure Monitor": "azure/azure-monitor",
    "Azure AI Search": "azure/search", "Azure Backup": "azure/backup", "Azure Front Door": "azure/frontdoor",
    "Microsoft Fabric": "fabric/enterprise", "Power BI": "fabric/enterprise",
    "Azure Multicloud Interconnect": "azure/multicloud-interconnect",
    "Azure Resource Manager": "azure/azure-resource-manager/management",
    "ARM templates": "azure/azure-resource-manager/templates",
    "Azure Bicep": "azure/azure-resource-manager/bicep",
    "Durable Functions": "azure/azure-functions/durable",
    "Azure Policy": "azure/governance/policy",
    "Azure Container Registry": "azure/container-registry",
    "Azure Traffic Manager": "azure/traffic-manager",
    "Azure Event Grid": "azure/event-grid",
    "Azure Virtual Desktop": "azure/virtual-desktop",
    "Microsoft Entra Domain Services": "entra/identity/domain-services",
    "Active Directory Domain Services": "windows-server/identity/ad-ds",
    "Active Directory Federation Services": "windows-server/identity/ad-fs",
    "Azure landing zones": "azure/cloud-adoption-framework/ready/landing-zone",
    "Cloud Adoption Framework": "azure/cloud-adoption-framework",
    "Well-Architected Framework": "azure/well-architected",
    "Azure Database for PostgreSQL": "azure/postgresql/flexible-server",
    "ExpressRoute": "azure/expressroute", "Virtual Network Manager": "azure/virtual-network-manager",
    "virtual network": "azure/virtual-network", "DNS": "azure/dns", "Private Link": "azure/private-link",
    "Key Vault": "azure/key-vault/general", "RBAC": "azure/role-based-access-control",
    "API Management": "azure/api-management", "Application Gateway": "azure/application-gateway",
    "Firewall": "azure/firewall", "Load Balancer": "azure/load-balancer", "VPN": "azure/vpn-gateway",
}
BASE = "https://learn.microsoft.com/en-us/"
CATALOG = "https://learn.microsoft.com/api/catalog?locale=en-us&type=products"


def product_index(data: dict) -> dict[str, str]:
    """Index only names from Learn's Azure branch, never words from a case or generated query."""
    aliases = {}
    for root in data.get("products", []):
        if not isinstance(root, dict) or root.get("id") != "azure":
            continue
        for entry in root.get("children", [])[:1000]:
            label = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 -]{1,75}", label):
                continue
            name = " ".join(label.replace("-", " ").split())
            name = re.sub(r"^azure ", "", name, flags=re.I)
            if not name:
                continue
            canonical = "Azure " + name
            terms = [canonical.casefold()]
            if len(name.split()) >= 2:
                terms.append(name.casefold())
                initials = "".join(word[0] for word in canonical.split() if word.lower() not in {"for", "on", "of"})
                if 3 <= len(initials) <= 6:
                    terms.append(initials.casefold())
            for term in terms:
                aliases.setdefault(term, set()).add(canonical)
    return {alias: next(iter(names)) for alias, names in aliases.items() if len(names) == 1}


def services(text: str, index: dict[str, str]) -> tuple[str, ...]:
    if not index:
        return ()
    words = [token.strip(".,?!:;()[]'\"`") for token in text.split()]
    azure = any(word.casefold() == "azure" for word in words)
    found = {}
    position = 0
    while position < len(words) and len(found) < 4:
        for size in range(min(10, len(words) - position), 0, -1):
            term = " ".join(words[position:position + size]).casefold()
            if size == 1 and not words[position].isupper() and not azure:
                continue
            if term in index:
                found[index[term]] = None
                position += size
                break
        else:
            position += 1
    return tuple(found)


_products: tuple[float, dict[str, str]] = (0, {})


async def catalog() -> dict[str, str]:
    global _products
    expires, index = _products
    if expires <= monotonic():
        try:
            async with asyncio.timeout(3), httpx.AsyncClient(follow_redirects=False) as client:
                response = await client.get(CATALOG)
                response.raise_for_status()
                fresh = product_index(response.json()) if len(response.content) <= 500_000 else {}
                if not fresh:
                    raise ValueError("Missing Azure product catalog")
            _products = monotonic() + 3600, fresh
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, AttributeError):
            _products = monotonic() + 60, index
    return _products[1]


@dataclass(frozen=True)
class Article:
    title: str
    url: str
    section: str = ""


_cache: dict[str, tuple[float, tuple[Article, ...]]] = {}


def collections() -> dict[str, str]:
    paths = COLLECTIONS.copy()
    for name in _products[1].values():
        label = name.removeprefix("Azure ")
        if label.casefold().startswith("microsoft "):
            label = label.split(" ", 1)[1]
            name = "Microsoft " + label.title()
        slug = label.lower().replace(" ", "-")
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
            paths.setdefault(name, "azure/" + slug)
    return paths


def articles(root: str, data: dict) -> tuple[Article, ...]:
    pending = [("", item) for item in data.get("items", [])]
    found = {}
    while pending and len(found) < 1500:
        section, entry = pending.pop()
        title = entry.get("toc_title", "").strip()
        pending.extend((title[:70], item) for item in entry.get("children", []))
        relative = entry.get("href", "").partition("?")[0].partition("#")[0]
        if not title or not re.fullmatch(r"[\w-]+(?:/[\w-]+)*", relative, re.ASCII):
            continue
        url = f"{BASE}{root}/{relative}"
        found[url] = Article(title[:120], url, section)
    return tuple(found.values())


async def collection(client: httpx.AsyncClient, root: str, *, directory=None) -> tuple[Article, ...]:
    if root not in collections().values() and not (directory and root in directory.values()
                                                    and re.fullmatch(r"azure/(?:[a-z0-9-]+/){0,2}[a-z0-9-]+", root)):
        return ()
    expires, entries = _cache.get(root, (0, ()))
    if expires > monotonic():
        return entries
    suffix = "?view=azuresql" if root == "azure/azure-sql" else ""
    try:
        async with asyncio.timeout(4):
            response = await client.get(f"{BASE}{root}/toc.json{suffix}")
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                return ()
            entries = articles(root, response.json())
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, AttributeError):
        return ()
    _cache[root] = monotonic() + 3600, entries
    return entries


def title_compounds(title):
    words = re.findall(r"\b[A-Za-z]{2,}\b", title)
    for start in range(len(words) - 1):
        for end in range(start + 2, min(len(words), start + 6) + 1):
            yield "".join(words[start:end]).casefold(), " ".join(words[start:end])


def split_identifiers(text, entries=()):
    """Recover word boundaries lost to case folding only from contiguous publisher terms."""
    expanded = re.sub(r"(?<=[a-z0-9])(?=[A-Z][a-z])", " ", text)
    joined = {word.strip(".,?!:;()[]`\"'").casefold() for word in expanded.split()}
    joined = {word for word in joined if re.fullmatch(r"[a-z]{8,64}", word)}
    if not joined:
        return expanded
    for entry in entries:
        for key, phrase in title_compounds(entry.title):
            if key in joined:
                expanded += " " + phrase
                joined.remove(key)
                if not joined:
                    return expanded
    return expanded


def title_query(query: str, focus: str, menu: dict[str, Article]) -> str:
    """Reconstruct matching technical notation and phrases from approved TOC labels only."""
    terms = {}
    phrases = {}
    for page in menu.values():
        for label in (page.title, page.section):
            words = re.findall(r"\b[A-Za-z][A-Za-z0-9]{1,39}\b(?: \d{1,2}\.\d{1,2}\b)?", label)
            for word in words:
                name, _, version = word.partition(" ")
                if name.isupper() or re.search(r"[a-z][A-Z]|\d", name):
                    terms.setdefault(name.casefold(), name)
                if version:
                    phrases.setdefault((name.casefold(), version), (name, version))
            for left, right in zip(words, words[1:]):
                if min(len(left), len(right)) >= 3 and " " not in left and " " not in right:
                    phrases.setdefault((left.casefold(), right.casefold()), (left, right))
    seen = set(query.casefold().split())
    extra = []
    for text in dict.fromkeys([focus, split_identifiers(focus, menu.values())]):
        words = [word.strip(".,?!:;()[]`\"'").casefold() for word in text.replace("-", " ").split()]
        for position, word in enumerate(words):
            pair = tuple(words[position:position + 2])
            candidates = phrases.get(pair, (terms.get(word),))
            for label in candidates:
                if label and label.casefold() not in seen and len(extra) < 6:
                    seen.add(label.casefold())
                    extra.append(label)
    return " ".join([query, *extra])


def shortlist(entries: tuple[Article, ...], question: str, limit: int = 45) -> list[Article]:
    def words(text):
        return {term.removesuffix("s") for term in re.findall(r"[a-z][a-z0-9]{2,}", text.lower())} - {
            "azure", "microsoft", "the", "for", "and", "with", "from", "this", "our", "can", "how", "are", "what"}

    terms = words(question) | words(split_identifiers(question, entries))
    tokens = {entry: words(f"{entry.title} {entry.section} {entry.url.rsplit('/', 1)[-1]}") for entry in entries}
    counts = Counter(term for document in tokens.values() for term in document)
    weights = {term: math.log((len(entries) + 1) / (counts[term] + 1)) for term in terms}

    def rank(entry):
        matched = terms & tokens[entry]
        return sum(weights[term] for term in sorted(matched)) / (3 + len(tokens[entry])) ** 0.5

    ranked = sorted(entries, key=rank, reverse=True)
    related = {entry.section for entry in ranked[:10] if terms & words(entry.section)}
    siblings = [entry for entry in ranked if entry.section in related]
    overview = [entry for entry in ranked if entry.section.casefold() == "overview"
                or words(entry.title) & {"quota", "limit", "limitation"}]
    return list(dict.fromkeys([*ranked[:limit // 2], *overview[:limit // 6], *siblings[:limit // 3], *ranked]))[:limit]


def reference_pages(menu: dict[str, Article], query: str) -> tuple[Article, ...]:
    """Prefer the service reference over generic results if the planner chose no pages."""
    if not re.search(r"\b(?:regions|availability|limits|quotas|pricing)\b", query, re.I):
        return ()
    selected = {}
    for page in menu.values():
        slug = page.url.rsplit("/", 1)[-1]
        if re.search(r"(?:^|-)(?:availability|limits|quotas)(?:-|$)", slug):
            selected.setdefault("scope", page)
        elif slug == "overview" or slug.endswith("-overview"):
            selected.setdefault("overview", page)
    return tuple(selected.values())


async def choices(query: str, question: str) -> dict[str, Article]:
    menu = collections()
    matches = [term for term in menu if f" {term} " in f" {query} "]
    matches.sort(key=lambda term: (not (query + " ").startswith(term + " "), -len(term)))
    if matches:
        focus = " " + " ".join(re.findall(r"[a-z0-9]+", question.casefold())) + " "
        nested = [term for term in menu if term not in matches and len(term.split()) > 1
                  and f" {term.lower()} " in focus]
        matches[1:1] = sorted(nested, key=len, reverse=True)
    roots = list(dict.fromkeys(menu[term] for term in matches))[:2]
    if not roots:
        return {}
    async with httpx.AsyncClient(follow_redirects=False) as client:
        menus = await asyncio.gather(*(collection(client, root) for root in roots))
    selected = [page for index, menu in enumerate(menus)
                for page in shortlist(menu, f"{query} {question}", 48 if index == 0 else 12)]
    return {f"T{number}": page for number, page in enumerate(selected, 1)}
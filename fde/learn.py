import asyncio
import math
import re
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from itertools import groupby, zip_longest
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .topics import BASE, Article, collections, services, split_identifiers


ENDPOINT = "https://learn.microsoft.com/api/mcp"
_observations = ContextVar("learn_observations", default=None)


@contextmanager
def observe_operations(*, searches=None):
    counts = Counter()
    receipt = _observations.set((counts, searches))
    try:
        yield counts
    finally:
        _observations.reset(receipt)


def _attempt(operation, query=None):
    if observed := _observations.get():
        counts, searches = observed
        counts[operation] += 1
        if searches is not None and query:
            searches.append(query)


MAX_ARTICLES = 9
LIMITS_QUERY = "Azure subscription service limits"
LIMITS_ARTICLE = "https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-subscription-service-limits"
ROUTING_QUERY = "Azure virtual network traffic routing BGP propagation next hop user-defined routes"
ROUTING_ARTICLE = "https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-udr-overview"
BLOB_TIERS_ARTICLE = "https://learn.microsoft.com/en-us/azure/storage/blobs/access-tiers-overview"
MULTICLOUD = "Azure Multicloud Interconnect"
PRODUCTS = {
    "multicloud interconnect": MULTICLOUD, "multi cloud interconnect": MULTICLOUD,
    "foundry iq": "Microsoft Foundry IQ Azure AI Search", "foundry": "Microsoft Foundry",
    "azure ai search": "Azure AI Search", "azure openai": "Azure OpenAI", "aks": "Azure Kubernetes Service AKS",
    "azure kubernetes service": "Azure Kubernetes Service AKS",
    "adls": "Azure Data Lake Storage", "data lake storage": "Azure Data Lake Storage",
    "azure postgresql": "Azure PostgreSQL", "azure database for postgresql": "Azure PostgreSQL",
    "ampls": "Azure Monitor Private Link Scope AMPLS", "azure monitor private link scope": "Azure Monitor Private Link Scope AMPLS",
    "azure monitor private link scopes": "Azure Monitor Private Link Scope AMPLS",
    "entra domain services": "Microsoft Entra Domain Services", "aadds": "Microsoft Entra Domain Services",
    "active directory domain services": "Active Directory Domain Services", "ad ds": "Active Directory Domain Services",
    "active directory federation services": "Active Directory Federation Services", "ad fs": "Active Directory Federation Services",
    "adfs": "Active Directory Federation Services", "adds": "Active Directory Domain Services",
    "azure virtual desktop": "Azure Virtual Desktop", "avd": "Azure Virtual Desktop",
    "azure landing zones": "Azure landing zones", "azure landing zone": "Azure landing zones",
    "cloud adoption framework": "Cloud Adoption Framework", "well architected framework": "Well-Architected Framework",
    "entra": "Microsoft Entra ID", "azure sql": "Azure SQL", "cosmos db": "Azure Cosmos DB",
    "blob storage": "Azure Blob Storage", "block blobs": "Azure Blob Storage", "block blob": "Azure Blob Storage",
    "azure storage": "Azure Storage", "azure monitor": "Azure Monitor",
    "private resolver": "Azure DNS Private Resolver",
    "azure functions": "Azure Functions", "app service": "Azure App Service", "container apps": "Azure Container Apps",
    "azure service bus": "Azure Service Bus", "event hubs": "Azure Event Hubs", "azure front door": "Azure Front Door",
    "azure virtual machines": "Azure Virtual Machines", "azure files": "Azure Files", "azure backup": "Azure Backup",
    "microsoft fabric": "Microsoft Fabric", "power bi": "Power BI", "power platform": "Power Platform",
    "sharepoint": "SharePoint", "onedrive": "OneDrive", "teams": "Microsoft Teams", "microsoft 365": "Microsoft 365",
    "microsoft graph": "Microsoft Graph", "copilot studio": "Copilot Studio", "azure devops": "Azure DevOps",
    "azure": "Azure", "microsoft learn": "Microsoft Learn",
}
FEATURES = {
    "graphrag": "GraphRAG entity graph topic graph", "graph rag": "GraphRAG entity graph topic graph",
    "entity graph": "entity graph", "topic graph": "topic graph", "knowledge graph": "knowledge graph",
    "knowledge base": "knowledge base", "knowledge source": "knowledge source", "content understanding": "Content Understanding",
    "workload identity": "workload identity", "workload id": "workload identity", "oidc": "OIDC issuer",
    "forest trust": "forest trusts", "forest trusts": "forest trusts", "resource forest": "resource forest",
    "windows server": "Windows Server", "self managed": "self-managed",
    "kerberos": "Kerberos", "ntlm": "NTLM", "saml": "SAML", "ldap": "LDAP", "claims": "claims",
    "external identity": "external identities", "external identities": "external identities", "sso": "SSO",
    "remote gateways": "remote gateways", "remote gateway": "remote gateways", "forced tunneling": "forced tunneling",
    "support matrix": "support matrix", "vaulted": "vaulted", "limitations": "limitations",
    "domain controllers": "domain controllers", "federation": "federation", "migration": "migration",
    "managed identity": "managed identity", "private endpoint": "private endpoint", "private link": "Private Link",
    "private resolver": "DNS Private Resolver", "private dns zone": "private DNS zones",
    "private dns zones": "private DNS zones", "shared dns": "shared DNS",
    "api management": "API Management", "application gateway": "Application Gateway", "key vault": "Key Vault",
    "virtual network": "virtual network", "vnet": "virtual network", "vnets": "virtual network", "expressroute": "ExpressRoute",
    "aws": "AWS", "amazon web services": "AWS", "gcp": "Google Cloud", "google cloud": "Google Cloud",
    "oci": "Oracle Cloud Infrastructure", "oracle cloud infrastructure": "Oracle Cloud Infrastructure",
    "connect": "connectivity", "connecting": "connectivity", "connectivity": "connectivity", "interconnect": "interconnect",
    "direct connect": "Direct Connect", "latency": "latency", "rtt": "latency", "round trip time": "latency",
    "vpn": "VPN", "dns": "DNS", "firewall": "Firewall", "load balancer": "Load Balancer", "virtual machines": "virtual machines",
    "postgresql": "PostgreSQL", "kubernetes": "Kubernetes", "vector": "vector", "indexer": "indexer",
    "failover": "failover", "failback": "failback", "disaster recovery": "disaster recovery", "secondary": "secondary",
    "availability zones": "availability zones", "redundancy": "redundancy", "backup": "backup", "restore": "restore",
    "geo priority replication": "Geo Priority Replication", "replication": "replication", "last sync time": "Last Sync Time",
    "ra gzrs": "RA-GZRS", "ra grs": "RA-GRS", "rpo": "RPO", "rto": "RTO", "sla": "SLA", "service level agreement": "SLA",
    "rbac": "RBAC", "authentication": "authentication", "licensing": "licensing", "quotas": "quotas",
    "acl": "access control lists", "acls": "access control lists", "access control lists": "access control lists",
    "role assignments": "role assignments", "role assignment": "role assignments", "subscription": "subscription",
    "subscriptions": "subscription", "subnets": "subnet",
    "role based access control": "RBAC", "managed identities": "managed identity", "federated credentials": "federated credentials",
    "federated identity credentials": "federated identity credentials", "federated identity credential": "federated identity credentials",
    "resource group": "resource group", "quota": "quotas", "limits": "limits", "limit": "limits",
    "throttling": "throttling", "throughput": "throughput", "capacity": "capacity", "bandwidth": "bandwidth",
    "private endpoints": "private endpoint", "subnet": "subnet", "ip addresses": "IP addresses", "peering": "peering",
    "network interfaces": "network interfaces", "nat gateway": "NAT Gateway", "snat": "SNAT", "routes": "routes",
    "bgp": "BGP", "propagation": "propagation", "gateway transit": "gateway transit", "next hop": "next hop",
    "udr": "user-defined routes", "udrs": "user-defined routes", "user defined route": "user-defined routes",
    "user defined routes": "user-defined routes", "route tables": "route tables", "route table": "route table",
    "virtual network manager": "Virtual Network Manager", "avnm": "Virtual Network Manager",
    "routing configuration": "routing configuration", "private peering": "private peering", "routing": "routing",
    "inter subnet": "inter-subnet", "between subnets": "inter-subnet", "intra vnet": "inter-subnet",
    "same subnet": "intra-subnet", "intra subnet": "intra-subnet",
    "inspection": "inspection", "hub": "hub", "spoke": "spoke",
    "per region": "per region", "per subscription": "per subscription", "resource manager": "Resource Manager",
    "classic deployment": "classic deployment", "service limits": "service limits",
    "virtual network gateway": "Virtual Network Gateway", "vcpus": "vCPUs", "disks": "disks", "iops": "IOPS",
    "storage account": "storage account", "storage accounts": "storage account", "partition": "partition",
    "requests per second": "requests per second", "tokens per minute": "tokens per minute", "connections": "connections",
    "pricing": "pricing", "price": "pricing", "prices": "pricing", "cost": "pricing", "costs": "pricing",
    "regions": "regions", "networking": "networking", "model": "models",
    "agents": "agents", "agent service": "agent service", "responses api": "Responses API",
    "portal": "portal", "ui": "portal", "preview": "preview", "enable": "enable", "support": "support",
}
SEARCH_TOPICS = (
    ("inter-subnet", "private endpoint", "Private Link", "DNS", "virtual network", "networking"),
    ("failover", "failback", "disaster recovery", "backup", "restore", "RTO"),
    ("Geo Priority Replication", "Last Sync Time", "replication", "RPO", "SLA"),
    ("RA-GZRS", "RA-GRS", "redundancy", "availability zones"),
    ("workload identity", "managed identity", "RBAC", "authentication"),
    ("pricing", "licensing", "quotas"), ("regions",),
)
EXPANSIONS = {"failover": "planned unplanned failover", "RA-GZRS": "RA-GZRS redundancy", "RA-GRS": "RA-GRS redundancy",
              "inter-subnet": "inter-subnet traffic inspection"}


def public_query(question: str, products=None) -> str:
    """Only emit approved terms or Microsoft catalog labels, never free text or model URLs."""
    words = " " + " ".join(re.findall(r"[a-z0-9]+", question.lower())) + " "
    product = next((name for key, name in PRODUCTS.items() if f" {key} " in words
                    and (key != 'adds' or re.search(r'\bADDS\b', question))), "")
    discovered = services(question, products)
    if discovered and (product in {"", "Azure", "Microsoft Learn"} or discovered[0].startswith(product + " ")):
        product = discovered[0]
    features = dict.fromkeys(name for key, name in FEATURES.items() if f" {key} " in words)
    if product in {"Azure Blob Storage", "Azure Storage", "Azure Data Lake Storage"}:
        tiers = [tier for tier in ("hot", "cool", "cold", "archive") if f" {tier} " in words]
        if tiers or re.search(r"\b(?:access tiers?|early deletion|minimum storage duration)\b", words):
            features["access tiers"] = None
            features.update(dict.fromkeys(tiers))
            if re.search(r"\b(?:early deletion|minimum (?:storage )?(?:retention|duration)|deletion penalty)\b", words):
                features["early deletion"] = None
            if " gpv2 " in words or " general purpose v2 " in words:
                features["general purpose v2"] = None
    for other in discovered:
        label = other.removeprefix("Azure ")
        if label.casefold() not in product.casefold() and label.casefold() not in {name.casefold() for name in features}:
            features[label] = None
    if product and " how many " in words:
        features["limits"] = None
    if re.search(r"\b(?:(?:what|which|supported|available) (?:azure )?region|region (?:is )?(?:availability|support\w*))\b", words):
        features["regions"] = None
    if features.keys() & {"limits", "quotas", "service limits"}:
        if " tenant " in words:
            features["per tenant"] = None
        if " region " in words:
            features["per region"] = None
    if " traffic " in words and re.search(r"\b(?:within|inside) (?:\w+ ){0,3}subnets?\b", words):
        features["intra-subnet"] = None
    if not product:
        other_cloud = re.search(r"\b(?:aws|amazon|google cloud|gcp|oracle cloud|oci)\b", words)
        scoped = "subscription" in features and features.keys() & {
            "subnet", "route tables", "virtual network", "resource group", "managed identity", "role assignments", "storage account"
        }
        if "ExpressRoute" in features or " avnm " in words or (not other_cloud and (scoped or re.search(r"\bvnets?\b", words))):
            product = "Azure"
            if "subnet" in features:
                features["virtual network"] = None
    if not product or (product == "Microsoft Teams" and " microsoft teams " not in words):
        return ""
    if not features and product in {"Azure", "Microsoft Learn"}:
        return ""
    subterms = {word for name in features if " " in name for word in name.casefold().split()}
    return " ".join([product, *(name for name in features if name.casefold() not in subterms
                               and f" {name.casefold()} " not in f" {product.casefold()} ")])


def product_name(query: str, products=None) -> str:
    names = (*PRODUCTS.values(), *(products or {}).values())
    return max((name for name in names if (query + " ").startswith(name + " ")), key=len, default="")


def search_queries(query: str, products=None) -> tuple[str, ...]:
    """Keep the combined public query and give independent concerns a place in the results."""
    product = product_name(query, products)
    if product in ('Active Directory Domain Services', 'Active Directory Federation Services'):
        return (query, 'Windows Server ' + query)
    if not product or query == product:
        return (query,)
    provider = next((name for name in ("AWS", "Google Cloud", "Oracle Cloud Infrastructure")
                     if f" {name} " in f" {query} "), None)
    if provider and product in ("Azure", MULTICLOUD) and (product == MULTICLOUD or re.search(
            r"\b(?:connectivity|interconnect|Direct Connect|ExpressRoute)\b", query)):
        subject = f"{MULTICLOUD} {provider}"
        focused = [f"{subject} availability and limits"]
        focused.extend(f"{subject} {term}" for term in ("pricing", "latency") if term in query)
        return (query, *focused)
    topics = []
    for group in SEARCH_TOPICS:
        term = next((name for name in group if f" {name} " in f" {query} "), None)
        if term:
            topics.append(f"{product} {EXPANSIONS.get(term, term)}")
    focused = topics if len(topics) > 1 or "inter-subnet" in query else []
    for other in services(query[len(product):], products):
        if other != product:
            focused.append(other)
    if "DNS Private Resolver" in query:
        focused.insert(0, "Azure DNS Private Resolver inbound endpoints linked private DNS zones")
    if product != "Azure" and "per region" in query and "per tenant" in query:
        focused.insert(0, f"{product} create resource location")
    if "intra-subnet" in query:
        focused.insert(0, "Azure virtual network inter-subnet traffic inspection intra-subnet routing route tables")
    if ("BGP" in query and "propagation" in query) or ("next hop" in query and "user-defined routes" in query):
        focused.insert(0, ROUTING_QUERY)
    if product == PRODUCTS["aks"] and "workload identity" in query:
        focused[:0] = [f"{product} {FEATURES['oidc']}", f"{product} workload identity limitations service account pods"]
    return tuple(dict.fromkeys([query, *focused]))[:5]


def article_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.netloc != "learn.microsoft.com":
        return ""
    if not re.fullmatch(r"/[a-zA-Z0-9_./-]+", parts.path) or ".." in parts.path:
        return ""
    path = re.sub(r"^/[a-z]{2}-[a-z]{2}/", "/", parts.path)
    if path.lower().startswith("/answers/"):
        return ""
    return "https://learn.microsoft.com/en-us" + path


def _resource_terms(text: str) -> set[str]:
    common = {"azure", "microsoft", "per", "region", "subscription", "service", "limit", "quota", "resource", "manager"}
    return {word.removesuffix("s") for word in re.findall(r"[a-z]+", text.casefold())} - common


def local_selector(request: str, goals: list[str], *, operation_rules=False):
    """Rank downloaded text against local concepts without putting them into any MCP argument."""
    words = re.findall(r"[a-z0-9]+", " ".join([request, *goals]).casefold())
    focus = " ".join([request, *goals]) if operation_rules else ""
    keywords = {word for word in words if len(word) >= 3} - {
        "the", "and", "for", "are", "what", "how", "from", "has", "our", "with", "this", "can", "will",
        "not", "its", "that", "when", "any", "azure", "microsoft", "learn", "which", "should", "only", "does"}
    keywords.update(word.casefold() for word in re.findall(r"\b[A-Z]{2}\b", focus))
    phrases = {(left, right) for left, right in zip(words, words[1:]) if left in keywords and right in keywords}

    def select(markdown: str, query: str) -> str:
        return passages(markdown, query, keywords=keywords, pairs=phrases, operation_rules=operation_rules, focus=focus)

    return select


def document_rows(markdown: str):
    """Keep blank-label table continuations with their operation, not an unrelated matching row."""
    for table, block in groupby(markdown.splitlines(keepends=True), lambda raw: raw.lstrip().startswith("|")):
        if not table:
            for raw in block:
                yield raw.strip(), ""
            continue
        header = ""
        row = []
        for raw in block:
            if re.fullmatch(r"\|[| :-]+\|", raw.strip()):
                header = row[0].strip() if row else ""
                row = []
            elif re.match(r"\s*\|\s*\|", raw):
                if row:
                    row.append(raw)
            else:
                if row:
                    yield "".join(row).strip(), header
                row = [raw]
        if row:
            yield "".join(row).strip(), header


def table_headers(markdown):
    headers = {}
    for row, header in document_rows(markdown):
        if header:
            headers.setdefault(row, set()).add(header)
    return headers


def _matrix_cells(header, row):
    def labels(line):
        cells = re.split(r"(?<!\\)\|", line.removeprefix("|").removesuffix("|"))
        visible = [re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cell).strip() for cell in cells]
        return [re.sub(r"^(\*\*|\*|`)(.+)\1$", r"\2", cell).strip() for cell in visible]

    if "\n" in row or not header.startswith("|") or not row.startswith("|"):
        return None
    names = [name.casefold() for name in labels(header)]
    values = labels(row)
    if (len(names) < 3 or len(names) != len(values) or not values[0] or not all(names[1:])
            or len(set(names[1:])) != len(names) - 1):
        return None
    return values[0].casefold(), dict(zip(names[1:], values[1:], strict=True))


def feature_matrix(header, row):
    """Read unambiguous support cells without turning qualified or numeric limits into booleans."""
    cells = _matrix_cells(header, row)
    if not cells:
        return None
    feature, values = cells
    binary = {"yes": True, "supported": True, "no": False, "not supported": False, "n/a": False}
    support = {name: binary[value.casefold()] for name, value in values.items() if value.casefold() in binary}
    return (feature, support) if support else None


def quantity_matrix(header, row):
    """Read whole upper bounds, preserving unit case and declining qualified values."""
    cells = _matrix_cells(header, row)
    if not cells:
        return None
    feature, values = cells
    scope = header.split("|", 2)[1].casefold() + " " + feature
    if not re.search(r"\b(?:max(?:imum)?|limits?|quotas?)\b", scope) or re.search(
            r"\b(?:min(?:imum)?|default|price|cost|example|recommended)\b", scope):
        return None
    quantities = {}
    for name, value in values.items():
        match = re.fullmatch(r"(0|[1-9][0-9]{0,14}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,4})"
                             r"(?:\s+(days?|hours?|minutes?|seconds?|[KMGT]i?B(?:/s)?))?", value)
        if match:
            unit = match[2] or "count"
            if unit.endswith("s") and not unit.endswith("/s"):
                unit = unit[:-1]
            quantities[name] = (int(match[1].replace(",", "")), unit)
    return (feature, quantities) if quantities else None


def operation_rows(ranked, scopes, keywords):
    def stem(word):
        return re.sub(r"(?<=.{4})(?:ing|ed|e)$", "", word)

    requested = {stem(word) for word in keywords}
    actions, requirements = {}, []
    for _, _, line in ranked:
        header = scopes.get(line, "")
        if not header.startswith("|") or not line.startswith("|") or len(line) > 600:
            continue
        cells = line.split("|", 2)
        if len(cells) != 3:
            continue
        column = header.split("|", 2)[1].strip(" `*").casefold()
        label = re.findall(r"[a-z]{3,}", cells[1].casefold())
        if not label:
            continue
        if column in ("action", "operation") and header.count("|") >= 4 and stem(label[0]) in requested:
            actions.setdefault(stem(label[0]), line)
        elif column in ("header", "request header", "parameter", "parameter name", "query parameter"):
            text = cells[2].casefold()
            if re.search(r"\brequired\b", text):
                overlap = requested & {stem(word) for word in re.findall(r"[a-z]{3,}", text)}
                if overlap:
                    requirements.append((len(overlap), line))
    requirements.sort(key=lambda entry: entry[0], reverse=True)
    return [line for _, line in requirements[:2]] + list(actions.values())[:3]


def section_rules(markdown, focus):
    def terms(value):
        text = re.sub(r"\broll[ -]+back\b", "rollback", value.casefold())
        return {term.removesuffix("s") for term in re.findall(r"[a-z][a-z0-9]+", text)} - {
            "the", "and", "what", "how", "to", "of", "in", "an", "is", "or", "for", "it", "on", "with", "your",
            "azure", "microsoft", "from", "this", "can", "are", "should", "do", "if", "when", "a", "at", "be"}

    wanted = terms(focus)
    decisions = {}
    heading = None
    code = False
    for line in markdown.splitlines():
        line = line.strip()
        if line.startswith("```"):
            code = not code
        if code or not line or line.startswith(("![", ":::")):
            continue
        if line.startswith("#"):
            heading = None if "#tab/" in line else line
            continue
        if line.startswith("|"):
            heading = None
            continue
        if not heading or not 40 <= len(line) <= 800 or line.startswith(("- [", "* [")):
            continue
        subject = terms(heading)
        overlap = subject & wanted
        if len(overlap) >= 2 or (len(subject) <= 3 and any(len(word) >= 7 for word in overlap)):
            decisions[line] = (len(overlap) / len(subject), len(terms(line) & wanted))
        heading = None
    return sorted(decisions, key=decisions.get, reverse=True)[:2]


def _singular(word):
    if word.endswith("xes"):
        return word[:-2]
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def named_settings(text, keywords, pairs=()):
    for name in re.findall(r"`([A-Za-z][A-Za-z0-9]{1,79})`", text):
        label = name.casefold()
        if label in keywords:
            yield label
        elif pairs:
            parts = split_identifiers(name).casefold().split()
            if any(pair in pairs for pair in zip(parts, parts[1:])):
                yield label


def section_text(markdown, search):
    """Restrict a local reread to a unique heading, including its subsections."""
    wanted = " ".join(search.lstrip("#").casefold().split())
    start = end = depth = None
    offset = 0
    fence = None
    for raw in markdown.splitlines(keepends=True):
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            if not fence:
                fence = line[:3]
            elif line.startswith(fence):
                fence = None
        if not fence and (heading := re.fullmatch(r"(#{1,6})\s+(.+)", line)):
            if start is not None and end is None and len(heading[1]) <= depth:
                end = offset
            if " ".join(heading[2].casefold().split()) == wanted:
                if start is not None:
                    return markdown
                start, depth = offset, len(heading[1])
        offset += len(raw)
    return markdown[start:end] if start is not None else markdown


def passages(markdown: str, query: str, *, keywords=frozenset(), pairs=frozenset(), operation_rules=False, focus="") -> str:
    terms = set(re.findall(r"[a-z0-9]+", query.casefold())) - {"azure", "microsoft"}
    subject = _resource_terms(query)
    wants_locations = (terms | keywords) & {"where", "region", "regions", "location", "locations", "availability"}
    wants_prices = (terms | keywords) & {"price", "pricing", "cost", "costs", "charges"}
    wants_latency = (terms | keywords) & {"latency", "rtt"}
    phrases = {name.casefold().removesuffix("s") for name in FEATURES.values()
               if " " in name and name in query and len(_resource_terms(name)) >= 2}
    lines = []
    table_scope = ""
    table_intro = ""
    list_scope = ""
    qualifiers = {}
    scopes = {}
    groups = {}
    counterparts = {}
    matches_by_line = {}
    near = {}
    wanted_terms = {_singular(word) for word in keywords} if operation_rules else set()
    wanted_pairs = {frozenset((_singular(left), _singular(right))) for left, right in pairs}
    focus_frequency = Counter()
    frequency = Counter()
    definitions = []
    features = {}
    previous = ""
    code = False
    for line, header in document_rows(markdown):
        if line.startswith("```"):
            code = not code
            previous = ""
        if not code and line.startswith("#"):
            table_scope = ""
        if not header:
            table_intro = ""
        elif operation_rules and previous.endswith(":") and len(previous) <= 300:
            table_intro = previous
        bullet = re.match(r"(?:[-*+]\s|\d+[.)]\s)", line)
        if line and not bullet:
            list_scope = ""
            if operation_rules and not code and ((line.startswith("#") and len(line) <= 300)
                                                 or (line.endswith(":") and len(line) < 24)):
                list_scope = line
                previous = ""
                continue
        location_row = wants_locations and re.match(r"\|[^|]*\b(?:locations?|regions?)\b", header, re.I)
        matrix = None
        if operation_rules and header and len(header) <= 300 and len(line) <= 1100:
            matrix = feature_matrix(header, line) or quantity_matrix(header, line)
        minimum = 3 if list_scope else 6 if location_row or matrix or (operation_rules and header) else 24
        if code or not minimum <= len(line) <= 1100 or line.startswith(("#", "![", ":::")):
            if line:
                previous = ""
            continue
        lower = re.sub(r"\]\([^)]+\)", "]", line.casefold())
        refers_back = previous and not line.startswith("|") and re.search(
            r"\b(?:the (?:previous|preceding) (?:route|rule|step|setting|condition|limit|requirement)|"
            r"(?:exception|alternative) to (?:this|the above))\b", lower)
        if refers_back:
            scopes[line] = previous
        elif list_scope:
            scopes[line] = list_scope
            groups.setdefault(list_scope, []).append(line)
        conditional = re.match(r"^[-*+]\s+(?:when|if|unless)\s+([\w*-]+)", lower)
        if conditional and previous.casefold().startswith(conditional[0]):
            counterparts[previous] = line
            counterparts[line] = previous
        if not bullet and not line.startswith("|") and line.endswith(":"):
            list_scope = line
        previous = "" if line.startswith("|") else line
        if not line.startswith("|") and re.search(r"\blimits? apply\b", lower):
            table_scope = line
        if line.startswith("|") and table_scope:
            if "classic" in table_scope.casefold() and "classic" not in terms:
                continue
            scopes[line] = table_scope
        if header and len(header) <= 300 and (operation_rules or not table_scope):
            scopes[line] = header
            if operation_rules and (table_intro or table_scope):
                qualifiers[line] = table_intro or table_scope
        if matrix:
            label, _ = matrix
            matched = (terms | keywords).intersection(re.findall(r"[a-z0-9]+", label))
            if matched:
                scopes[line] = header
                features[line] = len(matched)
        tokens = re.findall(r"[a-z0-9]+", lower)
        score = len(terms.intersection(tokens))
        if wanted_terms:
            normalized = [_singular(token) for token in tokens]
            hits = wanted_terms.intersection(normalized)
            if hits:
                for gap in (1, 2):
                    nearby = zip(normalized, normalized[gap:])
                    hits.update(wanted_pairs.intersection(map(frozenset, nearby)))
                near[line] = hits
                focus_frequency.update(hits)
        if keywords:
            overlap = keywords.intersection(tokens)
            if overlap:
                frequency.update(overlap)
                matches_by_line[line] = overlap
                score += 3 * min(4, len(pairs.intersection(zip(tokens, tokens[1:]))))
                if line.startswith("|"):
                    label = re.findall(r"[a-z0-9]+", lower.split("|", 2)[1])
                    matched = pairs.intersection(zip(label, label[1:]))
                    if matched or (label and label[0] in keywords):
                        definitions.append((len(matched), len(keywords.intersection(label)), -len(line), line))
                    elif not label:
                        score = 0
        detail = "exception" if score and refers_back else None
        if line in counterparts:
            score += 4
            detail = "branches"
        if bullet and list_scope and not refers_back:
            parent_terms = terms.intersection(re.findall(r"[a-z0-9]+", list_scope.casefold()))
            if score or parent_terms:
                score += 3 + len(parent_terms)
                detail = "condition"
        if score and re.search(r"\b(supported only|only supported|cannot|can't|not permitted)\b", lower):
            score += 5
        if keywords and re.search(r"\b(?:do(?:es)? not|cannot|can't|must not|not supported)\b", lower):
            if matches_by_line.get(line):
                score += 7
            detail = "exclusion" if "do not" in lower else "restriction"
        if location_row:
            scopes[line] = header
            groups.setdefault(header, []).append(line)
            detail = "locations"
        elif line.startswith("|") and re.search(r"\|\s*\d[\d,]*\s*\|", lower):
            heading = lower.split("|", 2)[1]
            overlap = subject & _resource_terms(heading)
            if overlap:
                score = 5 * len(overlap) + 8 * sum(name in heading for name in phrases)
                detail = "limit"
            else:
                score = 0
        if score and re.search(r"\b(must|needs?|requires?|required|only if|automatically|guaranteed|re-enable|unavailable)\b", lower):
            score += 3
        if score and re.search(r"\b(deletes?|disables?|resets?|restarts?|downtime|permanently|irreversible|cannot be undone)\b", lower):
            detail = "consequence"
        elif score and re.search(r"\b(?:\d+|one|an?) (?:seconds?|minutes?|hours?|days?)\b", lower):
            detail = "duration"
        elif score and re.search(r"\b(?:maximum of|limited to|limit of|at most|up to)\s+\D{0,3}\d", lower):
            detail = "limit"
        elif score and re.match(r"\|\s*`[\w.-]+/[\w-]+`\s*\|", lower):
            detail = "setting"
        elif "dns" in terms and re.search(r"`[\w-]+(?:\.[\w-]+){2,}`", lower):
            detail = "address"
        if detail or (score and re.search(r"\d%", lower)):
            score += 4
        if score and any(term in lower for term in ("api-only", "public preview", "not supported", "doesn't support",
                               "isn't supported", "requires a new", "must be linked")):
            score += 4
        if keywords & {"outbound", "inbound", "egress", "ingress"}:
            for direction in ("outbound", "inbound", "egress", "ingress"):
                if direction in tokens:
                    detail = direction
                    break
        if header and "\n" in line and keywords:
            operation = keywords.intersection(re.findall(r"[a-z0-9]+", lower.split("|", 2)[1]))
            if operation:
                score += 3 * len(operation)
                detail = "matrix"
        if line in matches_by_line and re.match(r"^(?:[-*+]|\d+[.)])\s+if\b.*\b(?:not|otherwise|no)\b", lower):
            score += 2 * len(matches_by_line[line])
            detail = "fallback"
        if wants_prices and re.search(r"\b(?:pric(?:e[ds]?|ing)|costs?|charg(?:es?|ed)|billed)\b", lower):
            if re.search(r"\b(?:depends?|based|per|includes?|additional|separately|hourly|monthly)\b|\$\d", lower):
                detail = "pricing"
        if wants_latency and re.search(r"\b(?:latency|round.trip time|rtt)\b", lower):
            if re.search(r"\b(?:measur\w*|depends?|varies|guarantee\w*|milliseconds?|ms)\b", lower):
                detail = "latency"
        lines.append((score, detail, line))
    def relevance(entry):
        score, _, text = entry
        hits = matches_by_line.get(text, ())
        rarity = sum(math.log((len(lines) + 1) / (frequency[word] + 1)) for word in sorted(hits))
        return score + min(16, rarity)

    ranked = sorted(lines, key=relevance, reverse=True)
    highlights = {}
    if operation_rules:
        if (terms | keywords) & {"limits", "limit", "quotas", "quota", "maximum"}:
            scoped = {}
            requested = subject | _resource_terms(" ".join(keywords))
            counted = _resource_terms(" ".join(re.findall(r"\b([a-z]+)[ -]+(?:limits?|quotas?)\b", focus, re.I)))
            matches = {}
            for _, detail, line in ranked:
                if detail != "limit":
                    continue
                label = line.split("|", 2)[1] if line.startswith("|") else line
                resources = _resource_terms(re.sub(r"\]\([^)]+\)", "]", label)) - {"the", "and", "for", "of", "a", "an"}
                if overlap := requested & resources:
                    matches[line] = overlap
                    scoped[line] = (len(counted & overlap), len(overlap), -len(resources - requested))
            if scoped:
                best = max(scoped, key=scoped.get)
                highlights["limit"] = best
                if counted & matches[best]:
                    other = [line for line in scoped if matches[line] - matches[best]]
                    if other:
                        highlights["other scope"] = max(other, key=scoped.get)
        identifiers = {}
        for _, _, line in ranked:
            for name in named_settings(line, keywords, pairs):
                identifiers.setdefault(name, line)
        for name in sorted(identifiers, key=len, reverse=True)[:2]:
            highlights[identifiers[name]] = identifiers[name]
        if "early deletion" in query.casefold() or ("early", "deletion") in pairs:
            for _, _, line in ranked:
                if re.search(r"\bearly[ -]deletion\b", line, re.I) and re.search(r"\b\d+[ -]days?\b", line, re.I):
                    highlights["minimum billing period"] = line
                    break
        for line in sorted(features, key=features.get, reverse=True)[:4]:
            highlights[line] = line
        for line in section_rules(markdown, focus):
            highlights[line] = line
        for line in operation_rows(ranked, scopes, keywords):
            highlights[line] = line
        steps = {}
        for _, _, line in ranked:
            heading = scopes.get(line, "")
            if heading.startswith("|") and re.search(r"\b(?:step|stage|phase|state)\b", heading.split("|", 2)[1], re.I):
                label = set(re.findall(r"[a-z]{4,}", line.split("|", 2)[1].casefold())) & keywords
                if label and len(line) <= 700:
                    steps[line] = len(label)
        for line in sorted(steps, key=steps.get, reverse=True)[:2]:
            highlights[line] = line
    if wants_locations:
        compact_query = re.sub(r"[^a-z0-9]", "", query.casefold())
        for declaration in re.finditer(
                r"(?im)^resource \w+ 'Microsoft\.[\w.]+/(\w+)@[\w-]+' = \{\r?\n"
                r"[ \t]+name: \w+\r?\n[ \t]+location: 'global'", markdown):
            if declaration[1].casefold().removesuffix("s") in compact_query:
                highlights["location example"] = declaration[0]
                break
    if "dns" in terms or "Private Link" in query:
        dns_lines = [line for _, _, line in ranked if re.search(r"\bDNS\b", line, re.I)]
        for line in sorted(dns_lines, key=lambda text: not re.search(r"\b(?:overrid\w*|per DNS|resolved by)\b", text, re.I)):
            if re.search(r"\b(?:per DNS|same DNS|shared DNS|share (?:the )?same DNS)\b", line, re.I):
                highlights.setdefault("shared resolution", line)
            if re.search(r"\b(?:separate|isolated|different)\b[^.]{0,90}\bDNS\b", line, re.I):
                highlights.setdefault("separate resolution", line)
            if re.search(r"\bprivate DNS zones?\b[^.]{0,140}\binbound endpoint\b", line, re.I):
                highlights.setdefault("resolver scope", line)
    if definitions:
        highlights["definition"] = max(definitions)[-1]
    compact = {parent: children for parent, children in groups.items() if len(children) > 1
               and sum(len(text) + 2 for text in [parent, *children]) <= 900
               and (operation_rules or parent.startswith("|") or re.search(
                   r"\b(?:conditions?|requirements?|prerequisites?|prevent|exceptions?|all of)\b", parent, re.I))}
    for parent in compact:
        if terms.intersection(re.findall(r"[a-z0-9]+", parent.lower())):
            highlights.setdefault(parent, parent)
    for _, detail, line in ranked:
        if detail:
            highlights.setdefault(detail, line)
    distinct = []
    if keywords:
        covered = set()
        for _, _, line in sorted(ranked, key=lambda entry: relevance(entry) / (120 + len(entry[2])) ** 0.6,
                                 reverse=True):
            if line.startswith("|") and not line.split("|", 2)[1].strip():
                continue
            terms_here = matches_by_line.get(line, set())
            if terms_here - covered:
                distinct.append(line)
                covered.update(terms_here)
            if len(distinct) == 10:
                break
    excerpts = []
    remaining = 3600
    primary = list(highlights.values())
    if near:
        def rarity(hits):
            return math.fsum(1 / focus_frequency[hit] for hit in hits)

        covered = set()
        specific = []
        for line in sorted(near, key=lambda text: rarity(near[text] & wanted_pairs), reverse=True):
            if (near[line] & wanted_pairs) - covered:
                specific.append(line)
                covered.update(near[line])
            if len(specific) == 3:
                break
        missing = wanted_terms - covered
        if missing:
            extra = max(near, key=lambda text: (rarity(near[text] & missing), len(near[text])))
            if near[extra] & missing:
                specific.append(extra)
        primary[2:2] = specific
    for line in dict.fromkeys([*primary, *distinct, *(text for _, _, text in ranked)]):
        if line in excerpts:
            continue
        parent = scopes.get(line, line)
        candidates = (parent, *compact[parent]) if parent in compact else (scopes.get(line), line, counterparts.get(line))
        group = [text for text in dict.fromkeys([qualifiers.get(line), *candidates]) if text and text not in excerpts]
        size = sum(len(text) + 2 for text in group)
        if size - 2 <= remaining:
            excerpts.extend(group)
            remaining -= size
        if remaining < 24:
            break
    return "\n\n".join(excerpts)


RELEASE_LIST = re.compile(
    r"^[^\r\n]{0,180}\b(?:preview|general availability|generally available|GA)\b[^\r\n]{0,100}:"
    r"(?:(?:\r?\n){1,2}[-*+] [^\r\n]+)+", re.I | re.M)
HEADING_LIST = re.compile(
    r"^#{1,6} [^\r\n]{1,300}(?:(?:\r?\n){1,2}(?:[-*+]|\d+[.)]) [^\r\n]+)+", re.M)


def article_content(markdown: str, body: str) -> dict:
    """Preserve a compact, contiguous list with its original heading or release qualifier."""
    scoped = {}
    for match in RELEASE_LIST.finditer(markdown):
        block = match[0]
        if len(block) <= 1100:
            for line in block.splitlines():
                if line.strip():
                    scoped[line.strip()] = block
    groups = {}
    for match in HEADING_LIST.finditer(markdown):
        if len(match[0]) <= 1100:
            rows = [line.strip() for line in match[0].splitlines() if line.strip()]
            groups.setdefault(rows[0], []).append((rows, match[0]))
    if not scoped and not groups:
        return dict(body=body)
    quotes = []
    remaining = 3600
    lines = body.split("\n\n")
    position = 0
    while position < len(lines):
        line = lines[position]
        quote = scoped.get(line, line)
        for rows, block in groups.get(line, ()):
            if lines[position:position + len(rows)] == rows:
                quote = block
                position += len(rows) - 1
            break
        position += 1
        if quote not in quotes and len(quote) <= remaining:
            quotes.append(quote)
            remaining -= len(quote) + 2
    return dict(body="\n\n".join(quotes), quotes=quotes)


def cited_passages(key: str, page: dict) -> dict[str, str]:
    quotes = page.get("quotes")
    if not quotes or "\n\n".join(quotes) != page["body"]:
        quotes = page["body"].split("\n\n")
    return {f"{key}:P{number}": text for number, text in enumerate(quotes, 1)}


async def matches(session: ClientSession, query: str) -> dict[str, str]:
    if query.startswith(LIMITS_QUERY + " "):
        return {LIMITS_ARTICLE: "Azure subscription and service limits, quotas, and constraints"}
    if query == ROUTING_QUERY:
        return {ROUTING_ARTICLE: "Azure virtual network traffic routing"}
    _attempt("microsoft_docs_search", query)
    response = await session.call_tool("microsoft_docs_search", {"query": query})
    if response.isError or not response.structuredContent:
        raise ValueError("Learn search unavailable")
    pages = {}
    for result in response.structuredContent.get("results", []):
        url = article_url(result.get("contentUrl") or "")
        if url and url not in pages:
            pages[url] = re.sub(r" \((rest|python|csharp)\)$", "", result.get("title") or url)
    return pages


async def discover_articles(session, queries, *, priority=(), exclude=(), prefer_guides=False, lookup=None):
    """Fuse distinct search rankings before applying any fetch budget."""
    queries = tuple(dict.fromkeys(queries))
    find = lookup or matches
    batches = await asyncio.gather(*(find(session, text) for text in queries), return_exceptions=True)
    results = [batch if isinstance(batch, dict) else {} for batch in batches]
    pages = {}
    for article in priority[:3]:
        url = article_url(article.url)
        if url and url not in exclude:
            topic = f"{article.section} {article.title} {url.rsplit('/', 1)[-1]}"
            pages[url] = (article.title, topic)
    for text, result in zip(queries, results):
        if text == ROUTING_QUERY or text.startswith(LIMITS_QUERY + " "):
            for url, title in result.items():
                if priority and url not in exclude:
                    pages.setdefault(url, (title, text))
    ranked = {}
    scores = Counter()
    for rank, batch in enumerate(zip_longest(*results), 1):
        for text, result, url in zip(queries, results, batch):
            if url and url not in exclude:
                ranked.setdefault(url, (result[url], text))
                scores[url] += 1 / rank
    references = ("cli/", "powershell/", "dotnet/", "java/", "javascript/", "python/", "azure/templates/")
    for url in sorted(ranked, key=lambda url: (prefer_guides and url.removeprefix(BASE).startswith(references), -scores[url])):
        pages.setdefault(url, ranked[url])
    if not pages and any(isinstance(batch, BaseException) for batch in batches):
        raise ValueError("Learn search unavailable")
    return pages


def is_guide_url(url):
    """Accept a canonical Learn path or that exact path with one documentation view."""
    path, separator, query = url.partition('?')
    return bool(path and article_url(path) == path and
                (not separator or re.fullmatch(r'view=[A-Za-z0-9][A-Za-z0-9_.-]{0,89}', query)))


async def fetch_markdown(session, url, markdown_client=None):
    """Read a canonical Learn result, retaining whether the Markdown fallback was used."""
    if not is_guide_url(url):
        raise ValueError("Not a Learn article")
    _attempt("microsoft_docs_fetch")
    result = await session.call_tool("microsoft_docs_fetch", {"url": url})
    if result.isError or not result.content:
        return "", False
    markdown = getattr(result.content[0], "text", "")
    if not markdown.lstrip().startswith("The provided URL points to a page that could not be retrieved"):
        return markdown, False
    if markdown_client is None:
        return "", False
    return await _markdown_text(markdown_client, url), True


async def search(session: ClientSession, query: str, *focused: str, exclude: tuple[str, ...] = (),
                 priority: tuple[Article, ...] = (), select=passages, markdown_client=None,
                 max_articles=MAX_ARTICLES, prefer_guides=False, on_read=None) -> list[dict]:
    queries = (query, *focused)
    pages = await discover_articles(session, queries, priority=priority, exclude=exclude, prefer_guides=prefer_guides)
    budget = min(max(5, len(queries)), max(0, max_articles - len(exclude)))
    targets = list(pages)[:budget]

    async def read(url):
        markdown, fallback = await fetch_markdown(session, url, markdown_client)
        if not markdown:
            return None
        title, topic = pages[url]
        if fallback:
            return _markdown_record(markdown, Article(title, url, topic), query, select, on_read)
        body = select(markdown, f"{query} {topic}")
        if body:
            if on_read:
                on_read(url, markdown)
            return dict(title=title, kind="Live documentation", owner="Microsoft Learn", url=url, **article_content(markdown, body),
                        date=datetime.now(timezone.utc).date().isoformat())

    fetched = await asyncio.gather(*(read(url) for url in targets), return_exceptions=True)
    records = [result for result in fetched if isinstance(result, dict)]
    for number, record in enumerate(records, 1):
        record["id"] = f"MS{number}"
    if targets and not records:
        raise ValueError("No Learn page could be fetched")
    return records


def timed_out(error: BaseException) -> bool:
    if isinstance(error, BaseExceptionGroup):
        return all(timed_out(child) for child in error.exceptions)
    return isinstance(error, (TimeoutError, httpx.TimeoutException))


async def _markdown_text(client, url):
    if url != article_url(url) or not any(url.startswith(f"{BASE}{root}/") for root in collections().values()):
        return ""
    params = {"accept": "text/markdown"}
    if "/azure/azure-sql/" in url:
        params["view"] = "azuresql"
    _attempt("markdown_fetch")
    response = await client.get(url, params=params, headers={"Accept": "text/markdown"}, follow_redirects=False)
    if response.status_code != 200 or response.headers.get("content-type", "").split(";")[0] != "text/markdown":
        return ""
    return re.sub(r"\A---\r?\n.*?\r?\n---\r?\n", "", response.text, count=1, flags=re.S)


def _markdown_record(text, article, query, select, on_read):
    body = select(text, f"{query} {article.section} {article.title} {article.url.rsplit('/', 1)[-1]}")
    if body:
        if on_read:
            on_read(article.url, text)
        return dict(title=article.title, url=article.url, kind="Live documentation", via="markdown",
                    owner="Microsoft Learn", **article_content(text, body), date=datetime.now(timezone.utc).date().isoformat())


async def _markdown_article(client, article, query, select, *, on_read=None):
    text = await _markdown_text(client, article.url)
    if text:
        return _markdown_record(text, article, query, select, on_read)


async def markdown_pages(client, query, articles, select, exclude=(), *, max_articles=MAX_ARTICLES, on_read=None):
    limit = min(5, max(0, max_articles - len(exclude)))
    candidates = {entry.url: entry for entry in articles[:3] if entry.url not in exclude}
    if len(candidates) < limit:
        try:
            _attempt("markdown_search", query)
            result = await client.get("https://learn.microsoft.com/api/search", timeout=3, follow_redirects=False,
                                      params={"locale": "en-us", "search": query, "$top": 10})
            result.raise_for_status()
            for row in result.json().get("results", []):
                url = article_url(row.get("url", ""))
                if url and url not in exclude and any(url.startswith(f"{BASE}{root}/") for root in collections().values()):
                    candidates.setdefault(url, Article(row.get("title") or url, url))
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            pass

    responses = await asyncio.gather(*(_markdown_article(client, article, query, select, on_read=on_read)
                                       for article in list(candidates.values())[:limit]), return_exceptions=True)
    return [page for page in responses if isinstance(page, dict)]


DOC_TOOLS = {"microsoft_docs_search": "query", "microsoft_docs_fetch": "url"}


def string_argument(schema, argument):
    fields = schema.get("properties")
    if (schema.get("type") != "object" or not isinstance(fields, dict) or not isinstance(fields.get(argument), dict)
            or schema.get("required", []) not in ([], [argument])):
        return False
    field = fields[argument]
    kinds = field.get("type")
    if isinstance(kinds, str):
        return kinds == "string"
    if "anyOf" in field and isinstance(field["anyOf"], list):
        kinds = [option.get("type") if isinstance(option, dict) else None for option in field["anyOf"]]
    return isinstance(kinds, list) and "string" in kinds and all(kind in ("string", "null") for kind in kinds)


async def discover_tools(session, allowed):
    approved = set(allowed) & DOC_TOOLS.keys()
    found = {}
    cursor = None
    for _ in range(4):
        _attempt("mcp_list")
        page = await session.list_tools(cursor=cursor)
        for entry in page.tools:
            if entry.name not in approved:
                continue
            if entry.name in found:
                return ()
            argument = DOC_TOOLS[entry.name]
            annotations = entry.annotations
            found[entry.name] = (string_argument(entry.inputSchema, argument)
                                 and getattr(annotations, "readOnlyHint", None) is not False
                                 and getattr(annotations, "destructiveHint", None) is not True)
        cursor = page.nextCursor
        if not cursor:
            return tuple(sorted(name for name, valid in found.items() if valid))
    return ()


@asynccontextmanager
async def document_session(client):
    async with streamable_http_client(ENDPOINT, http_client=client, terminate_on_close=False) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            yield session


async def public_tools(allowed):
    if not allowed:
        return ()
    try:
        async with asyncio.timeout(6), httpx.AsyncClient(follow_redirects=False) as client:
            async with document_session(client) as session:
                return await discover_tools(session, allowed)
    except (TimeoutError, ValueError, httpx.HTTPError, ExceptionGroup):
        return ()


async def lookup(query: str, *focused: str, exclude: tuple[str, ...] = (),
                 priority: tuple[Article, ...] = (), select=passages, recover_missing=False,
                 max_articles=MAX_ARTICLES, authorized=None, prefer_guides=False, on_read=None) -> list[dict]:
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        try:
            async with asyncio.timeout(18), document_session(client) as session:
                if authorized is not None and set(await discover_tools(session, authorized())) != DOC_TOOLS.keys():
                    return []
                return await search(session, query, *focused, exclude=exclude, priority=priority, select=select,
                                    markdown_client=client if recover_missing else None, max_articles=max_articles,
                                    prefer_guides=prefer_guides, on_read=on_read)
        except Exception as error:
            if not priority or not timed_out(error):
                raise
            async with asyncio.timeout(8):
                pages = await markdown_pages(client, query, priority, select, exclude, max_articles=max_articles, on_read=on_read)
            if not pages:
                raise
            return pages
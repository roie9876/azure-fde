"""Official public list prices of Azure, AWS, Google Cloud and Oracle Cloud. Requests contain only published service and region codes."""

import asyncio
import html
import json
import re
from itertools import zip_longest

import httpx

from .vendors import SourceUnavailable, receive, words


AWS_PRICES = 'https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/'
AWS_SITE = 'https://b0.p.awsstatic.com/'
EC2_PAGE = 'https://aws.amazon.com/ec2/pricing/on-demand/'
ORACLE_PRICES = 'https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/'
ORACLE_PAGE = 'https://www.oracle.com/cloud/price-list/'
GOOGLE_PAGES = (
    (r'\brun\b|function', 'run/pricing'), (r'storage|gcs', 'storage/pricing'), (r'alloydb', 'alloydb/pricing'), (r'\bsql\b', 'sql/pricing'),
    (r'kubernetes|\bgke\b', 'kubernetes-engine/pricing'), (r'bigquery', 'bigquery/pricing'), (r'pub.?sub', 'pubsub/pricing'),
    (r'spanner', 'spanner/pricing'), (r'firestore', 'firestore/pricing'), (r'bigtable', 'bigtable/pricing'), (r'memorystore|redis', 'memorystore/redis/pricing'),
    (r'load balanc|network|vpc|egress|\bnat\b', 'vpc/network-pricing'), (r'disk', 'compute/disks-image-pricing'),
    (r'compute|\bgce\b|\bvm\b|virtual machine|instance', 'compute'))
MAX_PRICES = 45_000_000
AZURE_PRICES = 'https://prices.azure.com/api/retail/prices'
# Names people use that differ from the names in the Azure retail price list.
AZURE_NAMES = ((r'virtual machine|\bvms?\b', 'Virtual Machines'), (r'\bblob', 'Block Blob'), (r'bandwidth|egress|data transfer', 'Bandwidth'),
               (r'postgres', 'Azure Database for PostgreSQL'), (r'mysql', 'Azure Database for MySQL'), (r'cosmos', 'Azure Cosmos DB'),
               (r'kubernetes|\baks\b', 'Azure Kubernetes Service'), (r'\bfunctions?\b', 'Functions'), (r'firewall', 'Azure Firewall'),
               (r'log analytics|azure monitor', 'Log Analytics'), (r'private (?:link|endpoint)', 'Private Link'), (r'ai search|cognitive search', 'Azure AI Search'))
ROWS = 15
INSTANCE = re.compile(r'\b[a-z][a-z0-9-]{1,14}\.(?:nano|micro|small|medium|large|metal(?:-\w+)?|\d*xlarge)\b')
large_file = asyncio.Semaphore(1)


def best(wanted, rows):
    """Rows that match the most requested words, most specific first."""
    scores = {row: len(wanted & words(re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', row) + ' ' + row)) for row in rows}
    top = max(scores.values(), default=0)
    if wanted and not top:
        return []
    near = [row for row in scores if scores[row] >= max(top - 1, 1) or not wanted]
    return sorted(near, key=lambda row: (-scores[row], len(row)))[:ROWS]


async def load(client, url, **options):
    text, _ = await receive(client, 'GET', url, limit=MAX_PRICES, **options)
    return await asyncio.to_thread(json.loads, text)


def offer_rows(data, region):
    published = data['publicationDate'][:10]
    rows = []
    for sku, terms in data['terms'].get('OnDemand', {}).items():
        attributes = data['products'].get(sku, {}).get('attributes', {})
        details = [attributes.get(key, '') for key in ('group', 'instanceType', 'databaseEngine', 'deploymentOption', 'storageClass', 'volumeType', 'usagetype')]
        for term in terms.values():
            for price in term['priceDimensions'].values():
                rate = price['pricePerUnit'].get('USD')
                if rate is None:
                    continue
                span = f"from {price['beginRange']} to {price['endRange']} units" if price.get('endRange', 'Inf') != 'Inf' or price.get('beginRange', '0') != '0' else ''
                parts = [price['description'], f"USD {rate.rstrip('0').rstrip('.') or '0'} per {price['unit']}", span, *dict.fromkeys(filter(None, details)),
                         region, f'on demand, price list published {published}']
                rows.append(' | '.join(' '.join(part.split()) for part in parts if part))
    return rows


async def aws_instances(client, region, focus):
    places = await load(client, AWS_SITE + 'locations/1.0/aws/current/locations.json')
    place = next((name for name, item in places.items() if item.get('code') == region and item.get('type') == 'AWS Region'), None)
    if not place:
        return None
    system = 'Windows' if re.search(r'\bwindows\b', focus, re.I) else 'Linux'
    url = httpx.URL(AWS_SITE).copy_with(path=f'/pricing/2.0/meteredUnitMaps/ec2/USD/current/ec2-ondemand-without-sec-sel/{place}/{system}/index.json')
    data = await load(client, url)
    published = data['manifest']['hawkFilePublicationDate'][:10]
    names = set(INSTANCE.findall(focus.lower()))
    rows = [f"Amazon EC2 {item['Instance Type']} | {item['Operating System']} | {region} | on demand | USD {float(item['price']):g} per hour | "
            f"{item['vCPU']} vCPU | {item['Memory']} | {item['Network Performance']} | published {published}"
            for group in data['regions'].values() for item in group.values() if not names or item.get('Instance Type') in names]
    if not names:
        rows = best(words(focus), rows)
    return f'Amazon EC2 on-demand prices, {region}', EC2_PAGE, sorted(set(rows))[:ROWS]


async def aws(client, service, region, focus):
    if not re.fullmatch(r'[a-z]{2}(?:-[a-z]+)+-\d', region):
        return dict(notice='Use an AWS region code such as us-east-1.')
    if re.search(r'\bec2\b|elastic compute|\binstances?\b', service, re.I) and not re.search(r'\b(?:rds|database|cache|search)\b', service, re.I):
        found = await aws_instances(client, region, focus)
        return found or dict(notice='Unknown AWS region.')
    offers = (await load(client, AWS_PRICES + 'index.json'))['offers']
    wanted = words(service) - {'aws', 'amazon', 'service', 'simple'}
    aliases = {'s3': 'AmazonS3', 'sqs': 'AWSQueueService', 'sns': 'AmazonSNS', 'elb': 'AWSELB', 'load': 'AWSELB', 'efs': 'AmazonEFS', 'eks': 'AmazonEKS'}
    names = {offer: words(re.sub(r'([a-z])([A-Z])', r'\1 \2', offer.removeprefix('Amazon').removeprefix('AWS'))) for offer in offers}
    code = next((aliases[word] for word in wanted if word in aliases and aliases[word] in offers), None)
    if not code:
        joined = ''.join(re.findall('[a-z0-9]+', re.sub(r'(?i)\b(?:aws|amazon)\b', '', service).lower()))
        code = next((offer for offer in offers if re.sub('^(?:amazon|aws)', '', offer.lower()) == joined), None)
    if not code:
        near = sorted((offer for offer in names if wanted & names[offer]), key=lambda offer: (-len(wanted & names[offer]), len(offer)))
        return dict(notice='Choose one exact service code and try again.', services=near[:12])
    url = f'{AWS_PRICES}{code}/current/{region}/index.json'
    async with large_file:
        data = await load(client, url)
        rows = await asyncio.to_thread(offer_rows, data, region)
    return f'{code} price list, {region}', url, best(words(focus), rows)


def plain(cell):
    """Text of one cell in the data Google embeds in its pricing pages."""
    while isinstance(cell, list):
        cell = next((part for part in reversed(cell) if isinstance(part, (list, str))), '')
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', cell or '')).split())


def strings(node):
    if isinstance(node, str):
        yield plain(node)
    elif isinstance(node, list):
        for item in node:
            yield from strings(item)


def content(cell):
    """One price, or every tier of a tiered price."""
    return plain(cell[3]) if cell[3] or len(cell) < 7 else ' '.join(filter(None, strings(cell[6])))


def google_tables(node):
    """Yield (title, tables) for every price table with a region selector."""
    if not isinstance(node, list):
        return
    if len(node) > 3 and isinstance(node[1], list) and node[1] and all(isinstance(name, str) for name in node[1]) and isinstance(node[3], list):
        intro = node[2][0] if isinstance(node[2], list) and node[2] else None
        yield plain(intro[7]) if isinstance(intro, list) and len(intro) > 7 else '', node[3]
        return
    for item in node:
        yield from google_tables(item)


def google_rows(page, region):
    start = page.index('data:', page.index("AF_initDataCallback({key: 'ds:0'")) + 5
    data, _ = json.JSONDecoder().raw_decode(page, start)
    kept = {}
    for title, tables in google_tables(data):
        for table in tables:
            place = next((part for part in table[2:4] if isinstance(part, str)), '')
            if f'({region})' not in place and ('(' in place or region.split('-')[0] not in place.lower()):
                continue
            header = [plain(cell[3]) for cell in table[0][0][0]] if table[0] else []
            carried = {}
            for row in table[1] or ():
                cells = []
                waiting = list(row[0])
                while waiting or len(cells) in carried:
                    column = len(cells)
                    if column in carried:
                        left, value = carried.pop(column)
                    else:
                        cell = waiting.pop(0)
                        left, value = cell[0] or 1, content(cell)
                    if left > 1:
                        carried[column] = left - 1, value
                    cells.append(value)
                text = ' | '.join(f'{name}: {value}' if name else value for name, value in zip_longest(header, cells, fillvalue='') if value)
                unit = next((value.partition('/')[2][:40] for value in cells if '$' in value), None)
                if unit is None:
                    continue
                key = title, cells[0], cells[1] if len(cells) > 1 and '$' not in cells[1] else '', place, unit
                kept[key] = max(kept.get(key, ''), f'{title} | {text} | {place}', key=len)
    return list(kept.values())


async def google(client, service, region, focus):
    name = service.lower()
    path = next((path for pattern, path in GOOGLE_PAGES if re.search(pattern, name)), None)
    if path == 'compute':
        family = re.search(r'\b(?:n1|n2d?|n4\w?|e2|c3d?|c4[ad]?|t2[ad]|c2d?|h\d\w?|m\d\w?|x4|a\d\w?|g\d\w?|z3)(?=-|\b)', f'{focus} {name}'.lower())
        letter = family.group()[0] if family else 'e'
        kind = 'compute-optimized' if letter == 'h' or family and family.group() in ('c2', 'c2d') else {
            'm': 'memory-optimized', 'x': 'memory-optimized', 'a': 'accelerator-optimized', 'g': 'accelerator-optimized', 'z': 'storage-optimized'}.get(letter, 'general-purpose')
        path = 'products/compute/pricing/' + kind
    if not path:
        return dict(notice='No price table is configured for this service. Search its pricing page and read it instead.')
    url = 'https://cloud.google.com/' + path
    async with large_file:
        page, _ = await receive(client, 'GET', url, limit=MAX_PRICES)
        try:
            rows = await asyncio.to_thread(google_rows, page, region.lower())
        except (ValueError, IndexError):
            rows = []
    if not rows:
        return dict(notice='No price table for that region. Read the pricing page instead and name the region it shows.', page=url)
    return f'Google Cloud pricing, {region}', url, best(words(focus), rows) or best(set(), rows)


async def oracle(client, service, region, focus):
    data = await load(client, ORACLE_PRICES, params=dict(currencyCode='USD'))
    rows = []
    for item in data['items']:
        for price in item['currencyCodeLocalizations'][0]['prices']:
            if price['model'] != 'PAY_AS_YOU_GO':
                continue
            span = f" | from {price['rangeMin']} to {price['rangeMax']} units" if 'rangeMin' in price else ''
            rows.append(f"{item['displayName']} | {item['serviceCategory']} | USD {price['value']:g} per {item['metricName']}{span} | "
                        f"pay as you go, list updated {data['lastUpdated'][:10]}")
    return 'Oracle Cloud price list', ORACLE_PAGE, best(words(f'{service} {focus}'), rows)


async def azure(client, service, region, focus):
    place = re.sub(r'[^a-z0-9]', '', region.lower())
    name = next((name for pattern, name in AZURE_NAMES if re.search(pattern, service, re.I)), None) or re.sub(r'(?i)^(?:microsoft |azure )+', '', service)
    name = ' '.join(re.sub(r'[^\w .+/-]', ' ', name).split())
    if not name or not place:
        return dict(notice='Name one Azure service and one region code such as westus3.')
    sizes = {'Standard_' + size for size in re.findall(r'(?i)\bstandard_([a-z]+\d[\w-]*)', focus)} if name == 'Virtual Machines' else set()
    match = ' or '.join(f"armSkuName eq '{size}'" for size in sorted(sizes)[:5]) or f"contains(serviceName, '{name}') or contains(productName, '{name}')"
    for zone in (f"armRegionName eq '{place}' and ", ''):
        filters = f"{zone}priceType eq 'Consumption' and ({match})"
        url = httpx.URL(AZURE_PRICES, params={'$filter': filters})
        items, following = [], str(url)
        for _ in range(5):
            data = await load(client, following)
            items += data['Items']
            following = data.get('NextPageLink')
            if not following or not httpx.URL(following).host == 'prices.azure.com':
                break
        if items:
            break
    rows = []
    for item in items:
        wanted = f'{focus} {service}'.lower()
        if any(word in f"{item['skuName']} {item['meterName']}".lower() and word not in wanted for word in ('spot', 'low priority')):
            continue
        start = f" | from {item['tierMinimumUnits']:g} units" if item.get('tierMinimumUnits') else ''
        rows.append(f"{item['productName']} | {item['skuName']} | {item['meterName']} | USD {item['retailPrice']:.10f}".rstrip('0').rstrip('.')
                    + f" per {item['unitOfMeasure']}{start} | {item['armRegionName'] or item.get('location') or 'global'} | pay as you go, effective {item['effectiveStartDate'][:10]}")
    return f'Azure retail prices, {name}, {region}', str(url), best(words(focus), rows)


SOURCES = {'azure': azure, 'aws': aws, 'google': google, 'oracle': oracle}


async def lookup(client, vendor, service, region, focus):
    try:
        return await SOURCES[vendor](client, service, region, focus)
    except (KeyError, TypeError, json.JSONDecodeError, httpx.HTTPError):
        raise SourceUnavailable('price list unavailable') from None


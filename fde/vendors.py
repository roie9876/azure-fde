"""Official documentation services of each vendor. Only public product terms are ever sent to them."""

import asyncio
import json
import re
from functools import cache
from pathlib import Path
from urllib.parse import quote, urldefrag, urljoin, urlsplit

import httpx

from .runtime import SCOPE_MESSAGE
from .skills import VENDORS


# Prefixes are long enough not to collide with product names such as GH200 or OR1.
PREFIXES = {'azure': 'MS', 'aws': 'AWSDOC', 'google': 'GCPDOC', 'oracle': 'OCIDOC', 'github': 'GHDOC', 'anthropic': 'CLDOC'}
SOURCE = '(?:' + '|'.join(PREFIXES.values()) + ')'
PASSAGE = SOURCE + r'\d+:P\d+'
# Azure's own price list and price pages keep their earlier label.
AZURE_PRICES = re.compile(r'https://(?:prices\.azure\.com/api/retail/prices(?:\?[^\s<>"]{0,900})?|azure\.microsoft\.com/en-us/pricing/[\w./-]{0,200})')
PUBLISHERS = {'azure': 'Microsoft Learn', 'aws': 'AWS documentation', 'google': 'Google Cloud documentation',
              'oracle': 'Oracle documentation', 'github': 'GitHub Docs', 'anthropic': 'Claude documentation'}
SCOPES = {'azure': 'Microsoft Azure, Microsoft itself, its products, platforms, services or technologies',
          'aws': 'Amazon Web Services', 'google': 'Google Cloud, including Gemini and Vertex AI on Google Cloud',
          'oracle': 'Oracle Cloud Infrastructure and Oracle Database services', 'github': 'GitHub Copilot and GitHub',
          'anthropic': 'Anthropic, Claude models, the Claude API, Claude apps and Claude Code'}
NAMES = {'aws': r'\b(?:aws|amazon)\b', 'google': r'\b(?:google|gcp|gemini|vertex|gke|bigquery)\b', 'oracle': r'\b(?:oracle|oci)\b',
         'github': r'\b(?:github|copilot)\b', 'anthropic': r'\b(?:anthropic|claude)\b'}
HOSTS = {'aws': re.compile(r'https://(?:docs\.aws\.amazon\.com|aws\.amazon\.com|pricing\.us-east-1\.amazonaws\.com/offers)/[\w./%+-]{1,300}'),
         'google': re.compile(r'https://(?:docs\.cloud\.google\.com|cloud\.google\.com|ai\.google\.dev)/[\w./%+-]{1,300}'),
         'oracle': re.compile(r'https://docs\.oracle\.com/(?:en-us/iaas|en/cloud/paas|en/database|en/engineered-systems)/[\w./%+-]{1,300}\.html?|https://www\.oracle\.com/cloud/price-list/'),
         'github': re.compile(r'https://docs\.github\.com/en/[\w./%+@-]{1,300}'),
         'anthropic': re.compile(r'https://(?:platform|code)\.claude\.com/docs/en/[\w./%+-]{1,300}')}
TERMS = Path(__file__).with_name('vendor_terms.txt')
MAX_BYTES = 4_000_000
RESULTS = 10
ORACLE_HOME = 'https://docs.oracle.com/en-us/iaas/Content/home.htm'
EDITOR_GUIDE = re.compile(r'https://code\.visualstudio\.com/docs/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+){1,7}')


class SourceUnavailable(ValueError):
    pass


class Moved(SourceUnavailable):
    pass


def vendor_of(source):
    prefix = re.match(r'[A-Z]+', source)
    return next((vendor for vendor, label in PREFIXES.items() if prefix and prefix[0] == label), None)


def clean_url(vendor, url):
    """The canonical public page for a link, or an empty string when it belongs to somebody else."""
    url = urldefrag(url)[0]
    parts = urlsplit(url)
    if parts.query or '..' in parts.path or '//' in parts.path:
        return ''
    if vendor in ('aws', 'anthropic'):
        url = re.sub(r'\.md$', '.html' if vendor == 'aws' else '', url)
    if vendor == 'oracle':
        url = url.replace('docs.oracle.com/iaas/', 'docs.oracle.com/en-us/iaas/', 1)
    return url if HOSTS[vendor].fullmatch(url) else ''


def is_source(ref, url):
    """A citation is valid only when its label and its address belong to the same vendor."""
    from . import learn

    vendor = vendor_of(ref)
    if isinstance(ref, str) and isinstance(url, str) and re.fullmatch(r'EXT\d+:P\d+', ref):
        return bool(AZURE_PRICES.fullmatch(url))
    if not vendor or not isinstance(url, str) or not re.fullmatch(PASSAGE, ref):
        return False
    if vendor == 'azure':
        return learn.is_guide_url(url) or bool(EDITOR_GUIDE.fullmatch(url))
    return clean_url(vendor, url) == url


@cache
def vocabulary():
    return frozenset(TERMS.read_text(encoding='utf-8').split())


def public_terms(topic):
    """Keep only words the vendors publish themselves, so names and private details never leave."""
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9.+#/-]*", topic)
    known = vocabulary()

    def published(word):
        parts = [part for part in re.split(r'[./+#-]', word.lower()) if part]
        return all(part in known or re.fullmatch(r'\d{1,4}', part) for part in parts)
    return ' '.join(word.rstrip('.') for word in words if published(word))[:180]


def mentioned(topic):
    return [vendor for vendor, pattern in NAMES.items() if re.search(pattern, topic, re.I)]


async def bounded(client, method, url, **options):
    for wait in (1.5, None):
        try:
            return await receive(client, method, url, **options)
        except SourceUnavailable as error:
            if wait is None or str(error) not in ('status 429', 'status 503'):
                raise
        await asyncio.sleep(wait)


async def receive(client, method, url, *, limit=MAX_BYTES, **options):
    async with client.stream(method, url, follow_redirects=False, **options) as response:
        if response.status_code in (301, 302, 307, 308):
            raise Moved(response.headers.get('location', ''))
        if response.status_code != 200:
            raise SourceUnavailable(f'status {response.status_code}')
        data = bytearray()
        async for part in response.aiter_bytes():
            data.extend(part)
            if len(data) > limit:
                raise SourceUnavailable('page too large')
        return bytes(data).decode('utf-8', 'replace'), response.headers.get('content-type', '')


async def call(client, url, tool, arguments):
    """One stateless request to a public documentation MCP server."""
    text, kind = await bounded(client, 'POST', url, headers={'Accept': 'application/json, text/event-stream'}, json=dict(
        jsonrpc='2.0', id=1, method='tools/call', params=dict(name=tool, arguments=arguments)))
    if 'event-stream' in kind:
        text = ''.join(line[5:].strip() for line in text.splitlines() if line.startswith('data:'))
    result = json.loads(text).get('result') or {}
    if result.get('isError') or not result.get('content'):
        raise SourceUnavailable('search failed')
    return '\n'.join(part.get('text', '') for part in result['content'])


async def search_aws(client, query):
    data = json.loads(await call(client, 'https://knowledge-mcp.global.api.aws', 'aws___search_documentation',
                                 dict(search_phrase=query, limit=RESULTS)))
    rows = [(row.get('url', ''), row.get('title', '')) for row in data['content']['result']]
    return sorted(rows, key=lambda row: '/blogs/' in row[0])


async def search_google(client, query):
    data = json.loads(await call(client, 'https://developerknowledge.googleapis.com/mcp', 'search_documents', dict(query=query)))
    pages = {}
    for row in data.get('results', []):
        name = row.get('parent', '').removeprefix('documents/')
        heading = re.search(r'(?m)^#{1,3} (.+)', row.get('content', ''))
        slug = name.rstrip('/').rsplit('/', 1)[-1].replace('-', ' ')
        product = name.split('/')[1] if name.count('/') > 1 else ''
        pages.setdefault('https://' + name, f'{product}: {slug}' + (f' ({heading[1][:80]})' if heading else ''))
    return list(pages.items())


async def search_github(client, query):
    text, _ = await bounded(client, 'GET', 'https://docs.github.com/api/search/v1', params=dict(
        query=query, version='free-pro-team@latest', language='en', size=RESULTS))
    return [('https://docs.github.com' + row['url'], row['title']) for row in json.loads(text)['hits']]


async def search_anthropic(client, query):
    text = await call(client, 'https://platform.claude.com/docs/mcp', 'search_docs', dict(query=query, limit=RESULTS))
    found = [(url, title) for title, url in re.findall(r'\[([^\]\n]{1,160})\]\((https://platform\.claude\.com/docs/en/[^)\s]+)\)', text)]
    if not found:
        found = [(url.rstrip('.,'), '') for url in re.findall(r'https://platform\.claude\.com/docs/en/[\w./-]+', text)]
    if re.search(r'\bclaude code\b|\bhooks?\b|\bsubagents?\b|\bcli\b|\bterminal\b', query, re.I):
        index, _ = await bounded(client, 'GET', 'https://code.claude.com/docs/llms.txt')
        rows = re.findall(r'(?m)^\s*- \[([^\]]+)\]\((https://code\.claude\.com/docs/en/[^)\s]+)\)(.*)$', index)
        found = ranked(query, [(url, 'Claude Code: ' + title, title + note) for title, url, note in rows])[:5] + found
    return found


def words(text):
    return {re.sub(r'(?<=\w{3})s$', '', word) for word in re.findall(r'[a-z0-9]+', text.lower())} - {
        'the', 'and', 'for', 'oracle', 'oci', 'cloud', 'infrastructure', 'overview', 'claude', 'code', 'with', 'how', 'what'}


def ranked(query, rows):
    wanted = words(query)
    scores = {row: (len(wanted & words(row[2])), -len(words(row[2]))) for row in rows}
    return [(row[0], row[1]) for row in sorted(scores, key=scores.get, reverse=True) if scores[row][0]]


def page_links(html, base):
    from lxml import html as parser

    found = {}
    for link in parser.fromstring(html).iter('a'):
        url = clean_url('oracle', urljoin(base, link.get('href') or ''))
        title = ' '.join(link.text_content().split())
        if url and title and len(title) <= 160:
            found.setdefault(url, title)
    return found


async def search_oracle(client, query):
    """Oracle has no documentation search for programs, so follow its own index: services, then their pages."""
    home = page_links((await bounded(client, 'GET', ORACLE_HOME))[0], ORACLE_HOME)
    services = ranked(query, [(url, title, f"{title} {re.sub(r'([a-z])([A-Z])', r'\1 \2', url.split('/Content/')[-1])}")
                              for url, title in home.items()])[:3]
    rows = [(url, title, title) for url, title in services]
    for url, service in services:
        try:
            pages = page_links((await bounded(client, 'GET', url))[0], url)
        except (httpx.HTTPError, SourceUnavailable):
            continue
        rows += [(page, f'{service}: {title}', f'{service} {title}') for page, title in pages.items() if page not in home]
    if re.search(r'\b(?:limits?|quotas?|maximum)\b', query, re.I):
        rows.append(('https://docs.oracle.com/en-us/iaas/Content/General/service-limits/default.htm',
                     'Oracle Cloud Infrastructure limits by service', query))
    return ranked(query, list(dict.fromkeys(rows)))


SEARCHES = {'aws': search_aws, 'google': search_google, 'oracle': search_oracle, 'github': search_github,
            'anthropic': search_anthropic}


async def search(client, vendor, topic):
    query = public_terms(topic)
    if not query:
        return query, []
    pages = {}
    for url, title in await SEARCHES[vendor](client, query):
        url = clean_url(vendor, url)
        if url:
            pages.setdefault(url, title.strip() or url.rstrip('/').rsplit('/', 1)[-1].replace('-', ' '))
    return query, list(pages.items())[:RESULTS]


def markdown(html):
    """Headings, paragraphs, lists and tables of an HTML article as Markdown."""
    from lxml import html as parser

    root = parser.fromstring(html)
    for node in root.xpath('//script|//style|//nav|//header|//footer|//svg|//button|//form|//noscript|//aside'):
        node.drop_tree()
    body = next(iter(root.xpath('//main|//article|//*[@role="main"]|//*[@id="dcoc-content-body"]')), root)
    lines = []

    def text(node):
        return ' '.join(node.text_content().split())

    def cells(row):
        for cell in row.xpath('./th|./td'):
            value = text(cell).replace('|', '\\|')
            span = cell.get('colspan') or '1'
            yield from [value] * (min(int(span), 12) if span.isdigit() else 1)

    def walk(node):
        for item in node:
            if not isinstance(item.tag, str) or item.get('role') == 'listbox':
                continue
            if item.get('role') == 'combobox' and re.search(r'\([a-z]+-[a-z]+\d\)', text(item)):
                lines.extend(['', '##### Prices shown for ' + text(item), ''])
                continue
            if re.fullmatch('h[1-6]', item.tag):
                lines.extend(['', '#' * int(item.tag[1]) + ' ' + text(item), ''])
            elif item.tag == 'table':
                rows = [list(cells(row)) for row in item.iter('tr')]
                rows = [row for row in rows if any(row)]
                if rows:
                    width = max(map(len, rows))
                    rows = [row + [''] * (width - len(row)) for row in rows]
                    lines.extend(['', *('| ' + ' | '.join(row) + ' |' for row in rows[:1]), '|' + ' --- |' * width,
                                  *('| ' + ' | '.join(row) + ' |' for row in rows[1:]), ''])
            elif item.tag in ('p', 'pre', 'dt', 'dd', 'blockquote'):
                lines.extend([text(item), ''])
            elif item.tag == 'li':
                lines.append('- ' + text(item))
            else:
                walk(item)
    walk(body)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


async def fetch(client, vendor, url):
    """One official page as Markdown."""
    if clean_url(vendor, url) != url:
        raise SourceUnavailable('not an official page')
    if vendor == 'google' and urlsplit(url).netloc != 'cloud.google.com':
        data = json.loads(await call(client, 'https://developerknowledge.googleapis.com/mcp', 'get_documents',
                                     dict(names=['documents/' + url.removeprefix('https://')])))
        text = next((item.get('content', '') for item in data.get('documents', [])), '')
        return re.sub(r'(?m)^_(?:START|END)_OF_TABLE_$|^TABLE_IN_MARKDOWN:$', '', text)
    if vendor == 'github':
        text, _ = await bounded(client, 'GET', 'https://docs.github.com/api/article/body',
                                params=dict(pathname=urlsplit(url).path))
        return text
    target = url
    if vendor == 'aws' and urlsplit(url).netloc == 'docs.aws.amazon.com':
        target = re.sub(r'\.html$', '.md', url)
    elif vendor == 'anthropic':
        target = url + '.md'
    pricing = '/pricing' in target
    for _ in range(2):
        try:
            text, kind = await bounded(client, 'GET', quote(target, safe=':/%+@'), limit=12_000_000 if pricing else MAX_BYTES)
            break
        except Moved as moved:
            target = clean_url(vendor, urljoin(target, str(moved)))
            if not target:
                raise SourceUnavailable('moved elsewhere') from None
    else:
        raise SourceUnavailable('moved too often')
    if 'html' in kind:
        return markdown(text)
    text = re.sub(r'<a (?:name|id)="[^"]*"></a>', '', text)
    return re.sub(r'\A---\r?\n.*?\r?\n---\r?\n', '', text, count=1, flags=re.S)


def requested(topic, enabled):
    """Which vendors a public topic is about. Microsoft is the default when no other vendor is named."""
    named = [vendor for vendor in mentioned(topic) if vendor in enabled]
    if not named or re.search(r'\b(?:azure|microsoft|entra|foundry|cosmos|aks)\b', topic, re.I):
        named.insert(0, 'azure')
    return named


def out_of_scope(enabled):
    names = [VENDORS[vendor] for vendor in enabled if vendor != 'azure']
    if not names:
        return SCOPE_MESSAGE
    listed = ', '.join(['Azure', 'Microsoft', *names[:-1]]) + ' or ' + names[-1]
    return f'I can only help with questions about {listed}. Which of these products is your question about?'

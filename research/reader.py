"""A private, per-turn index of public documents. Discovery is not evidence."""

import asyncio
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import cached_property
from itertools import zip_longest
from urllib.parse import urljoin, urlsplit

from fde import learn, references, topics, vendor_prices, vendors
from fde.model import ModelUnavailable
from fde.runtime import public_question


SEARCH_LIMIT = 12
DOCUMENT_LIMIT = 24
RESULTS_PER_SEARCH = 12
WINDOW_CHARS = 9_000
MAX_DOCUMENT_CHARS = 512_000
RELATED_LIMIT = 4
GUIDE_LINK = re.compile(r'(?<!!)\[([^\[\]\n]{1,120})\]\(((?:https://learn\.microsoft\.com/)?'
                        r'[A-Za-z0-9_./-]{1,360}(?:\?[^\s()#]{1,100})?)(?:#[\w-]+)?\)')
VENDOR_LINK = re.compile(r'(?<!!)\[([^\[\]\n]{1,120})\]\(([^)\s]{1,400})\)')


def interleave(groups):
    return dict.fromkeys(ref for group in zip_longest(*groups) for ref in group if ref is not None)


def terms(text):
    return {learn._singular(word) for word in re.findall(r'[a-z0-9]{2,}', topics.split_identifiers(text).casefold())
            if word not in {'in', 'of', 'on', 'for', 'to', 'and', 'the', 'with', 'per', 'azure', 'microsoft', 'aws', 'amazon'}}


def title_focus(topic):
    """Match inflected phrases locally; only publisher labels can enter outbound searches."""
    singular = re.sub(r'\b([a-z]{3,})ies\b', r'\1y', topic, flags=re.I)
    return topic if singular == topic else f'{topic} {singular}'


def visible_phrase(text):
    text = re.sub(r'\]\([^\n)]*\)|https?://\S+', ' ', text, flags=re.I)
    return ' '.join(learn._singular(word) for word in re.findall('[a-z0-9]+', text.casefold()))


def linked_collections(base, text):
    for _, href in GUIDE_LINK.findall(text):
        url = learn.article_url(urljoin(base, href))
        if url.removeprefix(learn.BASE).count('/') >= 2:
            yield url.rsplit('/', 1)[0] + '/'


def vendor_links(vendor, line, base):
    for label, href in VENDOR_LINK.findall(line):
        url = vendors.clean_url(vendor, urljoin(base, href))
        if url and url != base:
            yield url, label


def passages(markdown, *, linked=None, base='', vendor='azure'):
    """Keep section and table context separate from the exact text used as proof."""
    headings = []
    fence = None
    for line, columns in learn.document_rows(markdown):
        if line.startswith(('```', '~~~')):
            if not fence:
                fence = line[:3]
            elif line.startswith(fence):
                fence = None
            continue
        if not fence and (heading := re.fullmatch(r'(#{1,6})\s+(.+)', line)):
            depth = len(heading[1])
            headings = [item for item in headings if item[0] < depth]
            headings.append((depth, heading[2][:200]))
            continue
        if linked is not None and not fence and len(linked) < 500:
            if vendor != 'azure':
                for url, label in vendor_links(vendor, line, base):
                    linked.setdefault(url, label)
                links = ()
            else:
                links = GUIDE_LINK.findall(line)
            for label, href in links:
                if href.startswith('//'):
                    continue
                joined = urljoin(base, href)
                url = learn.article_url(joined)
                slug = url.rsplit('/', 1)[-1]
                if query := urlsplit(joined).query:
                    url += '?' + query
                if learn.is_guide_url(url) and url != base and re.fullmatch(r'[A-Za-z0-9_-]+', slug):
                    linked.setdefault(url, label)
        if line and len(line) <= 4000 and len(columns) <= 1600:
            scope = ' / '.join(label for _, label in headings[-3:])
            yield '\n'.join(filter(None, (scope, columns))), line


@dataclass
class Document:
    title: str
    url: str
    rows: list = field(default_factory=list)
    links: dict = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @cached_property
    def limit_rows(self):
        """Index short counted units, retaining the full original row and scope for verification."""
        labels = {}
        for number, (header, quote) in enumerate(self.rows, 1):
            if not quote.startswith('|') or len(header) + len(quote) > 900:
                continue
            label, _, cells = quote[1:].partition('|')
            if not re.search(r'\d', visible_phrase(cells)) or not re.search(r'\b(?:limits?|quotas?|maximum)\b', header, re.I):
                continue
            unit = visible_phrase(label).partition(' per ')[0]
            unit = re.sub(r'^(?:(?:number of|maximum|total|microsoft|azure) )+', '', unit)
            if 2 <= len(unit.split()) <= 6 and not re.search(r'\d', unit):
                labels[number] = unit
        return labels

    def related(self, focus, context, opened):
        wanted = terms(focus)
        scores = {}
        for url, title in self.links.items():
            if url in opened:
                continue
            words = terms(title + ' ' + urlsplit(url).path.rsplit('/', 1)[-1])
            overlap = words & (wanted | context)
            if overlap:
                scores[url] = (len(overlap), len(words & wanted), -len(words))
        for url in sorted(scores, key=scores.get, reverse=True)[:RELATED_LIMIT]:
            yield url, self.links[url]

    def ranked(self, focus, context):
        """After a table hit, keep related requirements in the same scope together."""
        wanted = terms(focus)
        phrase = focus.casefold()
        scores = {}
        related = {}
        scopes = {}
        for index, (header, quote) in enumerate(self.rows):
            if header not in scopes:
                scopes[header] = wanted & terms(header)
            words = terms(quote)
            row = wanted & words
            matches = context & words
            exact = phrase in quote.casefold() or phrase in header.casefold()
            scores[index] = (exact, len(row | scopes[header]), len(row), len(matches))
            if len(matches) >= 2 and quote.startswith('|') and header.rpartition('\n')[2].startswith('|'):
                related.setdefault(header, {})[index] = matches
        order = {}
        for index in sorted(scores, key=scores.get, reverse=True):
            order[index] = None
            siblings = related.pop(self.rows[index][0], None)
            if siblings:
                counts = Counter(word for group in siblings.values() for word in group)
                weights = {key: sum(1 / counts[word] for word in words) for key, words in siblings.items()}
                for sibling in sorted(weights, key=weights.get, reverse=True)[:12]:
                    order[sibling] = None
        return list(order)

    def section_order(self, order, focus, context, leading):
        """Keep the strongest matches, then sample relevant sections before revisiting them."""
        primary = {}
        sections = defaultdict(list)
        headers = set()
        used = 0
        for index in order:
            header, quote = self.rows[index]
            if len(primary) < leading or used < WINDOW_CHARS // 2:
                primary[index] = None
                used += len(quote) + 24 + (0 if header in headers else len(header) + 40)
                headers.add(header)
            elif header:
                sections[header].append(index)
        if not sections:
            return order
        wanted = terms(focus)
        scores = {}
        for header in sections:
            words = terms(header.partition('\n')[0].split(' / ')[-1])
            if overlap := words & wanted:
                scores[header] = (len(overlap) / len(words | wanted), len(words & context) / len(words))
        ranked = sorted(scores, key=scores.get, reverse=True)[:6]
        def relevance(index):
            quote = self.rows[index][1]
            return len(terms(quote) & wanted), -len(quote)

        for header in ranked:
            remaining = (WINDOW_CHARS - used) // len(ranked) - (0 if header in headers else len(header) + 40)
            for index in sorted(sections[header], key=relevance, reverse=True):
                size = len(self.rows[index][1]) + 24
                if size <= remaining:
                    primary[index] = None
                    remaining -= size
        return [*primary, *(index for index in order if index not in primary)]

    def window(self, source, focus, offset, context, *, multiple=False):
        leading = 1
        if multiple and ';' in focus:
            phrases = dict.fromkeys(part.strip() for part in focus.split(';', 2) if part.strip())
            rankings = [self.ranked(phrase, context) for phrase in phrases]
            leading = len(rankings)
            order = list(dict.fromkeys(index for group in zip(*rankings) for index in group)) if rankings else range(len(self.rows))
        else:
            order = self.ranked(focus, context) if focus else range(len(self.rows))
        if multiple and focus:
            order = self.section_order(order, focus, context, leading)
        window = {}
        headers = set()
        space = WINDOW_CHARS
        for index in order[offset:]:
            header, quote = self.rows[index]
            space -= len(quote) + 24 + (0 if header in headers else len(header) + 40)
            if space < 0:
                break
            headers.add(header)
            window[f'{source}:P{index + 1}'] = dict(header=header, quote=quote)
        packet = dict(source=source, title=self.title, passages=window)
        if offset + len(window) < len(order):
            packet['next_offset'] = offset + len(window)
        return packet


class Reader:
    def __init__(self, session, client, question='', *, focused=False, search_limit=SEARCH_LIMIT,
                 document_limit=DOCUMENT_LIMIT):
        self.session = session
        self.client = client
        self.focused = focused
        self.document_limit = document_limit
        self.query_results = {}
        self.query_locks = defaultdict(asyncio.Lock)
        self.link_publishers = ()
        self.context = {word for word in terms(question) if len(word) >= 3 and not word.isdecimal()} - {
            'all', 'any', 'are', 'can', 'from', 'how', 'not', 'our', 'should', 'that', 'this', 'what', 'which', 'will'}
        self.book = references.EvidenceBook({'question': question}, lambda label: None, max_tools=search_limit,
                            max_pages=document_limit, paginated=True)
        self.book.product_hint = ' '.join(topics.services(question, {
            product.casefold(): product for product in topics.COLLECTIONS
        }))
        self.documents = {}
        self.ids = {}
        self.opened = set()
        self.evidence = {}
        self.searches = 0

    def check(self):
        if self.session is None or set(references.allowed_mcp()) != learn.DOC_TOOLS.keys():
            raise ModelUnavailable('Public documentation access is unavailable.')

    async def queries(self, topic, *, priority=None):
        """Reconstruct outbound terms only from approved vocabulary and publisher labels."""
        self.check()
        public_question(topic)
        index = await references.documentation_catalog()
        base = await self.book.resolve_topic(topic, index)
        if not base:
            return ()
        local = title_focus(topic) if self.focused else topic
        menu = await references.documentation_menu(base, local)
        primary = topics.title_query(base, local, menu)
        product = learn.product_name(base, index) or 'Azure'
        features = references.feature_pages(menu, product if self.focused else base, local)
        if self.focused and priority is not None:
            specific = terms(local) - terms(product)
            scores = {}
            for page in menu.values():
                title = terms(page.title)
                label = title | terms(page.url.rsplit('/', 1)[-1])
                overlap = specific & label
                if len(overlap) >= 2:
                    scores[page] = (len(overlap), len(specific & title), -len(label))
            if scores:
                best = max(scores, key=scores.get)
                priority.extend(dict.fromkeys([best, *(page for page in features if page in scores)]))
        titles = [product + ' ' + ' '.join(re.findall(r'[A-Za-z0-9-]+', page.title))[:100]
                  for page in features]
        variants = [primary, *titles, *learn.search_queries(base, index)]
        if {'limits', 'quotas'} & set(primary.casefold().split()):
            variants.insert(1, learn.LIMITS_QUERY)
        return tuple(dict.fromkeys(variants))[:5]

    def register(self, pages, vendor='azure'):
        self.check()
        choices = {}
        prefix = vendors.PREFIXES[vendor]
        for url, title in pages:
            official = vendors.is_source(prefix + '1:P1', url or '')
            if not url or not official or ('?' in url and not self.focused):
                continue
            if url not in self.ids:
                source = f'{prefix}{sum(vendors.vendor_of(key) == vendor for key in self.documents) + 1}'
                self.ids[url] = source
                self.documents[source] = Document(title[:200], url)
            source = self.ids[url]
            choices[source] = dict(title=self.documents[source].title, path=url.removeprefix(learn.BASE),
                                   opened=bool(self.documents[source].rows))
            if len(choices) == RESULTS_PER_SEARCH:
                break
        return dict(matches=choices)

    async def cached_matches(self, session, query):
        async with self.query_locks[query]:
            self.check()
            if query in self.query_results:
                learn._attempt('cached_search')
                return self.query_results[query]
            matches = await learn.matches(session, query)
            self.check()
            if matches:
                self.query_results[query] = matches
            return matches

    async def search(self, queries, *, priority=()):
        self.check()
        pages = await learn.discover_articles(self.session, queries, priority=priority, prefer_guides=True,
                                              lookup=self.cached_matches if self.focused else None)
        return self.register((url, title) for url, (title, _) in pages.items())

    async def search_vendor(self, vendor, topic):
        """Other vendors' own documentation search, with only words those vendors publish."""
        self.check()
        public_question(topic)
        key = (vendor, vendors.public_terms(topic))
        async with self.query_locks[key]:
            if key not in self.query_results:
                learn._attempt('vendor_search')
                self.query_results[key] = await vendors.search(self.client, vendor, topic)
        query, pages = self.query_results[key]
        self.check()
        return query, self.register(pages, vendor)

    async def prices(self, vendor, service, region, focus):
        """Matching rows of a vendor's public price list, as citable passages."""
        self.check()
        for value in (service, region, focus):
            public_question(value)
        learn._attempt('price_list')
        found = await vendor_prices.lookup(self.client, vendor, service, region, focus)
        self.check()
        if isinstance(found, dict):
            return found
        title, url, rows = found
        if not rows:
            return dict(notice='No matching price. Use other words from the vendor price list, or fewer.')
        key = ('prices', vendor, title, focus)
        if key not in self.ids:
            # The Azure price list keeps the external label; 9000 leaves room for the external pages the session numbers itself.
            source = (f"EXT{9001 + sum(item.startswith('EXT') for item in self.documents)}" if vendor == 'azure' else
                      f'{vendors.PREFIXES[vendor]}{sum(vendors.vendor_of(item) == vendor for item in self.documents) + 1}')
            self.ids[key] = source
            self.documents[source] = Document(title, url, rows=[(title, row) for row in rows])
        source = self.ids[key]
        passages = {f'{source}:P{number}': dict(header=header, quote=quote) for number, (header, quote) in enumerate(self.documents[source].rows, 1)}
        self.evidence.update({ref: dict(title=title, url=url, **row) for ref, row in passages.items()})
        return dict(source=source, title=title, passages=passages)

    def unopened_guides(self, topics):
        if len(self.opened) >= self.document_limit:
            return {}
        objectives = [terms(topic) for topic in topics if topic]
        candidates = {}
        for key, page in self.documents.items():
            if key in self.opened:
                continue
            candidates[key] = terms(page.title + ' ' + urlsplit(page.url).path.rsplit('/', 1)[-1])
        rankings = []
        for wanted in objectives:
            scores = {key: (len(wanted & words), -len(words)) for key, words in candidates.items() if wanted & words}
            rankings.append(sorted(scores, key=scores.get, reverse=True)[:RESULTS_PER_SEARCH])
        ranked = interleave(rankings)
        return {key: self.documents[key].title for key in list(ranked)[:RESULTS_PER_SEARCH]}

    def related_limits(self, recent):
        """Match a delivered prerequisite against a different, already opened guide in either order."""
        self.check()
        if not recent or len(self.opened) < 2:
            return {}
        mentions = defaultdict(list)
        collections = defaultdict(set)
        for ref, entry in self.evidence.items():
            source = ref.partition(':')[0]
            if source in self.opened and not entry['quote'].startswith('|'):
                mentions[source].append(' ' + visible_phrase(entry['quote']) + ' ')
                collections[source].update(linked_collections(entry['url'], entry['quote']))
        prose = {source: '\n'.join(lines) for source, lines in mentions.items()}
        scopes = defaultdict(set)
        for source in self.opened:
            page = self.documents[source]
            if page.rows:
                for number, unit in page.limit_rows.items():
                    scopes[unit].add(page.rows[number - 1][0])
        matches = []
        for source, page in self.documents.items():
            if source not in self.opened or not page.rows:
                continue
            for number, unit in page.limit_rows.items():
                ref = f'{source}:P{number}'
                if ref in self.evidence:
                    continue
                header, quote = page.rows[number - 1]
                count = 0
                for other, text in prose.items():
                    if other == source or not (source in recent or other in recent):
                        continue
                    occurrences = text.count(' ' + unit + ' ')
                    if occurrences and len(scopes[unit]) > 1:
                        if not any(left.startswith(right) or right.startswith(left)
                                   for left in linked_collections(page.url, quote) for right in collections[other]):
                            continue
                    count += occurrences
                if count:
                    matches.append((count, len(unit), ref, dict(title=page.title, url=page.url, header=header, quote=quote)))
        return {ref: entry for _, _, ref, entry in sorted(matches, reverse=True)[:2]}

    def web_results(self, response):
        """Only admit URLs from completed search actions. Never use the generated summary as evidence."""
        sources = {}
        titles = {}
        for item in response.output:
            if item.type == 'web_search_call' and item.status == 'completed':
                for source in getattr(item.action, 'sources', None) or ():
                    url = learn.article_url(getattr(source, 'url', '') or '')
                    if url:
                        sources[url] = url.rsplit('/', 1)[-1].replace('-', ' ')
            elif item.type == 'message':
                for part in item.content:
                    for mark in getattr(part, 'annotations', ()):
                        if mark.type == 'url_citation':
                            titles[learn.article_url(mark.url)] = mark.title
        order = sorted(sources, key=lambda url: url not in titles)
        return self.register((url, titles.get(url) or sources[url]) for url in order)

    def linked_publisher(self, url):
        for vendor in self.link_publishers:
            if vendors.is_source(vendors.PREFIXES[vendor] + '1:P1', url):
                return vendor
        return None

    def find_passages(self, source, terms):
        """Look up literal terms within one already opened publisher document, retaining its original IDs."""
        self.check()
        document = self.documents.get(source)
        if source not in self.opened or not document or not document.rows:
            return dict(notice='Open this source with read_doc first.')
        phrases = list(dict.fromkeys(term.strip().casefold() for term in terms if term.strip()))
        matches = [[] for _ in phrases]
        for index, (header, quote) in enumerate(document.rows):
            body = quote.casefold()
            for phrase, hits in zip(phrases, matches):
                if phrase in body:
                    hits.append(index)
        def priority(index):
            quote = document.rows[index][1].casefold()
            specificity = sum(1 for phrase in phrases if phrase in quote)
            return -specificity, len(quote), index

        order = interleave(sorted(group, key=priority) for group in matches)
        if not order:
            return dict(notice='No literal match in the open guide. Try a different term or use read_doc for headings.')
        unseen = [index for index in order if f'{source}:P{index + 1}' not in self.evidence]
        hits = list(dict.fromkeys([*list(order)[:len(phrases)], *unseen, *order]))[:12]
        neighbors = [index + step for index in hits if not document.rows[index][1].startswith('|')
                     for step in (-1, 1) if 0 <= index + step < len(document.rows)
                     and document.rows[index + step][0] == document.rows[index][0]]
        selected = {}
        space = WINDOW_CHARS // 2
        for index in dict.fromkeys([*hits, *neighbors]):
            header, quote = document.rows[index]
            cost = len(header) + len(quote) + 40
            if selected and cost > space:
                continue
            ref = f'{source}:P{index + 1}'
            selected[ref] = dict(header=header, quote=quote)
            self.evidence[ref] = dict(title=document.title, url=document.url, **selected[ref])
            space -= cost
        return dict(source=source, title=document.title, passages=selected, matching_rows=len(order),
                unseen_matches=sum(f'{source}:P{index + 1}' not in self.evidence for index in unseen))

    async def read(self, source, focus='', offset=0):
        self.check()
        document = self.documents.get(source)
        if not document or offset < 0:
            return dict(notice='Choose a source ID from this turn and a nonnegative offset.')
        async with document.lock:
            self.check()
            if not document.rows:
                if len(self.opened) >= self.document_limit:
                    return dict(notice='Document limit reached. Revisit an open source or state the gap.')
                self.opened.add(source)
                vendor = vendors.vendor_of(source)
                if vendor == 'azure' and vendors.EDITOR_GUIDE.fullmatch(document.url):
                    learn._attempt('markdown_fetch')
                    html, _ = await vendors.bounded(self.client, 'GET', document.url)
                    text = vendors.markdown(html)
                elif vendor == 'azure':
                    text, _ = await learn.fetch_markdown(self.session, document.url, self.client)
                else:
                    learn._attempt('markdown_fetch')
                    text = await vendors.fetch(self.client, vendor, document.url)
                self.check()
                if not text or len(text) > MAX_DOCUMENT_CHARS:
                    return dict(notice='No readable document. Try another source.')
                document.rows = list(passages(text, linked=document.links if self.focused else None, base=document.url, vendor=vendor))
                if self.focused and self.link_publishers:
                    for _, quote in document.rows:
                        if len(document.links) >= 500:
                            break
                        for label, href in VENDOR_LINK.findall(quote):
                            url = href.partition('#')[0]
                            if url.startswith('https://') and url != document.url and self.linked_publisher(url):
                                document.links.setdefault(url, label)
        packet = document.window(source, focus, offset, self.context, multiple=self.focused)
        if self.focused and document.links:
            opened = {self.documents[key].url for key in self.opened}
            related = {}
            for url, label in document.related(focus, self.context, opened):
                owner = self.linked_publisher(url) or vendors.vendor_of(source)
                related.update(self.register([(url, label)], owner)['matches'])
            if related:
                packet['related'] = related
        for ref, passage in packet['passages'].items():
            self.evidence[ref] = dict(title=document.title, url=document.url, **passage)
        return packet
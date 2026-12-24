"""One-turn public article references for Enterprise questions."""

import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urlsplit

import aiohttp

from .runtime import SourceError, public_question


LINK = re.compile(r'https?://[^\s<>"`]+', re.I)
HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')


def split_articles(question):
    links = []

    def replace(match):
        raw = match[0].rstrip('.,;:!)]}')
        try:
            url = urlsplit(raw)
        except ValueError:
            raise SourceError() from None
        host = url.netloc.lower()
        if (url.scheme != 'https' or not HOST.fullmatch(host) or len(host) > 253 or len(raw) > 1024
                or host.endswith(('.internal', '.localhost', '.local', '.localdomain', '.lan', '.home.arpa', '.invalid', '.test'))
                or not re.fullmatch(r'[A-Za-z0-9/._~-]*', url.path)
                or not re.fullmatch(r'[A-Za-z0-9._~-]*', url.fragment)
                or (url.query and not (host == 'learn.microsoft.com' and re.fullmatch(
                    r'(?:view|tabs)=[\w.-]+(?:&(?:view|tabs)=[\w.-]+)*', url.query)))):
            raise SourceError()
        public_question(raw.split('://', 1)[1])
        target = url._replace(netloc=host, fragment='').geturl()
        if target not in links:
            links.append(target)
        if len(links) > 3:
            raise SourceError()
        return ' ' + match[0][len(raw):]

    text = LINK.sub(replace, question).strip()
    if links and not re.search(r'\w', text):
        raise SourceError()
    return text, tuple(links)


def public_socket(address):
    family, kind, protocol, _, endpoint = address
    ip = ipaddress.ip_address(endpoint[0])
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or str(ip) == '168.63.129.16'
            or getattr(ip, 'ipv4_mapped', None) or getattr(ip, 'sixtofour', None) or getattr(ip, 'teredo', None)):
        raise OSError('Public addresses only')
    return socket.socket(family, kind, protocol)


class ArticleText(HTMLParser):
    skip = {'script', 'style', 'noscript', 'nav', 'footer', 'form', 'aside', 'template', 'svg'}
    blocks = {'title', 'h1', 'h2', 'h3', 'h4', 'li', 'p', 'tr', 'pre', 'blockquote'}

    def __init__(self):
        super().__init__()
        self.hidden = []
        self.parts = []
        self.lines = []

    def handle_starttag(self, tag, attrs):
        if tag in self.skip:
            self.hidden.append(tag)
        if not self.hidden and tag in self.blocks:
            self.flush()

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()
        elif not self.hidden and tag in self.blocks:
            self.flush()

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def flush(self):
        line = ' '.join(' '.join(self.parts).split())
        self.parts.clear()
        if line:
            self.lines.append(line)


async def read_article(url, question):
    connector = aiohttp.TCPConnector(socket_factory=public_socket, family=socket.AF_INET)
    async with aiohttp.ClientSession(connector=connector, trust_env=False, auto_decompress=False,
                                     headers={'Accept-Encoding': 'identity'}, timeout=aiohttp.ClientTimeout(total=15)) as client:
        async with client.get(url, allow_redirects=False) as response:
            if (response.status != 200 or response.content_type not in ('text/html', 'text/plain')
                    or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'):
                raise SourceError()
            data = bytearray()
            async for chunk in response.content.iter_chunked(32768):
                if len(data) + len(chunk) > 1_500_000:
                    raise SourceError()
                data.extend(chunk)
    parser = ArticleText()
    parser.feed(data.decode('utf-8', errors='replace'))
    parser.close()
    parser.flush()
    terms = set(re.findall(r'[a-z0-9]{4,}', question.lower()))
    lines = parser.lines
    scores = [sum(len(term) for term in terms if term in line.lower()) for line in lines]
    indices = sorted(range(len(lines)), key=lambda index: -max(scores[max(0, index-3):index+1]))
    selected = set()
    remaining = 12000
    for index in indices:
        size = len(lines[index]) + 1
        if size <= remaining:
            selected.add(index)
            remaining -= size
    text = '\n'.join(lines[index] for index in sorted(selected))
    if len(text) < 80:
        raise SourceError()
    return text
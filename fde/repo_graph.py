"""Local Graphify extraction for one approved GitHub snapshot."""

import base64
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote
import zlib

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from . import indexing


CODE = {'.'+suffix for suffix in ('py js ts jsx tsx mjs cjs cs java kt kts go rs rb php c h cpp hpp swift scala '
                                  'lua dart vue svelte tf hcl yaml yml sh bash ps1 csproj').split()}
RELATIONS = ('calls', 'inherits', 'imports', 'imports_from')


def diagram_pages(data):
    def label(value):
        return ' '.join(html.unescape(re.sub(r'<[^>]{1,1024}>', ' ', value or '')).split())[:500]

    remaining = 4 * 1024 * 1024
    if len(data) > remaining:
        raise indexing.IngestionError('diagram_too_large')
    result = []
    try:
        root = ElementTree.fromstring(data, forbid_dtd=True)
        pages = [root] if root.tag == 'mxGraphModel' else root.findall('diagram')
        for number, page in enumerate(pages, 1):
            model = page if page.tag == 'mxGraphModel' else page.find('mxGraphModel')
            if model is None:
                payload = (page.text or '').strip()
                if not payload.startswith('<'):
                    decoder = zlib.decompressobj(-15)
                    raw = decoder.decompress(base64.b64decode(payload, validate=True), remaining+1)
                    if not decoder.eof or len(raw) > remaining or decoder.unused_data:
                        raise ValueError
                    remaining -= len(raw)
                    payload = unquote(raw.decode('utf-8'), errors='strict')
                model = ElementTree.fromstring(payload, forbid_dtd=True)
            nodes, edges = {}, []
            for item in model.findall('./root/*'):
                cell = item if item.tag == 'mxCell' else item.find('mxCell')
                if cell is None:
                    continue
                text = label(item.get('label') or cell.get('value'))
                if cell.get('edge') == '1':
                    edges.append((cell.get('source'), cell.get('target'), text))
                elif text and item.get('id'):
                    nodes[item.get('id')] = text
            lines = list(nodes.values())
            for source, target, text in edges:
                if source in nodes and target in nodes:
                    lines.append(f'{nodes[source]} -> {nodes[target]}' + (f': {text}' if text else ''))
                elif text:
                    lines.append(text)
                if len(lines) > 10000:
                    raise ValueError
            if lines:
                text = '\n'.join(lines)
                remaining -= len(text.encode())
                if remaining < 0:
                    raise ValueError
                result.append(dict(page=number, name=label(page.get('name')), text=text))
        if not result:
            raise ValueError
    except (ValueError, ElementTree.ParseError, DefusedXmlException, zlib.error, LookupError):
        raise indexing.IngestionError('invalid_diagram') from None
    return result


def extract(sources):
    with TemporaryDirectory(prefix='fde-graph-') as directory:
        root = Path(directory) / 'snapshot'
        root.mkdir()
        for name, text in sources.items():
            path = PurePosixPath(name)
            if (path.is_absolute() or str(path) != name or '\\' in name or any(part.startswith('.') for part in path.parts)
                    or path.suffix.lower() not in CODE):
                raise ValueError('invalid_graph_path')
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open('x', encoding='utf-8') as stream:
                stream.write(text)
        environment = dict(HOME=directory, TMPDIR=directory, PATH=os.defpath, GRAPHIFY_BACKEND='none',
                           GRAPHIFY_QUERY_LOG_DISABLE='1', PYTHONNOUSERSITE='1', PYTHONSAFEPATH='1',
                           PYTHONPATH=os.pathsep.join(item for item in sys.path if os.path.isabs(item)))
        subprocess.run([sys.executable, '-P', '-m', 'graphify', 'extract', '.', '--code-only'], cwd=root,
                       env=environment, check=True, timeout=60, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        output = root / 'graphify-out' / 'graph.json'
        if output.stat().st_size > 16 * 1024 * 1024:
            raise ValueError('graph_capacity')
        return json.loads(output.read_bytes())


def build(scope, entries, files):
    sources, passages = {}, {}
    for entry, evidence in zip(entries, files, strict=True):
        name = entry['path']
        if PurePosixPath(name).suffix.lower() not in CODE:
            continue
        sources[name] = evidence['text']
        for record in indexing.documents(scope, entry, evidence):
            first, last = map(int, re.search(r' L(\d+)-L(\d+) ', record['location']).groups())
            for line in range(first, last + 1):
                passages.setdefault((name, f'L{line}'), record['id'])
    if not sources:
        return None
    graph = extract(sources)
    if graph['graph']['schema_version'] != 1:
        raise ValueError('unknown_graph_schema')

    def passage(item):
        return passages.get((item.get('source_file'), item.get('source_location')))

    nodes = {node['id']: passage(node) for node in graph['nodes']}
    links = set()
    for edge in graph['links']:
        relation, confidence = edge.get('relation'), edge.get('confidence')
        if relation not in RELATIONS or confidence not in ('EXTRACTED', 'INFERRED'):
            continue
        target = nodes.get(edge['target'])
        for source in (passage(edge), nodes.get(edge['source'])):
            if source and target and source != target:
                links.add((confidence, RELATIONS.index(relation), source, target))
    return dict(commit=files[0]['commit'], version=graph['graph']['graphify_version'], links=sorted(links))


def expand(graph, hits, records):
    if not graph or not hits:
        return hits[:5], set()
    seeds = list(dict.fromkeys(hits[:3]))
    related = []
    for confidence, rank, source, target in graph['links']:
        if source not in records or target not in records:
            raise indexing.IngestionError('unverified_reference')
        if (source in seeds) != (target in seeds):
            seed, neighbor = (source, target) if source in seeds else (target, source)
            related.append((confidence, rank, seeds.index(seed), neighbor))
    extra = list(dict.fromkeys(item[-1] for item in sorted(related)))[:2]
    return list(dict.fromkeys([*seeds, *extra, *hits]))[:5], set(extra)
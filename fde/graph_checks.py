"""Read-only checks for published graphs, independent of ordinary GA knowledge retrieval."""

import hashlib
import io
import math
import re
from time import time
from typing import Annotated, Literal
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .indexing import identifier
from .ingestion import MAX_FOLDER_BYTES, IngestionError, eligible_state


PREVIEW_VERSION = '2026-11-01-preview'
Digest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
ReleaseId = Annotated[str, Field(pattern=r'^[a-zA-Z0-9_:.-]{8,150}$')]


class DefinitionPin(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{1,126}[a-z0-9]$')
    etag: str = Field(min_length=2, max_length=160, pattern=r'^[a-zA-Z0-9_/".:-]+$')


class ApprovedText(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    binding: Digest
    manifest: Digest
    expires_at: int = Field(gt=0)
    synthetic: Literal[True]
    uniform_unlabelled_text: Literal[True]


class TextHandoff(ApprovedText):
    approval: ReleaseId
    operator: UUID


def approved_handoffs(raw):
    entries = TypeAdapter(list[TextHandoff]).validate_json(raw)
    registry = {entry.binding:entry for entry in entries}
    if len(registry) != len(entries) or any(not entry.operator.int for entry in entries):
        raise ValueError('Expected one named operator per approved graph handoff.')
    return registry


class GraphRelease(ApprovedText):
    generation: ReleaseId
    build_plan: ReleaseId
    preview_and_cost_approved: Literal[True]
    readers_verified: Literal[True]
    soft_delete_without_versioning: Literal[True]
    blob_source: DefinitionPin
    sync_end: str = Field(min_length=10, max_length=48)
    base: DefinitionPin

    @property
    def pin(self):
        return identifier(self.model_dump())


class EntityRelease(GraphRelease):
    mode: Literal['entity']
    graph: DefinitionPin


class TopicRelease(GraphRelease):
    mode: Literal['topic']
    retrieval_plan: ReleaseId
    source: DefinitionPin
    content: DefinitionPin
    topics: DefinitionPin

    @model_validator(mode='after')
    def check_separation(self):
        if (self.content.name == self.topics.name or self.source.name == self.blob_source.name
                or self.retrieval_plan == self.build_plan):
            raise ValueError('A topic generation needs a separate index, source and retrieval approval.')
        return self


def approved_graphs(raw):
    entries = TypeAdapter(list[EntityRelease | TopicRelease]).validate_json(raw)
    registry = {(entry.binding, entry.mode): entry for entry in entries}
    if len(registry) != len(entries):
        raise ValueError('Expected at most one approved generation per mode and source revision.')
    targets = {}
    for entry in entries:
        for name, value in vars(entry).items():
            if isinstance(value, DefinitionPin):
                kind = 'index' if name in ('graph', 'topics', 'content') else 'base' if name == 'base' else 'source'
                if targets.setdefault((kind, value.name), entry.binding) != entry.binding:
                    raise ValueError('Graph resources cannot span distinct FDE scopes.')
    return registry


def graph_binding(scope, row):
    return identifier(scope.name, row['revision'], row['approved_scope'], row['analysis']['digest'],
                      [item['digest'] for item in row['files']])


def text_manifest(records):
    chunks = sorted((item['id'], hashlib.sha256(item['content'].encode()).hexdigest())
                    for item in records if not item['generated'])
    if not chunks or len({key for key, _ in chunks}) != len(chunks):
        raise IngestionError('invalid_graph_manifest')
    return identifier(chunks)


def graph_container(binding):
    return 'fde-graph-'+binding[:40]


def text_archive(records):
    output = io.BytesIO()
    total = 0
    with ZipFile(output, 'w') as bundle:
        for record in sorted(records, key=lambda item: item['id']):
            if record['generated']:
                continue
            text = record['content'].encode()
            total += len(text)
            if total > MAX_FOLDER_BYTES or not re.fullmatch('[a-f0-9]{64}', record['id']):
                raise IngestionError('invalid_graph_manifest')
            entry = ZipInfo(record['id']+'.txt')
            entry.create_system = 3
            entry.external_attr = 0o100600 << 16
            bundle.writestr(entry, text, compress_type=ZIP_DEFLATED)
    if not total:
        raise IngestionError('invalid_graph_manifest')
    return output.getvalue()


def available_graphs(registry, scope, row):
    if (not registry or row['provider'] != 'folder' or row.get('binding') or row['status'] != 'Ready'
            or row['id'] != scope.source or row['index'] != scope.name or row['version'] != scope.version):
        return {}
    binding = graph_binding(scope, row)
    return {mode: release for (key, mode), release in registry.items() if key == binding and release.expires_at > time()
            and release.base.name != scope.name and release.blob_source.name != scope.name}


def vector_settings(index, name):
    fields = {item['name']: item for item in index.get('fields', [])}
    vector = fields.get(name, {})
    search = index.get('vectorSearch') or {}
    profiles = {item['name']: item for item in search.get('profiles', [])}
    algorithms = {item['name']: item for item in search.get('algorithms', [])}
    profile = profiles.get(vector.get('vectorSearchProfile'), {})
    algorithm = algorithms.get(profile.get('algorithm'), {})
    metric = (algorithm.get('hnswParameters') or {}).get('metric', 'cosine')
    if (not vector.get('searchable') or vector.get('stored') is False or not vector.get('dimensions')
            or algorithm.get('kind') != 'hnsw' or metric not in ('cosine', 'dotProduct')
            or not vector.get('type') or name != 'object_vector' and vector.get('retrievable') is not True):
        return None
    return vector['type'], vector['dimensions'], metric


def graph_review(scope, row, index, *, storage=None, topics=None, scan_required=True):
    if (not row['files'] or row['status'] != 'Ready' or row['index'] != scope.name or index.get('name') != scope.name
            or row['version'] != scope.version or row['id'] != scope.source
            or any(not eligible_state(entry, scope.version, scan_required=scan_required) for entry in row['files'])):
        raise IngestionError('unverified_graph_scope')
    baseline = ['Collection-specific preview and cost approval required.']
    if row.get('binding') or index.get('permissionFilterOption') == 'enabled' or any(
            field.get('permissionFilter') for field in index.get('fields', [])):
        baseline.append('Item permissions cannot be inherited by the graph.')
    entity = [*baseline, 'A separate graph-enabled knowledge base and verified reader access are required.']
    if not storage or storage.get('softDelete') is not True or storage.get('versioning') is not False:
        entity.append('Verify native Blob soft delete and disabled versioning before indexing.')
    if not storage or storage.get('textScope') != scope.name or storage.get('unlabelled') is not True:
        entity.append('An approved text-only Blob collection with one audience is required.')
    topic = [*baseline, 'A verified generation and separate retrieval approval are required.']
    vector = vector_settings(index, 'vector')
    if not vector:
        topic.append('The content index needs a stored, retrievable HNSW vector field.')
    if (not topics or not topics.get('name') or topics['name'] == scope.name
            or topics.get('permissionFilterOption') == 'enabled' or any(field.get('permissionFilter') for field in topics.get('fields', []))
            or not any(field['name'] == 'subject_id' and field['type'] == 'Edm.String' for field in topics.get('fields', []))
            or not vector or vector_settings(topics, 'object_vector') != vector):
        topic.append('A separate compatible topic index on this Search service is required.')
    return dict(source=row['id'], revision=row['revision'], binding=graph_binding(scope, row),
                record_scope=identifier(scope.name, scope.acl, scope.version), preview=PREVIEW_VERSION,
                entity=entity, topic=topic, enabled=False)


def verified_records(review, records, binding):
    if review['binding'] != binding:
        raise IngestionError('stale_graph')
    allowed = {record['id']: record for record in records}
    if (not records or len(allowed) != len(records) or any(record['source'] != review['source'] or
            identifier(record['scope'], record['acl'], record['version']) != review['record_scope'] for record in records)):
        raise IngestionError('mixed_graph_scope')
    return allowed


def cited_path(allowed, path):
    if not 1 <= len(path) <= 3:
        raise IngestionError('unverified_graph_path')
    hops = []
    for edge in path:
        labels = (edge['from'], edge['to'], edge['predicate'])
        if (not 1 <= len(edge['chunks']) <= 5 or not set(edge['chunks']) <= allowed.keys()
                or any(not isinstance(label, str) or not label.strip() or len(label) > 180 or not label.isprintable() for label in labels)
                or edge['from'] == edge['to'] or hops and hops[-1]['to'] != edge['from']):
            raise IngestionError('unverified_graph_path')
        citations = []
        for key in dict.fromkeys(edge['chunks']):
            record = allowed[key]
            if record['generated'] or not all(re.search(r'(?<!\w)'+re.escape(label)+r'(?!\w)', record['content'], re.I)
                                              for label in labels[:2]):
                raise IngestionError('unverified_graph_path')
            citations.append(dict(chunk=key, position=record['position'], location=record['location']))
        hops.append({'from': edge['from'], 'to': edge['to'], 'predicate': edge['predicate'], 'citations': citations})
    return hops


def topic_comparison(allowed, baseline, diverse):
    def metrics(result):
        cost = result.get('cost_usd')
        if (result.get('warnings') or not result['chunks'] or not set(result['chunks']) <= allowed.keys()
                or any(allowed[key]['generated'] for key in result['chunks'])
                or not math.isfinite(result['elapsed_ms']) or result['elapsed_ms'] < 0
                or cost is not None and (not math.isfinite(cost) or cost < 0)):
            raise IngestionError('unverified_topic_result')
        return dict(documents=len({allowed[key]['position'] for key in result['chunks']}),
                    citations=len(set(result['chunks'])), elapsed_ms=result['elapsed_ms'], cost_usd=cost)

    if not baseline['question_id'] or baseline['question_id'] != diverse['question_id']:
        raise IngestionError('incomplete_graph_comparison')
    return dict(standard=metrics(baseline), diverse=metrics(diverse))


def compare_evidence(review, records, *, binding, path, baseline, diverse):
    allowed = verified_records(review, records, binding)
    hops = cited_path(allowed, path)
    if len(hops) < 2:
        raise IngestionError('incomplete_graph_comparison')
    return dict(hops=hops, **topic_comparison(allowed, baseline, diverse))
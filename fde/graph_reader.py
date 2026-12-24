"""Query already published Foundry IQ graphs. Never provision or update preview resources."""

import re
from time import monotonic, time

from .graph_checks import PREVIEW_VERSION, available_graphs, graph_container, text_manifest, vector_settings
from .ingestion import IngestionError


class GraphReader:
    def __init__(self, index, storage_id, releases):
        match = re.fullmatch(r'/subscriptions/[a-f0-9-]{36}/resourceGroups/[\w.()-]+/providers/'
                             r'Microsoft\.Storage/storageAccounts/([a-z0-9]{3,24})', storage_id, re.I)
        if not match or not index.reader or not index.configuration:
            raise ValueError('A graph reader requires the enterprise storage account and split Search identities.')
        self.index = index
        self.storage_id = storage_id
        self.account = match[1].lower()
        self.releases = releases

    def resolve(self, scope, row, mode, pin):
        release = available_graphs(self.releases, scope, row).get(mode)
        if not release or release.pin != pin or (self.index.installation and self.index.installation != scope.installation):
            raise IngestionError('stale_graph')
        return release

    async def read(self, kind, target):
        record = await self.index.request(self.index.configuration, 'GET', f"/{kind}('{target.name}')", version=PREVIEW_VERSION)
        if not record or record.get('name') != target.name or record.get('@odata.etag') != target.etag:
            raise IngestionError('graph_definition_changed')
        return record

    def current(self, release):
        if release.expires_at <= time() or self.releases.get((release.binding, release.mode)) != release:
            raise IngestionError('stale_graph')

    def check_model(self, model, deployment):
        params = model.get('azureOpenAIParameters') or {}
        if (model.get('kind') != 'azureOpenAI' or params.get('resourceUri', '').rstrip('/') != self.index.resource
                or params.get('deploymentId') != deployment or params.get('modelName', deployment) != deployment
                or params.get('apiKey') or params.get('authIdentity')):
            raise IngestionError('graph_model_changed')

    async def check(self, release):
        self.current(release)
        entity = release.mode == 'entity'
        source = release.blob_source if entity else release.source
        base = await self.read('knowledgebases', release.base)
        if ([item['name'] for item in base['knowledgeSources']] != [source.name]
                or base.get('outputMode') != 'extractiveData' or base.get('answerInstructions')
                or base['retrievalReasoningEffort']['kind'] != ('low' if entity else 'minimal')):
            raise IngestionError('graph_definition_changed')
        if entity:
            model, = base['models']
            self.check_model(model, self.index.planner)
            if 'graph_search' not in base.get('retrievalInstructions', ''):
                raise IngestionError('graph_definition_changed')
        blob = await self.read('knowledgesources', release.blob_source)
        config = blob['azureBlobParameters']
        container = graph_container(release.binding)
        if (blob.get('kind') != 'azureBlob' or config.get('containerName') != container
                or config.get('connectionString', '').lower() != 'resourceid='+self.storage_id.lower() or config.get('query')
                or config.get('ingestionPermissionOptions') or config.get('ingestionParameters', {}).get('ingestionPermissionOptions')):
            raise IngestionError('invalid_graph_corpus')
        status = await self.index.request(self.index.configuration, 'GET',
            f"/knowledgesources('{release.blob_source.name}')/status", version=PREVIEW_VERSION)
        last = (status or {}).get('lastSynchronizationState') or {}
        if (last.get('endTime') != release.sync_end or last.get('itemsUpdatesFailed') != 0
                or status.get('currentSynchronizationState') or last.get('errors') or last.get('warnings')):
            raise IngestionError('graph_sync_incomplete')
        resources = config['createdResources']
        if entity:
            if resources.get('graphIndex') != release.graph.name or not config.get('graphExtraction', {}).get('ontology'):
                raise IngestionError('graph_definition_changed')
            await self.read('indexes', release.graph)
        else:
            await self.check_topic(release, resources['index'])
        self.current(release)
        return f'https://{self.account}.blob.core.windows.net/{container}/'

    async def check_topic(self, release, managed_index):
        source = await self.read('knowledgesources', release.source)
        params = source['searchIndexParameters']
        if (managed_index != release.content.name or source['kind'] != 'searchIndex'
                or params.get('searchIndexName') != managed_index or params.get('baseFilter')
                or [field['name'] for field in params['searchFields']] != ['snippet_vector']
                or not {'uid', 'snippet', 'blob_url'} <= {field['name'] for field in params['sourceDataFields']}):
            raise IngestionError('invalid_topic_source')
        content = await self.read('indexes', release.content)
        topics = await self.read('indexes', release.topics)
        for index in (content, topics):
            if index.get('permissionFilterOption') == 'enabled' or any(field.get('permissionFilter') for field in index['fields']):
                raise IngestionError('unsupported_graph_access')
        vector = vector_settings(content, 'snippet_vector')
        field, = [field for field in content['fields'] if field['name'] == 'snippet_vector']
        search = content['vectorSearch']
        links = [item['indexName'] for item in search.get('topicGraphProfiles', []) if item['name'] == field.get('topicGraphProfile')]
        if (links != [release.topics.name] or not vector or vector[:2] != ('Collection(Edm.Single)', self.index.dimensions)
                or vector_settings(topics, 'object_vector') != vector
                or not any(item['name'] == 'subject_id' and item['type'] == 'Edm.String' for item in topics['fields'])):
            raise IngestionError('invalid_topic_link')
        profiles = [item for item in search['profiles'] if item['name'] == field['vectorSearchProfile']]
        if len(profiles) != 1 or not profiles[0].get('vectorizer'):
            raise IngestionError('invalid_topic_vectorizer')
        vectorizers = [item for item in search.get('vectorizers', []) if item['name'] == profiles[0]['vectorizer']]
        if len(vectorizers) != 1:
            raise IngestionError('invalid_topic_vectorizer')
        self.check_model(vectorizers[0], self.index.embedding)

    async def retrieve(self, release, records, question, *, authorize, standard=False):
        if text_manifest(records) != release.manifest:
            raise IngestionError('stale_graph')
        prefix = await self.check(release)
        entity = release.mode == 'entity'
        source = release.blob_source if entity else release.source
        params = dict(knowledgeSourceName=source.name, includeReferences=True, includeReferenceSourceData=True, failOnError=True)
        body = dict(includeActivity=True, outputMode='extractiveData', knowledgeSourceParams=[params], maxRuntimeInSeconds=25)
        if entity:
            if standard:
                raise IngestionError('invalid_graph_mode')
            params.update(kind='azureBlob', graphParameters=dict(includeQuery=False, provenance=dict(kind='hydrate',
                          hydrateDocuments=dict(select='uid,snippet,snippet_parent_id,blob_url', top=5))))
            body['messages'] = [dict(role='user', content=[dict(type='text', text=question)])]
        else:
            params.update(kind='searchIndex', topicGraph=dict(kind='none') if standard else
                          dict(kind='diverse', diversityFactor=0.1, minDiversityPoolSize=1000))
            body.update(intents=[dict(type='semantic', search=question)], retrievalReasoningEffort=dict(kind='minimal'),
                        maxOutputDocuments=5)
        async def confirm_release():
            await authorize()
            self.current(release)

        started = monotonic()
        result = await self.index.request(self.index.reader, 'POST', f"/knowledgebases('{release.base.name}')/retrieve",
                                          body=body, version=PREVIEW_VERSION, authorize=confirm_release)
        elapsed = round((monotonic()-started)*1000)
        hits = self.references(result, release, source.name, prefix, records)
        self.current(release)
        return dict(chunks=hits, elapsed_ms=elapsed, cost_usd=None)

    @staticmethod
    def references(result, release, source, prefix, records):
        entity = release.mode == 'entity'
        expected = 'graphSearch' if entity else 'searchIndex'
        steps = set()
        if (result.get('metadata') or {}).get('responseSensitivityLabelInfo') or result.get('warnings'):
            raise IngestionError('unverified_graph_activity')
        for event in result.get('activity', []):
            if (event.get('knowledgeSourceName', source) != source or event.get('warning') or event.get('error')
                    or event.get('type') not in (expected, 'agenticReasoning', 'modelQueryPlanning')):
                raise IngestionError('unverified_graph_activity')
            if event['type'] == expected and event.get('knowledgeSourceName') == source:
                steps.add(event['id'])
        if not steps:
            raise IngestionError('unverified_graph_activity')
        allowed = {prefix+item['id']+'.txt':item for item in records if not item['generated']}
        graph_steps, passages = set(), []
        for ref in result.get('references', []):
            step = ref.get('activitySource')
            if step not in steps or ref.get('sensitivityLabelInfo') or ref.get('searchSensitivityLabelInfo'):
                raise IngestionError('unverified_graph_reference')
            if entity and 'graphIndexName' in ref:
                if ref['graphIndexName'] != release.graph.name:
                    raise IngestionError('unverified_graph_reference')
                graph_steps.add(step)
                continue
            data = ref.get('sourceData') or {}
            item = allowed.get(data.get('blob_url'))
            if (not item or not data.get('uid') or ref.get('docKey', data['uid']) != data['uid']
                    or not data.get('snippet', '').strip() or data['snippet'] not in item['content']
                    or entity and not data.get('snippet_parent_id') or not entity and ref.get('type') != 'searchIndex'):
                raise IngestionError('unverified_graph_reference')
            passages.append((step, item['id']))
        if not passages or entity and (graph_steps != steps or {step for step, _ in passages} != steps):
            raise IngestionError('unverified_graph_reference')
        return list(dict.fromkeys(key for _, key in passages))[:5]
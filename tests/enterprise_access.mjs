import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import test from 'node:test';

const packages = createRequire(new URL('../.fde/browser-test/package.json', import.meta.url));
const { chromium } = packages('playwright-core');
const origin = 'https://workspace.example';
const config = { enabled: true, client: randomUUID(), tenant: randomUUID(), scope: `api://${randomUUID()}/access_as_user` };
const html = readFileSync(new URL('../fde/enterprise.html', import.meta.url), 'utf8').replaceAll('FDE_BROWSER_MODE', 'azure');
const script = readFileSync(new URL('../node_modules/@azure/msal-browser/lib/msal-browser.min.js', import.meta.url));

async function workspace(context) {
    const browser = await chromium.launch({ channel: 'msedge', headless: true, args: ['--disable-background-networking'] });
    context.after(() => browser.close());
    const profile = await browser.newContext({ serviceWorkers: 'block' });
    profile.setDefaultTimeout(6000);
    await profile.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.origin === origin) {
            if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (url.pathname === '/auth/config') return route.fulfill({ json: config });
            if (url.pathname === '/msal-browser.js') return route.fulfill({ contentType: 'text/javascript', body: script });
            if (url.pathname === '/solo-markdown.js') return route.fulfill({ contentType: 'text/javascript', body: readFileSync(new URL('../node_modules/marked/lib/marked.esm.js', import.meta.url)) });
            if (url.pathname === '/fde-topology.js') return route.fulfill({ contentType: 'text/javascript', body: readFileSync(new URL('../research/topology.js', import.meta.url)) });
            if (url.pathname === '/fde-layout.js') return route.fulfill({ contentType: 'text/javascript', body: readFileSync(new URL('../node_modules/elkjs/lib/elk.bundled.js', import.meta.url)) });
            if (url.pathname === '/fde-azure2/aks.svg') return route.fulfill({ contentType: 'image/svg+xml', body: JSON.parse(readFileSync(new URL('../research/azure2.json', import.meta.url)))['compute/Kubernetes_Services'] });
            if (url.pathname === '/icons.svg') return route.fulfill({ contentType: 'image/svg+xml', body: '<svg/>' });
        }
        if (url.origin === 'https://login.microsoftonline.com' && url.pathname.endsWith('/authorize')) {
            return route.fulfill({ contentType: 'text/html', body: '<title>Account selection</title>' });
        }
        return route.abort();
    });
    const page = await profile.newPage();
    await page.goto(origin);
    return page;
}

test('personal GitHub import needs no publisher and never sends GitHub credentials to FDE', async context => {
    const page = await workspace(context);
    const get = id => page.locator('#' + id);
    const issues = [];
    page.on('pageerror', error => issues.push(error.message));
    await page.evaluate(() => {
        const client = msal.PublicClientApplication.prototype;
        client.loginPopup = async () => ({ account: { name: 'Synthetic user' } });
        client.acquireTokenSilent = async () => ({ accessToken: 'synthetic' });
    });
    const commit = 'a'.repeat(40), tree = 'b'.repeat(40);
    const body = 'def save(): return 42\npassword=fixture\n';
    const blob = createHash('sha1').update(`blob ${body.length}\0${body}`).digest('hex');
    const sources = [];
    const sent = [];
    let paused = true;
    let interrupted = true;
    let downloads = 0;
    let authenticated = false;
    await page.route('https://raw.githubusercontent.com/**', route => {
        downloads++;
        if (authenticated || route.request().headers().authorization || !route.request().url().endsWith('/'+commit+'/src/app.py')) issues.push('Unexpected public raw file request');
        return route.fulfill({ headers: { 'access-control-allow-origin': origin }, body });
    });
    await page.route('https://api.github.com/**', route => {
        const request = route.request();
        const url = new URL(request.url());
        if (request.method() === 'OPTIONS') return route.fulfill({ headers: { 'access-control-allow-origin': origin,
            'access-control-allow-headers': 'authorization, accept', 'access-control-allow-methods': 'GET' } });
        if (request.headers().authorization !== (authenticated ? 'Bearer github_pat_mock' : undefined)) issues.push('Wrong GitHub authorization');
        const headers = { 'access-control-allow-origin': origin };
        if (url.pathname.endsWith('/demo')) return route.fulfill({ headers, json: { default_branch: 'trunk' } });
        if (url.pathname.endsWith('/branches/trunk')) return route.fulfill({ headers, json: { name: 'trunk', commit: { sha: commit, commit: { tree: { sha: tree } } } } });
        if (url.pathname.endsWith('/trees/' + tree)) return route.fulfill({ headers, json: { truncated: false, sha: tree,
            tree: ['src/app.py', 'src/secret.py', '.env', 'README.md', 'app.exe', 'build/app.py'].map(path => ({ type: 'blob', mode: '100644', path, size: body.length, sha: blob })) } });
        if (url.pathname.endsWith('/blobs/' + blob)) return route.fulfill({ headers, body });
        return route.abort();
    });
    await page.route('**/api/**', route => {
        const request = route.request();
        const path = new URL(request.url()).pathname;
        if (JSON.stringify([request.headers(), request.postData(), request.url()]).includes('github_pat_')) issues.push('GitHub credential reached FDE');
        if (path === '/api/session') return route.fulfill({ json: { offline: false, roles: ['FDE.Admin', 'FDE.User'], permissions: ['ask','add_personal','configure_connectors'] } });
        if (path === '/api/knowledge/policy') return route.fulfill({ json: { personal_sources: true } });
        if (path === '/api/knowledge/locations') return route.fulfill({ json: { trust: {}, locations: [] } });
        if (path === '/api/chat') return route.fulfill({ json: { topics: [], collections: [], libraries: [] } });
        if (path === '/api/knowledge') return route.fulfill({ json: { sources, approvals: [], requestable: {}, scan_required: false,
            intake: { online: true, ingestion: true, documents: true }, upload_limits: { files: 100, total: 33554432, per_file: 16777216 },
            repository_policy: { types: { Code: 'py', Documentation: 'md' }, names: [], sensitive: 'secret', generated: 'build/', restricted: 'password=', files: 500, total: 134217728 },
            providers: { folder: { title: 'Files', audiences: ['personal'] }, github: { title: 'GitHub', audiences: [] } } } });
        if (path.endsWith('/github/snapshots')) {
            if (paused) {
                paused = false;
                return route.fulfill({ status: 503, json: { detail: 'Upload paused.' } });
            }
            const data = request.postDataJSON();
            sent.push(data);
            sources.push({ id: randomUUID(), provider: 'github', revision: 1, audience: 'personal', name: 'demo', scope: 'folder-upload',
                locations: { 'folder-upload': 'Personal GitHub snapshot' }, folder: { version: 1, count: 1, size: body.length },
                files: data.files.map(item => ({ ...item, position: 0, state: 'Pending' })), actions: ['disconnect'], status: 'Awaiting upload' });
            return route.fulfill({ status: 201, json: sources.at(-1) });
        }
        if (path.endsWith('/files/0')) {
            if (interrupted) {
                interrupted = false;
                return route.fulfill({ status: 503, json: {} });
            }
            if (request.postData() !== 'def save(): return 42\n\n') issues.push('Unexpected upload');
            const source = sources.at(-1);
            source.files[0].state = 'Uploaded';
            source.status = 'Ready to process';
            source.revision++;
            return route.fulfill({ json: source });
        }
        if (path.endsWith('/publish')) {
            const source = sources.at(-1);
            const data = request.postDataJSON();
            if (!path.endsWith(`/${source.id}/publish`) || data.revision !== source.revision || !data.reviewed)
                issues.push('Incorrect publication request');
            source.revision++;
            if (source.status === 'Ready to process') {
                source.status = 'Processing failed';
                source.failed_position = 1;
                source.files.push({ path: 'figures/network.png', position: 1, size: 555, state: 'Uploaded', reason: 'analysis_throttled' });
                source.folder.count = 2;
            } else {
                source.status = 'Analyzing';
                delete source.failed_position;
                delete source.files[1].reason;
            }
            return route.fulfill({ json: source });
        }
        return route.fulfill({ json: [] });
    });
    await get('signin').click();
    await get('knowledge-tab').click();
    for (const width of [1440, 390]) {
        authenticated = width === 390;
        await page.setViewportSize({ width, height: 850 });
        await get('add-source').click();
        await page.locator('input[name=provider][value=github]').check();
        await get('repo-url').fill('https://github.com/example/demo');
        if (authenticated) {
            await get('repo-auth').check();
            await get('repo-key').fill('github_pat_mock');
        }
        await get('next').click();
        await get('repo-review').waitFor();
        assert.match(await get('repo-count').innerText(), /6 discovered \/ 2 of 2 supported/);
        assert.equal(await get('repo-skip-count').textContent(), '1 unsupported / 3 excluded');
        await get('repo-group-0').uncheck();
        assert.equal(await get('repo-file-0').isChecked(), false);
        await get('repo-all').check();
        await get('repo-file-1').uncheck();
        await get('repo-consent').check();
        assert.ok(await get('setup-fields').evaluate(panel => panel.scrollWidth <= panel.clientWidth + 1));
        await get('next').click();
        await get('repo-screening').waitFor();
        assert.match(await get('repo-omissions').innerText(), /src\/app.py: 1 line omitted/);
        assert.equal(await get('next').innerText(), 'Upload 1 file');
        assert.equal(await get('repo-key').inputValue(), '');
        assert.equal(sent.length, authenticated ? 1 : 0);
        await get('next').click();
        if (!authenticated) {
            await get('setup-message').filter({ hasText: 'Import paused' }).waitFor();
            assert.equal(await get('repo-screening').isVisible(), true);
            assert.equal(await get('repo-file-1').isChecked(), false);
            assert.equal(sent.length, 0);
            await get('next').click();
            await get('setup-message').filter({ hasText: 'remaining' }).waitFor();
            assert.equal(await get('next').innerText(), 'Resume upload');
            assert.equal(sent.length, 1);
            await get('copy-files').check();
            await get('next').click();
        }
        await get('next').filter({ hasText: 'Publish library' }).waitFor();
        assert.equal(await get('repo-key').inputValue(), '');
        assert.deepEqual(sent.at(-1).files.map(item => item.path), ['src/app.py']);
        assert.equal(sent.at(-1).commit, commit);
        assert.equal(sent.at(-1).files[0].original_blob, blob);
        assert.notEqual(sent.at(-1).files[0].blob, blob);
        await get('reviewed').check();
        await get('next').click();
        const row = page.locator('#sources .source').filter({ hasText: 'figures/network.png: Content Understanding or its model reached a rate limit' });
        await row.waitFor({ timeout: 5000 });
        await get('close-setup').click();
        await row.getByRole('button', { name: 'Manage: demo' }).click({ timeout: 5000 });
        assert.equal(await get('next').innerText(), 'Retry publication');
        await get('reviewed').check();
        await get('next').click();
        await row.waitFor({ state: 'detached', timeout: 5000 });
        assert.equal(sources.at(-1).status, 'Analyzing');
        await get('close-setup').click();
    }
    assert.equal(sent.length, 2);
    assert.equal(downloads, 1);
    assert.deepEqual(issues, []);
});

test('Add source requests a GitHub root before the first approval', async context => {
    const page = await workspace(context);
    const requests = [];
    await page.evaluate(() => {
        const client = msal.PublicClientApplication.prototype;
        client.loginPopup = async () => ({ account: { name: 'Synthetic publisher' } });
        client.acquireTokenSilent = async () => ({ accessToken: 'synthetic' });
    });
    await page.route('**/api/**', route => {
        const path = new URL(route.request().url()).pathname;
        if (path === '/api/session') return route.fulfill({ json: { offline: false, roles: ['FDE.KnowledgeManager'], permissions: ['publish_shared'] } });
        if (path === '/api/knowledge') return route.fulfill({ json: { sources: [], approvals: [], requestable: { github: 123 },
            providers: { github: { title: 'GitHub', access: 'Read only', audiences: [] } } } });
        requests.push([path, route.request().postDataJSON()]);
        if (path.endsWith('/resolve')) return route.fulfill({ json: { snapshot: 'a'.repeat(64), target: {
            repository: 'example/demo', folder: '/', branch: 'release', git: { commit: 'a'.repeat(40) } } } });
        if (path.endsWith('/requests')) return route.fulfill({ status: 201, json: {} });
        return route.abort();
    });
    await page.locator('#signin').click();
    await page.locator('#add-source').click();
    await page.locator('#next').click();
    const repo = 'https://github.com/example/demo';
    await page.locator('#proposal-repo').fill(repo);
    await page.getByText('Whole repository', { exact: true }).click();
    assert.equal(await page.locator('#proposal-path').isDisabled(), true);
    await page.locator('#proposal-lookup').check();
    await page.locator('#proposal-next').click();
    await page.locator('#proposal-review').waitFor();
    assert.match(await page.locator('#proposal-summary').innerText(), /release/);
    await page.setViewportSize({ width: 320, height: 740 });
    assert.ok(await page.locator('#proposal-fields').evaluate(panel => panel.scrollWidth <= panel.clientWidth + 1));
    await page.locator('#proposal-reviewed').check();
    await page.locator('#proposal-next').click();
    await page.locator('#proposal-dialog').waitFor({ state: 'hidden' });
    assert.deepEqual(requests.map(([path]) => path), ['/api/knowledge/locations/resolve', '/api/knowledge/locations/requests']);
    assert.deepEqual(requests[0][1], { provider: 'github', reviewed: true, repository: repo, folder: '/' });
    assert.deepEqual(requests[1][1].lookup, requests[0][1]);
    assert.equal(requests[1][1].title, 'demo');
});

test('automatic public research needs no picker and keeps private drafts isolated', async context => {
    const page = await workspace(context);
    const sent = [];
    let progress;
    await page.evaluate(() => {
        const client = msal.PublicClientApplication.prototype;
        client.loginPopup = async () => ({ account: { name: 'Synthetic user' } });
        client.acquireTokenSilent = async () => ({ accessToken: 'synthetic' });
    });
    await page.route('**/api/**', route => {
        const current = new URL(route.request().url()).pathname;
        if (current === '/api/session') return route.fulfill({ json: { offline: false, roles: ['FDE.User'], permissions: ['ask'] } });
        if (current === '/api/knowledge') return route.fulfill({ json: { sources: [], approvals: [], providers: {} } });
        if (current === '/api/chat') return route.fulfill({ json: { deep_research: true, trace_notice: 'enterprise-turn-v1', topics: ['Azure Storage'],
            collections: [{ name: 'Saved library', sources: { doc: 1 } }],
            libraries: [{ id: 'doc', name: 'Synthetic', revision: 1, version: 1, tag: 'doc' }] } });
        if (current === '/api/chat/turns') {
            sent.push(route.request().postDataJSON());
            return route.fulfill({ json: { id: randomUUID() } });
        }
        if (current.startsWith('/api/chat/turns/') && progress) return route.fulfill({ json: { status: 'searching', progress } });
        if (current.startsWith('/api/chat/turns/') && sent.at(-1).question === 'How do I bake bread?') {
            return route.fulfill({ json: { id: current.split('/').at(-1), question: sent.at(-1).question,
                status: 'answered', retrieval: 'out_of_scope', failed: [], claims: [], citations: [], searched: [],
                report: 'I can only help with questions about Azure or Microsoft.' } });
        }
        if (current.startsWith('/api/chat/turns/')) return route.fulfill({ json: {
            id: current.split('/').at(-1), question: sent.at(-1).question, status: 'answered', claims: [], failed: [],
            run: { depth: 'standard', lead: 4, reviewer: 0, tools: 7, tokens: 2400, seconds: 22, timeline: [{ step: 'search_docs', seconds: 3 }], timings: [] },
            selected: ['learn'], searched: ['learn'], cited: ['learn'], retrieval: 'deep',
            diagram_icons: { aks: 'compute/Kubernetes_Services' },
            views: ['Connectivity', 'Configuration'].map(title => ({ title,
                nodes: [{ id: 'app', label: 'App', kind: 'external' }, { id: 'aks', label: 'AKS', kind: 'aks', vnet: 'Lab', subnet: 'Apps' }],
                edges: [{ source: 'app', target: 'aks', label: 'HTTPS', kind: 'traffic' }] })),
            report: '## Design\n\n**Use private DNS** [MS1:P1]\n\n<img src=x onerror=alert(1)>',
            citations: [{ source: 'learn', name: 'DNS', text: 'Private DNS', location: 'MS1:P1', url: 'https://learn.microsoft.com/' }]
        } });
        return route.fulfill({ json: [] });
    });
    await page.locator('#signin').click();
    const question = page.locator('#question');
    for (const width of [1440, 390, 320]) {
        await page.setViewportSize({ width, height: 850 });
        if (width !== 1440) {
            await page.locator('#choose-sources').click();
            assert.equal(await page.locator('input[value="learn"]').isChecked(), true);
            assert.equal(await page.locator('#topic-field').isVisible(), false);
            await page.locator('#apply-sources').click();
        }
        assert.equal(await page.locator('#public-research-field').isVisible(), false);
        await page.locator('#turn-notice').waitFor();
        assert.match(await page.locator('#turn-notice').innerText(), /private questions and answers/);
        await question.fill('Design a synthetic Azure network.');
        progress = { step: 'scope', label: 'Checking topic', tools: 0, recent: [] };
        await page.locator('#send').click();
        await page.getByText('Checking topic', { exact: true }).waitFor();
        assert.equal(await page.locator('#thinking-recent').textContent(), '');
        progress = { step: 'read_doc', label: 'Reading Microsoft Learn', tools: 3, recent: ['Checking topic', 'Finding Microsoft Learn guides'] };
        await page.getByText('Reading Microsoft Learn', { exact: true }).waitFor();
        assert.match(await page.locator('#thinking-stats').innerText(), /3 tool calls/);
        assert.match(await page.locator('#thinking-recent').innerText(), /Finding Microsoft Learn guides/);
        assert.equal(await page.locator('#pending .phase use').getAttribute('href'), '/icons.svg#learn');
        assert.ok(await page.locator('#pending').evaluate(node => node.scrollWidth <= node.clientWidth));
        progress = null;
        await page.locator('.report strong').last().waitFor();
        await page.locator('#pending').waitFor({ state: 'hidden' });
        const article = page.locator('#turns article').last();
        await article.locator('.chart-scene svg .component image').first().waitFor();
        await article.getByRole('button', { name: 'Configuration', exact: true }).click();
        await article.locator('figure:not([inert])').getByTitle('Fit diagram').click();
        assert.equal(await article.locator('.chart-scene svg').count(), 2);
        await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
            writeText: async text => { window.copied = text; }
        } }));
        await article.getByText('Copy answer', { exact: true }).click();
        await page.waitForFunction(() => window.copied?.startsWith('Standard research'));
        assert.match(await page.evaluate(() => window.copied), /## Diagram: Configuration/);
        await article.getByText('Copy report', { exact: true }).click();
        await page.waitForFunction(() => window.copied?.startsWith('# FDE troubleshooting report'));
        assert.match(await page.evaluate(() => window.copied), /> Private DNS[\s\S]+7 tools[\s\S]+search_docs/);
        for (const [label, filename] of [['Download answer', 'fde-answer.html'], ['Draw.io', 'fde-architecture.drawio']]) {
            const [download] = await Promise.all([page.waitForEvent('download'), article.getByText(label, { exact: true }).last().click()]);
            assert.equal(download.suggestedFilename(), filename);
            const content = readFileSync(await download.path(), 'utf8');
            if (filename.endsWith('.html')) {
                assert.equal(content.match(/data:image\/svg\+xml,/g)?.length, 2);
                assert.match(content, /href="#source-1"/);
                assert.doesNotMatch(content, /<script|<button|<img |href="\/fde-azure2/);
            } else assert.equal(content.match(/<diagram /g)?.length, 2);
        }
        assert.equal(await page.locator('.report img').count(), 0);
        await page.locator('.report button').last().click();
        assert.ok(await page.locator('.evidence[open]').count());
        assert.equal(sent.at(-1).learn_topic, undefined);
        assert.equal(sent.at(-1).public_research_question, undefined);
        assert.equal(sent.at(-1).deep_research, true);
        assert.equal(sent.at(-1).trace_notice, 'enterprise-turn-v1');
    }
    assert.deepEqual(sent.map(item => item.sources), [{ learn: 0 }, { learn: 0 }, { learn: 0 }]);
    await page.setViewportSize({ width: 1258, height: 850 });
    const mixed = 'Based on this diagram and Microsoft Learn, how does the agent reach the internet?';
    await question.fill(mixed);
    await page.locator('#choose-sources').click();
    await page.locator('input[value="doc"]').check();
    await page.locator('#apply-sources').click();
    assert.equal(await question.inputValue(), mixed);
    assert.ok(await page.locator('#send').isEnabled());
    await page.setViewportSize({ width: 320, height: 850 });
    assert.ok(await page.locator('#send').isEnabled());
    assert.equal(await page.locator('#public-research-question').count(), 0);
    await page.locator('#send').click();
    await page.locator('#pending').waitFor({ state: 'hidden' });
    assert.equal(sent.at(-1).question, mixed);
    assert.deepEqual(Object.keys(sent.at(-1).sources).sort(), ['doc', 'learn']);
    assert.equal(sent.at(-1).public_research_question, undefined);
    await page.locator('#choose-sources').click();
    const learn = page.locator('input[value="learn"]');
    await page.locator('#collections').selectOption('Saved library');
    assert.equal(await learn.isChecked(), true);
    await learn.uncheck();
    await page.locator('#collections').selectOption('Saved library');
    assert.equal(await learn.isChecked(), false);
    await page.locator('#apply-sources').click();
    await question.fill('Check the library alone.');
    await page.locator('#send').click();
    await page.locator('#pending').waitFor({ state: 'hidden' });
    assert.deepEqual(sent.at(-1).sources, { doc: 1 });
    assert.equal(sent.at(-1).deep_research, undefined);
    await page.locator('#choose-sources').click();
    await page.locator('input[value="doc"]').uncheck();
    await page.locator('#apply-sources').click();
    const count = sent.length;
    await question.fill('Do not fall back to Learn.');
    await page.locator('#send').click();
    await page.locator('#picker-status').getByText('Choose a source for this question.').waitFor({ timeout: 2500 });
    assert.equal(sent.length, count);
    await page.locator('#close-sources').click();
    await page.setViewportSize({ width: 1258, height: 850 });
    await page.locator('#new-chat').click();
    await page.locator('#source-pins').getByRole('button', { name: 'Remove Microsoft Learn' }).waitFor();
    assert.equal(await learn.isChecked(), true);
    await page.locator('#choose-sources').click();
    await page.locator('input[value="doc"]').check();
    await page.locator('#apply-sources').click();
    await question.fill('Private draft');
    await page.locator('#choose-sources').click();
    await page.locator('input[value="doc"]').uncheck();
    await page.locator('#apply-sources').click();
    assert.equal(await question.inputValue(), '');
    await question.fill('How do I bake bread?');
    await page.locator('#send').click();
    await page.getByText('I can only help with questions about Azure or Microsoft.').waitFor();
    assert.equal(await page.locator('#pending').isVisible(), false);
    assert.equal(await page.locator('#resume-turn').isVisible(), false);
    assert.equal(await page.locator('#turns article').last().locator('.answer-actions,.evidence,.trace').count(), 0);
    assert.ok(await question.isEditable());
    await page.evaluate(() => renderTurn({ id: 'visual', question: 'Explain this diagram', retrieval: 'vision',
        report: '## Request flow\n\nThe client connects to the gateway.', selected: ['doc'], searched: ['doc'],
        failed: [], claims: [], cited: ['doc'], citations: [{ name: 'Lab', source: 'doc', path: 'Lab.png',
            text: 'Arrow from client to gateway', location: 'Original image 1', generated: true, kind: 'vision' }] }));
    const visual = page.locator('#turns article').last();
    assert.match(await visual.innerText(), /Visual interpretation/);
    assert.doesNotMatch(await visual.innerText(), /Microsoft Learn/);
    assert.equal(await visual.locator('.report h4').innerText(), 'Request flow');
    const linked = await page.evaluate(async () => {
        const turn = { id: 'article', question: 'Explain Azure peering https://example.org/peering', retrieval: 'articles',
            report: 'Peering [WEB1] and routing [MS1:P1]', selected: ['learn'], searched: ['learn', 'web1'],
            failed: [], claims: [], cited: ['web1', 'learn'], citations: [
                { name: 'example.org', source: 'web1', kind: 'article', location: 'WEB1', text: 'Article', url: 'https://example.org/peering' },
                { name: 'Learn', source: 'learn', location: 'MS1:P1', text: 'Official', url: 'https://learn.microsoft.com/' }] };
        renderTurn(turn);
        const article = document.querySelector('#turns article:last-child');
        return { copy: answerText(turn), html: await (await offlineAnswer(article)).text() };
    });
    assert.match(linked.copy, /1 linked article/);
    assert.match(linked.copy, /https:\/\/example.org\/peering/);
    assert.match(linked.html, /href="#source-1"/);
    assert.match(linked.html, /href="https:\/\/example.org\/peering"/);
    assert.doesNotMatch(linked.html, /Download original|Unavailable/);
    const copied = await page.evaluate(() => {
        const turn = { id: 'mixed', question: 'Compare the paths', retrieval: 'mixed',
            stages: { research: 'completed', report: 'validated', repair: 'unknown_reference', delivery: 'ready' },
            trace_id: 'synthetic-operation',
            report: '**Egress** [LIB3]\n\n| Path | Evidence |\n| --- | --- |\n| Direct | Routing [MS7:P2] |',
            selected: ['doc', 'learn'], searched: ['doc', 'learn'], failed: [], claims: [], cited: ['doc', 'learn'],
            citations: [{ name: 'Lab', source: 'doc', path: 'Lab.png', text: 'HTTPS', generated: true,
                kind: 'vision', ref: 'LIB3', location: 'Original image 1' }, { source: 'learn', name: 'Routes',
                text: 'Direct', ref: 'MS7:P2', location: 'MS7:P2', url: 'https://learn.microsoft.com/' }] };
        renderTurn(turn);
        return answerText(turn, true);
    });
    const combined = page.locator('#turns article').last();
    assert.match(copied, /1 library .* 1 Microsoft Learn source\n/);
    assert.match(copied, /Trace ID: synthetic-operation/);
    assert.match(copied, /Private synthesis: validated/);
    assert.match(copied, /Report repair: unknown_reference/);
    assert.match(copied, /\[LIB3\] Lab \/ Lab.png \/ Original image 1/);
    await combined.locator('.report strong + button, .report p button').first().click();
    await combined.locator('.report table button').click();
    assert.equal(await combined.locator('.evidence[open]').count(), 2);
});

test('an abandoned Microsoft popup cannot block sign-in in a second FDE tab', async context => {
    const page = await workspace(context);
    const [popup] = await Promise.all([page.waitForEvent('popup'), page.locator('#signin').click()]);
    await popup.waitForURL(url => url.pathname.endsWith('/authorize'));
    const [restored] = await Promise.all([page.waitForEvent('popup'), page.evaluate(() => { window.open(location.origin); })]);
    await restored.waitForFunction(() => !document.getElementById('signin')?.disabled);
    await popup.close();
    await page.close();
    const [fresh] = await Promise.all([restored.waitForEvent('popup'), restored.locator('#signin').click()]);
    await fresh.waitForURL(url => url.pathname.endsWith('/authorize'));
    assert.equal(await fresh.title(), 'Account selection');
    assert.equal(await restored.locator('#access').isVisible(), false);
});

test('only a rejected initial session can refresh once, and later failures stay private', async context => {
    const page = await workspace(context);
    for (const [refusal, expected, message] of [[401, [false, true], /session.*401/], [403, [false], /403.*FDE role/],
                                                [503, [false, true, false], /unavailable.*503/]]) {
        await page.reload();
        await page.evaluate(() => {
            window.renewals = [];
            const client = msal.PublicClientApplication.prototype;
            client.loginPopup = async () => ({ account: { name: 'Synthetic user' } });
            client.acquireTokenSilent = async ({ forceRefresh }) => {
                window.renewals.push(forceRefresh);
                return { accessToken: 'synthetic' };
            };
        });
        let sessions = 0;
        await page.route('**/api/**', route => {
            const current = new URL(route.request().url()).pathname;
            if (current === '/api/session') {
                if (++sessions === 1 && refusal !== 403) return route.fulfill({ status: 401 });
                if (refusal === 503) return route.fulfill({ json: { offline: false, roles: ['FDE.User'], permissions: ['ask'] } });
            }
            return route.fulfill({ status: refusal, json: { detail: 'Private response text' } });
        });
        await page.locator('#signin').click();
        const alert = page.locator('#message[role=alert]');
        await alert.waitFor();
        assert.match(await alert.innerText(), message);
        assert.doesNotMatch(await alert.innerText(), /Private|Synthetic/);
        assert.deepEqual(await page.evaluate(() => window.renewals), expected);
        assert.equal(await page.locator('#access').isVisible(), false);
        assert.equal(await page.locator('#signin').isEnabled(), true);
        await page.unroute('**/api/**');
    }
});
"""Build the three Azure FDE packages from explicit file lists: website, document worker and research agent."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from packaging.requirements import Requirement


ROOT = Path(__file__).resolve().parents[1]
ICONS = {
    '16_regular': 'chevron_right chevron_down open lock_closed folder chat info',
    '16_filled': 'chat checkmark_circle warning dismiss_circle',
    '20_regular': '''navigation search dismiss add building_bank beaker edit pulse arrow_download delete
        panel_right attach database apps shield_checkmark stop pause play arrow_left arrow_right
        arrow_up_right arrow_sort copy pin settings arrow_clockwise history document_search note
        chat_multiple arrow_upload checkmark book_open weather_moon weather_sunny desktop document_text
        table document_edit clipboard task_list_square_ltr diagram zoom_in zoom_out arrow_fit_in
        full_screen_maximize full_screen_minimize braces save''',
    '20_filled': 'send',
    '24_regular': 'chat_multiple',
    '24_filled': 'cloud_cube book_open_globe document_arrow_up notebook cube_multiple mail people_team cloud library',
    '48_filled': 'cloud_cube',
}
AGENT = '''fde/architecture fde/browser fde/constraints fde/feasibility fde/grounding fde/learn fde/model fde/policy
    fde/references fde/runtime fde/skills fde/topics fde/turn_trace fde/vendor_prices fde/vendors fde/version fde/workspace research/agent research/app_service
    research/design research/editor_design research/editor_memory research/fde_public research/focused research/local_skills
    research/reader research/runner research/solo research/solo_flexible research/solo_web research/topology'''.split()
SKILLS = ('fde/research_skills.json', 'fde/vendor_guides.json', 'fde/vendor_skills.json', 'fde/vendor_terms.txt', 'fde/vendor_licenses.txt')
AGENT_PYTHON = '''agent-framework-core agent-framework-openai aiohttp azure-identity azure-storage-blob fastapi httpx httpx-sse
    jsonschema lxml mcp openai pydantic python-dotenv pyyaml uvicorn azure-ai-agentserver-core azure-ai-agentserver-invocations
    azure-monitor-opentelemetry-exporter opentelemetry-sdk'''.split()
PACKAGES = {'workspace': 'gateway', 'worker': 'worker', 'research-agent': 'agent'}


def source(name):
    file = ROOT / name
    if not file.is_file() or file.resolve() != file:
        raise ValueError(f'Missing or linked source: {name}')
    return file


def requirements(names):
    selected = {}
    for manifest in ('requirements.txt', 'enterprise/requirements.txt'):
        for line in source(manifest).read_text(encoding='utf-8').splitlines():
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            requirement = Requirement(line)
            name = requirement.name.lower()
            if name not in names or name in selected and manifest != 'requirements.txt':
                continue
            if requirement.url or name in selected:
                raise ValueError(f'Expected a single registry requirement for {name}.')
            selected[name] = str(requirement)
    if selected.keys() != set(names):
        raise ValueError(f'Missing runtime requirements: {sorted(set(names) - selected.keys())}')
    return sorted(selected.values())


def runtime_inputs(role):
    if role == 'agent':
        return dict(files=sorted([*SKILLS, *(f'{name}.py' for name in AGENT)]), requirements=requirements(AGENT_PYTHON))
    if role not in ('gateway', 'worker'):
        raise ValueError('Unknown enterprise role.')
    modules = '''azure_catalog azure_library azure_runtime azure_storage browser external foundry_index gateway
                 graph_checks graphs history identity indexing ingestion library onboarding repo_graph runtime setup_page structured telemetry version'''.split()
    files = {f'fde/{name}.py' for name in modules}
    dependencies = set('''aiohttp azure-identity azure-monitor-opentelemetry-exporter azure-storage-blob defusedxml fastapi httpx openai
                          openpyxl opentelemetry-sdk pydantic pyjwt pypdf uvicorn'''.split())
    if role == 'gateway':
        files.update({*SKILLS, 'fde/skills.py', 'fde/skill_store.py', 'fde/vendors.py', 'fde/enterprise.html', 'fde/enterprise.py', 'fde/dialogue.py', 'fde/articles.py', 'fde/learn.py', 'fde/topics.py',
                      'fde/graph_reader.py', 'fde/model.py', 'fde/turn_trace.py', 'research/topology.py', 'research/topology.js',
                      'research/azure2.json', 'node_modules/elkjs/lib/elk.bundled.js', 'node_modules/elkjs/LICENSE.md',
                      'node_modules/marked/lib/marked.esm.js', 'node_modules/marked/LICENSE',
                      'node_modules/@azure/msal-browser/lib/msal-browser.min.js', 'node_modules/@azure/msal-browser/LICENSE'})
        for variant, names in ICONS.items():
            files.update(f'node_modules/@fluentui/svg-icons/icons/{name}_{variant}.svg' for name in names.split())
        lock = json.loads(source('package-lock.json').read_text(encoding='utf-8'))['packages']
        for name in ('@azure/msal-browser', '@fluentui/svg-icons', 'marked', 'elkjs'):
            folder = 'node_modules/' + name
            installed = json.loads(source(folder + '/package.json').read_text(encoding='utf-8'))
            if installed['version'] != lock[folder]['version']:
                raise ValueError('Browser assets do not match the lock file. Run npm ci --ignore-scripts.')
        dependencies.update({'agent-framework-core', 'agent-framework-openai', 'mcp', 'httpx-sse', 'python-dotenv', 'pyyaml'})
    else:
        dependencies.update({'azure-ai-contentunderstanding', 'graphifyy'})
    for name in files:
        source(name)
    return dict(files=sorted(files), requirements=requirements(dependencies))


def package_role(role, destination, *, check=False):
    if destination.suffix != '.zip' or destination.is_symlink() or destination.parent.resolve() != destination.absolute().parent:
        raise ValueError('Use a .zip path in an existing directory without links.')
    inputs = runtime_inputs(role)
    files = {'requirements.txt': ('\n'.join(inputs['requirements']) + '\n').encode()}
    if role == 'agent':
        files['main.py'] = source('hosted/enterprise.py').read_bytes()
    files.update((name, source(name).read_bytes()) for name in inputs['files'])
    checked_zip(destination, files, check=check)


def checked_zip(destination, files, *, check):
    if not check:
        with ZipFile(destination, 'x') as bundle:
            for name, content in files.items():
                entry = ZipInfo(name)
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                bundle.writestr(entry, content, compress_type=ZIP_DEFLATED)
    with ZipFile(destination) as bundle:
        if bundle.namelist() != list(files):
            raise ValueError('Missing, unexpected or duplicate deployment files.')
        for entry in bundle.infolist():
            if (entry.external_attr >> 16 != 0o100644 or entry.file_size != len(files[entry.filename])
                    or bundle.read(entry) != files[entry.filename]):
                raise ValueError(f'Stale or invalid deployment file: {entry.filename}')
        print(f'Checked {destination.name}: {len(bundle.namelist())} files ({destination.stat().st_size:,} bytes).')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, nargs='?', default=ROOT / 'packages')
    parser.add_argument('--check', action='store_true', help='Verify existing packages against the source files')
    args = parser.parse_args()
    if not args.check:
        args.directory.mkdir(parents=True, exist_ok=True)
    for name, role in PACKAGES.items():
        target = args.directory.resolve() / f'{name}.zip'
        if not args.check:
            target.unlink(missing_ok=True)
        package_role(role, target, check=args.check)

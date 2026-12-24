"""Build the web ZIP and the Foundry code package from explicit runtime allowlists."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from packaging.requirements import Requirement


ROOT = Path(__file__).resolve().parents[1]
CORE = '''architecture browser constraints feasibility grounding learn model policy references
runtime topics version workspace'''.split()
RESEARCH = '''agent app_service design editor_design editor_memory fde_public focused local_skills
reader solo solo_flexible solo_web topology'''.split()
PYTHON = {'agent-framework-core', 'agent-framework-openai', 'aiohttp', 'azure-identity', 'azure-storage-blob',
          'fastapi', 'httpx', 'httpx-sse', 'jsonschema', 'lxml', 'mcp', 'openai', 'pydantic', 'python-dotenv',
          'pyyaml', 'uvicorn'}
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


def shared_files():
    files = {'fde/research_skills.json', 'pilot/app.py', 'pilot/jobs.py', 'pilot/runner.py', 'pilot/storage.py'}
    files.update(f'fde/{name}.py' for name in CORE)
    files.update(f'research/{name}.py' for name in RESEARCH)
    return files


def runtime_files():
    files = shared_files() | {'pilot/remote.py', 'pilot/browser.js', 'research/solo.html', 'research/topology.js', 'research/azure2.json',
             'node_modules/marked/lib/marked.esm.js', 'node_modules/marked/LICENSE',
             'node_modules/elkjs/lib/elk.bundled.js', 'node_modules/elkjs/LICENSE.md'}
    for variant, names in ICONS.items():
        files.update(f'node_modules/@fluentui/svg-icons/icons/{name}_{variant}.svg' for name in names.split())
    return files


def source(name):
    file = ROOT / name
    if not file.is_file() or file.resolve() != file:
        raise ValueError(f'Missing or linked source: {name}')
    return file


def requirements():
    selected = {}
    for line in source('requirements.txt').read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        requirement = Requirement(line)
        name = requirement.name.lower()
        if name in PYTHON:
            if requirement.url or name in selected:
                raise ValueError(f'Expected a single registry requirement for {name}')
            selected[name] = str(requirement)
    if selected.keys() != PYTHON:
        raise ValueError(f'Missing runtime requirements: {sorted(PYTHON - selected.keys())}')
    return ''.join(selected[name] + '\n' for name in sorted(PYTHON)).encode()


def stage_agent(*, check=False, enterprise=False):
    destination = ROOT / ('enterprise/.fde/worker' if enterprise else 'pilot/.fde/worker')
    if destination.resolve() != destination:
        raise ValueError('Expected an isolated agent staging directory.')
    files = {name: source(name).read_bytes() for name in shared_files()}
    files['pilot/documents.py'] = source('pilot/documents.py').read_bytes()
    if enterprise:
        files['fde/turn_trace.py'] = source('fde/turn_trace.py').read_bytes()
    files['main.py'] = source('hosted/enterprise.py' if enterprise else 'hosted/worker.py').read_bytes()
    files['requirements.txt'] = requirements() + source('pilot/requirements.txt').read_bytes()
    files['.agentignore'] = b'.venv/\n__pycache__/\n.env*\n.azure/\n.git/\n*.log\n'
    for item in destination.rglob('*'):
        if item.is_symlink() or (not item.is_dir() and item.relative_to(destination).as_posix() not in files):
            raise ValueError('Unexpected agent staging input. Use a clean staging directory.')
    for name, content in files.items():
        target = destination / name
        if not check:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        if target.read_bytes() != content:
            raise ValueError(f'Stale agent input: {name}')
    print(f'Checked {len(files)} hosted runtime files.')
    return destination


def inputs():
    lock = json.loads((ROOT / 'package-lock.json').read_text(encoding='utf-8'))['packages']
    for name in ('@fluentui/svg-icons', 'marked', 'elkjs'):
        package = f'node_modules/{name}'
        installed = json.loads((ROOT / package / 'package.json').read_text(encoding='utf-8'))
        if installed['version'] != lock[package]['version']:
            raise ValueError(f'{name} does not match the lockfile. Run npm ci --ignore-scripts.')
    files = runtime_files()
    if (ROOT / 'LICENSE').exists():
        files.update({'LICENSE', 'THIRD-PARTY-NOTICES.md'})
    yield 'requirements.txt', requirements()
    for name in sorted(files):
        yield name, source(name).read_bytes()


def build(destination, *, check=False):
    checked_zip(destination, dict(inputs()), check=check)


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
        print(f'Checked {len(bundle.namelist())} runtime files ({destination.stat().st_size:,} bytes).')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path, nargs='?', help='Path to the deployment ZIP')
    parser.add_argument('--agent', action='store_true', help='Stage the Python agent instead of building a web ZIP')
    parser.add_argument('--enterprise', action='store_true', help='Stage only the Enterprise public research agent')
    parser.add_argument('--check', action='store_true', help='Verify an existing package against the runtime inputs')
    args = parser.parse_args()
    if args.agent == bool(args.destination) or args.enterprise and not args.agent:
        parser.error('Specify either --agent or a web ZIP destination.')
    if args.agent:
        stage_agent(check=args.check, enterprise=args.enterprise)
    else:
        build(args.destination, check=args.check)
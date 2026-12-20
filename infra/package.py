"""Build the public App Service ZIP from an explicit runtime allowlist."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
CORE = '''architecture browser constraints feasibility grounding learn model policy references
runtime topics workspace'''.split()
RESEARCH = '''agent app_service editor_design editor_memory fde_public focused local_skills
reader solo solo_flexible solo_web topology'''.split()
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


def runtime_files():
    files = {'fde/research_skills.json', 'research/solo.html', 'research/topology.js', 'research/azure2.json',
             'node_modules/marked/lib/marked.esm.js', 'node_modules/marked/LICENSE',
             'node_modules/elkjs/lib/elk.bundled.js', 'node_modules/elkjs/LICENSE.md'}
    files.update(f'fde/{name}.py' for name in CORE)
    files.update(f'research/{name}.py' for name in RESEARCH)
    for variant, names in ICONS.items():
        files.update(f'node_modules/@fluentui/svg-icons/icons/{name}_{variant}.svg' for name in names.split())
    return files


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
    for name in files | {'requirements.txt'}:
        source = ROOT / name
        if source != source.resolve() or not source.is_file():
            raise ValueError(f'Missing or linked deployment input: {name}')
    dependencies = (ROOT / 'requirements.txt').read_text(encoding='utf-8').splitlines()
    yield 'requirements.txt', ''.join(line + '\n' for line in dependencies
                                     if not line.startswith(('pytest', 'debugpy'))).encode('utf-8')
    for name in sorted(files):
        yield name, (ROOT / name).read_bytes()


def build(destination, *, check=False):
    files = dict(inputs())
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
    parser.add_argument('destination', type=Path, help='Path to the deployment ZIP')
    parser.add_argument('--check', action='store_true', help='Verify an existing ZIP against the runtime inputs')
    args = parser.parse_args()
    build(args.destination, check=args.check)
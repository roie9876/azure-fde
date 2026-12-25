"""Private library analysis, separate from the public question attachment path."""

import asyncio
import hashlib
import io
import os
import re
import shutil
import struct
import unicodedata
import zlib
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from uuid import UUID
from zipfile import BadZipFile, ZipFile

from azure.core.exceptions import AzureError, HttpResponseError
from pypdf import PdfReader


ANALYZER_VERSION = '2025-11-01'
DOCUMENT_SEARCH = 'prebuilt-documentSearch'
IMAGE_SEARCH = 'prebuilt-imageSearch'
ANALYZER_ALIASES = {'completion': 'prebuilt-analyzer-completion-mini', 'embedding': 'prebuilt-analyzer-embedding'}
MAX_FILE_BYTES = 200_000_000
MAX_FOLDER_FILES = 100
MAX_FOLDER_BYTES = 32 * 1024 * 1024
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
OFFICE = {
    '.docx': ('word/document.xml', 'wordprocessingml.document'),
    '.xlsx': ('xl/workbook.xml', 'spreadsheetml.sheet'),
    '.pptx': ('ppt/presentation.xml', 'presentationml.presentation'),
}
IMAGES = {
    '.png': ('image/png', b'\x89PNG\r\n\x1a\n'),
    '.jpeg': ('image/jpeg', b'\xff\xd8\xff'),
    '.jpg': ('image/jpeg', b'\xff\xd8\xff'),
}


class IngestionError(Exception):
    """Only a reason code is safe for job status and diagnostics."""


class AnalysisThrottled(IngestionError):
    def __init__(self, headers):
        super().__init__('analysis_throttled')
        self.headers = {name.lower(): value for name, value in headers.items()
                        if name.lower() in ('retry-after', 'retry-after-ms', 'x-ms-retry-after-ms')}


def analysis_failure(error, stage):
    if error.status_code in (401, 403):
        return IngestionError('analysis_access')
    response = error.response
    headers = getattr(response, 'headers', {}) or {}
    body = {}
    if response is not None:
        with suppress(ValueError, TypeError, AttributeError):
            body = response.json()
    body = body if isinstance(body, dict) else {}
    codes = {str(headers.get('x-ms-error-code', '')).lower(), str(getattr(error.error, 'code', '')).lower()}
    detail = body.get('error')
    for _ in range(5):
        if not isinstance(detail, dict):
            break
        codes.add(str(detail.get('code', '')).lower())
        detail = detail.get('innererror') or detail.get('innerError')
    throttled = error.status_code == 429 or codes.intersection({
        '429', 'toomanyrequests', 'ratelimitexceeded', 'throttled', 'modelratelimitexceeded', 'modelthrottled',
        'openairatelimitexceeded', 'requeststhrottled', 'ratelimitreached'})
    if throttled:
        if stage != 'poll' or str(body.get('status', '')).lower() == 'failed':
            return AnalysisThrottled(headers)
        return IngestionError('analysis_poll_throttled')
    if error.status_code in (400, 413, 415, 422) or codes.intersection({'invalidcontent', 'invalidrequest', 'invalidimage'}):
        return IngestionError('analysis_rejected')
    if error.status_code in (408, 500, 502, 503, 504):
        return IngestionError('analysis_unavailable')
    return IngestionError('analysis_failed')


@dataclass(frozen=True)
class FileAnalysis:
    tenant: str = field(repr=False)
    path: str = field(repr=False)
    digest: str = field(repr=False)
    analyzer: str
    api_version: str
    contents: list[dict] = field(repr=False)


def eligible_state(entry, version, *, scan_required=True):
    required = 'Uploaded' if scan_required is False else 'Cleared'
    return entry['state'] == required and entry['version'] == version


async def analyze_cleared(analyzer, entry, *, tenant, version, scan_required=True):
    data = entry['original']
    if (not eligible_state(entry, version, scan_required=scan_required) or analyzer.tenant != tenant
            or not isinstance(data, bytes) or len(data) != entry['size']):
        raise IngestionError('clearance_required')
    digest = (await asyncio.to_thread(hashlib.sha256, data)).hexdigest()
    if digest != entry['digest']:
        raise IngestionError('content_mismatch')
    result = await analyzer.analyze(entry['path'], data, image_kind=entry['image_kind'])
    if (result.tenant != tenant or result.path != entry['path'] or result.digest != digest
            or not result.contents or not result.api_version or not result.analyzer):
        raise IngestionError('unexpected_analysis')
    return result


def validate_path(path, size):
    if (not isinstance(path, str) or not path or len(path) > 1024
            or any(not part or len(part) > 255 or part.startswith('.') or part.endswith((' ', '.')) for part in path.split('/'))
            or any(char in '\\:' or not char.isprintable() for char in path)):
        raise IngestionError('invalid_path')
    if type(size) is not int or not 0 < size <= MAX_FILE_BYTES:
        raise IngestionError('invalid_size')
    suffix = PurePosixPath(path).suffix.lower()
    if suffix not in IMAGES and suffix not in OFFICE and suffix not in ('.pdf', '.csv'):
        raise IngestionError('unsupported_format')
    return suffix


def validate_input(path, data):
    return validate_path(path, len(data) if isinstance(data, bytes) else 0)


def folder_errors(entries):
    if not 0 < len(entries) <= MAX_FOLDER_FILES:
        raise IngestionError('invalid_file_count')
    root = None
    seen = set()
    errors = []
    total = 0
    for index, (path, size) in enumerate(entries):
        try:
            validate_path(path, size)
            if size > MAX_UPLOAD_BYTES:
                raise IngestionError('invalid_size')
            folder, separator, _ = path.partition('/')
            if not separator or root is not None and folder != root:
                raise IngestionError('invalid_folder')
            root = folder
            key = unicodedata.normalize('NFC', path).casefold()
            if key in seen:
                raise IngestionError('duplicate_path')
            seen.add(key)
            total += size
            if total > MAX_FOLDER_BYTES:
                raise IngestionError('folder_too_large')
        except IngestionError as error:
            errors.append(dict(index=index, reason=str(error)))
    return errors


def check_signature(suffix, data):
    if suffix == '.csv':
        if b'\x00' in data:
            raise IngestionError('invalid_csv')
    elif suffix in IMAGES:
        if not data.startswith(IMAGES[suffix][1]):
            raise IngestionError('invalid_image')
    elif suffix == '.pdf':
        if not data.startswith(b'%PDF-'):
            raise IngestionError('pdf_invalid')
    elif data.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
        raise IngestionError('protected_or_active_office')
    elif not data.startswith(b'PK\x03\x04'):
        raise IngestionError('invalid_office')


def pdf_page_count(data):
    try:
        document = PdfReader(io.BytesIO(data))
        if document.is_encrypted or '/Collection' in document.root_object:
            raise IngestionError('pdf_protected')
        names = document.root_object.get('/Names')
        action = document.root_object.get('/OpenAction')
        if names and '/EmbeddedFiles' in names.get_object():
            raise IngestionError('pdf_protected')
        if '/AA' in document.root_object or names and '/JavaScript' in names.get_object():
            raise IngestionError('active_pdf')
        if action and isinstance(action.get_object(), dict):
            raise IngestionError('active_pdf')
        pages = len(document.pages)
    except IngestionError:
        raise
    except Exception:
        raise IngestionError('pdf_invalid') from None
    if not pages:
        raise IngestionError('pdf_invalid')
    if pages > 2000:
        raise IngestionError('pdf_too_large')
    return pages


def png_analysis_copy(data):
    end = b'\x00\x00\x00\x00IEND\xaeB`\x82'
    if not data.endswith(end[:4]) or not data.startswith(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR') or len(data) < 33:
        return data
    width, height, depth, mode, compression, filtering, interlace = struct.unpack('>IIBBBBB', data[16:29])
    if (not 50 <= width <= 10000 or not 50 <= height <= 10000 or width * height > 16_000_000
            or depth != 8 or mode not in (2, 6) or compression or filtering or interlace):
        return data
    offset = 8
    broken = None
    pixels = bytearray()
    for _ in range(4096):
        if len(data) - offset < 12:
            break
        length, kind = struct.unpack_from('>I4s', data, offset)
        following = offset + length + 12
        if following > len(data) or kind not in (b'IHDR', b'iCCP', b'zTXt', b'IDAT'):
            return data
        if (kind == b'IHDR' and offset != 8) or (pixels and kind != b'IDAT'):
            return data
        if zlib.crc32(data[offset+4:following-4]) != int.from_bytes(data[following-4:following], 'big'):
            if kind != b'zTXt' or broken is not None:
                return data
            broken = offset, following
        if kind == b'IDAT':
            pixels.extend(data[offset+8:following-4])
        offset = following
    if not broken or not pixels or len(data) - offset != 4:
        return data
    stride = width * (3 if mode == 2 else 4) + 1
    decoder = zlib.decompressobj()
    try:
        rows = decoder.decompress(pixels, stride * height + 1)
    except zlib.error:
        return data
    if (not decoder.eof or decoder.unused_data or len(rows) != stride * height
            or any(value > 4 for value in rows[::stride])):
        return data
    start, stop = broken
    return data[:start] + data[stop:offset] + end


def inspect_file(suffix, data):
    check_signature(suffix, data)
    if suffix == '.csv':
        from .structured import csv_table
        csv_table(data)
        return 'text/csv', None
    if suffix in IMAGES:
        return IMAGES[suffix][0], None
    if suffix == '.pdf':
        return 'application/pdf', pdf_page_count(data)
    main, subtype = OFFICE[suffix]
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            items = archive.infolist()
            if len(items) > 10_000 or sum(item.file_size for item in items) > 512 * 1024 * 1024:
                raise IngestionError('office_too_large')
            if any(item.flag_bits & 1 or item.filename.lower().endswith('vbaproject.bin') for item in items):
                raise IngestionError('protected_or_active_office')
            names = set(archive.namelist())
            if len(names) != len(items) or '[Content_Types].xml' not in names or main not in names:
                raise IngestionError('invalid_office')
            with archive.open('[Content_Types].xml') as metadata:
                types = metadata.read(1024 * 1024 + 1).lower()
            if len(types) > 1024 * 1024:
                raise IngestionError('office_too_large')
            if b'macroenabled' in types or b'vbaproject' in types or b'activex' in types:
                raise IngestionError('protected_or_active_office')
    except (BadZipFile, ValueError, RuntimeError, OSError, EOFError):
        raise IngestionError('invalid_office') from None
    return 'application/vnd.openxmlformats-officedocument.' + subtype, None


def clamav_scanner(binary):
    if not os.path.isabs(binary) or os.path.basename(binary) != 'clamscan' or not shutil.which(binary):
        raise ValueError('FDE_LIBRARY_CLAMSCAN must point to an installed clamscan executable by absolute path.')

    async def scan(data):
        process = await asyncio.create_subprocess_exec(
            binary, '--no-summary', '--alert-encrypted=yes', '--alert-macros=yes', '--alert-exceeds-max=yes',
            '--fail-if-cvd-older-than=2', '--max-filesize=100M', '--max-scansize=400M', '-',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env={'LC_ALL': 'C'})
        try:
            await process.communicate(data)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if process.returncode not in (0, 1):
            raise IngestionError('scan_failed')
        return process.returncode == 0

    return scan


async def screen_file(path, data, scan, *, image_kind='document'):
    suffix = validate_input(path, data)
    if image_kind not in ('document', 'photo') or (image_kind == 'photo' and suffix not in IMAGES):
        raise IngestionError('invalid_image_kind')
    try:
        async with asyncio.timeout(30):
            cleared = await scan(data)
    except Exception:
        raise IngestionError('scan_failed') from None
    if cleared is not True:
        raise IngestionError('scan_not_cleared')
    try:
        return await asyncio.to_thread(inspect_file, suffix, data)
    except IngestionError:
        raise
    except Exception:
        raise IngestionError('invalid_file') from None


def analysis_contents(result, analyzer, pages):
    record = result.as_dict()
    if record.get('analyzerId') != analyzer or record.get('apiVersion') != ANALYZER_VERSION:
        raise IngestionError('unexpected_analysis')
    contents = record.get('contents')
    if record.get('warnings') or not isinstance(contents, list) or not contents:
        raise IngestionError('incomplete_analysis')
    covered = set()
    for content in contents:
        if not isinstance(content, dict) or content.get('kind') != 'document':
            raise IngestionError('unexpected_analysis')
        text = content.get('markdown')
        if analyzer == IMAGE_SEARCH and not (text and text.strip()):
            text = ((content.get('fields') or {}).get('Summary') or {}).get('valueString')
        if not isinstance(text, str) or not text.strip():
            raise IngestionError('incomplete_analysis')
        if pages:
            if re.search(r'(?i)this pdf (?:file is|document has been) protected', text):
                raise IngestionError('pdf_protected')
            start, end = content.get('startPageNumber'), content.get('endPageNumber')
            if type(start) is not int or type(end) is not int or not 1 <= start <= end <= pages:
                raise IngestionError('incomplete_analysis')
            covered.update(range(start, end + 1))
    if pages and len(covered) != pages:
        raise IngestionError('incomplete_analysis')
    return contents


def analyzer_models(analyzer, definition, expected):
    if (analyzer not in (DOCUMENT_SEARCH, IMAGE_SEARCH) or definition.get('analyzerId') != analyzer
            or str(definition.get('status')).lower() != 'ready' or definition.get('warnings')):
        raise IngestionError('analyzer_unavailable')
    models = definition.get('models') or {}
    supported = definition.get('supportedModels') or {}
    required = {'completion', 'embedding'} if analyzer == DOCUMENT_SEARCH else {'completion'}
    if not isinstance(models, dict) or not isinstance(supported, dict) or not required <= models.keys():
        raise IngestionError('analysis_configuration')
    for purpose, alias in models.items():
        candidates = supported.get(purpose)
        if (purpose not in ANALYZER_ALIASES or alias != ANALYZER_ALIASES[purpose] or not expected.get(purpose)
                or not isinstance(candidates, list) or expected[purpose] not in candidates):
            raise IngestionError('analysis_configuration')
    return {alias:expected[purpose] for purpose, alias in models.items()}


class LibraryAnalyzer:
    def __init__(self, client, *, scan):
        if (os.getenv('FDE_ENABLE_KNOWLEDGE') != '1' or os.getenv('FDE_AUTH_MODE') != 'entra'
                or os.getenv('FDE_TRACE_PUBLIC_TURNS') != '0'
                or os.getenv('OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT') != 'false'):
            raise RuntimeError('Library analysis requires a separate enterprise installation with content tracing off.')
        try:
            tenant = UUID(os.environ['FDE_ENTRA_TENANT_ID'])
            admin = UUID(os.environ['FDE_INITIAL_ADMIN_ID'])
        except (KeyError, ValueError):
            raise RuntimeError('Expected enterprise tenant and administrator IDs.') from None
        if (not tenant.int or not admin.int or tenant == admin
                or os.getenv('FDE_INITIAL_ADMIN_TYPE') not in ('User', 'Group')):
            raise RuntimeError('Invalid enterprise tenant or administrator.')
        self.tenant = str(tenant)
        self.client = client
        self.scan = scan

    async def verify_models(self, analyzer):
        expected = {'completion': os.getenv('FDE_ANALYSIS_DEPLOYMENT'),
                    'embedding': os.getenv('FDE_EMBEDDING_DEPLOYMENT')}
        definition = (await self.client.get_analyzer(analyzer)).as_dict()
        required = analyzer_models(analyzer, definition, expected)
        defaults = (await self.client.get_defaults()).model_deployments
        if not isinstance(defaults, dict) or not required.items() <= defaults.items():
            raise IngestionError('analysis_configuration')

    async def analyze(self, path: str, data: bytes, *, image_kind: str = 'document') -> FileAnalysis:
        media_type, pages = await screen_file(path, data, self.scan, image_kind=image_kind)
        if media_type == 'text/csv':
            raise IngestionError('structured_input_required')
        analyzer = IMAGE_SEARCH if image_kind == 'photo' else DOCUMENT_SEARCH
        payload = await asyncio.to_thread(png_analysis_copy, data) if media_type == 'image/png' else data
        stage = 'preflight'
        try:
            async with asyncio.timeout(600):
                await self.verify_models(analyzer)
                stage = 'submit'
                poller = await self.client.begin_analyze_binary(analyzer, payload, content_type=media_type,
                                                                processing_location='geography')
                stage = 'poll'
                result = await poller.result()
            contents = await asyncio.to_thread(analysis_contents, result, analyzer, pages)
        except HttpResponseError as error:
            raise analysis_failure(error, stage) from None
        except TimeoutError:
            raise IngestionError('analysis_timeout') from None
        except AzureError:
            raise IngestionError('analysis_unavailable') from None
        except (AttributeError, TypeError, ValueError):
            raise IngestionError('invalid_analysis') from None
        digest = await asyncio.to_thread(hashlib.sha256, data)
        return FileAnalysis(self.tenant, path, digest.hexdigest(), analyzer, ANALYZER_VERSION, contents)
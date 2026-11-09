"""Build and verify the source delivery without printing environment values."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[3]
OUT = Path(__file__).resolve().parents[1]
ROOT_FILES = (
    '.env', '.env.example', '.gitignore', '.dockerignore', 'README.md',
    'RULE_CENTER_README.md', 'Dockerfile', 'docker-compose.yml',
    'requirements.txt', 'alembic.ini', 'install.bat', 'api_model_probe.py',
)
TREES = ('app', 'alembic', 'deploy', 'scripts', 'tests', 'frontend', 'resources')
DOC_TREES = ('docs/architecture', 'docs/operations', 'docs/development')
DOC_FILES = ('docs/README.md', 'docs/single_image_amazon_flow.md')
SKIP_DIRS = {
    '.git', '.venv', 'node_modules', 'dist', '__pycache__', '.pytest_cache',
    '.mypy_cache', '.ruff_cache', '.vision-cache', '.cache', '.vite',
    '.review-artifacts', '.tmp_rarfile', '.VSCodeCounter', 'coverage',
    'test-results', 'playwright-report', 'curve-tests', 'production-tests',
}
SKIP_SUFFIXES = {'.pyc', '.pyo', '.log', '.tmp', '.bak'}
EXCLUDED_ROOTS = {
    '.git', '.venv', 'storage', 'output', 'outputs', 'dramatiq-prometheus',
    'delivery', '.review-artifacts', '.tmp_rarfile', '.VSCodeCounter',
    'execution-checklists',
}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def main() -> None:
    sources: dict[str, Path] = {}

    def add(source: Path, relative: str) -> None:
        if not source.is_file() or source.is_symlink():
            raise RuntimeError(f'Missing or unsafe source: {relative}')
        source.resolve().relative_to(ROOT.resolve())
        name = 'crawler/' + relative
        if name in sources:
            raise RuntimeError(f'Duplicate archive entry: {name}')
        sources[name] = source

    for name in ROOT_FILES + DOC_FILES:
        add(ROOT / name, name)
    for tree in TREES + DOC_TREES:
        start = ROOT / tree
        if not start.is_dir():
            raise RuntimeError(f'Missing source tree: {tree}')
        for current, dirs, files in os.walk(start, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (Path(current) / d).is_symlink())
            for name in sorted(files):
                source = Path(current) / name
                if source.suffix.lower() in SKIP_SUFFIXES or name in {'.DS_Store', 'Thumbs.db', '.coverage'}:
                    continue
                if source.is_symlink():
                    raise RuntimeError(f'Unexpected symlink: {source.relative_to(ROOT)}')
                add(source, source.relative_to(ROOT).as_posix())
    for name in ('项目说明.md', '项目说明.html'):
        add(OUT / name, '交付说明/' + name)

    required = {
        'crawler/.env', 'crawler/.env.example', 'crawler/docker-compose.yml',
        'crawler/frontend/package-lock.json', 'crawler/alembic.ini',
        'crawler/resources/main-image-templates/orange-frame-v1/layout.json',
        'crawler/resources/main-image-templates/orange-frame-v1/template-background.png',
        'crawler/resources/main-image-templates/orange-frame-v1/NotoSansSC-VF.ttf',
        'crawler/resources/main-image-templates/orange-frame-v1/OFL.txt',
        'crawler/resources/miaoshou_douyin_v1.xlsx',
        'crawler/resources/miaoshou_crossborder_v1.xlsx',
        'crawler/resources/miaoshou_xiaohongshu_v1.xlsx',
        'crawler/resources/批量导入模板.xlsx',
    }
    if not required.issubset(sources):
        raise RuntimeError(f'Missing required files: {sorted(required - sources.keys())}')
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    entries = [
        {'path': name, 'bytes': source.stat().st_size, 'sha256': file_digest(source)}
        for name, source in sorted(sources.items())
    ]
    manifest = {
        'project': 'crawler', 'delivery_date': '2026-11-09', 'git_commit': commit,
        'contains_real_env': True, 'file_count_excluding_manifest': len(entries),
        'uncompressed_bytes_excluding_manifest': sum(e['bytes'] for e in entries),
        'scope': 'Application source, configuration, resources, tests and selected documentation.',
        'excluded': sorted(EXCLUDED_ROOTS | SKIP_DIRS),
        'documentation_scope': list(DOC_TREES + DOC_FILES),
        'files': entries,
    }
    manifest_data = json_bytes(manifest)
    archive = OUT / 'crawler-code-20261109.zip'
    staging = OUT / 'crawler-code-20261109.zip.tmp'
    with zipfile.ZipFile(staging, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for name, source in sorted(sources.items()):
            bundle.write(source, name)
        bundle.writestr('crawler/PACKAGE_MANIFEST.json', manifest_data)

    with zipfile.ZipFile(staging, 'r') as bundle:
        names = bundle.namelist()
        if len(names) != len(set(names)) or len(names) != len(entries) + 1:
            raise RuntimeError('Archive entry count or uniqueness mismatch.')
        if bundle.testzip() is not None:
            raise RuntimeError('Archive CRC validation failed.')
        for name in names:
            parts = PurePosixPath(name).parts
            if not parts or parts[0] != 'crawler' or '..' in parts or '\\' in name:
                raise RuntimeError(f'Unsafe archive path: {name}')
            if len(parts) > 1 and parts[1] in EXCLUDED_ROOTS:
                raise RuntimeError(f'Runtime directory included: {name}')
            if any(part in SKIP_DIRS for part in parts):
                raise RuntimeError(f'Excluded directory included: {name}')
        for entry in entries:
            data = bundle.read(entry['path'])
            if len(data) != entry['bytes'] or digest(data) != entry['sha256']:
                raise RuntimeError(f'Archive content mismatch: {entry["path"]}')
            if file_digest(sources[entry['path']]) != entry['sha256']:
                raise RuntimeError(f'Source changed during packaging: {entry["path"]}')
        if bundle.read('crawler/.env') != (ROOT / '.env').read_bytes():
            raise RuntimeError('Environment file identity check failed.')
        if bundle.read('crawler/PACKAGE_MANIFEST.json') != manifest_data:
            raise RuntimeError('Manifest identity check failed.')
    staging.replace(archive)
    (OUT / '文件清单.json').write_bytes(manifest_data)
    zip_sha = file_digest(archive)
    (OUT / (archive.name + '.sha256')).write_text(zip_sha + '  ' + archive.name + '\n', encoding='ascii')
    report = {
        'archive': archive.name, 'bytes': archive.stat().st_size,
        'mib': round(archive.stat().st_size / 1024**2, 2),
        'file_count': len(entries) + 1, 'sha256': zip_sha,
        'crc_ok': True, 'all_file_sha256_ok': True, 'real_env_byte_identical': True,
        'required_resources_present': True, 'runtime_and_dependencies_excluded': True,
    }
    (OUT / '打包校验.json').write_bytes(json_bytes(report))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

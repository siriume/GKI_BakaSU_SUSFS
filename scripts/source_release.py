"""Store pristine, commit-locked repo checkouts in GitHub Release assets."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from source_snapshot import verify_checkout
from source_git_seed import BUNDLE, create_seed_bundle, restore_seed_bundle

PART_LIMIT = 2 * 1024**3 - 1  # Hard cap: strictly below GitHub's 2 GiB asset limit.
SAFE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,230}$')


def safe_name(value):
    if not SAFE_NAME.fullmatch(value):
        raise ValueError(f'Invalid asset name: {value!r}')
    return value


def target_name(android, kernel, sublevel, patch_level, revision):
    for value, pattern in [(android, r'android\d+'), (kernel, r'\d+\.\d+'),
                           (sublevel, r'\d+'), (patch_level, r'lts|\d{4}-\d{2}'),
                           (revision, r'(?:r\d+)?')]:
        if not re.fullmatch(pattern, value):
            raise ValueError(f'Invalid source target: {value!r}')
    if patch_level == 'lts':
        return f'{android}-{kernel}.{sublevel}-lts'
    return f'{android}-{kernel}.{sublevel}-{patch_level}' + (f'-{revision}' if revision else '')


def index_name(target, epoch, digest):
    safe_name(target)
    safe_name(epoch)
    return safe_name(f'{target}-{epoch}.json')


def manifest_digest(locked, gcc_sha):
    return hashlib.sha256((locked + gcc_sha.lower()).encode()).hexdigest()


def variant_index(marker, include_history=False):
    suffix = '-with-history' if include_history else ''
    return marker.removesuffix('.json') + suffix + '.json'


def validate_identity(metadata, expected_digest=''):
    if metadata.get('schema') != 1:
        raise ValueError('Unsupported source archive schema')
    gcc_sha = metadata.get('gcc_sha', '')
    if gcc_sha and not re.fullmatch(r'[a-f0-9]{40}', gcc_sha):
        raise ValueError('Invalid GCC revision')
    actual = manifest_digest(metadata['locked'], gcc_sha)
    if actual != metadata.get('digest') or (expected_digest and actual != expected_digest):
        raise ValueError('Source archive identity does not match its locked manifest')


class NoAssetRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        # The signed CDN URL needs no GitHub token. Never forward it to the CDN.
        return None


def signed_asset_url(repository, asset_id):
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if not token:
        token = subprocess.check_output(['gh', 'auth', 'token'], text=True).strip()
    request = Request(
        f'https://api.github.com/repos/{repository}/releases/assets/{asset_id}?download={time.time_ns()}',
        headers={'Accept': 'application/octet-stream', 'Authorization': f'Bearer {token}',
                 'User-Agent': 'gki-source-release'})
    try:
        with build_opener(NoAssetRedirect()).open(request, timeout=30):
            raise RuntimeError('GitHub did not return a signed asset download URL')
    except HTTPError as error:
        location = error.headers.get('Location', '')
        status = error.code
        error.close()
        parsed = urlparse(location)
        if status not in (301, 302, 303, 307, 308) or parsed.scheme != 'https' \
                or parsed.hostname not in {'release-assets.githubusercontent.com',
                                           'objects.githubusercontent.com'} \
                or parsed.username or parsed.password:
            raise RuntimeError(f'Cannot resolve Release asset {asset_id}: HTTP {status}') from None
        return location


class ReleaseStore:
    def __init__(self, repository, tag, description='Pristine sources'):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
            raise ValueError('Invalid GitHub repository')
        self.repository = repository
        self.tag = safe_name(tag)
        self.description = description

    def gh(self, *args, missing_ok=False):
        for attempt in range(3):
            result = subprocess.run(['gh', *args], text=True, capture_output=True)
            if result.returncode == 0:
                return result.stdout
            if missing_ok and 'HTTP 404' in result.stderr:
                return None
            if 'already_exists' in result.stderr or 'already exists' in result.stderr:
                break
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
        raise RuntimeError(f'GitHub Release operation failed: {result.stderr.strip()}')

    def release(self):
        text = self.gh('api', f'repos/{self.repository}/releases/tags/{self.tag}', missing_ok=True)
        return json.loads(text) if text is not None else None

    def assets(self):
        release = self.release()
        if release is None:
            return []
        pages = json.loads(self.gh('api',
            f'repos/{self.repository}/releases/{release["id"]}/assets?per_page=100',
            '--paginate', '--slurp'))
        return [asset for page in pages for asset in page]

    def read_metadata(self, name):
        safe_name(name)
        asset = next((item for item in self.assets() if item['name'] == name), None)
        if asset is None:
            return None
        if asset['size'] > 4 * 1024 * 1024:
            raise ValueError('Source index is unexpectedly large')
        print(f'Reading Release index into memory: {self.tag}/{name}', flush=True)
        content = self.gh('api', f'repos/{self.repository}/releases/assets/{asset["id"]}',
                          '--header', 'Accept: application/octet-stream', missing_ok=True)
        if content is None:
            return None
        if len(content.encode('utf-8')) > 4 * 1024 * 1024:
            raise ValueError('Source index is unexpectedly large')
        return json.loads(content)

    def download(self, name, destination, missing_ok=False):
        safe_name(name)
        asset = next((item for item in self.assets() if item['name'] == name), None)
        if asset is None:
            if missing_ok:
                return False
            raise RuntimeError(f'Release asset is missing: {self.tag}/{name}')
        # Use the exact asset from the paginated listing. A second name lookup
        # through `gh release download --pattern` can see a different asset list.
        endpoint = f'repos/{self.repository}/releases/assets/{asset["id"]}'
        print(f'Downloading Release asset: {self.tag}/{name}', flush=True)
        for attempt in range(3):
            if not name.endswith('.json'):
                if not shutil.which('aria2c'):
                    raise RuntimeError('aria2c is required for parallel Release downloads')
                try:
                    url = signed_asset_url(self.repository, asset['id'])
                    result = subprocess.run(['aria2c', '--split=16', '--max-connection-per-server=16',
                        '--min-split-size=1M', '--file-allocation=none', '--allow-overwrite=true',
                        '--auto-file-renaming=false', '--max-tries=3', '--retry-wait=3',
                        '--connect-timeout=20', '--timeout=60', '--summary-interval=0',
                        '--console-log-level=warn', '--download-result=hide',
                        '--dir', str(destination.parent), '--out', destination.name, url],
                        capture_output=True, text=True)
                    if result.returncode == 0:
                        return True
                    detail = (result.stderr or result.stdout).strip().replace(url, '<signed asset URL>')
                    error = f'aria2c exit {result.returncode}: {detail}'
                except (OSError, RuntimeError) as failure:
                    error = str(failure)
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise RuntimeError(f'Release asset download failed: {self.tag}/{name}: {error}')
            # Stream binary output to disk; source archives can approach 2 GiB.
            with destination.open('wb') as output:
                result = subprocess.run(['gh', 'api', endpoint,
                    '--header', 'Accept: application/octet-stream'],
                    stdout=output, stderr=subprocess.PIPE, text=True)
            if result.returncode == 0:
                return True
            destination.unlink(missing_ok=True)
            if missing_ok and 'HTTP 404' in result.stderr:
                return False
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
        raise RuntimeError(f'Release asset download failed: {self.tag}/{name}: '
                           f'{result.stderr.strip()}')

    def ensure_release(self):
        if self.release() is not None:
            return
        try:
            self.gh('release', 'create', self.tag, '--repo', self.repository,
                    '--target', os.environ.get('GITHUB_REF_NAME', 'main'),
                    '--title', f'{self.description}: {self.tag}', '--prerelease', '--latest=false',
                    '--notes', f'Automatically maintained {self.description.lower()}. JSON indexes are uploaded '
                    'only after all archive parts are available. Keep referenced parts together.')
        except RuntimeError:
            # A concurrent build may have created the same release.
            if self.release() is None:
                raise

    def upload(self, path):
        self.ensure_release()
        # In particular, completion indexes must be create-only: a concurrent
        # publisher must not replace the winner's index after reading a miss.
        self.gh('release', 'upload', self.tag, str(path), '--repo', self.repository)

    def delete_asset(self, name):
        safe_name(name)
        for asset in self.assets():
            if asset['name'] == name:
                self.gh('api', '--method', 'DELETE',
                        f'repos/{self.repository}/releases/assets/{asset["id"]}', missing_ok=True)
                return

    def has_parts(self, parts):
        available = {asset['name']: asset['size'] for asset in self.assets()}
        return bool(parts) and all(available.get(part['name']) == part['size'] for part in parts)


def split_stream(stream, work, prefix, limit=PART_LIMIT):
    limit = min(limit, PART_LIMIT)
    if limit <= 0:
        raise ValueError('Archive part size must be positive')
    parts = []
    while True:
        first = stream.read(min(8 * 1024 * 1024, limit))
        if not first:
            break
        name = safe_name(f'{prefix}.tar.zst.part{len(parts):04d}')
        checksum = hashlib.sha256()
        size = 0
        with (work / name).open('wb') as output:
            chunk = first
            while chunk:
                output.write(chunk)
                checksum.update(chunk)
                size += len(chunk)
                if size == limit:
                    break
                chunk = stream.read(min(8 * 1024 * 1024, limit - size))
        parts.append({'name': name, 'size': size, 'sha256': checksum.hexdigest()})
    if not parts:
        raise ValueError('Refusing to publish an empty archive')
    if len(parts) == 1:
        name = safe_name(f'{prefix}.tar.zst')
        (work / parts[0]['name']).replace(work / name)
        parts[0]['name'] = name
    return parts


def archive_tree(root, work, prefix, exclude_gcc=False, exclude_history=False, seed_git=False,
                 *, part_limit=PART_LIMIT, compression=6):
    command = ['tar', '-C', str(root)]
    if exclude_gcc:
        command += ['--exclude=./gcc']
    if exclude_history:
        # Match metadata directories, .git files and .git symlinks at any depth.
        # Keep ordinary versioned files such as .gitignore and .gitmodules.
        command += ['--exclude=.repo', '--exclude=.git']
    command += ['-cf', '-', '.']
    if seed_git:
        create_seed_bundle(root, work / BUNDLE, exclude_gcc)
        command += ['-C', str(work), BUNDLE]
    # Never print binary archive data. Both subprocesses must finish successfully.
    with subprocess.Popen(command, stdout=subprocess.PIPE) as tar:
        with subprocess.Popen(['zstd', '-T0', f'-{compression}', '-c'], stdin=tar.stdout,
                              stdout=subprocess.PIPE) as zstd:
            tar.stdout.close()
            try:
                parts = split_stream(zstd.stdout, work, prefix, part_limit)
            except BaseException:
                zstd.kill()
                tar.kill()
                raise
            finally:
                zstd.stdout.close()
            zstd_status = zstd.wait()
        tar_status = tar.wait()
    if tar_status or zstd_status:
        raise RuntimeError(f'Archive creation failed: tar={tar_status}, zstd={zstd_status}')
    return parts


def assemble_parts(store, parts, output):
    if not isinstance(parts, list) or not parts:
        raise ValueError('Archive has no parts')
    names = set()
    for part in parts:
        name = safe_name(part['name'])
        if name in names or not re.fullmatch(r'[a-f0-9]{64}', part['sha256']) \
                or not isinstance(part['size'], int) or not 0 < part['size'] <= PART_LIMIT:
            raise ValueError('Invalid archive part descriptor')
        names.add(name)
        if output.parent / name == output:
            raise ValueError('Archive part collides with output')

    def download_verified(part):
        path = output.parent / part['name']
        store.download(part['name'], path)
        checksum = hashlib.sha256()
        size = 0
        with path.open('rb') as source:
            while chunk := source.read(8 * 1024 * 1024):
                checksum.update(chunk)
                size += len(chunk)
        if size != part['size'] or checksum.hexdigest() != part['sha256']:
            raise ValueError(f'Archive checksum mismatch: {part["name"]}')
        return path

    try:
        with ThreadPoolExecutor(max_workers=min(4, len(parts))) as pool:
            futures = [pool.submit(download_verified, part) for part in parts]
            if len(parts) == 1:
                futures[0].result().replace(output)
            else:
                with output.open('wb') as combined:
                    for future in futures:
                        with future.result().open('rb') as source:
                            shutil.copyfileobj(source, combined, 8 * 1024 * 1024)
                        future.result().unlink()
    finally:
        for name in names:
            (output.parent / name).unlink(missing_ok=True)


def discard_unreferenced_uploads(store, parts, winner):
    """Delete only this attempt's unique payloads not referenced by the index."""
    referenced = {part['name'] for part in winner['parts']}
    for part in parts:
        if part['name'] not in referenced:
            try:
                store.delete_asset(part['name'])
                print(f'Removed redundant upload: {part["name"]}', flush=True)
            except (RuntimeError, OSError) as error:
                # The winning archive remains usable even if cleanup is denied.
                print(f'Could not remove redundant upload {part["name"]}: {error}', file=sys.stderr)


def publish_archive(store, root, marker, metadata, exclude_gcc=False, exclude_history=False,
                    seed_git=False, *, archive_options=None):
    existing = store.read_metadata(marker)
    if existing is not None:
        return existing
    with tempfile.TemporaryDirectory(prefix='source-pack-') as directory:
        work = Path(directory)
        # Distinct payload names prevent concurrent builders from replacing parts
        # referenced by another builder's completion marker.
        prefix = marker.removesuffix('.json')
        if metadata.get('digest') and metadata['digest'] not in prefix:
            prefix += '-' + metadata['digest'][:16]
        prefix += '-' + uuid.uuid4().hex[:12]
        options = dict(archive_options or {})
        if seed_git or exclude_history:
            options['exclude_history'] = True
        if seed_git:
            options['seed_git'] = True
        parts = archive_tree(root, work, prefix, exclude_gcc, **options)
        # Compression can take minutes; avoid uploading if another job finished
        # publishing the same target while we were packing it.
        existing = store.read_metadata(marker)
        if existing is not None:
            return existing
        attempted = []
        try:
            for part in parts:
                print(f'Uploading {part["name"]} ({part["size"] / 1024**2:.1f} MiB)', flush=True)
                attempted.append(part)
                store.upload(work / part['name'])
                (work / part['name']).unlink()
        except (RuntimeError, OSError):
            # No index has been uploaded for this attempt.
            discard_unreferenced_uploads(store, attempted, {'parts': []})
            raise
        existing = store.read_metadata(marker)
        if existing is not None:
            discard_unreferenced_uploads(store, parts, existing)
            return existing
        metadata = {**metadata, 'parts': parts}
        path = work / marker
        path.write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
        try:
            store.upload(path)
        except RuntimeError:
            # The API atomically rejects a duplicate index name. Also handle a
            # lost success response: never delete payloads the index references.
            winner = store.read_metadata(marker)
            if winner is None:
                raise
            discard_unreferenced_uploads(store, parts, winner)
            return winner
        return metadata


def extract_archive(archive, destination):
    destination.mkdir(parents=True, exist_ok=True)
    subprocess.run(['tar', '--zstd', '-xf', str(archive), '-C', str(destination)], check=True)


def restore_archive(store, parts, destination, work):
    with tempfile.TemporaryDirectory(prefix='download-', dir=work) as directory:
        archive = Path(directory) / 'archive.tar.zst'
        assemble_parts(store, parts, archive)
        extract_archive(archive, destination)


def cleanup_lts_archives(store, android, kernel, keep):
    """Remove older LTS source snapshots (including legacy digest-named ones)."""
    patterns = [
        re.compile(rf'^{re.escape(android)}-{re.escape(kernel)}\.\d+-lts-v\d+(?:-with-history)?\.json$'),
        re.compile(rf'^{re.escape(android)}-{re.escape(kernel)}-lts-v\d+-[a-f0-9]{{64}}(?:-with-history)?\.json$'),
    ]
    try:
        assets = store.assets()
        keep_metadata = store.read_metadata(keep)
    except (RuntimeError, OSError) as error:
        print(f'Could not inspect old LTS snapshots: {error}', file=sys.stderr)
        return
    keep_parts = {part.get('name') for part in (keep_metadata or {}).get('parts', [])}
    for asset in assets:
        name = asset.get('name', '')
        if name == keep or not any(pattern.fullmatch(name) for pattern in patterns):
            continue
        metadata = None
        try:
            metadata = store.read_metadata(name)
        except (RuntimeError, OSError):
            pass
        try:
            store.delete_asset(name)
            print(f'Removed old LTS source index: {name}', flush=True)
        except (RuntimeError, OSError) as error:
            print(f'Could not remove old LTS source index {name}: {error}', file=sys.stderr)
            continue
        for part in (metadata or {}).get('parts', []):
            part_name = part.get('name')
            if not part_name or part_name in keep_parts:
                continue
            try:
                store.delete_asset(part_name)
                print(f'Removed old LTS source part: {part_name}', flush=True)
            except (RuntimeError, OSError) as error:
                print(f'Could not remove old LTS source part {part_name}: {error}', file=sys.stderr)


def publish_snapshot(store, gcc_store, root, marker, metadata, include_history=False):
    validate_identity(metadata)
    verify_checkout(metadata['locked'], root, metadata['gcc_sha'])
    exported = {key: value for key, value in metadata.items() if key != 'parts'}
    exported['git_metadata'] = include_history
    if not include_history:
        exported['git_seed_version'] = 1
    gcc_sha = metadata['gcc_sha']
    if gcc_sha:
        gcc_marker = variant_index(f'gcc-{gcc_sha}-v1.json', include_history)
        gcc_metadata = {'schema': 1, 'gcc_sha': gcc_sha, 'git_metadata': include_history}
        if not include_history:
            gcc_metadata['git_seed_version'] = 1
        publish_archive(gcc_store, root / 'gcc', gcc_marker, gcc_metadata,
                        exclude_history=not include_history, seed_git=not include_history)
        exported['gcc_index'] = gcc_marker
    return publish_archive(store, root, variant_index(marker, include_history), exported,
                           exclude_gcc=True, exclude_history=not include_history,
                           seed_git=not include_history)




def restore_snapshot(store, gcc_store, marker, root, locked_path, expected_digest='',
                     metadata_only=False, expected_target=''):
    metadata = store.read_metadata(marker)
    if metadata is None:
        print(f'Release archive not found: {store.tag if isinstance(store, ReleaseStore) else "test"}/{marker}')
        return None
    validate_identity(metadata, expected_digest)
    if metadata.get('git_metadata') is False and metadata.get('git_seed_version') != 1:
        raise ValueError('History-free comparison archives cannot be restored as verified Git checkouts')
    if expected_target and metadata.get('target') != expected_target:
        raise ValueError('Source archive target does not match the requested version')
    gcc_sha = metadata['gcc_sha']
    gcc_index = metadata.get('gcc_index', f'gcc-{gcc_sha}-v1.json')

    def read_gcc_metadata():
        gcc = gcc_store.read_metadata(gcc_index)
        if gcc is None or gcc.get('gcc_sha') != gcc_sha:
            print('GCC archive missing; source synchronization is required', flush=True)
            return None
        return gcc

    if metadata_only:
        if gcc_sha and read_gcc_metadata() is None:
            return None
        print(f'Complete Release archive already exists: {marker}; skipping download')
        return metadata
    # Extract and verify in isolation before replacing the initialized checkout.
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.source-restore-', dir=root.parent) as directory:
        work = Path(directory)
        staging = work / 'checkout'
        staging.mkdir()

        def restore_gcc():
            gcc = read_gcc_metadata()
            if gcc is not None:
                restore_archive(gcc_store, gcc['parts'], staging / 'gcc', work)
            return gcc

        print('Source index ready; starting source restore alongside GCC index/restore', flush=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            source_restore = pool.submit(restore_archive, store, metadata['parts'], staging, work)
            gcc_restore = pool.submit(restore_gcc) if gcc_sha else None
            source_restore.result()
            gcc = gcc_restore.result() if gcc_restore is not None else None
        if gcc_sha and gcc is None:
            return None
        if metadata.get('git_metadata') is False:
            restore_seed_bundle(staging)
        if gcc_sha:
            if gcc.get('git_metadata') is False:
                if gcc.get('git_seed_version') != 1:
                    raise ValueError('GCC archive lacks required current-commit metadata')
                restore_seed_bundle(staging / 'gcc')
        verify_checkout(metadata['locked'], staging, gcc_sha)
        if root.is_symlink():
            raise ValueError('Refusing to replace a symlink checkout')
        if root.exists():
            # Only repo init and optional GCC restoration may precede this step.
            if any(p.name not in {'.repo', 'gcc'} for p in root.iterdir()):
                raise ValueError('Refusing to replace a populated source checkout')
            shutil.rmtree(root)
        staging.replace(root)
    locked_path.write_text(metadata['locked'], encoding='utf-8')
    print(f'Restored pristine sources from Release: {marker}')
    return metadata


def write_outputs(**values):
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a', encoding='utf-8') as output:
            for name, value in values.items():
                output.write(f'{name}={value}\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['restore', 'save', 'names', 'restore-gcc'])
    parser.add_argument('--android', required=True)
    parser.add_argument('--kernel', required=True)
    parser.add_argument('--sublevel', required=True)
    parser.add_argument('--patch', required=True)
    parser.add_argument('--revision', default='')
    parser.add_argument('--epoch', default='v1')
    parser.add_argument('--root', type=Path)
    parser.add_argument('--locked', type=Path)
    parser.add_argument('--digest', default='')
    parser.add_argument('--gcc-sha', default='')
    parser.add_argument('--release-tag', default='')
    parser.add_argument('--include-history', action='store_true',
                        help='Opt in to full Git metadata instead of lightweight source snapshots')
    parser.add_argument('--metadata-only', action='store_true',
                        help='Updater: skip downloads when the complete archive already exists')
    args = parser.parse_args()
    target = target_name(args.android, args.kernel, args.sublevel, args.patch, args.revision)
    tag = f'source-{args.android}-{args.kernel}'
    if args.command == 'names':
        write_outputs(target=target, tag=tag)
        return
    if args.root is None or args.locked is None:
        parser.error('--root and --locked are required')
    # All callers use a generated, dedicated checkout directly inside the workspace.
    workspace = Path(os.environ['GITHUB_WORKSPACE']).resolve()
    expected_root = workspace / f'{args.android}-{args.kernel}-{args.sublevel}'
    if args.root.resolve() != expected_root or args.root.is_symlink():
        raise ValueError('Source checkout must be the generated workspace directory')
    repository = os.environ['GITHUB_REPOSITORY']
    store = ReleaseStore(repository, tag)
    gcc_store = ReleaseStore(repository, 'source-toolchains')
    if args.command == 'restore-gcc':
        if not args.gcc_sha:
            return
        if not re.fullmatch(r'[a-f0-9]{40}', args.gcc_sha):
            raise ValueError('Invalid GCC commit')
        metadata = gcc_store.read_metadata(variant_index(f'gcc-{args.gcc_sha}-v1.json', args.include_history))
        if metadata is not None and metadata.get('gcc_sha') == args.gcc_sha:
            with tempfile.TemporaryDirectory(prefix='gcc-download-') as directory:
                archive = Path(directory) / 'gcc.tar.zst'
                assemble_parts(gcc_store, metadata['parts'], archive)
                extract_archive(archive, args.root / 'gcc')
                if metadata.get('git_metadata') is False:
                    if metadata.get('git_seed_version') != 1:
                        raise ValueError('GCC archive lacks required current-commit metadata')
                    restore_seed_bundle(args.root / 'gcc')
            print('Restored shared GCC toolchain from Release')
        return
    marker = index_name(target, args.epoch, args.digest)
    if args.command == 'restore':
        selected_marker = variant_index(marker, args.include_history)
        metadata = restore_snapshot(store, gcc_store, selected_marker, args.root, args.locked,
                                    '', args.metadata_only, target)
        write_outputs(hit='true' if metadata else 'false',
                      digest=metadata['digest'] if metadata else '',
                      gcc_sha=metadata['gcc_sha'] if metadata else '')
        return 0 if metadata else 3
    locked = args.locked.read_text(encoding='utf-8')
    metadata = {'schema': 1, 'target': target, 'locked': locked,
                'digest': args.digest, 'gcc_sha': args.gcc_sha,
                'release_tag': args.release_tag}
    validate_identity(metadata)
    verify_checkout(locked, args.root, args.gcc_sha)
    makefile = (args.root / 'common' / 'Makefile').read_text(encoding='utf-8')
    actual_sublevel = re.search(r'^SUBLEVEL\s*=\s*(\d+)', makefile, re.M).group(1)
    metadata['kernel'] = f'{args.kernel}.{actual_sublevel}'
    publish_snapshot(store, gcc_store, args.root, marker, metadata, args.include_history)
    selected_marker = variant_index(marker, args.include_history)
    if args.patch == 'lts':
        cleanup_lts_archives(store, args.android, args.kernel, selected_marker)
    print(f'Pristine source archive is available in Release {tag}: {selected_marker}')


if __name__ == '__main__':
    try:
        sys.exit(main() or 0)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'Source Release error: {error}', file=sys.stderr)
        sys.exit(1)

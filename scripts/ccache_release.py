"""Publish and restore ccache snapshots using the source Release archive format."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from source_release import ReleaseStore, publish_archive, restore_archive, safe_name, write_outputs


CCACHE_PART_LIMIT = 2037 * 1024**2  # 1.99 GiB, rounded down to whole MiB.
CCACHE_SCHEMA = 1
INDEX_PATTERN = r'-[0-9]+-[0-9]+\.json'


def cache_indexes(store, family):
    if not family:
        return
    assets = sorted(store.assets(), key=lambda asset: asset['id'], reverse=True)
    pattern = re.compile(re.escape(family) + INDEX_PATTERN)
    for asset in assets:
        if pattern.fullmatch(asset['name']):
            yield asset['name']


def replace_cache(root, destination):
    if root.is_symlink() or root.is_file():
        root.unlink()
    elif root.exists():
        shutil.rmtree(root)
    destination.replace(root)


def restore_cache(store, root, family):
    for candidate in cache_indexes(store, family):
        try:
            metadata = store.read_metadata(candidate)
            if metadata is None:
                continue
            if metadata.get('schema') != CCACHE_SCHEMA or metadata.get('marker') != candidate:
                raise ValueError('Invalid ccache index')
            # Restore beside the final directory. An incomplete extract never becomes live.
            with tempfile.TemporaryDirectory(prefix='ccache-restore-', dir=root.parent) as directory:
                work = Path(directory)
                destination = work / 'cache'
                restore_archive(store, metadata['parts'], destination, work)
                replace_cache(root, destination)
            print(f'Restored ccache from {store.tag}/{candidate}', flush=True)
            return True
        except (KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f'::warning::Unable to restore ccache index {candidate}: {error}', flush=True)
    print('No usable ccache snapshot found.', flush=True)
    return False


def prune_cache_family(store, family, keep):
    """Keep only the newest snapshot for this KMI/config/source family."""
    if not family:
        return
    pattern = re.compile(re.escape(family) + r'-[0-9]+-[0-9]+\.json')
    try:
        assets = sorted(store.assets(), key=lambda asset: asset.get('id', 0), reverse=True)
    except (RuntimeError, OSError) as error:
        print(f'::warning::Could not list old ccache snapshots: {error}', flush=True)
        return
    try:
        keep_metadata = store.read_metadata(keep)
    except (RuntimeError, OSError) as error:
        keep_metadata = None
        print(f'::warning::Could not read saved ccache index {keep}: {error}', flush=True)
    keep_parts = {part.get('name') for part in (keep_metadata or {}).get('parts', [])}
    for asset in assets:
        name = asset.get('name', '')
        if name == keep or not pattern.fullmatch(name):
            continue
        metadata = None
        try:
            metadata = store.read_metadata(name)
        except (RuntimeError, OSError):
            pass
        try:
            store.delete_asset(name)
            print(f'Removed old ccache index: {name}', flush=True)
        except (RuntimeError, OSError) as error:
            print(f'::warning::Could not remove old ccache index {name}: {error}', flush=True)
            continue
        for part in (metadata or {}).get('parts', []):
            part_name = part.get('name')
            if not part_name or part_name in keep_parts:
                continue
            try:
                store.delete_asset(part_name)
                print(f'Removed old ccache part: {part_name}', flush=True)
            except (RuntimeError, OSError) as error:
                print(f'::warning::Could not remove old ccache part {part_name}: {error}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('restore', 'save'))
    parser.add_argument('tag', type=safe_name)
    parser.add_argument('name', type=safe_name,
                        help='family prefix for restore, or index marker for save')
    parser.add_argument('family', nargs='?', default='',
                        help='family prefix for pruning older snapshots on save')
    args = parser.parse_args()

    root = Path.home() / '.ccache'
    store = ReleaseStore(os.environ['GITHUB_REPOSITORY'], args.tag, 'ccache build cache')
    if args.operation == 'restore':
        write_outputs(restored=str(restore_cache(store, root, args.name)).lower())
    else:
        publish_archive(store, root, args.name, {'schema': CCACHE_SCHEMA, 'marker': args.name},
                        archive_options={'part_limit': CCACHE_PART_LIMIT, 'compression': 1})
        prune_cache_family(store, args.family, args.name)


if __name__ == '__main__':
    main()
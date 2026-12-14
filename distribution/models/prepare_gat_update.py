#!/usr/bin/env python3
"""Build the matched October GAT checkpoint and preprocessing as one model pack."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import zipfile

from catalog import digest

APP = Path(__file__).resolve().parents[2]
SOURCE_COMMIT = '07926c5365893d1ebf22e7a46048db6720a5cfcd'
VERSION = '20261029-v1'
FILES = {
    'best_model.pt': 'a9ea658322a68318f6aaa524ec955cc5b7bc522d09f6d4c4d0031b2f6af83cf7',
    'train_config.json': 'fcc11bb89f3c7e21f2f979aa6dd8e41a2959bc04f9970d216cf4f71094eda3e1',
}


def build(source, checkpoint, output):
    for name, expected in FILES.items():
        if digest(checkpoint / name) != expected:
            raise ValueError(f'{name} does not match the October 29 training run.')
    tracked = subprocess.check_output(['git', '-C', str(source), 'archive', SOURCE_COMMIT])
    payload = {}
    with tarfile.open(fileobj=io.BytesIO(tracked)) as archive:
        for member in archive.getmembers():
            if member.isfile():
                payload['source/GAT-NeuroPAL/' + member.name] = archive.extractfile(member).read()
    source_prefix = 'source/GAT-NeuroPAL/'
    manifest = dict(schema_version=1, source_commit=SOURCE_COMMIT, version=VERSION,
                    checkpoint_epoch=406, checkpoint_sha256=FILES['best_model.pt'],
                    reference_sha256=hashlib.sha256(
                        payload[source_prefix + 'utils/reference_foreground.npz']
                    ).hexdigest())
    payload[source_prefix + 'neuropal_gat_volume.json'] = (
        json.dumps(manifest, indent=2) + '\n'
    ).encode()
    payload[source_prefix + 'run_app_volume_inference.py'] = (APP / '+Wrapper/gat_volume.py').read_bytes()
    for name in FILES:
        payload['models/gat/' + name] = (checkpoint / name).read_bytes()
    payload['START_HERE.md'] = (Path(__file__).with_name('GAT_UPDATE.md')).read_bytes()
    payload['SHA256SUMS'] = ''.join(
        f'{hashlib.sha256(value).hexdigest()}  {name}\n' for name, value in sorted(payload.items())
    ).encode()

    with zipfile.ZipFile(output, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in sorted(payload.items()):
            archive.writestr(zipfile.ZipInfo(name), value, compress_type=zipfile.ZIP_DEFLATED)
    return dict(
        id='gat', file=output.name, version=VERSION, bytes=output.stat().st_size,
        sha256=digest(output), unpacked_bytes=sum(map(len, payload.values())), source_commit=SOURCE_COMMIT,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='Git checkout containing the pinned research commit')
    parser.add_argument('--checkpoint', type=Path, required=True, help='Folder with the October 29 checkpoint and config')
    parser.add_argument('--output', type=Path, required=True, help='New ZIP path')
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.checkpoint, args.output), indent=2))


if __name__ == '__main__':
    main()

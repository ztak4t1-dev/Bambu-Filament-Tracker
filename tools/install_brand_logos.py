"""Install the selected manufacturer PNGs at build time, never on a dashboard request."""

import hashlib
import io
from pathlib import Path
import re
from urllib.request import urlopen
from zipfile import ZipFile


REVISION = '999409cc6bb29c0957500ac6e11e245072cbbe90'
URL = 'https://codeload.github.com/MarksMakerSpace/filament-profiles/zip/' + REVISION
# Hash the sorted filenames and individual file digests. GitHub can repackage
# the zip without changing any of the actual artwork.
EXPECTED = '389f62c59d2a6e5fe36fc3d87fc742703b385f34d7c7a82d5c832a2b87eacb20'
STATIC = Path(__file__).resolve().parents[1] / 'static'


def selected_files():
    catalog = (STATIC / 'brand-catalog.js').read_text(encoding='utf-8')
    return sorted(re.findall(r"""file: ['"]marks/(web/[a-z0-9-]+\.png)['"]""", catalog))


def verify(images):
    digest = hashlib.sha256()
    for name, data in sorted(images.items()):
        if not data.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError(f'Invalid PNG: {name}')
        digest.update(name.encode() + b'\0' + hashlib.sha256(data).digest())
    if digest.hexdigest() != EXPECTED:
        raise ValueError(f'Unexpected logo selection or artwork: {digest.hexdigest()}')


def install():
    with urlopen(URL, timeout=60) as response, ZipFile(io.BytesIO(response.read())) as archive:
        images = {name: archive.read(f'filament-profiles-{REVISION}/logos/{name}')
                  for name in selected_files()}
    verify(images)
    for name, data in images.items():
        path = STATIC / 'brands' / 'marks' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    print(f'Installed {len(images)} verified manufacturer logos.')


if __name__ == '__main__':
    install()

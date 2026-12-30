"""Copies photos from the Google Drive folder and gets them ready for the website.

Every photo becomes two JPEGs (a small one for the wall, a large one for full
screen) with location and other hidden data removed. Photos that have not
changed are reused from the cache folder. The finished site goes in "public".
"""
import io, json, os, re, shutil, sys
from pathlib import Path
import numpy as np
import tifffile
from PIL import Image, ImageCms, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()
Image.MAX_IMAGE_PIXELS = 400_000_000      # film scans can be very large
FULL, THUMB = 2400, 700                   # longest side when opened; width on the wall
VERSION = 'v1'                            # change this to redo every photo
API = 'https://www.googleapis.com/drive/v3/files'
CACHE, OUT, SITE = Path('cache'), Path('public'), Path('site')
TYPES = {'.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif', '.tif', '.tiff'}


def connect():
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials
    info = json.loads(os.environ['GOOGLE_KEY'])
    return AuthorizedSession(Credentials.from_service_account_info(
        info, scopes=['https://www.googleapis.com/auth/drive.readonly']))


def list_photos(web, folder):
    files, page = [], None
    while True:
        params = {'q': f"'{folder}' in parents and trashed = false", 'pageSize': 1000, 'orderBy': 'name',
                  'fields': 'nextPageToken,files(id,name,md5Checksum)'}
        if page:
            params['pageToken'] = page
        r = web.get(API, params=params, timeout=60)
        r.raise_for_status()
        data = r.json()
        files += data['files']
        page = data.get('nextPageToken')
        if not page:
            return [f for f in files if Path(f['name']).suffix.lower() in TYPES and f.get('md5Checksum')]


def open_tiff(data):
    """TIFF scans come in kinds the usual reader can't open or gets wrong, such as 16-bit colour."""
    with tifffile.TiffFile(io.BytesIO(data)) as t:
        page = t.pages[0]
        a, icc = page.asarray(), page.tags.get('InterColorProfile')
        turn, kind = page.tags.get('Orientation'), page.photometric.name
        planar = a.ndim == 3 and getattr(page.planarconfig, 'name', '') == 'SEPARATE'
    if kind not in ('RGB', 'MINISBLACK', 'MINISWHITE', 'YCBCR'):
        raise ValueError(f'unsupported TIFF colour type {kind}')
    if planar:
        a = np.moveaxis(a, 0, -1)
    if a.dtype == np.uint16:
        a = ((a.astype(np.uint32) + 128) // 257).astype(np.uint8)
    elif a.dtype != np.uint8:
        raise ValueError(f'unsupported TIFF pixel type {a.dtype}')
    if a.ndim == 3:
        a = a[..., 0] if a.shape[2] < 3 else a[..., :3]
    if kind == 'MINISWHITE':
        a = 255 - a
    im = Image.fromarray(np.ascontiguousarray(a))
    if icc:
        im.info['icc_profile'] = bytes(icc.value)
    if turn:
        im.getexif()[274] = int(turn.value)
    return im


def load(data, name):
    if Path(name).suffix.lower() in ('.tif', '.tiff'):
        try:
            im = open_tiff(data)
        except Exception as first:
            try:
                im = Image.open(io.BytesIO(data)); im.load()
            except Exception:
                raise first
            if im.mode.startswith(('I', 'F')):              # would come out washed out
                raise first
    else:
        im = Image.open(io.BytesIO(data)); im.load()
    icc = im.info.get('icc_profile')
    im = ImageOps.exif_transpose(im)                    # turn it the right way up
    if im.mode in ('RGBA', 'LA', 'PA') or 'transparency' in im.info:
        im = im.convert('RGBA'); base = Image.new('RGBA', im.size, 'black')
        im = Image.alpha_composite(base, im).convert('RGB')
    if icc:                                             # keep colours true on every screen
        try:
            im = ImageCms.profileToProfile(im, ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                                           ImageCms.createProfile('sRGB'), outputMode='RGB')
        except (ImageCms.PyCMSError, OSError):
            pass
    return im.convert('RGB')


def write(im, path, size, quality):
    im = im.resize(size, Image.LANCZOS) if im.size != size else im
    clean = Image.new('RGB', im.size); clean.paste(im)  # pixels only, so no hidden data
    tmp = path.with_suffix('.tmp')
    clean.save(tmp, 'JPEG', quality=quality, optimize=True, progressive=True)
    tmp.replace(path)


def prepare(web, f):
    key = f"{VERSION}-{f['id']}-{f['md5Checksum']}"
    full, thumb = CACHE / f'{key}-full.jpg', CACHE / f'{key}-thumb.jpg'
    if not (full.exists() and thumb.exists()):
        r = web.get(f"{API}/{f['id']}", params={'alt': 'media'}, timeout=300)
        r.raise_for_status()
        im = load(r.content, f['name'])
        k = min(1, FULL / max(im.size))
        write(im, full, (max(1, round(im.width * k)), max(1, round(im.height * k))), 88)
        k = min(1, THUMB / im.width)
        write(im, thumb, (max(1, round(im.width * k)), max(1, round(im.height * k))), 80)
        print('added', f['name'])
    return full, thumb


def main(web=None):
    web = web or connect()
    files = list_photos(web, os.environ['DRIVE_FOLDER'])
    CACHE.mkdir(exist_ok=True)
    shutil.rmtree(OUT, ignore_errors=True)
    shutil.copytree(SITE, OUT)
    for d in ('full', 'thumb'):
        (OUT / 'photos' / d).mkdir(parents=True)
    photos, names, used, failed = [], set(), set(), 0
    for f in files:
        try:
            full, thumb = prepare(web, f)
        except Exception as e:                          # one bad file must not stop the rest
            failed += 1
            print(f"::warning::Skipped {f['name']}: {str(e).split(' for url')[0]}")
            continue
        used |= {full.name, thumb.name}
        stem = re.sub(r'[^A-Za-z0-9_-]+', '-', Path(f['name']).stem).strip('-') or 'photo'
        name, n = f'{stem}.jpg', 2
        while name.lower() in names:
            name, n = f'{stem}-{n}.jpg', n + 1
        names.add(name.lower())
        shutil.copy(full, OUT / 'photos/full' / name)
        shutil.copy(thumb, OUT / 'photos/thumb' / name)
        with Image.open(full) as im:
            photos.append({'name': name, 'w': im.width, 'h': im.height})
    if not photos:
        sys.exit('No usable photos found, so the live site was left as it is.')
    if not failed:                                      # forget photos deleted from Drive
        for p in CACHE.iterdir():
            if p.name not in used:
                p.unlink()
    (OUT / 'photos.json').write_text('[\n' + ',\n'.join(map(json.dumps, photos)) + '\n]')
    print(f'{len(photos)} photos ready, {failed} skipped')


if __name__ == '__main__':
    main()

"""Local Word conversion and exhaustive document visual traversal; no model keys."""
from contextlib import contextmanager
from itertools import groupby, islice
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile
from xml.etree import ElementTree
from fastapi import HTTPException
from avatar.core import config
from avatar.core.performance import measure
from avatar.files.parsing.images import MAX_JPEG_BYTES, jpeg_bytes

RASTER = ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.tif', '.tiff', '.webp')


def pdf_image(path,page):
    return _bounded_page(_render_page(path, page, 1600))


def _bounded_page(data):
    if len(data) > MAX_JPEG_BYTES:
        return jpeg_bytes(io.BytesIO(data))
    return data


def _render_page(path, page, size):
    result=subprocess.run(['pdftoppm','-f',str(page),'-l',str(page),'-singlefile',
        '-scale-to',str(size),'-jpeg',str(path)],stdin=subprocess.DEVNULL,capture_output=True,check=True,timeout=30)
    return result.stdout


def office_runtime():
    root = Path(os.environ.get('AVATAR_OFFICE_RUNTIME') or Path(sys.prefix) / 'share/avatar-office').resolve()
    local = root / 'usr/lib/libreoffice/program'
    binary = shutil.which('libreoffice') or shutil.which('soffice')
    env = {**os.environ, 'SAL_USE_VCLPLUGIN': 'svp', 'OMP_THREAD_LIMIT': '1'}
    if not binary and (local / 'soffice').is_file():
        binary = str(local / 'soffice')
        libs = (root / 'usr/lib').glob('*-linux-gnu')
        env['LD_LIBRARY_PATH'] = os.pathsep.join([str(local), *map(str, libs)])
    if not binary:
        raise ValueError('Word 转换需要 LibreOffice；请安装 libreoffice-writer 或执行 scripts/install_runtime.py office')
    return binary, env


@contextmanager
def converted(path, extension, output):
    binary, env = office_runtime()
    with tempfile.TemporaryDirectory(prefix='avatar-office-') as directory:
        root = Path(directory)
        profile = root / 'profile/user'
        profile.mkdir(parents=True)
        # Each conversion has a fresh profile with macros and link updates disabled.
        (profile / 'registrymodifications.xcu').write_text('''<?xml version="1.0"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>
</oor:items>''')
        source = root / ('source' + extension)
        shutil.copyfile(path, source)
        result = subprocess.run([sys.executable,'-m','avatar.files.parsing.office',binary, '-env:UserInstallation=' + (root/'profile').as_uri(),
            '--headless', '--nologo', '--nodefault', '--norestore', '--nolockcheck',
            '--convert-to', output, '--outdir', str(root), str(source)],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        target = root / ('source.' + output)
        if result.returncode or not target.is_file():
            raise ValueError('Word 转换失败：文件可能已损坏、加密或格式不受支持')
        if target.stat().st_size > 64*1024*1024:
            raise ValueError('Word 转换结果超过 64 MiB 资源上限，未作为完整解析')
        yield target


def word_vectors(path, extension):
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError('Word 原件超过 64 MiB 转换上限')
    vector = True
    if extension == '.docx':
        try:
            with zipfile.ZipFile(path) as archive:
                entries = archive.infolist()
                if len(entries) > 5000 or sum(item.file_size for item in entries) > 64 * 1024 * 1024:
                    raise ValueError('DOCX 解压规模超限')
                if any('vbaproject' in item.filename.lower() for item in entries):
                    raise ValueError('DOCX 不接受宏')
                if archive.getinfo('word/document.xml').file_size > 5 * 1024 * 1024:
                    raise ValueError('DOCX XML 超限')
                names = archive.namelist()
                vector = any(name.startswith(('word/charts/', 'word/diagrams/'))
                             or name.startswith('word/media/') and not name.endswith('/') and Path(name).suffix.lower() not in RASTER
                             or name.startswith('word/') and name.endswith('.xml') and needs_word_render(archive.read(name))
                             for name in names)
        except (zipfile.BadZipFile, KeyError, ElementTree.ParseError):
            raise ValueError('DOCX 文件结构无效') from None
    return vector


def _visual_content(content, resources, reader, vector, seen):
    from pypdf.generic import ContentStream

    if hasattr(resources, 'get_object'):
        resources = resources.get_object()
    objects = resources.get('/XObject', {}) if resources else {}
    if hasattr(objects, 'get_object'):
        objects = objects.get_object()
    point = last_axis = None
    directions = set()
    turns = 0
    shaped = False
    rectangles = []
    bars = {}
    for args, op in content.operations:
        if op == b'INLINE IMAGE' or (vector and op == b'sh'):
            return True
        if op == b'Do' and args and args[0] in objects:
            obj = objects[args[0]].get_object()
            if obj.get('/Subtype') == '/Image':
                return True
            if obj.get('/Subtype') == '/Form' and id(obj) not in seen:
                if len(seen) >= 128:
                    return True  # Render unusually complex form graphs instead of expanding them indefinitely.
                seen.add(id(obj))
                if _visual_content(ContentStream(obj, reader), obj.get('/Resources', resources),
                                   reader, vector, seen):
                    return True
        if not vector:
            continue
        if op in (b'm', b'l', b're') and not all(isinstance(value, (int, float)) for value in args):
            if op != b're':
                point = None
            continue
        if op == b'm' and len(args) == 2:
            shaped |= turns >= 2 and len(directions) == 2
            point, last_axis, turns = tuple(args), None, 0
            directions.clear()
        elif op == b'l' and len(args) == 2 and point:
            dx, dy = args[0]-point[0], args[1]-point[1]
            if dx and dy:
                shaped = True
            elif dx or dy:
                axis = 'x' if dx else 'y'
                directions.add((axis, (dx or dy)>0))
                turns += last_axis is not None and last_axis != axis
                last_axis = axis
            point = tuple(args)
        elif op in (b'c', b'v', b'y'):
            shaped = True
        elif op == b'h':
            turns = 0
        elif op == b're' and len(args) == 4:
            rectangles.append(tuple(args))
        elif op in (b'S', b's', b'f', b'F', b'f*', b'B', b'B*', b'b', b'b*', b'n'):
            if op != b'n' and (shaped or (turns >= 2 and len(directions) == 2)):
                return True
            if op not in (b'S', b's', b'n'):
                for x, y, width, height in rectangles:
                    # Aligned bars share a baseline and thickness, while their values and positions differ.
                    for key, position, value in ((('v',y,width),x,height), (('h',x,height),y,width)):
                        previous = bars.setdefault(key, (position,value))
                        if previous[0] != position and previous[1] != value:
                            return True
            shaped, point, last_axis, turns = False, None, None, 0
            directions.clear()
            rectangles.clear()
    return False


def pdf_visual_pages(reader, *, vector=True, pages=None, force_pages=()):
    for index in range(1, len(reader.pages)+1) if pages is None else sorted(pages):
        if not 1 <= index <= len(reader.pages):
            continue
        if index in force_pages:
            yield index
            continue
        page = reader.pages[index-1]
        content = page.get_contents()
        resources = page.get('/Resources', {})
        if content is not None and _visual_content(content, resources, reader, vector, set()):
            yield index


def _jpeg_pages(data):
    # Poppler emits baseline JPEGs. Headers contain arbitrary bytes, even FF D9.
    pos = 0
    while pos < len(data):
        start = pos
        if not data.startswith(b'\xff\xd8', pos):
            raise ValueError('PDF 页面渲染结果无效')
        pos += 2
        while True:
            while data[pos:pos+2] == b'\xff\xff':
                pos += 1
            if pos+4 > len(data) or data[pos] != 0xff:
                raise ValueError('PDF 页面渲染结果不完整')
            marker = data[pos+1]
            length = int.from_bytes(data[pos+2:pos+4], 'big')
            pos += 2+length
            if length < 2 or pos > len(data):
                raise ValueError('PDF 页面渲染结果无效')
            if marker == 0xda:  # Entropy data escapes every literal FF, so EOI is unambiguous.
                end = data.find(b'\xff\xd9', pos)
                if end < 0:
                    raise ValueError('PDF 页面渲染结果不完整')
                pos = end+2
                yield data[start:pos]
                break


def _render_pages(path, numbers, size):
    for _, group in groupby(enumerate(numbers), key=lambda pair: pair[1]-pair[0]):
        while batch := [page for _, page in islice(group, 4)]:
            if len(batch) == 1:
                yield batch[0], _bounded_page(_render_page(path, batch[0], size))
                continue
            completed = subprocess.run(['pdftoppm', '-f', str(batch[0]), '-l', str(batch[-1]),
                                        '-scale-to', str(size), '-jpeg', '-jpegopt', 'progressive=n', str(path)],
                                       stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30*len(batch))
            for number, data in zip(batch, _jpeg_pages(completed.stdout), strict=True):
                yield number, _bounded_page(data)


def pdf_images(path, pages=None, *, vector=True, size=1600, force_pages=()):
    from pypdf import PdfReader
    reader = PdfReader(path, strict=False)
    if reader.is_encrypted:
        raise ValueError('PDF 已加密，无法解析图片')
    numbers = pdf_visual_pages(reader, vector=vector, pages=pages, force_pages=force_pages)
    for number, data in _render_pages(path, numbers, size):
        # A full page preserves charts and layout even if an embedded bitmap cannot be decoded.
        yield {'id':f'page-{number}', 'page':number, 'label':f'第 {number} 页完整画面（含图表、矢量图及布局）', 'data':data}
        try:
            images = reader.pages[number-1].images
            for index in range(len(images)):
                try:
                    image = images[index]
                    data = jpeg_bytes(io.BytesIO(image.data))
                except (ValueError, OSError, NotImplementedError, HTTPException):
                    continue  # This object is already covered by the rendered page.
                yield {'id':f'page-{number}-image-{index+1}', 'page':number, 'label':f'第 {number} 页图片 {index+1}', 'data':data}
        except (ValueError, OSError, NotImplementedError):
            pass  # The full page remains the fallback for unsupported image codecs.


def needs_word_render(xml):
    picture = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}pict'
    drawing = '{http://schemas.microsoft.com/office/word/2010/wordprocessingShape}wsp'
    rect = '{urn:schemas-microsoft-com:vml}rect'
    horizontal_rule = '{urn:schemas-microsoft-com:office:office}hr'
    for element in ElementTree.fromstring(xml).iter():
        if element.tag in (drawing, '{urn:schemas-microsoft-com:vml}shape'):
            return True
        if element.tag == picture:
            # Word stores paragraph separators as VML rectangles, without image or drawing content.
            if len(element) == 1:
                child = element[0]
                if child.tag == rect and not len(child) and child.get(horizontal_rule) in ('t', 'true', '1'):
                    continue
            return True
    return False


async def traverse(path, *, vector=True, size=1600, force_pages=()):
    import asyncio
    import base64
    import json
    import signal
    with measure('document_image_process_start'):
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'avatar.files.parsing.document_images', str(path),
            'null', *([] if vector else ['--images-only']), *(['--embedding-size'] if size==2400 else []),
            *(['--force-pages', json.dumps(sorted(force_pages))] if force_pages else []),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            stdin=asyncio.subprocess.DEVNULL, cwd=config.ROOT, limit=16*1024*1024, start_new_session=True,
        )
    try:
        while True:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=90)
            if not line:
                raise ValueError('文档图片解析中断，未完成全部图片读取')
            item = json.loads(line)
            if item.get('error'):
                raise ValueError(item['error'])
            if item.get('done'):
                await process.wait()
                if process.returncode:
                    raise ValueError('文档图片解析进程异常退出')
                break
            item['data'] = base64.b64decode(item['data'])
            yield item
    finally:
        try:os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        await process.wait()


def main():
    import base64
    import json
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (4*1024**3, 4*1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    try:
        pages = json.loads(sys.argv[2])
        force_pages = set(json.loads(sys.argv[sys.argv.index('--force-pages')+1])) if '--force-pages' in sys.argv else set()
        collected = []
        size = 0
        for item in pdf_images(Path(sys.argv[1]), set(pages) if pages is not None else None, vector='--images-only' not in sys.argv,
                               size=2400 if '--embedding-size' in sys.argv else 1600, force_pages=force_pages):
            value = {**item, 'data':base64.b64encode(item['data']).decode()}
            if '--collect' in sys.argv:
                size += len(value['data'])
                if size > 64*1024*1024:
                    raise ValueError('文档图片合计超过 64 MiB，请拆分文档；未作为完整解析')
                collected.append(value)
            else:
                print(json.dumps(value), flush=True)
        print(json.dumps({'done':True, **({'images':collected} if '--collect' in sys.argv else {})}), flush=True)
    except Exception as exc:
        print(json.dumps({'error':str(exc) if isinstance(exc,ValueError) else '文档图片解析失败（'+type(exc).__name__+'）'}), flush=True)
        sys.exit(1)


if __name__ == '__main__':
    main()

"""Disk-backed upload buffers keep multi-GiB originals out of Python heap."""
from contextlib import contextmanager
import hashlib
import mmap
import os
import uuid
from fastapi import HTTPException
from avatar.core.execution import run_blocking
from avatar.files.word_pdfs import WORD_SUFFIXES, read_word_pdf, link_word_pdf, discard_original


@contextmanager
def upload_buffer(file):
    file.flush()
    file.seek(0, 2)
    if file.tell() == 0:
        yield b''
    else:
        with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            yield data


def store_word_pdf(path, extension, source=None):
    try:
        return link_word_pdf(source, path, extension) if source else read_word_pdf(path, extension)[0]
    except FileNotFoundError:
        raise HTTPException(410, 'Word 原件已删除或过期') from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


def write_original(path, data, *, extension=None, source=None, with_md5=False):
    """Hash the blocks as written. Only an owner-authorized (path, row) may supply a derivative."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        checksum = hashlib.sha256()
        md5 = hashlib.md5(usedforsecurity=False) if with_md5 else None
        with os.fdopen(descriptor, 'wb') as output, memoryview(data) as view:
            for start in range(0, len(view), 1024**2):
                with view[start:start+1024**2] as block:
                    checksum.update(block)
                    if md5 is not None:
                        md5.update(block)
                    output.write(block)
        digest = checksum.hexdigest()
        md5_digest = md5.hexdigest() if md5 is not None else ''
        if source:
            _, row = source
            if (len(data) != row['size'] or row['sha256'] and row['sha256'] != digest
                    or row.get('md5') and row['md5'] != md5_digest):
                raise HTTPException(409, '源文件校验失败，请重新选择文件')
        if extension in WORD_SUFFIXES:
            store_word_pdf(path, extension, source[0] if source else None)
        return digest, md5_digest
    except BaseException:
        discard_original(path)
        raise


async def upload_work(function,*args,**kwargs):
    return await run_blocking(function,*args,**kwargs)


@contextmanager
def staged_removals():
    """包住数据库事务，在提交后清理原件，回滚时恢复同目录暂存文件。"""
    originals = []
    def stage(path):
        if path.exists():
            staged = path.with_name('.removed-' + path.stem + '-' + uuid.uuid4().hex)
            path.replace(staged)
            originals.append((path, staged))
    try:
        yield stage
    except BaseException:
        for path, staged in reversed(originals):
            staged.replace(path)
        raise
    clean_removed(originals)


def clean_removed(originals):
    import logging
    for path,staged in originals:
        try:discard_original(path or staged, staged=staged)
        except OSError:logging.getLogger(__name__).warning('Deferred private original cleanup until restart')


def recover_removed(database,directory,table):
    if table not in ('attachments','knowledge_assets') or table != directory.table:
        raise ValueError('Invalid original table')
    for staged in directory.glob('.removed-*'):
        identifier = staged.name[9:45]
        try:
            if str(uuid.UUID(identifier)) != identifier or staged.name[45:46] != '-':
                continue
        except ValueError:
            continue
        owner = staged.parent.parent.name
        with database.connect(write=True,account_scope=owner) as db:
            if staged.is_symlink() or not staged.is_file():
                continue
            row = db.execute('SELECT user_id FROM '+table+' WHERE id=?',(identifier,)).fetchone()
            target = staged.with_name(identifier+'.blob')
            if row is None:
                if target.exists() or target.is_symlink():
                    staged.unlink(missing_ok=True)
                else:
                    clean_removed([(target,staged)])
            elif row['user_id'] == owner:
                try:
                    os.link(staged, target, follow_symlinks=False)
                except FileExistsError:
                    if target.is_symlink() or not staged.samefile(target):
                        continue
                staged.unlink(missing_ok=True)

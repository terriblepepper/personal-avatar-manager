"""Private, immutable Word derivatives owned by their original file."""
from contextlib import contextmanager
from pathlib import Path
import os
import stat
import subprocess
import shutil
import tempfile

WORD_SUFFIXES = ('.doc', '.docx')
WORD_PDF_SUFFIXES = ('.word-raster.pdf', '.word-vector.pdf')


@contextmanager
def _locked_folder(folder):
    from fcntl import LOCK_EX, flock

    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(fd, LOCK_EX)
        yield
    finally:
        os.close(fd)


def _stored_pdf(path):
    for vector, suffix in enumerate(WORD_PDF_SUFFIXES):
        candidate = path.with_suffix(suffix)
        if not candidate.is_symlink() and candidate.is_file():
            return candidate, bool(vector)
    return None


def read_word_pdf(path, extension):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise FileNotFoundError(path)
    if pdf := _stored_pdf(path):
        return pdf
    try:
        return prepare_word_pdf(path, extension)
    except subprocess.SubprocessError:
        raise ValueError('Word 转 PDF 失败或超时，请检查文件格式或联系管理员') from None


def prepare_word_pdf(path, extension):
    from fcntl import LOCK_EX, flock

    if extension not in WORD_SUFFIXES:
        raise ValueError('Word 原件扩展名无效')
    with path.open('rb') as original:
        flock(original, LOCK_EX)
        identity = os.fstat(original.fileno())
        if not os.path.samestat(path.stat(), identity):
            raise FileNotFoundError(path)
        if pdf := _stored_pdf(path):
            return pdf
        # Keep the optional conversion backend out of the isolated plain-text reader.
        from avatar.files.parsing.document_images import converted, word_vectors
        vector = word_vectors(path, extension)
        target = path.with_suffix(WORD_PDF_SUFFIXES[vector])
        with converted(path, extension, 'pdf') as pdf, _locked_folder(path.parent):
            if not os.path.samestat(path.stat(), identity):
                raise FileNotFoundError(path)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f'.word-pdf-{path.stem}-', delete=False) as staged:
                try:
                    with pdf.open('rb') as stream:
                        if stream.read(5) != b'%PDF-':
                            raise ValueError('LibreOffice 未返回有效的 PDF')
                        stream.seek(0)
                        shutil.copyfileobj(stream, staged)
                    staged.flush()
                    os.fsync(staged.fileno())
                    staged.close()
                    os.replace(staged.name, target)
                finally:
                    Path(staged.name).unlink(missing_ok=True)
        return target, vector


def link_word_pdf(source, target, extension, *, existing_only=False):
    pdf = _stored_pdf(source) if existing_only else read_word_pdf(source, extension)
    if pdf is None:
        return None
    original, vector = pdf
    destination = target.with_suffix(WORD_PDF_SUFFIXES[vector])
    try:
        os.link(original, destination, follow_symlinks=False)
    except OSError as error:
        import errno
        if error.errno != errno.EXDEV:
            raise
        with original.open('rb') as src:
            fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
            except BaseException:
                destination.unlink(missing_ok=True)
                raise
    return destination


def discard_original(path, *, staged=None):
    if path.suffix != '.blob':
        path.unlink(missing_ok=True)
        return
    try:
        with _locked_folder(path.parent):
            (staged or path).unlink(missing_ok=True)
            for suffix in WORD_PDF_SUFFIXES:
                path.with_suffix(suffix).unlink(missing_ok=True)
            for partial in path.parent.glob(f'.word-pdf-{path.stem}-*'):
                partial.unlink(missing_ok=True)
    except FileNotFoundError:
        pass

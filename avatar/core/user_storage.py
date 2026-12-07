"""Private per-user storage."""
import logging
import re
import stat
from pathlib import Path


def user_root(data_dir,user_id):
    if not isinstance(user_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',user_id):raise ValueError('Invalid storage owner')
    root=Path(data_dir)/'users'/user_id
    if any(p.is_symlink() for p in (Path(data_dir),root.parent,root)):raise ValueError('Symlink storage owner')
    return root


class UserBlobs:
    def __init__(self, data_dir, kind):
        self.data_dir, self.kind = Path(data_dir), kind

    def path(self, owner, filename, *, create=False):
        if not filename or Path(filename).name != filename or filename in ('.', '..'):
            raise ValueError('Invalid original name')
        folder = user_root(self.data_dir, owner) / self.kind
        if folder.is_symlink():
            raise ValueError('Symlink original directory')
        if create:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = folder / filename
        if path.is_symlink():
            raise ValueError('Symlink original')
        return path

    def folder(self,owner):
        path=user_root(self.data_dir,owner)/self.kind
        if path.is_symlink():raise ValueError('Symlink original directory')
        path.mkdir(parents=True,exist_ok=True,mode=0o700)
        return path
    def available(self, owner, identifier, size=None):
        """Check the authorized blob without creating directories or reading its contents."""
        if not identifier or Path(identifier).name != identifier:
            return False
        try:
            folder = user_root(self.data_dir, owner) / self.kind
            if folder.is_symlink():
                return False
            info = (folder / (identifier + '.blob')).lstat()
        except (FileNotFoundError, NotADirectoryError, ValueError):
            return False
        return stat.S_ISREG(info.st_mode) and (size is None or info.st_size == size)

    def glob(self,pattern):
        users = self.data_dir/'users'
        if self.data_dir.is_symlink() or users.is_symlink():
            return
        for folder in users.glob('*/'+self.kind):
            if not folder.parent.is_symlink() and not folder.is_symlink() and folder.is_dir():
                yield from folder.glob(pattern)


class ConversationBlobs:
    """Private originals and previews keyed by owner, conversation and file ID."""
    def __init__(self, database):
        self.database = database

    def workspace(self, owner, conversation, *, create=False):
        if not isinstance(conversation, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', conversation):
            raise ValueError('Invalid storage conversation')
        bucket = user_root(self.database.data_dir, owner) / 'chat_attachments'
        directory = bucket / conversation
        if bucket.is_symlink() or directory.is_symlink():
            raise ValueError('Symlink conversation directory')
        if create:
            bucket.mkdir(parents=True, exist_ok=True, mode=0o700)
            directory.mkdir(exist_ok=True, mode=0o700)
        return directory

    def path(self, owner, conversation, name, *, create=False):
        if Path(name).name != name or name in ('.', '..'):
            raise ValueError('Invalid original name')
        directory = self.workspace(owner, conversation, create=create)
        path = directory / name
        if path.is_symlink():
            raise ValueError('Symlink conversation original')
        return path

    def available_in(self, owner, conversation, identifier, size=None):
        try:
            info = self.path(owner, conversation, identifier + '.blob').lstat()
        except (FileNotFoundError, NotADirectoryError, ValueError):
            return False
        return stat.S_ISREG(info.st_mode) and (size is None or info.st_size == size)

    def remove_workspace(self, owner, conversation):
        try:
            self.workspace(owner, conversation).rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            # A writer or a recovered orphan may still be present. Never remove a newly opened scope.
            logging.getLogger(__name__).warning('Deferred conversation workspace cleanup')

    def glob(self):
        users = self.database.data_dir / 'users'
        if self.database.data_dir.is_symlink() or users.is_symlink():
            return
        for bucket in users.glob('*/chat_attachments'):
            if bucket.parent.is_symlink() or bucket.is_symlink():
                continue
            for path in bucket.iterdir():
                if path.is_symlink():
                    continue
                if path.is_dir():
                    yield from path.iterdir()
                else:
                    yield path

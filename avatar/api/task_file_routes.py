"""Temporary protocol file downloads and previously issued delivery URLs."""
from urllib.parse import quote

from fastapi import APIRouter, Path, Request
from fastapi.responses import StreamingResponse

from avatar.protocols.tasks.temporary_files import LEGACY_TASK_FILES_PATH, NONCE, TASK_FILES_PATH


router = APIRouter()


class TaskFileResponse(StreamingResponse):
    def __init__(self, stream, item):
        self.stream = stream
        super().__init__(iter(lambda:stream.read(256*1024),b''),media_type=item['mimeType'],headers={
            'Content-Length':str(item['size']),
            'Content-Disposition':"attachment; filename*=UTF-8''"+quote(item['name'],safe=''),
            'Content-Security-Policy':"sandbox; default-src 'none'",
        })

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope,receive,send)
        finally:
            self.stream.close()


@router.get(TASK_FILES_PATH + '/{rowid}/{token}/{identifier}', include_in_schema=False)
@router.get(LEGACY_TASK_FILES_PATH + '/{rowid}/{token}/{identifier}', include_in_schema=False)
def download_file(request: Request, rowid: int = Path(gt=0,le=2**63-1), token: str = Path(pattern='^'+NONCE+'$'),
                  identifier: str = Path(pattern=r'^[0-9a-f-]{36}$')):
    stream, item = request.app.state.personal_aip.tasks.download(rowid, token, identifier)
    return TaskFileResponse(stream,item)

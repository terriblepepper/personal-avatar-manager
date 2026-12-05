"""Serve the built Vue app without turning API or asset errors into HTML."""
from pathlib import Path
from stat import S_ISREG
from avatar.api.middleware import SHELL_CSP
import re
from fastapi import HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

PAGES = {'', 'avatar', 'profile', 'files', 'knowledge', 'models', 'skills',
         'dialogues', 'chat', 'messages', 'history', 'account', 'platform-entry',
         'admin'}


class BuildAssets(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        return response


PAGE_HEADERS = {
    'Cache-Control': 'no-cache', 'Referrer-Policy': 'no-referrer',
    'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


def mount_ops(app, dist: Path):
    if (dist / 'assets').is_dir():
        app.mount('/ops/assets', BuildAssets(directory=dist / 'assets'), name='ops-assets')

    @app.get('/ops', include_in_schema=False)
    def ops_redirect():
        return RedirectResponse('/ops/')

    @app.get('/ops/', include_in_schema=False)
    def ops_page():
        index = dist / 'index.html'
        if not index.is_file():
            raise HTTPException(503, '缺少运行监控构建产物，请在 frontend 执行 npm run build')
        return FileResponse(index, media_type="text/html", headers=PAGE_HEADERS)


def mount_frontend(app, dist: Path):
    if (dist / 'static').is_dir():
        app.mount('/static', StaticFiles(directory=dist / 'static'), name='static')
    if (dist / 'assets').is_dir():
        app.mount('/assets', BuildAssets(directory=dist / 'assets'), name='frontend-assets')

    @app.get('/{path:path}', include_in_schema=False)
    def frontend(path: str):
        page = path.rstrip('/')
        # The admin console renders unknown sections client-side, so /admin/:page must serve the SPA shell.
        if page not in PAGES and not re.fullmatch(r'admin/[\w-]+', page):
            raise HTTPException(404, '页面不存在')
        index = dist / 'index.html'
        try:
            file_stat = index.stat()
        except OSError:
            file_stat = None
        if file_stat is None or not S_ISREG(file_stat.st_mode):
            raise HTTPException(503, '缺少 Vue 构建产物，请在 frontend 目录执行 npm ci 和 npm run build')
        return FileResponse(index, media_type="text/html", stat_result=file_stat, headers={
            'Cache-Control': 'no-cache', 'Referrer-Policy': 'no-referrer',
            'Content-Security-Policy': SHELL_CSP,
        })

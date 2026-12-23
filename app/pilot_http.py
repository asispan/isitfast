"""Isolated contributor service. Never mount the production site or start its lifespan; this app has its own."""
from contextlib import asynccontextmanager
import hashlib
import hmac
import ipaddress
import os
from pathlib import Path
import re

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
import uvicorn

from . import contributor, interest

WEB = Path(os.environ.get('WEB_DIR', '/srv/web'))
APK = WEB / 'contributor.apk'
INTEREST = '/api/contributor/interest'
ORIGIN_SECRET = os.environ.get('ORIGIN_SECRET', '')


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Fail closed however the service is launched (python -m, uvicorn app.pilot_http:app, ...)."""
    from . import main as site
    site.check_origin_lock()  # needs ORIGIN_SECRET unless ALLOW_NO_ORIGIN_LOCK=1
    contributor._master()
    if contributor.identity_required() or not os.environ.get('IP_SALT'):
        raise RuntimeError('Unsafe public pilot configuration')
    yield


app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False, lifespan=lifespan)
app.include_router(contributor.router)


def metric(*_labels):
    """No external analytics or lead logging on the pilot."""


def ip_key(req: Request) -> str:
    # Trustworthy only behind the origin lock below: anyone reaching this port directly could forge them.
    addr = req.headers.get('cf-connecting-ip') or req.headers.get('x-forwarded-for', '').split(',')[-1]
    addr = addr.strip() or (req.client.host if req.client else '?')
    try:
        ip = ipaddress.ip_address(addr)
        if ip.version == 6:
            addr = str(ipaddress.ip_network(f'{ip}/64', strict=False))
    except ValueError:
        addr = '?'
    return hashlib.sha256((os.environ['IP_SALT'] + addr).encode()).hexdigest()[:16]


@app.middleware('http')
async def no_store(req: Request, call_next):
    response = await call_next(req)
    if req.url.path == INTEREST:
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.middleware('http')
async def origin_lock(req: Request, call_next):
    """Same rule as the main site: only traffic carrying the edge's secret gets in, so its IP headers can be trusted."""
    if ORIGIN_SECRET and not hmac.compare_digest(req.headers.get('x-origin-auth', '').encode('latin-1', 'replace'),
                                                 ORIGIN_SECRET.encode()):
        return Response('Forbidden', status_code=403, media_type='text/plain')
    return await call_next(req)


@app.post(INTEREST)
def register(s: interest.InterestIn, req: Request):
    ready = APK.is_file()
    if not s.is_bot():
        lead = s.cleaned()
        lead_id = interest.save(ip_key(req), *lead)
        if lead_id:
            interest.notify(lead_id, *lead, ready, metric)
    return {'ok': True, 'apk_url': '/contributor.apk' if ready else None}


def single_range(header: str, size: int) -> bool:
    if not re.fullmatch(r'bytes=(?:[0-9]{1,15}-[0-9]{0,15}|-[0-9]{1,15})', header):
        return False
    lo, hi = header[6:].split('-')
    return 0 < int(hi) <= size if not lo else not hi or int(lo) <= int(hi)


def serve(req: Request, path: Path, **kwargs):
    # Avoid the older Starlette multipart range parser for *all* FileResponses.
    ranges = req.headers.getlist('range')
    if len(ranges) != 1 or not single_range(ranges[0], path.stat().st_size):
        req.scope['headers'] = [h for h in req.scope['headers'] if h[0].lower() != b'range']
    return FileResponse(path, headers={'Cache-Control': 'no-cache, no-transform'}, **kwargs)


@app.api_route('/contributor', methods=['GET', 'HEAD'])
@app.api_route('/get', methods=['GET', 'HEAD'])
def page(req: Request):
    return serve(req, WEB / 'contributor.html', media_type='text/html; charset=utf-8')


@app.api_route('/contributor-privacy.html', methods=['GET', 'HEAD'])
def privacy(req: Request):
    return serve(req, WEB / 'contributor-privacy.html', media_type='text/html; charset=utf-8')


@app.api_route('/contributor.apk', methods=['GET', 'HEAD'])
def download(req: Request):
    if not APK.is_file():
        return JSONResponse({'detail': 'Not Found'}, 404, headers={'Cache-Control': 'no-store'})
    return serve(req, APK, media_type='application/vnd.android.package-archive', filename='IsItFast-Contributor.apk')


if __name__ == '__main__':
    uvicorn.run(app, host='0.0.0.0', port=8000, proxy_headers=False, access_log=False)

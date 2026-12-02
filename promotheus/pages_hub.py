"""Build a static briefs hub with its original generator and publish its complete Pages bundle."""

import asyncio
from base64 import b64encode
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep
from urllib.parse import urlsplit

from agents.mcp import MCPServerStreamableHttp
from blake3 import blake3
import requests

from .routine_delivery import DatedSections
from .sources import SourceUnavailable


CF_API = 'https://api.cloudflare.com/client/v4'
CF_MCP = 'https://mcp.cloudflare.com/mcp'
MAX_ITEMS = {'sf-brief': 6, 'x-brief': 6, 'ai-workflows': 3, 'sf-consultant': 6, 'recap': 6, 'shelfer': 6}
CONTROL_FILES = ('_headers', '_redirects')


@dataclass(frozen=True)
class PagesHub:
    seed: Path
    working: Path
    account: str
    project: str
    branch: str

    @classmethod
    def configured(cls, settings, routine_id: str):
        default = Path(__file__).resolve().parents[1] / 'private' / 'briefs-hub'
        seed = Path(os.getenv('BRIEFS_HUB_SEED') or default)
        config = seed / 'promotheus.json'
        if not config.is_file():
            return None
        data = json.loads(config.read_text())
        if data['routine'] != routine_id:
            return None
        if (not re.fullmatch('[0-9a-f]{32}', data['account'])
                or not re.fullmatch('[a-z0-9][a-z0-9-]{0,62}', data['project'])
                or not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}', data['branch'])):
            raise SourceUnavailable('The configured Pages hub target is invalid.')
        return cls(seed, settings.state_db.resolve().parent / 'briefs-hub',
                   data['account'], data['project'], data['branch'])

    @property
    def url(self):
        return f'https://{self.project}.pages.dev'

    def _prepare(self):
        if self.working.exists():
            return
        with TemporaryDirectory(dir=self.working.parent) as scratch:
            checkout = Path(scratch) / 'hub'
            shutil.copytree(self.seed, checkout, ignore=shutil.ignore_patterns('promotheus.json', '__pycache__'))
            checkout.rename(self.working)

    def _generator(self, *args, data=None):
        self._prepare()
        result = subprocess.run(
            [sys.executable, '-EsB', str(self.working / 'hub.py'), *args],
            cwd=self.working, env={'PATH': os.defpath}, input=data or '',
            capture_output=True, text=True, timeout=25,
        )
        if result.returncode:
            raise SourceUnavailable('The original hub generator rejected this input or could not build the hub.')

    def stage(self, day: str, brief: str) -> dict:
        if len(brief) > 18_000:
            raise SourceUnavailable('Send one brief of at most 18,000 characters.')
        data = json.loads(brief)
        if not isinstance(data, dict) or data.get('date') != day or data.get('slug') not in MAX_ITEMS:
            raise SourceUnavailable('Use the current routine date and one of the supported brief slugs.')
        slug, items = data['slug'], data.get('items')
        if not isinstance(items, list) or len(items) > MAX_ITEMS[slug]:
            raise SourceUnavailable(f'{slug} accepts up to {MAX_ITEMS[slug]} items. An empty list marks a quiet brief.')
        self._generator('drop', '-', data=brief)
        return {'staged': slug, 'items': len(items)}

    def _build(self, day: str, output: Path, notion_links: str):
        self._prepare()
        links = json.loads(notion_links)
        if not isinstance(links, dict) or not links.keys() <= MAX_ITEMS.keys():
            raise SourceUnavailable('Supply a JSON object mapping supported brief slugs to verified Notion row URLs.')
        state = self.working / 'state' / 'notion_urls.json'
        previous = json.loads(state.read_text())
        for slug, link in links.items():
            parsed = urlsplit(link)
            notion_id = parsed.path.rsplit('/', 1)[-1].replace('-', '')
            if (parsed.scheme != 'https' or parsed.netloc not in {'www.notion.so', 'app.notion.com', 'notion.so'}
                    or not re.search(r'[0-9a-f]{32}$', notion_id)
                    or not (self.working / 'inbox' / slug / f'{day}.json').is_file()):
                raise SourceUnavailable('Each Notion URL must refer to a row for a staged brief.')
            previous[f'{slug}:{day}'] = link
        if links:
            updated = state.with_suffix('.tmp')
            updated.write_text(json.dumps(previous, ensure_ascii=False))
            updated.replace(state)
        self._generator('--slim', day, '--out', str(output), '--base-url', self.url)
        content = (output / 'index.html').read_bytes()
        parser = DatedSections(date.fromisoformat(day))
        parser.feed(content.decode())
        parser.close()
        if not parser.published.intersection(MAX_ITEMS) or not (output / 'graph' / 'graph.json').is_file():
            raise SourceUnavailable('The build is missing dated briefs or the knowledge graph.')
        return sorted(parser.published.intersection(MAX_ITEMS))

    async def publish(self, token: str, day: str, notion_links: str, *, preview=False) -> dict:
        date.fromisoformat(day)
        with TemporaryDirectory() as scratch:
            output = Path(scratch) / 'site'
            sections = await asyncio.to_thread(self._build, day, output, notion_links)
            branch = 'promotheus-recovered-build' if preview else self.branch
            if preview and branch == self.branch:
                raise SourceUnavailable('The preview branch must differ from the production branch.')
            path = f'/accounts/{self.account}/pages/projects/{self.project}'
            async with MCPServerStreamableHttp({
                'url': CF_MCP, 'headers': {'Authorization': f'Bearer {token}'}, 'timeout': 25,
            }, client_session_timeout_seconds=25) as server:
                grant = await _execute(server, f'{path}/upload-token', 'GET')
                upload_token = grant.get('jwt')
                if not isinstance(upload_token, str) or not upload_token:
                    raise SourceUnavailable('Cloudflare did not issue a Pages asset upload grant.')
                manifest = await asyncio.to_thread(_upload, output, upload_token)
                fields = {
                    'manifest': json.dumps(manifest), 'branch': branch,
                    'commit_message': f'Promotheus briefs {day}',
                    **{name: (output / name).read_text() for name in CONTROL_FILES},
                }
                deployment = await _execute(server, f'{path}/deployments', 'POST', fields)
            environment = 'preview' if preview else 'production'
            url = deployment.get('url', '')
            if deployment.get('environment') != environment or not url.endswith(f'.{self.project}.pages.dev'):
                raise SourceUnavailable('Cloudflare did not confirm a deployment to the expected target.')
            await asyncio.to_thread(_verify, output, url if preview else self.url)
        return {'deployment': deployment['id'], 'environment': environment, 'url': url if preview else self.url,
                'sections': sections, 'files': len(manifest)}


async def _execute(server, path, method, fields=None):
    form, options = '', f'path: {json.dumps(path)}, method: {json.dumps(method)}'
    if fields is not None:
        form = (
            f'const fields = {json.dumps(fields)}; const form = new FormData();'
            'for (const [name, value] of Object.entries(fields)) {'
            ' if (name.startsWith("_")) form.append(name, new Blob([value]), name);'
            ' else form.append(name, value); }'
        )
        options += ', body: form'
    code = f'async () => {{ {form} return await cloudflare.request({{ {options} }}); }}'
    result = await server.call_tool('execute', {'code': code})
    if not result.is_error:
        parts = [part.text for part in result.content if part.type == 'text']
        data = result.structured_content or (json.loads(parts[0]) if parts else {})
        if isinstance(data.get('result'), dict) and data.get('success') is not False:
            return data['result']
        if 'jwt' in data or 'environment' in data:
            return data
    raise SourceUnavailable('Cloudflare rejected the Pages deployment request. Check its deployment history before retrying.')


def _upload(output, grant):
    manifest, assets = {}, {}
    for file in sorted(output.rglob('*')):
        if not file.is_file():
            continue
        path = file.relative_to(output).as_posix()
        if path in CONTROL_FILES:
            continue
        if file.is_symlink() or file.name.startswith('_') or file.stat().st_size > 4 * 1024 * 1024:
            raise SourceUnavailable('The original hub produced an unsupported static asset.')
        value = b64encode(file.read_bytes())
        key = blake3(value + file.suffix[1:].encode()).hexdigest()[:32]
        manifest[f'/{path}'] = key
        assets[key] = {'key': key, 'value': value.decode(), 'base64': True,
                       'metadata': {'contentType': mimetypes.guess_type(path)[0] or 'application/octet-stream'}}

    def post(action, payload):
        response = requests.post(f'{CF_API}/pages/assets/{action}', json=payload, timeout=20,
                                 headers={'Authorization': f'Bearer {grant}'}, allow_redirects=False)
        if response.ok and (data := response.json()).get('success'):
            return data.get('result')
        raise SourceUnavailable('Cloudflare did not accept the Pages asset upload.')

    missing = post('check-missing', {'hashes': list(assets)})
    if not isinstance(missing, list) or any(key not in assets for key in missing):
        raise SourceUnavailable('Cloudflare returned an invalid missing-asset list.')
    for key in missing:
        post('upload', [assets[key]])
    post('upsert-hashes', {'hashes': list(assets)})
    return manifest


def _verify(output, url):
    for path, filename in (('/', 'index.html'), ('/graph/graph.json', 'graph/graph.json')):
        expected = sha256((output / filename).read_bytes()).digest()
        for _ in range(8):
            response = requests.get(url + path, params={'build': expected.hex()[:12]}, timeout=5, allow_redirects=False)
            if response.ok and sha256(response.content).digest() == expected:
                break
            sleep(2)
        else:
            raise SourceUnavailable('Cloudflare accepted the deployment, but the exact build is not yet live. Review before retrying.')
    response = requests.get(url + '/latest', timeout=5, allow_redirects=False)
    if response.status_code != 302 or urlsplit(response.headers.get('Location', '')).path != '/':
        raise SourceUnavailable('The published build does not serve the expected /latest redirect.')
    if requests.head(url + '/', timeout=5, allow_redirects=False).headers.get('X-Content-Type-Options') != 'nosniff':
        raise SourceUnavailable('Cloudflare did not apply the published hub headers.')

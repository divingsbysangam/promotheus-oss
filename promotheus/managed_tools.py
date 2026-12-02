"""Application-owned tools for the managed agent."""

import asyncio
from contextlib import asynccontextmanager
import json

from mcp.types import InputRequiredResult

from .agent import ConnectedServer, LocalProviderServer, google_review, requires_approval
from .mcp_connections import SERVICES
from .sources import SourceUnavailable


def function(name: str, description: str, /, **parameters) -> dict:
    return {'type': 'function', 'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': {key: {'type': kind} for key, kind in parameters.items()},
                           'required': list(parameters), 'additionalProperties': False}}


TOOLS = [
    function('list_connections', 'List enabled apps and the IDs to use with discover_tools.'),
    function('discover_tools', 'List connected tools and their exact argument schemas. Pass an enabled connection ID.', provider='string'),
    function('call_connected_tool', 'Invoke a discovered tool. Use its exact arguments as a JSON string. The current run determines whether a write is authorized.',
             provider='string', tool='string', arguments='string'),
]


def _needs_review(provider: str, tool) -> bool:
    return provider not in SERVICES or requires_approval(provider, tool)


class ConnectedTools:
    def __init__(self, connections, allowed: list[str] | None, *, unattended: bool = False):
        self.connections, self.allowed, self.unattended = connections, allowed, unattended

    def access(self) -> dict[str, str]:
        if not self.connections.enabled():
            raise SourceUnavailable('The Slack agent is paused.')
        return {key: rev for key, rev in self.connections.snapshot().items()
                if self.allowed is None or key in self.allowed}

    def apps(self) -> list[dict]:
        custom = self.connections.custom_remotes()
        return [{'id': key, 'name': SERVICES[key].name if key in SERVICES else custom.get(key, {}).get('title', key)}
                for key in self.access()]

    @asynccontextmanager
    async def server(self, provider: str, expected_revision: str | None = None):
        revision = self.access().get(provider)
        if not revision or expected_revision and revision != expected_revision:
            raise SourceUnavailable('That connection is unavailable or changed since the action was proposed.')
        token = await asyncio.to_thread(self.connections.access_token, provider, revision)
        if provider in {'cora', 'gemini', 'googlephotos', 'spotify'}:
            remote = LocalProviderServer(self.connections, provider, revision, token)
        else:
            repos = None
            if provider == 'github':
                repos = await asyncio.to_thread(self.connections.github_scope, token, revision)
                if repos is None:
                    raise SourceUnavailable('GitHub repository access could not be verified.')
            custom = self.connections.custom_runtime(provider, revision) if provider not in SERVICES else None
            if provider not in SERVICES and custom is None:
                raise SourceUnavailable('This custom MCP connection is unavailable.')
            remote = ConnectedServer(self.connections, provider, revision, token, {}, custom=custom, github_repos=repos)
        async with asyncio.timeout(40), remote as server:
            yield server, revision

    async def discover(self, provider: str) -> dict:
        async with self.server(provider) as (server, _):
            tools = await server.list_tools()
            return {'tools': [{'name': tool.name, 'description': (tool.description or '')[:600],
                               'arguments': tool.input_schema, 'requires_approval': _needs_review(provider, tool)}
                              for tool in tools if self.allowed is None or self.unattended or not _needs_review(provider, tool)]}

    async def invoke(self, provider: str, name: str, arguments: str, *, approved: dict | None = None,
                     claim_write=None) -> dict:
        try:
            params = json.loads(arguments)
        except (ValueError, TypeError):
            raise SourceUnavailable('Supply a JSON object using the discovered tool schema.') from None
        if not isinstance(params, dict) or len(arguments) > 30000:
            raise SourceUnavailable('Supply a JSON object of at most 30,000 characters.')
        async with self.server(provider, approved.get('revision') if approved else None) as (server, revision):
            descriptor = next((item for item in await server.list_tools() if item.name == name), None)
            if descriptor is None:
                raise SourceUnavailable('The requested tool is unavailable. Discover the current tools and try again.')
            if _needs_review(provider, descriptor) and approved is None:
                if self.allowed is None:
                    return {'approval': {'revision': revision}}
                if not self.unattended or claim_write is None:
                    raise SourceUnavailable('Private previews can read connected apps and prepare drafts.')
                if not claim_write(params):
                    raise SourceUnavailable('This automation already attempted the same change. Check its prior result before retrying.')
            if approved and approved.get('google'):
                form = approved['google']
                result = await server.google_call(name, params, review=form)
                if isinstance(result, InputRequiredResult):
                    return {'approval': {'revision': revision, 'google': {**form, **google_review(result)}}}
            else:
                result = await server.call_tool(name, params)
                if getattr(server, 'form', None):
                    if self.allowed is not None:
                        raise SourceUnavailable('The connected provider requires interactive confirmation for this operation.')
                    return {'approval': {'revision': revision, 'google': server.form}}
            if result.is_error:
                return {'error': 'The connected app returned an error.', 'details': self._content(result)}
            return {'result': self._content(result)}

    @staticmethod
    def _content(result) -> str:
        if result.structured_content is not None:
            return json.dumps(result.structured_content, ensure_ascii=False)[:40000]
        return '\n'.join(part.text for part in result.content if part.type == 'text')[:40000]

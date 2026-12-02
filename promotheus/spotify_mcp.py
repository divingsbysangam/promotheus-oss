"""Spotify playlist actions. Provider content stays outside the agent context."""

import os
import re

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
import requests

from .sources import SourceUnavailable


SCOPES = ('playlist-read-private', 'playlist-modify-private', 'playlist-modify-public')
MAX_CREDENTIAL_BYTES = 16_384
ID = r'[A-Za-z0-9]{22}'
server = MCPServer('spotify')


def _request(token: str, method: str, path: str, **kwargs) -> None:
    try:
        with requests.request(method, 'https://api.spotify.com/v1' + path,
                              headers={'Authorization': f'Bearer {token}'}, timeout=(4, 12),
                              stream=True, allow_redirects=False, **kwargs) as response:
            status = response.status_code
    except requests.RequestException:
        raise SourceUnavailable('Spotify could not confirm the request. Check Spotify before retrying a write.') from None
    if status == 401:
        raise SourceUnavailable('Spotify rejected this token. Reconnect Spotify in Connections.')
    if status == 403:
        raise SourceUnavailable('Spotify denied access. Check your app access, playlist permissions, and Spotify plan.')
    if status == 429:
        raise SourceUnavailable('Spotify is rate limiting requests. Try again later.')
    if not 200 <= status < 300:
        raise SourceUnavailable(f'Spotify returned HTTP {status}.')


def validate_access(token: str) -> None:
    _request(token, 'GET', '/me/playlists', params={'limit': 1})


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
def check_spotify_connection() -> dict:
    """Check access to your Spotify playlists. Returns connection status only."""
    validate_access(os.environ['SPOTIFY_ACCESS_TOKEN'])
    return {'connected': True}


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                        idempotentHint=False, openWorldHint=True))
def append_playlist_items(playlist: str, items: list[str]) -> dict:
    """Add up to 100 tracks or episodes to a playlist. Use an exact Spotify playlist ID, URL, or URI and exact track or episode URLs or URIs supplied by the owner or another source. Requires approval."""
    match = re.fullmatch(rf'(?:(?:spotify:playlist:|https://open\.spotify\.com/playlist/)?({ID}))(?:\?[^\s#]*)?', playlist)
    if not match or not 1 <= len(items) <= 100:
        raise SourceUnavailable('Supply an exact Spotify playlist link or ID and 1–100 item links.')
    uris = []
    for item in items:
        entry = re.fullmatch(rf'(?:spotify:(track|episode):({ID})|https://open\.spotify\.com/(track|episode)/({ID})(?:\?[^\s#]*)?)', item)
        if not entry:
            raise SourceUnavailable('Use exact Spotify track or episode links or URIs.')
        uri = f'spotify:{entry[1] or entry[3]}:{entry[2] or entry[4]}'
        if uri not in uris:
            uris.append(uri)
    _request(os.environ['SPOTIFY_ACCESS_TOKEN'], 'POST', f'/playlists/{match[1]}/items', json={'uris': uris})
    return {'added': len(uris)}


if __name__ == '__main__':
    server.run('stdio')

"""Private stdio MCP adapter for text generation with the Gemini API."""

import os

import requests
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .sources import SourceUnavailable


MODEL = 'gemini-3.5-flash-lite'
MODEL_URL = f'https://generativelanguage.googleapis.com/v1beta/models/{MODEL}'
server = MCPServer('gemini')


def _request(api_key: str, method: str, url: str, **kwargs) -> dict:
    try:
        response = requests.request(method, url, headers={'x-goog-api-key': api_key},
                                    timeout=(4, 22), allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise SourceUnavailable('Gemini could not complete the request. Try again.') from None
    if response.status_code in (400, 401, 403) and method == 'GET':
        raise SourceUnavailable('Gemini rejected the API key. Check your Google AI Studio key.')
    if response.status_code == 429:
        raise SourceUnavailable('Gemini reached its current API quota. Try again later.')
    if not 200 <= response.status_code < 300:
        raise SourceUnavailable(f'Gemini could not complete the request (HTTP {response.status_code}).')
    try:
        result = response.json()
    except ValueError:
        raise SourceUnavailable('Gemini returned an unreadable response.') from None
    if not isinstance(result, dict):
        raise SourceUnavailable('Gemini returned an unreadable response.')
    return result


def validate_api_key(api_key: str) -> None:
    """Verify access to the configured model without submitting a generation request."""
    if not api_key or not api_key.isascii() or any(character.isspace() for character in api_key):
        raise SourceUnavailable('Enter a valid Gemini API key.')
    model = _request(api_key, 'GET', MODEL_URL)
    if 'generateContent' not in model.get('supportedGenerationMethods', []):
        raise SourceUnavailable('This Gemini API key cannot use the configured text model.')


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                        idempotentHint=False, openWorldHint=True))
def generate_text(prompt: str) -> str:
    """Send the supplied text prompt to Gemini and return its text. This can consume API quota."""
    if not prompt.strip():
        raise SourceUnavailable('Enter text for Gemini to respond to.')
    result = _request(os.environ['GEMINI_API_KEY'], 'POST', MODEL_URL + ':generateContent', json={
        'contents': [{'parts': [{'text': prompt}]}],
        'generationConfig': {'maxOutputTokens': 2048},
    })
    candidates = result.get('candidates', [])
    if candidates:
        parts = candidates[0].get('content', {}).get('parts', [])
        answer = ''.join(part.get('text', '') for part in parts if not part.get('thought')).strip()
        if answer:
            return answer
    raise SourceUnavailable('Gemini returned no text. Try a different prompt.')


if __name__ == '__main__':
    server.run('stdio')

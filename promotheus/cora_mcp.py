"""Run the private Cora MCP bridge over stdio using Cora's official CLI."""

import json
import os
from pathlib import Path
import shutil
import subprocess

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .sources import SourceUnavailable


server = MCPServer('cora')
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)


def run_cora(token: str, *arguments: str) -> dict | list:
    executable = shutil.which('cora') or str(Path('.venv/bin/cora').resolve())
    # The vendor CLI receives only its own credential and standard process settings.
    environment = {key: os.environ[key] for key in ('HOME', 'LANG', 'PATH', 'TMPDIR') if key in os.environ}
    environment['CORA_API_TOKEN'] = token
    try:
        result = subprocess.run((executable, *arguments), env=environment, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=18, check=False)
    except FileNotFoundError:
        raise SourceUnavailable('The Cora CLI is unavailable on this server.') from None
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        raise SourceUnavailable('Cora did not finish the request. Try again.') from None
    if result.returncode == 2:
        raise SourceUnavailable('Cora rejected the connection. Check the token in Connections.')
    if result.returncode:
        raise SourceUnavailable('Cora could not complete the request.')
    if len(result.stdout) > 220_000:
        raise SourceUnavailable('The response was too large. Narrow the request and try again.')
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise SourceUnavailable('Cora did not return machine-readable results.') from None
    if not isinstance(data, (dict, list)) or isinstance(data, dict) and data.get('error'):
        raise SourceUnavailable('Cora could not complete the request.')
    return data


@server.tool(annotations=READ_ONLY, structured_output=False)
def search_email(query: str) -> dict | list:
    """Search Cora email using Gmail query syntax such as from:, subject:, and newer_than:."""
    if query.lstrip().startswith('-'):
        query = f'({query})'
    return run_cora(os.environ['CORA_API_TOKEN'], 'email', 'search', query, '--format', 'json')


@server.tool(annotations=READ_ONLY, structured_output=False)
def get_email(email_id: str) -> dict | list:
    """Read an email retrieved from Cora search or the inbox preview."""
    if not email_id.strip() or email_id.lstrip().startswith('-'):
        raise SourceUnavailable('Use an email ID returned by Cora.')
    return run_cora(os.environ['CORA_API_TOKEN'], 'email', 'show', email_id, '--format', 'json')


@server.tool(annotations=READ_ONLY, structured_output=False)
def get_thread(thread_or_email_id: str) -> dict | list:
    """Read a complete email thread and its status in Cora."""
    if not thread_or_email_id.strip() or thread_or_email_id.lstrip().startswith('-'):
        raise SourceUnavailable('Use a thread or email ID returned by Cora.')
    return run_cora(os.environ['CORA_API_TOKEN'], 'email', 'thread', thread_or_email_id, '--format', 'json')


@server.tool(annotations=READ_ONLY, structured_output=False)
def get_inbox_preview() -> dict | list:
    """Get a quick overview of the recent messages in Cora."""
    return run_cora(os.environ['CORA_API_TOKEN'], 'email', 'glimpse', '--format', 'json')


@server.tool(annotations=READ_ONLY, structured_output=False)
def get_latest_brief() -> dict | list:
    """Read the latest email brief Cora has already generated."""
    return run_cora(os.environ['CORA_API_TOKEN'], 'brief', 'show', '--json')


@server.tool(annotations=READ_ONLY, structured_output=False)
def list_todos() -> dict | list:
    """List Cora's email-related todos."""
    return run_cora(os.environ['CORA_API_TOKEN'], 'todo', 'list', '--format', 'json')


if __name__ == '__main__':
    server.run('stdio')

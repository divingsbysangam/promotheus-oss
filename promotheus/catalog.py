"""The curated Connections catalog. Runtime account state comes from the MCP store."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CatalogEntry:
    key: str
    name: str
    description: str
    category: str
    setup_account: str = ''
    auth: str = 'OAuth'
    docs_url: str = ''
    setup_note: str = ''
    unavailable: bool = False


CATALOG = {entry.key: entry for entry in (
    CatalogEntry('monologue', 'Monologue', 'Find meeting notes, summaries, and transcripts.',
                 'Productivity'),
    CatalogEntry('google', 'Google Workspace', 'Manage your Google apps and their Slack access.',
                 'Productivity'),
    CatalogEntry('gmail', 'Gmail', 'Search email and work with threads and drafts.',
                 'Communication', 'google'),
    CatalogEntry('calendar', 'Google Calendar', 'Find events and check your availability.',
                 'Productivity', 'google'),
    CatalogEntry('drive', 'Google Drive', 'Find files and folders by name or content.',
                 'Productivity', 'google'),
    CatalogEntry('docs', 'Google Docs', 'Read and edit your Google documents.',
                 'Productivity', 'google'),
    CatalogEntry('sheets', 'Google Sheets', 'Query and update your spreadsheets.',
                 'Productivity', 'google'),
    CatalogEntry('slides', 'Google Slides', 'Read and update your presentations.',
                 'Productivity', 'google'),
    CatalogEntry('universal_search', 'Google Workspace Search',
                 'Search across Google apps in one request. Also known here as Google Super.',
                 'Research', 'google',
                 setup_note='Google requires Workspace Developer Preview enrollment for Universal Search.',
                 docs_url='https://developers.google.com/workspace/guides/universal-search-mcp'),
    CatalogEntry('googlephotos', 'Google Photos', 'Find albums and media created by the connected app.',
                 'Productivity', auth='Composio',
                 setup_note='Connect through Composio with your project API key. Google limits this connection to app-created media.',
                 docs_url='https://docs.composio.dev/toolkits/googlephotos'),
    CatalogEntry('todoist', 'Todoist', 'Find and manage projects and tasks.',
                 'Productivity'),
    CatalogEntry('notion', 'Notion', 'Find notes and work with pages and databases.',
                 'Productivity'),
    CatalogEntry('spotify', 'Spotify', 'Add tracks and podcast episodes to your playlists.',
                 'Productivity', auth='OAuth', docs_url='https://developer.spotify.com/dashboard'),
    CatalogEntry('spiral', 'Spiral', 'Draft and revise in your writing voice.',
                 'Writing and design'),
    CatalogEntry('cora', 'Cora', 'Find email, threads, briefs, and email todos.',
                 'Communication', auth='API token'),
    CatalogEntry('apify', 'Apify', 'Discover Actors, run scrapers, and retrieve datasets.',
                 'Research'),
    CatalogEntry('cloudflare', 'Cloudflare', 'Work with Cloudflare resources and DNS.',
                 'Developer tools'),
    CatalogEntry('context7', 'Context7', 'Look up current library and framework documentation.',
                 'Developer tools', auth='API key'),
    CatalogEntry('gemini', 'Gemini', 'Generate and analyze text with Google’s Gemini API.',
                 'Writing and design', auth='API key'),
    CatalogEntry('gamma', 'Gamma', 'Create, find, and edit presentations and documents.',
                 'Writing and design'),
    CatalogEntry('github', 'GitHub', 'Work with repositories, issues, pull requests, and Actions.',
                 'Developer tools', auth='OAuth'),
    CatalogEntry('granola', 'Granola', 'Find saved meeting notes and transcripts.',
                 'Productivity'),
    CatalogEntry('hunter', 'Hunter', 'Find and verify business email addresses.',
                 'Research', auth='API key'),
    CatalogEntry('tavily', 'Tavily', 'Search the web and extract source content.',
                 'Research', auth='API key'),
)}

PROVIDER_LOGOS = {key: f"providers/{key}.png" for key in (*CATALOG, "slack")}
PROVIDER_LOGOS["universal_search"] = PROVIDER_LOGOS["google"]

"""The curated Connections catalog. Runtime account state comes from the MCP store."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CatalogEntry:
    key: str
    name: str
    description: str
    category: str
    monogram: str
    theme: str
    setup_account: str = ''
    auth: str = 'OAuth'
    docs_url: str = ''
    setup_note: str = ''
    unavailable: bool = False


CATALOG = {entry.key: entry for entry in (
    CatalogEntry('monologue', 'Monologue', 'Find meeting notes, summaries, and transcripts.',
                 'Productivity', 'M', 'mint'),
    CatalogEntry('google', 'Google Workspace', 'Manage your Google apps and their Slack access.',
                 'Productivity', 'G', 'blue'),
    CatalogEntry('gmail', 'Gmail', 'Search email and work with threads and drafts.',
                 'Communication', 'Gm', 'coral', 'google'),
    CatalogEntry('calendar', 'Google Calendar', 'Find events and check your availability.',
                 'Productivity', '31', 'blue', 'google'),
    CatalogEntry('drive', 'Google Drive', 'Find files and folders by name or content.',
                 'Productivity', 'Dr', 'mint', 'google'),
    CatalogEntry('docs', 'Google Docs', 'Read and edit your Google documents.',
                 'Productivity', 'Do', 'blue', 'google'),
    CatalogEntry('sheets', 'Google Sheets', 'Query and update your spreadsheets.',
                 'Productivity', 'Sh', 'mint', 'google'),
    CatalogEntry('slides', 'Google Slides', 'Read and update your presentations.',
                 'Productivity', 'Sl', 'amber', 'google'),
    CatalogEntry('universal_search', 'Google Workspace Search',
                 'Search across Google apps in one request. Also known here as Google Super.',
                 'Research', 'Gs', 'amber', 'google',
                 setup_note='Google requires Workspace Developer Preview enrollment for Universal Search.',
                 docs_url='https://developers.google.com/workspace/guides/universal-search-mcp'),
    CatalogEntry('googlephotos', 'Google Photos', 'Find albums and media created by the connected app.',
                 'Productivity', 'Ph', 'coral', auth='Composio',
                 setup_note='Connect through Composio with your project API key. Google limits this connection to app-created media.',
                 docs_url='https://docs.composio.dev/toolkits/googlephotos'),
    CatalogEntry('todoist', 'Todoist', 'Find and manage projects and tasks.',
                 'Productivity', 'T', 'coral'),
    CatalogEntry('notion', 'Notion', 'Find notes and work with pages and databases.',
                 'Productivity', 'N', 'stone'),
    CatalogEntry('spiral', 'Spiral', 'Draft and revise in your writing voice.',
                 'Writing and design', 'Sp', 'lilac'),
    CatalogEntry('cora', 'Cora', 'Find email, threads, briefs, and email todos.',
                 'Communication', 'Co', 'blue', auth='API token'),
    CatalogEntry('apify', 'Apify', 'Discover Actors, run scrapers, and retrieve datasets.',
                 'Research', 'Ap', 'blue'),
    CatalogEntry('cloudflare', 'Cloudflare', 'Work with Cloudflare resources and DNS.',
                 'Developer tools', 'Cf', 'amber'),
    CatalogEntry('context7', 'Context7', 'Look up current library and framework documentation.',
                 'Developer tools', 'C7', 'mint', auth='API key'),
    CatalogEntry('gemini', 'Gemini', 'Generate and analyze text with Google’s Gemini API.',
                 'Writing and design', 'Ge', 'lilac', auth='API key'),
    CatalogEntry('gamma', 'Gamma', 'Create, find, and edit presentations and documents.',
                 'Writing and design', 'Ga', 'lilac'),
    CatalogEntry('github', 'GitHub', 'Work with repositories, issues, pull requests, and Actions.',
                 'Developer tools', 'Gh', 'stone', auth='Personal access token'),
    CatalogEntry('granola', 'Granola', 'Find saved meeting notes and transcripts.',
                 'Productivity', 'Gr', 'amber'),
    CatalogEntry('hunter', 'Hunter', 'Find and verify business email addresses.',
                 'Research', 'H', 'coral', auth='API key'),
    CatalogEntry('superhuman', 'Superhuman Mail', 'Search and triage mail in Superhuman.',
                 'Communication', 'Sh', 'lilac'),
    CatalogEntry('tavily', 'Tavily', 'Search the web and extract source content.',
                 'Research', 'Ta', 'mint', auth='API key'),
)}

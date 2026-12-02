"""A timed link post checked against the live publication page."""

from datetime import date, time
from html.parser import HTMLParser
import re

import httpx2

from .mcp_registry import fetch, public_url
from .sources import SourceUnavailable


def normalize_delivery(config: dict, start: str, deadline: str) -> dict:
    try:
        at = config['at']
        if not re.fullmatch(r'[0-2][0-9]:[0-5][0-9]', at) or time.fromisoformat(at) <= time.fromisoformat(deadline or start):
            raise ValueError
        url = str(public_url(config['url']))
        weekly = {day: str(public_url(link)) for day, link in config.get('weekly_links', {}).items()}
        if any(any(character in link for character in '<>|') for link in (url, *weekly.values())):
            raise ValueError
        sections = config.get('sections', {})
        if any(day not in '0123456' or len(day) != 1 for day in weekly) or len(sections) > 20:
            raise ValueError
        for slug, days in sections.items():
            if not re.fullmatch(r'[a-z][a-z0-9-]{0,49}', slug) or not isinstance(days, list) or not days:
                raise ValueError
            if any(type(day) is not int or day not in range(7) for day in days):
                raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError, httpx2.InvalidURL):
        raise SourceUnavailable('Use a later link-post time, public HTTPS links, and valid report sections and weekdays.') from None
    return {'at': at, 'url': url, 'weekly_links': weekly, 'sections': sections}


class DatedSections(HTMLParser):
    def __init__(self, day: date):
        super().__init__()
        self.date_id = f'd-{day.isoformat()}'
        self.open_sections = []
        self.published = set()

    def handle_starttag(self, tag, attrs):
        if tag != 'section':
            return
        slug = dict(attrs).get('id')
        if slug and self.date_id in self.open_sections:
            self.published.add(slug)
        self.open_sections.append(slug)

    def handle_endtag(self, tag):
        if tag == 'section' and self.open_sections:
            self.open_sections.pop()


def link_post(config: dict, day: date) -> str:
    url = config['url']
    links = [f'<{url}|Daily briefs>']
    if weekly := config['weekly_links'].get(str(day.weekday())):
        links.append(f'<{weekly}|Post tracker>')
    expected = [slug for slug, days in config['sections'].items() if day.weekday() in days]
    if expected:
        page = DatedSections(day)
        try:
            _, _, body = fetch(url, raw_body=True, limit=4 * 1024 * 1024,
                               headers={'Accept': 'text/html', 'Cache-Control': 'no-cache'})
            if body:
                page.feed(body.decode('utf-8', errors='replace'))
                page.close()
        except (ValueError, OSError, httpx2.HTTPError, httpx2.InvalidURL):
            pass
        if missing := [slug.replace('-', ' ') for slug in expected if slug not in page.published]:
            links.append('missing: ' + ', '.join(missing))
    return ' · '.join(links)

"""Optional, bounded public-web evidence for dataset descriptions.

Explicit public URLs are preferred. If the current README is too short, a
recognised public dataset family can be searched by name. Local paths, samples
and private dataset names never leave the platform.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse


PUBLIC_HOSTS = {'huggingface.co', 'github.com', 'arxiv.org'}
URL_PATTERN = re.compile(r'https?://[^\s<>"\')\]]+', re.IGNORECASE)
PUBLIC_FAMILIES = (
    (re.compile(r'(?<![a-z])fineweb[-_ ]?edu(?![a-z])', re.I), 'FineWeb-Edu'),
    (re.compile(r'(?<![a-z])fineweb(?![a-z])', re.I), 'FineWeb'),
    (re.compile(r'(?<![a-z])dclm(?![a-z])', re.I), 'DCLM'),
    (re.compile(r'(?<![a-z])redpajama(?![a-z])', re.I), 'RedPajama'),
    (re.compile(r'(?<![a-z])slimpajama(?![a-z])', re.I), 'SlimPajama'),
    (re.compile(r'(?<![a-z])dolma(?![a-z])', re.I), 'Dolma'),
    (re.compile(r'(?<![a-z])openwebmath(?![a-z])', re.I), 'OpenWebMath'),
    (re.compile(r'(?<![a-z])the[-_ ]?pile(?![a-z])', re.I), 'The Pile'),
    (re.compile(r'(?<![a-z])starcoder(?![a-z])', re.I), 'StarCoderData'),
)


def _public_reference(readme_context: list[dict], dataset_path: str) -> str | None:
    for part in readme_context:
        if part.get('dataset_path') != dataset_path:
            continue
        for match in URL_PATTERN.finditer(str(part.get('text') or '')):
            url = match.group(0).rstrip('.,;:')
            parsed = urlparse(url)
            host = (parsed.hostname or '').lower()
            if host not in PUBLIC_HOSTS:
                continue
            if host == 'huggingface.co' and not parsed.path.startswith('/datasets/'):
                continue
            if host == 'github.com' and len([piece for piece in parsed.path.split('/') if piece]) < 2:
                continue
            if host == 'arxiv.org' and not parsed.path.startswith('/abs/'):
                continue
            return f'https://{host}{parsed.path}'[:240]
    return None


def search_public_sources(readme_context: list[dict], dataset_path: str,
                          dataset_name: str = '', public_hint: str = '') -> list[dict]:
    """Search public identity clues, without sending local content or paths."""
    reference = _public_reference(readme_context, dataset_path)
    own_readme = ' '.join(str(part.get('text') or '') for part in readme_context
                          if part.get('dataset_path') == dataset_path)
    family = next((public_name for pattern, public_name in PUBLIC_FAMILIES
                   if pattern.search(dataset_name) or pattern.search(public_hint)), None) \
        if len(own_readme.strip()) < 400 else None
    if not reference and not family:
        return []
    try:
        from ddgs import DDGS

        host = urlparse(reference).hostname if reference else None
        query = (f'site:{host} {reference} dataset license training' if reference else
                 f'{family} dataset card paper license training Hugging Face')
        results = list(DDGS(timeout=5).text(query, max_results=5) or [])
    except Exception:
        return []
    sources = []
    for result in results:
        if not isinstance(result, dict):
            continue
        url = str(result.get('href') or '')
        parsed = urlparse(url)
        if parsed.scheme != 'https' or parsed.hostname not in PUBLIC_HOSTS or (host and parsed.hostname != host):
            continue
        sources.append({'title': str(result.get('title') or url)[:160],
                        'url': url[:500], 'snippet': str(result.get('body') or '')[:700],
                        'identity_status': 'README 链接同站结果，待核实' if reference else '名称相似，待核实'})
        if len(sources) >= 3:
            break
    return sources

"""Collect public model metadata and channel leads without downloading model weights."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from html.parser import HTMLParser
import json
from ipaddress import ip_address
import re
import shutil
import socket
import ssl
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urldefrag, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

REPO_ID = re.compile(r'[\w.-]+/[\w.-]+', re.ASCII)
ATOM = '{http://www.w3.org/2005/Atom}'
USER_AGENT = 'modelexp-research/1.0'
MODEL_LINK = re.compile(r'\b(?:models?|modelzoo|releases?|announcements?|leaderboards?|benchmarks?|checkpoints?|weights)\b|模型|权重|排行榜|发布', re.I)
SOURCE_FAILURES = (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired, ElementTree.ParseError)
LICENSES = {key.lower(): key for key in (
    'Apache-2.0', 'MIT', 'BSD-2-Clause', 'BSD-3-Clause', 'CC-BY-4.0', 'CC-BY-NC-4.0',
    'CC-BY-NC-SA-4.0', 'Llama-3.1', 'Llama-3.2', 'Llama-3.3',
)}
VARIANT_HINT = re.compile(r'(?:^|[\W_])(?:gguf|gptq|awq|exl2|lora|qlora|adapter|quantized|int[248]|fp[48]|[248]-?bit)(?:$|[\W_])', re.I)


def https_url(value):
    if not isinstance(value, str):
        raise ValueError('URL 应为文本。')
    address = urlsplit(value.strip())
    if (address.scheme != 'https' or not address.hostname or address.username is not None
            or address.password is not None or any(character.isspace() for character in value.strip())):
        raise ValueError('需要不含凭据的 HTTPS 链接。')
    return value.strip()


def public_endpoint(url):
    address = urlsplit(https_url(url))
    hostname = address.hostname.lower().rstrip('.')
    try:
        public = ip_address(hostname).is_global
    except ValueError:
        public = '.' in hostname and not hostname.endswith(('.localhost', '.local', '.internal'))
    if not public:
        raise ValueError('采集入口应为公开站点。')
    return address.geturl()


def entry_url(value):
    value = (value or '').strip()
    markdown = re.fullmatch(r'\[[^\]]*\]\((https://.+)\)', value)
    return markdown[1] if markdown else value


def channel_url(value):
    if not isinstance(value, str) or not value:
        return ''
    try:
        address = urlsplit(entry_url(value))
    except ValueError:
        return ''
    host, path = address.netloc.lower(), address.path.rstrip('/')
    return host + (path.lower() if host == 'github.com' else path)


class PublicRedirect(ValueError):
    def __init__(self, target):
        self.target = public_endpoint(target)
        super().__init__(f'来源重定向到 {urlsplit(self.target).netloc}。')


class SameHostRedirect(HTTPRedirectHandler):
    def __init__(self, follow_same_host):
        self.follow_same_host = follow_same_host

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = public_endpoint(newurl)
        if not self.follow_same_host or urlsplit(target).netloc != urlsplit(req.full_url).netloc:
            fp.close()
            raise PublicRedirect(target)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, *, follow_same_host=True):
    request = Request(public_endpoint(url), headers={'User-Agent': USER_AGENT})
    address = urlsplit(request.full_url)
    addresses = socket.getaddrinfo(address.hostname, address.port or 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError('采集入口解析到了非公开网络地址。')
    try:
        with build_opener(SameHostRedirect(follow_same_host)).open(request, timeout=25) as response:
            data = response.read(8_000_001)
    except URLError as error:
        curl = shutil.which('curl.exe') if sys.platform == 'win32' else None
        if not curl or not isinstance(error.reason, ssl.SSLCertVerificationError):
            raise
        # Windows curl can use its native certificate store. TLS verification still applies.
        result = subprocess.run([curl, '--disable', '--proto', '=https', '--fail', '--silent', '--show-error',
                                 '--max-time', '25', '--max-filesize', '8000000',
                                 '--user-agent', USER_AGENT, '--write-out', '\n%{http_code}\n%{redirect_url}',
                                 request.full_url],
                                capture_output=True, timeout=30, check=False)
        data, _, trailer = result.stdout.rpartition(b'\n')
        data, _, status_text = data.rpartition(b'\n')
        if result.returncode:
            message = result.stderr.decode(errors='replace').strip()
            if status_text.isdigit() and int(status_text) >= 400:
                raise HTTPError(request.full_url, int(status_text), message, None, None) from error
            raise OSError(message) from error
        if status_text.startswith(b'3') and trailer:
            raise PublicRedirect(trailer.decode('utf-8')) from error
        if not status_text.startswith(b'2'):
            raise ValueError(f'采集入口返回 HTTP {status_text.decode(errors="replace")}。')
    if len(data) > 8_000_000:
        raise ValueError('来源响应超过 8 MB。')
    return data


def utc_date(value):
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        date = parsedate_to_datetime(value)
    return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def recent(items, date_field, cutoff):
    return [item for item in items if not item.get(date_field) or utc_date(item[date_field]) >= cutoff]


def github_repo(value):
    if not isinstance(value, str) or not REPO_ID.fullmatch(value) or {'..', '.'} & set(value.split('/')):
        raise ValueError('仓库名应为 owner/repo。')
    return quote(value, safe='/')


def hf_version(repo, revision, get):
    if not revision:
        raise ValueError('模型列表未返回发布仓库的 revision。')
    refs_url = f'https://huggingface.co/api/models/{quote(repo, safe="/")}/refs'
    tags = json.loads(get(refs_url))['tags']
    if not isinstance(tags, list):
        raise ValueError('版本接口未返回有效的标签列表。')
    if not tags:
        return 'default'
    matching = {item['name'] for item in tags if item['targetCommit'] == revision
                and isinstance(item['name'], str) and item['name'].strip()}
    if len(matching) != 1:
        raise ValueError('无法从版本标签中唯一识别当前 revision。')
    return next(iter(matching))


def hugging_face(source, channel, limit, cutoff, get):
    author = source.get('author')
    if author is not None and not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]*', author):
        raise ValueError('Hugging Face author 格式错误。')
    if source.get('accept_native') and not author:
        raise ValueError('Hugging Face 自动入库需要指定已核验的 author。')
    sort = source.get('sort', 'createdAt')
    if sort not in ('createdAt', 'lastModified'):
        raise ValueError('Hugging Face sort 应为 createdAt 或 lastModified。')
    params = {'sort': sort, 'direction': -1, 'limit': limit + 1,
              'expand': ['cardData', 'createdAt', 'lastModified', 'disabled', 'private', 'sha', 'tags']}
    if author:
        params['author'] = author
    rows = json.loads(get('https://huggingface.co/api/models?' + urlencode(params, doseq=True)))
    if not isinstance(rows, list):
        raise ValueError('Hugging Face 返回了非列表结果。')
    rows = recent(rows, sort, cutoff)
    models, leads = [], []
    for row in rows[:limit]:
        repo = row['id']
        if (not REPO_ID.fullmatch(repo) or (author and repo.split('/')[0].casefold() != author.casefold())
                or row.get('private') or row.get('disabled')):
            continue
        name = repo.split('/')[1]
        url = f'https://huggingface.co/{repo}'
        card = row.get('cardData') or {}
        tags = row.get('tags') or []
        variant = (card.get('base_model') or card.get('base_model_relation')
                   or any(tag.startswith(('base_model:', 'adapter:', 'quantized:')) for tag in tags)
                   or any(VARIANT_HINT.search(tag) for tag in [name, *tags]))
        lead = {'channel': channel, 'title': repo, 'url': url, 'created_at': row.get('createdAt'),
                'revision': row.get('sha'), 'base_model': card.get('base_model')}
        if not (source.get('accept_native') is True and card and row.get('createdAt') and not variant):
            leads.append(lead | {'reason': '请核实模型身份、版本和直接上游。'})
            continue
        try:
            version = hf_version(repo, row.get('sha'), get)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            leads.append(lead | {'reason': f'请核实发布版本：{error}'})
            continue
        model_url = url if version == 'default' else f'{url}/tree/{quote(version, safe="")}'
        model = {'name': name, 'version': version, 'publisher': source['publisher'],
                 'channel': channel, 'source_url': model_url, 'url': model_url}
        gaps = ['输入、输出、运行框架、规模、精度、任务类型｜已读取模型卡结构化元数据，字段待按正文或发布配置核实。']
        license_name = card.get('license')
        if isinstance(license_name, str) and license_name.lower() in LICENSES:
            model['license'] = LICENSES[license_name.lower()]
        elif isinstance(license_name, str) and re.fullmatch(r'[a-zA-Z0-9_.-]{1,80}', license_name):
            gaps.append(f'开放与许可｜模型卡元数据标注 {license_name}，现有选项未收录该原值。')
        else:
            gaps.append('开放与许可｜模型卡结构化元数据未给出可直接匹配的许可证，发布条款待核。')
        model['limitations'] = '\n'.join(gaps)
        models.append(model)
    return models, leads, len(rows) > limit


def github_releases(source, channel, limit, cutoff, get):
    repo = github_repo(source['repo'])
    rows = json.loads(get(f'https://api.github.com/repos/{repo}/releases?per_page={limit + 1}'))
    if not isinstance(rows, list):
        raise ValueError('GitHub Releases 返回了非列表结果。')
    rows = recent(rows, 'published_at', cutoff)
    leads = [{'channel': channel, 'title': row.get('name') or row['tag_name'],
              'url': https_url(row['html_url']), 'tag': row['tag_name'], 'repo': source['repo'],
              'published_at': row.get('published_at'), 'reason': '请核实发布标签是否对应模型版本。'}
             for row in rows[:limit] if not (row.get('draft') or row.get('prerelease'))]
    return [], leads, len(rows) > limit


def feed_entries(content):
    root = ElementTree.fromstring(content)
    if root.tag == ATOM + 'feed':
        for item in root.findall(ATOM + 'entry'):
            url = next((link.get('href') for link in item.findall(ATOM + 'link')
                        if link.get('rel', 'alternate') == 'alternate' and link.get('href')), None)
            yield (item.findtext(ATOM + 'title'), url,
                   item.findtext(ATOM + 'published') or item.findtext(ATOM + 'updated'),
                   item.findtext(ATOM + 'summary'))
    elif root.tag == 'rss':
        for item in root.findall('channel/item'):
            yield item.findtext('title'), item.findtext('link'), item.findtext('pubDate'), item.findtext('description')
    else:
        raise ValueError('来源不是支持的 RSS 2.0 或 Atom feed。')


def feed(source, channel, limit, cutoff, get):
    if source['type'] == 'arxiv':
        params = {'search_query': source['query'], 'max_results': limit + 1,
                  'sortBy': 'submittedDate', 'sortOrder': 'descending'}
        url = 'https://export.arxiv.org/api/query?' + urlencode(params)
    else:
        url = source['url']
    keywords = source.get('keywords', [])
    if not isinstance(keywords, list) or any(not isinstance(word, str) or not word.strip() for word in keywords):
        raise ValueError('keywords 应为非空文本组成的数组。')
    keywords = [word.casefold() for word in keywords]
    leads = []
    for title, link, date, description in feed_entries(get(url)):
        if not title or not link or (date and utc_date(date) < cutoff):
            continue
        if keywords and not any(word in f'{title} {description or ""}'.casefold() for word in keywords):
            continue
        # arXiv Atom entries can still use HTTP in their public alternate links.
        if source['type'] == 'arxiv' and link.startswith('http://arxiv.org/'):
            link = 'https://' + link.removeprefix('http://')
        leads.append({'channel': channel, 'title': ' '.join(title.split()), 'url': https_url(link),
                      'published_at': date, 'reason': '请核实是否发布了可入库的模型或提供了新的发布渠道。'})
    return [], leads[:limit], len(leads) > limit


class PageLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.href = None
        self.label = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.href = dict(attrs).get('href')
            self.label = []

    def handle_data(self, data):
        if self.href:
            self.label.append(data.strip())

    def handle_endtag(self, tag):
        if tag == 'a' and self.href:
            self.links.append((self.href, ' '.join(' '.join(self.label).split())))
            self.href = None


def read_redirects(url, get, before_fetch=None):
    for _ in range(6):
        if before_fetch:
            before_fetch(url, get)
        try:
            return url, get(url)
        except PublicRedirect as redirect:
            url = redirect.target
    raise ValueError('登记入口的重定向次数超过上限。')


def check_robots(url, get):
    robots_url = urljoin(url, '/robots.txt')
    robots = RobotFileParser(robots_url)
    try:
        _, rules = read_redirects(robots_url, get)
    except HTTPError as error:
        if error.code not in (404, 410):
            raise
        rules = b''
    robots.parse(rules.decode('utf-8-sig', errors='replace').splitlines())
    if not robots.can_fetch(USER_AGENT, url):
        raise ValueError('robots.txt 限制读取登记入口。')


def registered_page(url, channel, limit, cutoff, get):
    if get is fetch:
        get = partial(fetch, follow_same_host=False)
    url, content = read_redirects(url, get, check_robots)
    if re.search(br'<(?:rss|feed)\b', content[:4096], re.I):
        _, leads, has_more = feed({'type': 'rss', 'url': url}, channel, limit, cutoff, lambda _: content)
        return leads, has_more, url
    if not re.search(br'<(?:!doctype\s+html|html|head|body|a)\b', content[:8192], re.I):
        raise ValueError('入口未返回可解析的 HTML 或 feed。')
    page = PageLinks()
    page.feed(content.decode('utf-8-sig', errors='replace'))
    leads = {}
    for href, title in page.links:
        if href.startswith('#'):
            continue
        try:
            link = urldefrag(urljoin(url, href)).url
            path = urlsplit(public_endpoint(link)).path
        except ValueError:
            continue
        if channel_url(link) == channel_url(url) or not MODEL_LINK.search(f'{title} {path}'):
            continue
        leads.setdefault(link, {'channel': channel, 'title': title[:200] or path, 'url': link,
                                'source_url': url, 'reason': '登记入口可见的模型或发布链接，日期和版本待核。'})
    return list(leads.values())[:limit], len(leads) > limit, url


def discover_channels(query, limit, known_urls, get):
    params = {'q': query, 'sort': 'updated', 'order': 'desc', 'per_page': limit}
    result = json.loads(get('https://api.github.com/search/repositories?' + urlencode(params)))
    if result.get('incomplete_results'):
        raise ValueError('GitHub 渠道搜索返回不完整结果。')
    candidates = []
    for repo in result['items']:
        url = https_url(repo['html_url'])
        key = channel_url(url)
        if key in known_urls or repo.get('fork') or repo.get('archived'):
            continue
        known_urls.add(key)
        candidates.append({'name': repo['full_name'], 'url': url, 'source_url': url,
                           'description': repo.get('description'), 'query': query})
    return {'candidates': candidates, 'has_more': result.get('total_count', 0) > limit}


COLLECTORS = {'huggingface': hugging_face, 'github_releases': github_releases, 'arxiv': feed, 'rss': feed}


def bounded_int(value, name, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f'{name} 应为 1 到 {maximum} 之间的整数。')
    return value


def scan_channel(channel, link, sources, now, default_days, default_limit, get):
    models, leads, reports, errors = [], [], [], []
    for source in sources:
        source_id = source.get('id') or channel
        try:
            limit = bounded_int(source.get('limit', 25), 'limit', 99)
            days = bounded_int(source.get('lookback_days', default_days), 'lookback_days', 365)
            if source['type'] == 'rss':
                public_endpoint(source['url'])
            found, candidates, truncated = COLLECTORS[source['type']](
                source, channel, limit, now - timedelta(days=days), get)
            models.extend(found)
            leads.extend(candidates)
            reports.append({'id': source_id, 'channel': channel, 'method': source['type'], 'models': len(found),
                            'model_leads': len(candidates), 'truncated': truncated})
        except SOURCE_FAILURES as error:
            errors.append({'source': source_id, 'channel': channel, 'error': str(error)})

    source_id = f'{channel} / 渠道表'
    try:
        if not isinstance(link, str) or not link.strip():
            raise ValueError('渠道表缺少入口链接。')
        url = public_endpoint(entry_url(link))
        cutoff = now - timedelta(days=default_days)
        site = urlsplit(url)
        if site.hostname == 'huggingface.co' and site.path.rstrip('/') in ('', '/models'):
            method = 'huggingface_catalog'
            _, candidates, has_more = hugging_face({}, channel, default_limit, cutoff, get)
        else:
            method = 'registered_page'
            candidates, has_more, url = registered_page(url, channel, default_limit, cutoff, get)
        leads.extend(candidates)
        reports.append({'id': source_id, 'channel': channel, 'method': method, 'url': url,
                        'model_leads': len(candidates), 'has_more': has_more})
    except SOURCE_FAILURES as error:
        errors.append({'source': source_id, 'channel': channel, 'url': link, 'error': str(error)})

    model_urls = {row['source_url'].split('/tree/', 1)[0] for row in models}
    unique_leads = {}
    for lead in leads:
        if lead['url'].split('/tree/', 1)[0] not in model_urls:
            unique_leads.setdefault(lead['url'], lead)
    status = ('partial' if reports else 'failed') if errors else 'scanned'
    coverage = {'channel': channel, 'url': link, 'status': status, 'model_leads': len(unique_leads),
                'models': len(models)}
    return models, unique_leads.values(), reports, errors, coverage


def collect(config, channels, get=fetch, now=None):
    """Scan every SQLite channel, plus any targeted collectors configured for it."""
    now = now or datetime.now(timezone.utc)
    default_days = bounded_int(config.get('lookback_days', 7), 'lookback_days', 365)
    default_limit = bounded_int(config.get('channel_lead_limit', 15), 'channel_lead_limit', 99)
    result = {'batch': {'models': []}, 'model_leads': [], 'channel_candidates': [],
              'sources': [], 'errors': [], 'channel_coverage': []}
    known_urls = {channel_url(url) for url in channels.values()}
    grouped = {channel: [] for channel in channels}
    sources = config.get('sources', [])
    discovery = config.get('discovery', {})
    if not isinstance(sources, list) or any(not isinstance(source, dict) for source in sources):
        raise ValueError('sources 应为采集配置对象组成的数组。')
    if not isinstance(discovery, dict):
        raise ValueError('discovery 应为配置对象。')
    queries = discovery.get('github_queries', [])
    if not isinstance(queries, list) or any(not isinstance(query, str) or not query.strip() for query in queries):
        raise ValueError('discovery.github_queries 应为非空文本组成的数组。')
    for index, source in enumerate(sources, 1):
        channel = source.get('channel')
        source_id = source.get('id') or channel or f'sources[{index}]'
        if isinstance(channel, str) and channel in grouped:
            grouped[channel].append(source | {'id': source_id})
        else:
            result['errors'].append({'source': source_id, 'error': f'采集配置在本地渠道表中找不到「{channel}」。'})
    with ThreadPoolExecutor(max_workers=4) as workers:
        pending = [workers.submit(scan_channel, name, link, grouped[name], now, default_days, default_limit, get)
                   for name, link in channels.items()]
        for task in pending:
            models, leads, reports, errors, coverage = task.result()
            result['batch']['models'].extend(models)
            result['model_leads'].extend(leads)
            result['sources'].extend(reports)
            result['errors'].extend(errors)
            result['channel_coverage'].append(coverage)
    for query in queries:
        try:
            limit = bounded_int(discovery.get('limit', 10), 'discovery.limit', 100)
            found = discover_channels(query, limit, known_urls, get)
            result['channel_candidates'].extend(found['candidates'])
            result['sources'].append({'id': query, 'channel_candidates': len(found['candidates']),
                                      'has_more': found['has_more']})
        except SOURCE_FAILURES as error:
            result['errors'].append({'source': query, 'error': str(error)})
    return result

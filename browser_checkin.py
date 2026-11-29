"""Use the official check-in page in a temporary Chromium session."""

from datetime import datetime
import re
from time import monotonic
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import Error, TimeoutError, sync_playwright


SESSION_COOKIES = {'gld:sess', 'gld:sess.sig', 'koa:sess', 'koa:sess.sig'}
ORIGIN = 'https://glados.cloud'
CHECKIN_PAGE = f'{ORIGIN}/console/checkin'
VERIFICATION_REQUIRED = 'Cloudflare verification failed or requires manual interaction.'
ALREADY_CHECKED_IN = "Today's observation logged. Return tomorrow for more points."
CHECKIN_TIMEZONE = 'Asia/Shanghai'
SUBMISSION_TIMEOUT_MS = 90_000
SUBMISSION_ERRORS = {
    'Human verification timed out.': 'Cloudflare verification failed: 官网的人机验证超时。',
    'Human verification failed to load': '官网的人机验证组件未加载。',
    'This attempt was not recorded': '官网明确提示本次签到未入账。',
}


def session_cookies(header):
    """Only copy the GLaDOS session, scoped to the official HTTPS host."""
    cookies = {}
    for item in header.split(';'):
        name, sep, value = item.strip().partition('=')
        if sep and name in SESSION_COOKIES and value:
            cookies[name] = {
                'name': name, 'value': value, 'url': f'{ORIGIN}/',
                'httpOnly': True, 'secure': True,
            }
    return list(cookies.values())


def is_checkin_request(request, action=''):
    url = urlsplit(request.url)
    return (
        (url.scheme, url.netloc) == ('https', 'glados.cloud')
        and url.path in {f'/api/user/checkin{action}', f'/user/checkin{action}'}
    )


def is_checkin_response(response):
    return response.request.method == 'POST' and is_checkin_request(response.request)


def find_daily_checkin(page, day):
    """Read the official points ledger after its entries have loaded."""
    page.get_by_role('button', name='Points history', exact=True).click(timeout=12_000)
    heading = page.get_by_role('heading', name='Points History', exact=True)
    heading.wait_for(state='visible', timeout=12_000)
    table = page.get_by_role('table').filter(has=page.get_by_text('Action', exact=True))
    empty = page.get_by_text('No history records', exact=True)
    try:
        table.or_(empty).first.wait_for(state='visible', timeout=12_000)
        row = table.get_by_role('row').filter(
            has=page.get_by_role('cell', name=day, exact=True)
        ).filter(has=page.get_by_role('cell', name='checkin', exact=True))
        if not row.count():
            return None
        change = row.first.get_by_role('cell').nth(1).inner_text().replace(' ', '').strip()
        return change.lstrip('+') if change.lstrip('+').isdigit() else ''
    finally:
        heading.locator('..').get_by_role('button').click(timeout=5_000)
        heading.wait_for(state='hidden', timeout=5_000)


def observe_submission(page, responses):
    """Observe the site's response or visible result without interacting with verification."""
    markers = {
        message: page.get_by_text(re.compile(re.escape(marker)))
        for marker, message in SUBMISSION_ERRORS.items()
    }
    deadline = monotonic() + SUBMISSION_TIMEOUT_MS / 1000
    while monotonic() < deadline:
        if responses:
            return responses[0], None
        for message, locator in markers.items():
            if any(match.is_visible() for match in locator.all()):
                return None, message
        page.wait_for_timeout(500)
    return None, None


def browser_checkin(cookie):
    cookies = session_cookies(cookie)
    if not cookies:
        return {'message': '没有找到 GLaDOS 登录会话。请检查 GLADOS_COOKIE。'}

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='chromium')
            context = browser.new_context(locale='en-US', timezone_id=CHECKIN_TIMEZONE)
            try:
                context.add_cookies(cookies)
                page = context.new_page()
                navigation = page.goto(
                    CHECKIN_PAGE, wait_until='domcontentloaded', timeout=25_000
                )
                if navigation and navigation.headers.get('cf-mitigated') == 'challenge':
                    return {'message': VERIFICATION_REQUIRED}
                day = datetime.now(ZoneInfo(CHECKIN_TIMEZONE)).date().isoformat()
                button = page.get_by_role('button', name='Checkin', exact=True).or_(
                    page.get_by_role('button', name='签到', exact=True)
                )
                challenge = page.locator('iframe[src^="https://challenges.cloudflare.com/"]')
                try:
                    button.wait_for(state='visible', timeout=15_000)
                    if urlsplit(page.url).netloc != 'glados.cloud':
                        return {'message': '签到页跳转到其他站点，已停止。'}
                    if any(frame.is_visible() for frame in challenge.all()):
                        return {'message': VERIFICATION_REQUIRED}
                except TimeoutError:
                    if any(frame.is_visible() for frame in challenge.all()):
                        return {'message': VERIFICATION_REQUIRED}
                    if urlsplit(page.url).path.startswith(('/login', '/authenticate')):
                        return {'message': '官网要求重新登录。请检查 GLADOS_COOKIE。'}
                    return {'message': '浏览器签到超时，未找到签到按钮。'}

                try:
                    if find_daily_checkin(page, day) is not None:
                        return {'message': ALREADY_CHECKED_IN}
                except TimeoutError:
                    return {'message': '无法读取官网积分明细，未提交签到。'}

                request_stage = '未观察到官网发起请求'
                challenge_status = None
                widget_failures = 0
                submission_responses = []

                def record_request(request):
                    nonlocal request_stage
                    if is_checkin_request(request, '/challenge'):
                        request_stage = '官网已发起验证'
                    elif request.method == 'POST' and is_checkin_request(request):
                        request_stage = '官网已提交签到'

                page.on('request', record_request)

                def record_response(response):
                    nonlocal challenge_status
                    if is_checkin_request(response.request, '/challenge'):
                        challenge_status = response.status
                    elif is_checkin_response(response):
                        submission_responses.append(response)

                def record_failed_request(request):
                    nonlocal widget_failures
                    if urlsplit(request.url).hostname == 'challenges.cloudflare.com':
                        widget_failures += 1

                page.on('response', record_response)
                page.on('requestfailed', record_failed_request)
                result = {}
                response_status = None
                site_message = None
                try:
                    button.click(timeout=10_000)
                    response, site_message = observe_submission(page, submission_responses)
                    if response is not None:
                        response_status = response.status
                        if response.headers.get('cf-mitigated') == 'challenge':
                            return {'message': VERIFICATION_REQUIRED}
                        payload = response.json()
                        if isinstance(payload, dict):
                            result = payload
                except (Error, ValueError):
                    # The official page can submit successfully through a different endpoint.
                    pass
                if site_message:
                    return {'message': site_message}
                if any(frame.is_visible() for frame in challenge.all()):
                    return {'message': VERIFICATION_REQUIRED}
                if str(result.get('message', '')).lower().startswith('cloudflare verification failed'):
                    return {'message': VERIFICATION_REQUIRED}

                page.reload(wait_until='domcontentloaded', timeout=25_000)
                try:
                    points = find_daily_checkin(page, day)
                except TimeoutError:
                    points = None
                if points is not None:
                    if result.get('message') == ALREADY_CHECKED_IN:
                        return {'message': ALREADY_CHECKED_IN}
                    message = f'官网积分明细已记录签到，增加 {points} 积分。' if points else '官网积分明细已记录签到。'
                    return {'message': message, 'new_checkin': True}
                status = f'（HTTP {response_status}）' if response_status is not None else ''
                code = result.get('code')
                code_info = f'（官网结果码 {code}）' if type(code) is int else ''
                challenge_info = f'，验证入口 HTTP {challenge_status}' if challenge_status is not None else ''
                widget_info = f'，Cloudflare 资源请求失败 {widget_failures} 次' if widget_failures else ''
                return {'message': f'{request_stage}{status}{code_info}{challenge_info}{widget_info}，官网积分明细没有当天的签到记录。'}
            finally:
                context.close()
    except TimeoutError:
        return {'message': '打开官网签到页超时。'}
    except Error:
        return {'message': '打开官网签到页或启动 Chromium 失败。'}

"""Use the official check-in page in a temporary Chromium session."""

from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError, sync_playwright


SESSION_COOKIES = {'gld:sess', 'gld:sess.sig', 'koa:sess', 'koa:sess.sig'}
ORIGIN = 'https://glados.cloud'
CHECKIN_PAGE = f'{ORIGIN}/console/checkin'
VERIFICATION_REQUIRED = 'Cloudflare verification failed or requires manual interaction.'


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


def is_checkin_response(response):
    url = urlsplit(response.url)
    return (
        (url.scheme, url.netloc, url.path) == ('https', 'glados.cloud', '/api/user/checkin')
        and response.request.method == 'POST'
    )


def browser_checkin(cookie):
    cookies = session_cookies(cookie)
    if not cookies:
        return {'message': '没有找到 GLaDOS 登录会话。请检查 GLADOS_COOKIE。'}

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context()
            try:
                context.add_cookies(cookies)
                page = context.new_page()
                navigation = page.goto(
                    CHECKIN_PAGE, wait_until='domcontentloaded', timeout=25_000
                )
                if navigation and navigation.headers.get('cf-mitigated') == 'challenge':
                    return {'message': VERIFICATION_REQUIRED}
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
                    with page.expect_response(is_checkin_response, timeout=25_000) as observed:
                        button.click(timeout=10_000)
                except TimeoutError:
                    if any(frame.is_visible() for frame in challenge.all()):
                        return {'message': VERIFICATION_REQUIRED}
                    if urlsplit(page.url).path.startswith(('/login', '/authenticate')):
                        return {'message': '官网要求重新登录。请检查 GLADOS_COOKIE。'}
                    return {'message': '浏览器签到超时，未收到签到响应。'}

                response = observed.value
                if response.headers.get('cf-mitigated') == 'challenge':
                    return {'message': VERIFICATION_REQUIRED}
                if not response.ok:
                    return {'message': f'官网签到请求失败（HTTP {response.status}）。'}
                try:
                    result = response.json()
                except (ValueError, Error):
                    return {'message': '官网签到响应无法解析。'}
                if isinstance(result, dict):
                    return result
                return {'message': '官网签到响应格式不正确。'}
            finally:
                context.close()
    except TimeoutError:
        return {'message': '打开官网签到页超时。'}
    except Error:
        return {'message': '打开官网签到页或启动 Chromium 失败。'}

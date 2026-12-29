import asyncio
import ssl
import sys
import threading
from types import SimpleNamespace

import pytest
from aiohttp import web

import test_manager_login_routes
from login_testutil import self_signed_cert
from test_manager_login_routes import ELSEWHERE, ON, OTHERS, TOKEN, WRONG_SESSION, login_gate
from test_update_all_result import ANSWERS, JS, SCRIPTS

context = test_manager_login_routes.context
routes_module = test_manager_login_routes.routes_module
start = test_manager_login_routes.start

BOX = '#cm-message-dialog'
MENU = '#cm-manager-dialog'
PASSWORD = 'open sesame'
PAGE = '/v2/manager/auth/page'
NO_TOKEN = '[default]\nlogin_session = always\n'
SNAPSHOTS = '/v2/snapshot/getlist'

API = """
    class Api extends EventTarget {
        fetchApi(path, options) { return fetch(path, options); }
        getServerFeature(name) { return name == 'extension.manager.requires_login' ? LOGIN : undefined; }
        async getNodeDefs() { return {}; }
        async getSystemStats() { return {system: {comfyui_version: '0.50.0'}}; }
    }
    export const api = new Api();
"""


@pytest.fixture(scope='module')
def certificate(tmp_path_factory):
    folder = tmp_path_factory.mktemp('cert')
    self_signed_cert.make_cert(str(folder))
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(folder / 'cert.pem', folder / 'key.pem')
    return tls


@pytest.fixture
def comfyui(start, browser, certificate, tmp_path):
    stops = []

    def comfyui(config=ON, https=True, elsewhere=False, path='/', host='127.0.0.1'):
        routes = start(config, https)
        seen = []

        async def index(_):
            return web.Response(text='<body></body>', content_type='text/html')

        async def frontend(request):
            name = request.match_info['name']
            scripts = {**SCRIPTS, 'api.js': API.replace('LOGIN', 'true' if login_gate() else 'undefined')}
            return web.Response(text=scripts[name], content_type='text/javascript')

        async def manager(request):
            answer = {**ANSWERS, SNAPSHOTS: {'items': ['the snapshot']}}.get(request.path, {})
            return web.Response(text=answer) if isinstance(answer, str) else web.json_response(answer)

        manager.__module__ = 'comfyui_manager.legacy.manager_server'

        @web.middleware
        async def note(request, handler):
            response = await handler(request)
            if '/v2/' in request.path:
                seen.append((response.status, request.path))
            return response

        app = web.Application(middlewares=[note, sys.modules['comfyui_manager'].create_middleware()])
        app.add_routes(routes)
        app.router.add_get('/', index)
        app.router.add_get('/scripts/{name}', frontend)
        app.router.add_static('/extensions/comfyui-manager-legacy', JS)
        app.router.add_route('*', '/v2/{path:.*}', manager)

        # Playwright has a loop in this thread already
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever)
        thread.start()
        runner = web.AppRunner(app)

        async def serve():
            await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', 0, ssl_context=certificate if https else None)
            await site.start()
            return runner.addresses[0][1]

        def stop():
            asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result()
            loop.call_soon_threadsafe(loop.stop)
            thread.join()
            loop.close()

        address = ('https' if https else 'http') + '://%s:%d' % (host, asyncio.run_coroutine_threadsafe(serve(), loop).result())
        stops.append(stop)
        browsing = browser.new_context(ignore_https_errors=True, extra_http_headers=ELSEWHERE if elsewhere else {})
        stops.insert(0, browsing.close)
        page = browsing.new_page()
        requested = []
        page.on('request', lambda request: requested.append(request.url))
        page.goto(address + path)
        return SimpleNamespace(page=page, seen=seen, address=address, requested=requested, browsing=browsing,
                               config=lambda: (tmp_path / 'user/__manager/config.ini').read_text())

    yield comfyui
    for stop in stops:
        stop()


def toggle_manager(it):
    it.page.evaluate("window.menu.function()")


def load_legacy_ui(it):
    it.page.evaluate("""async () => {
        await import('/extensions/comfyui-manager-legacy/comfyui-manager.js');
        window.menu = window.extension.commands.find((command) => command.id == 'Comfy.Manager.Menu.ToggleVisibility');
        await import('/extensions/comfyui-manager-legacy/workflow-metadata.js');
        await window.extension.init();
    }""")
    return it


def legacy_ui(it):
    toggle_manager(load_legacy_ui(it))
    return it


def message(it):
    it.page.wait_for_selector(BOX)
    return ' '.join(it.page.locator(BOX).inner_text().split())


def title(it, name):
    it.page.wait_for_function("([box, name]) => document.querySelector(box + ' h2')?.innerText.trim() == name", arg=[BOX, name], timeout=10000)


def press(it, name):
    it.page.locator(BOX + ' .cm-message-footer').get_by_role('button', name=name, exact=True).click()


def fill(it, *texts):
    for index, text in enumerate(texts):
        it.page.locator(BOX + ' input').nth(index).fill(text)


def set_password(it, token=TOKEN):
    fill(it, token, PASSWORD, PASSWORD)
    press(it, 'Set password')


def with_password(it):
    set_password(it)
    title(it, 'The password is set')
    press(it, 'Close')
    it.browsing.clear_cookies()
    return it


def test_with_the_login_off_the_menu_is_the_one_of_before(comfyui):
    it = legacy_ui(comfyui('[default]\n'))

    it.page.wait_for_selector(MENU)
    assert it.page.locator(BOX).count() == 0
    assert it.page.locator(MENU).get_by_role('button', name='Log out').count() == 0
    assert not [path for _, path in it.seen if '/auth/' in path]


@pytest.mark.parametrize('https', [True, False], ids=['https', 'http'])
def test_a_browser_that_needs_no_login_gets_the_menu_at_once(comfyui, https):
    it = legacy_ui(comfyui(OTHERS, https))

    it.page.wait_for_selector(MENU)
    assert it.page.locator(BOX).count() == 0
    assert it.page.locator(MENU).get_by_role('button', name='Log out').count() == 0
    assert {status for status, _ in it.seen} == {200}


def test_with_non_loopback_another_machine_logs_in_and_can_log_out(comfyui):
    it = legacy_ui(comfyui(OTHERS, elsewhere=True))

    title(it, 'Set the Manager password')
    assert 'The Manager of this ComfyUI asks for a password, and none is set yet.' in message(it)
    set_password(it)
    title(it, 'The password is set')
    assert 'You are logged in.' in message(it)
    press(it, 'Close')
    it.page.wait_for_selector(MENU)
    assert it.page.locator(MENU).get_by_role('button', name='Log out').count() == 1


def test_a_page_that_loads_asks_nothing(comfyui):
    it = load_legacy_ui(comfyui())
    it.page.wait_for_timeout(300)

    assert it.page.locator(BOX).count() == 0
    assert it.seen and {status for status, _ in it.seen} == {401}


def test_the_first_password_opens_the_manager(comfyui):
    it = legacy_ui(comfyui())

    title(it, 'Set the Manager password')
    assert 'The Manager of this ComfyUI asks for a password, and none is set yet. Set it here.' in message(it)
    set_password(it)
    title(it, 'The password is set')
    assert it.config() == '[default]\nlogin_session = always\n# login_reset_token =\n'
    assert it.page.locator(MENU).count() == 0
    press(it, 'Close')
    it.page.wait_for_selector(MENU)
    assert it.page.locator(MENU + ' h2').inner_text().strip() == 'ComfyUI Manager V4.4.3'
    assert it.page.locator(BOX).count() == 0


def test_a_form_that_is_not_right_is_not_sent(comfyui):
    it = legacy_ui(comfyui())
    title(it, 'Set the Manager password')

    press(it, 'Set password')
    assert 'Fill in the three fields.' in message(it)
    fill(it, TOKEN, PASSWORD, PASSWORD + '!')
    press(it, 'Set password')
    assert 'The two passwords differ.' in message(it)
    assert not [path for _, path in it.seen if path.endswith('/setup/begin')]


def test_a_wrong_password_is_said_and_three_of_them_lock_the_form(comfyui):
    it = with_password(legacy_ui(comfyui()))
    toggle_manager(it)
    toggle_manager(it)
    title(it, 'Log in to the Manager')

    for _ in range(2):
        fill(it, 'not it')
        it.page.keyboard.press('Enter')
        it.page.wait_for_selector('text=The password is wrong.')
        it.page.wait_for_selector(BOX + ' .cm-message-primary:enabled')
        assert it.page.locator(BOX + ' input').input_value() == ''
    fill(it, 'not it')
    it.page.keyboard.press('Enter')
    it.page.wait_for_selector('text=Too many wrong tries. Try again in 1 second.')
    assert it.page.locator(BOX + ' .cm-message-primary').is_disabled()
    it.page.wait_for_selector(BOX + ' .cm-message-primary:enabled')
    assert 'The password is wrong.' in message(it)

    fill(it, PASSWORD)
    it.page.keyboard.press('Enter')
    it.page.wait_for_selector(BOX, state='detached')
    assert it.page.locator(MENU).is_visible()


def test_what_was_waiting_goes_on_after_the_login(comfyui):
    it = with_password(legacy_ui(comfyui()))
    it.page.wait_for_selector(MENU)
    it.page.locator(MENU).get_by_role('button', name='Snapshot Manager').click()

    title(it, 'Log in to the Manager')
    assert 'The session has ended. Log in again to go on: Snapshot Manager' in message(it)
    fill(it, PASSWORD)
    press(it, 'Log in')
    it.page.wait_for_selector('text=the snapshot')
    assert [status for status, path in it.seen if path == SNAPSHOTS] == [401, 200]


def test_a_login_that_is_not_made_opens_nothing_and_the_request_says_why_it_failed(comfyui):
    it = with_password(legacy_ui(comfyui()))
    it.page.wait_for_selector(MENU)
    it.page.locator(MENU).get_by_role('button', name='Snapshot Manager').click()
    title(it, 'Log in to the Manager')
    press(it, 'Cancel')
    it.page.wait_for_selector('text=This browser is not logged in to the Manager.')
    press(it, 'Close')

    toggle_manager(it)
    toggle_manager(it)
    title(it, 'Log in to the Manager')
    it.page.keyboard.press('Escape')
    it.page.wait_for_selector(BOX, state='detached')
    assert not it.page.locator(MENU).is_visible()


def test_a_log_out_closes_the_manager_and_ends_the_session(comfyui):
    it = legacy_ui(comfyui())
    title(it, 'Set the Manager password')
    set_password(it)
    title(it, 'The password is set')
    press(it, 'Close')

    it.page.locator(MENU).get_by_role('button', name='Log out').click()
    it.page.wait_for_function("(menu) => document.querySelector(menu).offsetParent == null", arg=MENU)
    toggle_manager(it)
    title(it, 'Log in to the Manager')
    assert 'The session has ended' not in message(it)
    assert it.browsing.cookies() == []


def test_over_http_the_lines_to_paste_are_shown_on_this_machine(comfyui, tmp_path):
    it = legacy_ui(comfyui(https=False))

    title(it, 'The Manager needs HTTPS')
    assert it.page.locator(BOX + ' pre').all_inner_texts() == [
        f'COMFYUI_PATH="{tmp_path}" "{sys.executable}" -m cm_cli make-cert --out "{tmp_path}"',
        f'--tls-keyfile "{tmp_path}/key.pem" --tls-certfile "{tmp_path}/cert.pem"']
    it.page.get_by_text('Another way').click()
    title(it, 'Make a certificate with one line')
    assert it.page.locator(BOX + ' pre').inner_text().startswith(f'cd "{tmp_path}" && openssl req -x509 ')
    press(it, 'Back')
    title(it, 'The Manager needs HTTPS')


def test_over_http_another_machine_is_told_where_the_manager_works(comfyui):
    it = legacy_ui(comfyui(OTHERS, https=False, elsewhere=True))

    title(it, 'The Manager needs HTTPS')
    said = message(it)
    assert 'for now the Manager works only in a browser on the machine that runs ComfyUI, at localhost or 127.0.0.1.' in said
    assert 'Open /api/v2/manager/auth/page of ComfyUI in a browser on that machine: it shows the lines to paste.' in said
    assert 'set login_session = disable in config.ini' in said


def test_without_a_token_the_config_ini_is_named_on_this_machine(comfyui, context):
    it = legacy_ui(comfyui(NO_TOKEN))

    title(it, 'Set a reset token first')
    assert f'Open {context.manager_config_path}. Find the line that begins with # login_reset_token =, take the # away and type a token of your own after the =' in message(it)
    it.page.get_by_text('Let cm-cli do it').click()
    title(it, 'Set a reset token with cm-cli')
    assert it.page.locator(BOX + ' pre').inner_text().endswith(' -m cm_cli reset-login')


WHY_NOT = pytest.mark.parametrize('config, https, name', [
    (ON, False, 'The Manager needs HTTPS'), (NO_TOKEN, True, 'Set a reset token first'),
    (WRONG_SESSION, True, 'The Manager is off: wrong login_session value'),
], ids=['http', 'no token', 'wrong value'])


@WHY_NOT
def test_another_machine_is_shown_no_path_and_no_value(comfyui, tmp_path, config, https, name):
    it = legacy_ui(comfyui(config, https, elsewhere=True))

    title(it, name)
    assert not [secret for secret in (str(tmp_path), 'cm_cli', 'alwyas', '--tls-keyfile') if secret in message(it)]


def test_a_wrong_value_is_shown_where_it_can_be_put_right(comfyui, context):
    it = legacy_ui(comfyui(WRONG_SESSION))

    title(it, 'The Manager is off: wrong login_session value')
    assert f'It reads login_session = alwyas in {context.manager_config_path}.' in message(it)
    assert it.page.locator(BOX + ' li > span').all_inner_texts() == ['disable', 'always', 'non-loopback']


def test_a_token_that_was_typed_while_the_dialog_was_open_counts(comfyui, tmp_path):
    it = with_password(legacy_ui(comfyui()))
    toggle_manager(it)
    toggle_manager(it)
    title(it, 'Log in to the Manager')
    it.page.get_by_text('Set a new password').click()
    title(it, 'Set a reset token first')
    press(it, 'Back')
    title(it, 'Log in to the Manager')

    (tmp_path / 'user/__manager/config.ini').write_text(ON)
    it.page.get_by_text('Set a new password').click()
    title(it, 'Set a new Manager password')


def test_the_page_logs_in_and_out_and_loads_nothing_from_outside(comfyui):
    it = comfyui(path=PAGE)

    title(it, 'Set the Manager password')
    set_password(it)
    title(it, 'The password is set')
    press(it, 'Close')
    title(it, 'You are logged in')
    press(it, 'Log out')
    title(it, 'Log in to the Manager')
    it.page.mouse.click(3, 3)
    fill(it, PASSWORD)
    press(it, 'Log in')
    title(it, 'You are logged in')
    assert not [url for url in it.requested if not url.startswith((it.address + '/', 'data:'))]
    press(it, 'Open ComfyUI')
    it.page.wait_for_url(it.address + '/')


@WHY_NOT
def test_the_page_shows_what_the_legacy_ui_shows(comfyui, config, https, name):
    title(comfyui(config, https, path=PAGE), name)


def test_the_page_sets_the_password_for_other_machines_over_http(comfyui, tmp_path):
    it = comfyui(OTHERS, https=False, path=PAGE)

    title(it, 'You need no login here')
    assert 'Other machines need a password, and none is set yet.' in message(it)
    press(it, 'Set a password')
    title(it, 'Set the Manager password')
    assert 'asks other machines for a password' in message(it)
    set_password(it)
    title(it, 'The password is set')
    assert 'Other machines log in to the Manager with it.' in message(it)
    press(it, 'Close')
    title(it, 'You need no login here')
    assert 'The password for other machines is set.' in message(it)

    press(it, 'Set a password')
    title(it, 'Set a reset token first')
    (tmp_path / 'user/__manager/config.ini').write_text(OTHERS)
    press(it, 'Close')
    title(it, 'You need no login here')
    press(it, 'Set a password')
    title(it, 'Set a new Manager password')
    press(it, 'Cancel')
    title(it, 'You need no login here')
    press(it, 'Open ComfyUI')
    it.page.wait_for_url(it.address + '/')


def test_the_page_shows_a_browser_that_needs_no_login_how_other_machines_get_in(comfyui, tmp_path):
    it = comfyui(OTHERS, https=False, path=PAGE)

    title(it, 'You need no login here')
    it.page.get_by_text('Show the lines to paste').click()
    title(it, 'The Manager needs HTTPS')
    assert 'To let other machines use the Manager:' in message(it)
    assert f'--tls-keyfile "{tmp_path}/key.pem"' in message(it)
    press(it, 'Close')
    title(it, 'You need no login here')


def test_the_page_says_so_when_the_address_has_no_cryptography(comfyui):
    it = comfyui(OTHERS, https=False, path=PAGE, host='0.0.0.0')

    title(it, 'You need no login here')
    press(it, 'Set a password')
    title(it, 'Set the Manager password')
    set_password(it)
    it.page.wait_for_selector('text=Open ComfyUI at localhost or 127.0.0.1 and set the password there.')
    assert it.config() == OTHERS

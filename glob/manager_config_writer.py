"""Changes config.ini line by line: what a change does not name, comments and empty lines included, stays as it is."""
import configparser
import logging
import os
import re
import tempfile
from enum import Enum
from typing import NamedTuple, Optional

LOGIN_LINES = {
    'login_session': '# login_session = always',
    'login_reset_token': '# login_reset_token =',
}

LOGIN_SESSION_LINE = re.compile(rb'\s*login_session\b\s*[=:]?(.*)', re.IGNORECASE)


def last_login_session_line(config_path):
    """What the last line that sets login_session says, in a file that configparser may refuse. None without one."""
    try:
        with open(config_path, 'rb') as file:
            utf16_as_ascii = file.read().replace(b'\0', b'')
    except OSError:
        return None
    values = [line[1] for line in map(LOGIN_SESSION_LINE.fullmatch, utf16_as_ascii.splitlines()) if line]
    return values[-1].decode(errors='replace').strip() if values else None


def without_token(text):
    """The text of an error about config.ini, which can quote the line of the reset token, without the token."""
    return re.sub('login_reset_token.*', 'login_reset_token ...', text, flags=re.IGNORECASE)


class _Kind(Enum):
    HEADER = 'header'
    OPTION = 'option'
    LOGIN_COMMENT = 'login comment'


class _Entry(NamedTuple):
    kind: _Kind
    section: Optional[str]
    name: str
    first: int
    end: int


def _read_lines(config_path):
    config = configparser.ConfigParser(strict=False, interpolation=None)
    with open(config_path) as file:
        text = file.read()
        newline = file.newlines
    config.read_string(text, config_path)
    return text.split('\n'), config, newline if isinstance(newline, str) else None


def _write_lines(config_path, lines, newline):
    # Written over the old text, which is not emptied first: a disk that is full leaves the file as it was. A link, the
    # owner and the mode of the file stay, and a file that is read-only is refused.
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    with open(config_path, 'r+' if os.path.exists(config_path) else 'w', newline=newline) as file:
        file.write('\n'.join(lines))
        file.truncate()


def _entries(lines):
    """The entries as configparser finds them: a line that is indented deeper than its option goes on with its value."""
    entries = []
    section, option, indent = None, None, 0
    for number, line in enumerate(lines):
        text = line.strip()
        if text.startswith(('#', ';')):
            comment = re.fullmatch(r'[#;]\s*(\w+)\s*[=:]\s*\S*', text)
            if comment and comment[1] in LOGIN_LINES:
                entries.append(_Entry(_Kind.LOGIN_COMMENT, section, comment[1], number, number + 1))
            continue
        if not text:
            continue

        depth = len(line) - len(line.lstrip())
        if option is not None and depth > indent:
            entries[option:] = [entries[option]._replace(end=number + 1)]  # a comment between is inside the value
            continue

        indent = depth
        header = configparser.ConfigParser.SECTCRE.match(text)
        if header:
            section, option = header['header'], None
            entries.append(_Entry(_Kind.HEADER, section, section, number, number + 1))
        else:
            option, name = len(entries), re.split('[=:]', text, maxsplit=1)[0].strip().lower()
            entries.append(_Entry(_Kind.OPTION, section, name, number, number + 1))
    return entries


def _set_line(lines, key, value):
    entries = _entries(lines)
    default = [entry for entry in entries if entry.section == 'default']
    own = [entry for entry in default if entry.kind is _Kind.OPTION and entry.name == key]
    comments = [entry for entry in default if entry.kind is _Kind.LOGIN_COMMENT and entry.name == key]
    if own or comments:
        replaced = (own or comments)[-1]  # configparser takes the last one of two
        first, end = replaced.first, replaced.end
    else:
        first = end = [entry for entry in default if entry.kind is not _Kind.LOGIN_COMMENT][-1].end

    # As deep as the line it replaces, or as the option below it, which would be a line of this value if it were deeper.
    model = own[-1] if own else next((entry for entry in entries if entry.kind is not _Kind.LOGIN_COMMENT and entry.first >= end), None)
    indent = re.match(r'\s*', lines[model.first])[0] if model and model.kind is _Kind.OPTION else ''
    lines[first:end] = [f'{indent}{key} = {value}']


def _add_missing_login_lines(lines):
    default = [entry for entry in _entries(lines) if entry.section == 'default']
    names = {entry.name for entry in default if entry.kind is not _Kind.HEADER}
    missing = [line for key, line in LOGIN_LINES.items() if key not in names]
    lines[default[-1].end:default[-1].end] = missing
    return bool(missing)


def write_settings(config_path, settings, changed):
    """Write the changed ones of the settings into config.ini, or all of them when it has no [default]. Returns the keys of what it says now."""
    lines, config, newline, login_session = [], configparser.ConfigParser(), None, None
    try:
        lines, config, newline = _read_lines(config_path)
    except FileNotFoundError:
        pass
    except OSError as e:
        # A write that cannot see what the file has would put the defaults in the place of it.
        raise OSError(f"'{config_path}' exists but could not be read; refusing to overwrite it with default settings. Fix the file's permissions, then retry.") from e
    except (configparser.Error, UnicodeDecodeError) as e:
        # A config.ini that cannot be parsed must not make a settings change fail. It is written anew, and keeps its login.
        logging.warning(f"[ComfyUI-Manager] '{config_path}' could not be parsed ({without_token(str(e))}); rewriting it from the current settings.")
        login_session = last_login_session_line(config_path)

    if config.has_section('default'):
        keys = [key for key in settings if key in changed]
    else:
        lines += ['[default]', '']
        keys = list(settings)

    for key in keys:
        # a line break in a value would start another setting
        value = str(settings[key]).replace('\r', '').replace('\n', '').replace('\x00', '')
        if config.get('default', key, fallback=None) != value:
            _set_line(lines, key, value)
    if login_session is not None:
        _set_line(lines, 'login_session', login_session)
    _add_missing_login_lines(lines)
    _write_lines(config_path, lines, newline)
    return keys


def add_login_lines(config_path):
    try:
        lines, config, newline = _read_lines(config_path)
        if config.has_section('default') and _add_missing_login_lines(lines):
            _write_lines(config_path, lines, newline)
    except (OSError, configparser.Error, UnicodeDecodeError):
        pass


def set_login(config_path, reset_token, turn_on):
    lines, config, newline = _read_lines(config_path)
    if not config.has_section('default'):
        lines += ['[default]', '']
    if turn_on:
        _set_line(lines, 'login_session', 'always')
    _set_line(lines, 'login_reset_token', reset_token)
    _write_lines(config_path, lines, newline)


def clear_reset_token(config_path):
    lines, _, newline = _read_lines(config_path)
    for entry in reversed(_entries(lines)):
        # [default] has what is in [DEFAULT] as well
        if entry.kind is _Kind.OPTION and entry.name == 'login_reset_token' and entry.section in ('default', configparser.DEFAULTSECT):
            lines[entry.first:entry.end] = [LOGIN_LINES['login_reset_token']]
    _write_lines(config_path, lines, newline)


def replace_file(path, text):
    """Write a file that only its owner can read, whole or not at all."""
    file = tempfile.NamedTemporaryFile('w', dir=os.path.dirname(path), prefix='.login-', suffix='.tmp', delete=False)
    try:
        with file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(file.name, path)
    except OSError:
        os.remove(file.name)
        raise

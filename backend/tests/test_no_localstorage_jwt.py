"""AP-007: frontend code must not read or write auth tokens in web storage.

JWTs belong in the httpOnly cookies set by the backend, with the Shopify
embedded session held only in the in-memory bearer in
``frontend/lib/auth/token.ts``. This scan fails when TypeScript or
JavaScript *code* (not a comment, not a string) calls ``localStorage`` or
``sessionStorage`` with a token key.

``sessionStorage`` key ``redirectAfterLogin`` is a post-login path, not a
token, and stays allowed. Dependency and build directories are not
application source.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_ROOT = REPO_ROOT / "frontend"
_SOURCE_SUFFIXES = {".ts", ".tsx", ".js", ".jsx"}
_SKIP_DIRS = {
    "node_modules",
    ".next",
    "dist",
    "build",
    "coverage",
    "out",
    ".turbo",
    ".vercel",
}
_STORAGE_NAMES = {"localStorage", "sessionStorage"}
_STORAGE_METHODS = {"getItem", "setItem", "removeItem"}
_TOKEN_SEGMENTS = {"token", "jwt", "bearer"}
_ALLOWED_KEYS = {"redirectAfterLogin"}
_HOSTS = {"window", "globalThis", "self"}


def _segments(key: str) -> set[str]:
    """Split a storage key into words (camelCase, ``_``, and ``-``)."""
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key.strip())
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", spaced)
    return {part.lower() for part in re.split(r"[^A-Za-z0-9]+", spaced) if part}


def is_token_storage_key(key: str) -> bool:
    """True for ``token``, ``jwt``, ``access_token``, ``authToken``, and similar.

    A key qualifies when any word is ``token``, ``jwt``, or ``bearer``.
    ``redirectAfterLogin`` is never a token key.
    """
    if key in _ALLOWED_KEYS:
        return False
    return bool(_segments(key) & _TOKEN_SEGMENTS)


def _skip_ws(source: str, index: int, line: int) -> tuple[int, int]:
    while index < len(source) and source[index] in " \t\r\n":
        if source[index] == "\n":
            line += 1
        index += 1
    return index, line


def _is_ident_start(char: str) -> bool:
    return char.isascii() and (char.isalpha() or char in "_$")


def _is_ident_continue(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char in "_$")


def _read_ident(source: str, index: int) -> tuple[str | None, int]:
    if index >= len(source) or not _is_ident_start(source[index]):
        return None, index
    end = index + 1
    while end < len(source) and _is_ident_continue(source[end]):
        end += 1
    return source[index:end], end


def _unescape(char: str) -> str:
    return {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "\\": "\\",
        "'": "'",
        '"': '"',
        "`": "`",
    }.get(char, char)


def _read_string(source: str, index: int, line: int) -> tuple[str, int, int]:
    """Read a JS string or template starting at ``index``. Return text, end, line."""
    quote = source[index]
    end = index + 1
    chars: list[str] = []
    while end < len(source):
        char = source[end]
        if char == "\n" and quote != "`":
            line += 1
            end += 1
            break
        if char == "\n":
            line += 1
        if char == "\\":
            if end + 1 < len(source):
                chars.append(_unescape(source[end + 1]))
                if source[end + 1] == "\n":
                    line += 1
                end += 2
                continue
        if char == quote:
            return "".join(chars), end + 1, line
        if quote == "`" and char == "$" and end + 1 < len(source) and source[end + 1] == "{":
            chars.append("${")
            end += 2
            depth = 1
            while end < len(source) and depth:
                if source[end] == "\n":
                    line += 1
                if source[end] in "'\"`":
                    _, end, line = _read_string(source, end, line)
                    chars.append("}")
                    continue
                if source[end] == "{":
                    depth += 1
                elif source[end] == "}":
                    depth -= 1
                    if depth == 0:
                        chars.append("}")
                        end += 1
                        break
                end += 1
            continue
        chars.append(char)
        end += 1
    return "".join(chars), end, line


def _skip_comment(source: str, index: int, line: int) -> tuple[int, int]:
    if source.startswith("//", index):
        end = index + 2
        while end < len(source) and source[end] != "\n":
            end += 1
        return end, line
    if source.startswith("/*", index):
        end = index + 2
        while end < len(source):
            if source[end] == "\n":
                line += 1
            if source.startswith("*/", end):
                return end + 2, line
            end += 1
        return end, line
    return index, line


def _consume_optional_chain(source: str, index: int, line: int) -> tuple[int, int]:
    index, line = _skip_ws(source, index, line)
    if source.startswith("?.", index):
        index, line = _skip_ws(source, index + 2, line)
    return index, line


def _member_storage(
    source: str, index: int, line: int
) -> tuple[str, int, int] | None:
    """If ``index`` is at ``.localStorage`` or ``["localStorage"]``, consume it."""
    index, line = _consume_optional_chain(source, index, line)
    if index < len(source) and source[index] == ".":
        name, end = _read_ident(source, index + 1)
        if name in _STORAGE_NAMES:
            return name, end, line
        return None
    if index < len(source) and source[index] == "[":
        cursor, cursor_line = _skip_ws(source, index + 1, line)
        if cursor < len(source) and source[cursor] in "'\"":
            key, cursor, cursor_line = _read_string(source, cursor, cursor_line)
            cursor, cursor_line = _skip_ws(source, cursor, cursor_line)
            if cursor < len(source) and source[cursor] == "]" and key in _STORAGE_NAMES:
                return key, cursor + 1, cursor_line
    return None


def _first_string_arg(
    source: str, index: int, line: int
) -> tuple[str | None, int, int]:
    """``index`` points at ``(``. Return the first string argument, if any."""
    cursor, cursor_line = _skip_ws(source, index + 1, line)
    if cursor < len(source) and source[cursor] in "'\"`":
        key, cursor, cursor_line = _read_string(source, cursor, cursor_line)
        return key, cursor, cursor_line
    return None, cursor, cursor_line


def _describe(storage: str, access: str, key: str, method: bool) -> str:
    if method:
        return f"{storage}.{access}({key!r})"
    if access == ".":
        return f"{storage}.{key}"
    return f"{storage}[{key!r}]"


def _storage_use(
    source: str,
    index: int,
    line: int,
    storage: str,
    storage_line: int,
    filename: str,
) -> tuple[str | None, int, int]:
    """Parse one use of a storage object. ``index`` is just after its name."""
    cursor, cursor_line = _consume_optional_chain(source, index, line)
    if cursor >= len(source):
        return None, index, line

    access = ""
    key_or_method: str | None = None
    if source[cursor] == ".":
        access = "."
        cursor, cursor_line = _skip_ws(source, cursor + 1, cursor_line)
        key_or_method, cursor = _read_ident(source, cursor)
        if key_or_method is None:
            return None, index, line
    elif source[cursor] == "[":
        access = "[]"
        cursor, cursor_line = _skip_ws(source, cursor + 1, cursor_line)
        if cursor >= len(source) or source[cursor] not in "'\"`":
            return None, index, line
        key_or_method, cursor, cursor_line = _read_string(source, cursor, cursor_line)
        cursor, cursor_line = _skip_ws(source, cursor, cursor_line)
        if cursor >= len(source) or source[cursor] != "]":
            return None, index, line
        cursor += 1
    else:
        return None, index, line

    call_at, call_line = _consume_optional_chain(source, cursor, cursor_line)
    if (
        key_or_method in _STORAGE_METHODS
        and call_at < len(source)
        and source[call_at] == "("
    ):
        arg, after, after_line = _first_string_arg(source, call_at, call_line)
        if arg is not None and is_token_storage_key(arg):
            detail = _describe(storage, key_or_method, arg, method=True)
            return f"{filename}:{storage_line}: {detail}", after, after_line
        return None, after, after_line

    if access == "." and key_or_method and is_token_storage_key(key_or_method):
        detail = _describe(storage, ".", key_or_method, method=False)
        return f"{filename}:{storage_line}: {detail}", cursor, cursor_line
    if access == "[]" and key_or_method is not None and is_token_storage_key(key_or_method):
        detail = _describe(storage, "[]", key_or_method, method=False)
        return f"{filename}:{storage_line}: {detail}", cursor, cursor_line
    return None, cursor, cursor_line


def find_token_storage_calls(source: str, filename: str = "<snippet>") -> list[str]:
    """Return ``file:line`` hits for token reads or writes via web storage.

    Comments and string literals are not code. The same function scans
    frontend files and synthetic snippets.
    """
    violations: list[str] = []
    index = 0
    line = 1
    length = len(source)
    while index < length:
        char = source[index]
        if char == "\n":
            line += 1
            index += 1
            continue
        if char in " \t\r":
            index += 1
            continue
        if char == "/" and index + 1 < length and source[index + 1] in "/*":
            index, line = _skip_comment(source, index, line)
            continue
        if char in "'\"`":
            _, index, line = _read_string(source, index, line)
            continue
        if not _is_ident_start(char):
            index += 1
            continue

        word, after = _read_ident(source, index)
        storage: str | None = None
        storage_line = line
        next_index = after
        next_line = line
        if word in _HOSTS:
            member = _member_storage(source, after, line)
            if member is None:
                index = after
                continue
            storage, next_index, next_line = member
            storage_line = next_line
        elif word in _STORAGE_NAMES:
            storage = word
        else:
            index = after
            continue

        violation, index, line = _storage_use(
            source,
            next_index,
            next_line,
            storage,
            storage_line,
            filename,
        )
        if violation:
            violations.append(violation)
    return violations


def _frontend_sources(root: Path) -> list[Path]:
    if not root.is_dir():
        raise AssertionError(f"frontend directory missing: {root}")
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in _SKIP_DIRS]
        for filename in filenames:
            path = Path(dirpath) / filename
            if path.suffix in _SOURCE_SUFFIXES:
                found.append(path)
    return sorted(found)


def scan_frontend_token_storage(root: Path = FRONTEND_ROOT) -> list[str]:
    """Scan frontend source with :func:`find_token_storage_calls`."""
    violations: list[str] = []
    sources = _frontend_sources(root)
    if not sources:
        raise AssertionError(f"no frontend sources under {root}")
    for path in sources:
        source = path.read_text(encoding="utf-8")
        relative = path.relative_to(REPO_ROOT).as_posix()
        violations.extend(find_token_storage_calls(source, relative))
    return violations


def test_frontend_does_not_read_tokens_from_web_storage():
    violations = scan_frontend_token_storage()
    assert not violations, "token web storage:\n" + "\n".join(violations)


def test_synthetic_localstorage_token_read_fails_the_same_check():
    """The tree scan and this snippet go through ``find_token_storage_calls``."""
    exact = 'localStorage.getItem("token")'
    assert find_token_storage_calls(exact, "<synthetic>") == [
        "<synthetic>:1: localStorage.getItem('token')"
    ]

    rejected = [
        "localStorage.getItem('jwt')",
        'sessionStorage.setItem("access_token", value)',
        'localStorage.removeItem("refresh_token")',
        'window.localStorage.getItem("bearer")',
        'sessionStorage.getItem("auth_token")',
        "localStorage.getItem('accessToken')",
        "localStorage['auth_token']",
        "localStorage.token",
        "window['localStorage'].getItem('jwt')",
        'globalThis.sessionStorage.setItem("refreshToken", secret)',
        """
        sessionStorage.getItem('redirectAfterLogin');
        localStorage.getItem("token");
        """,
    ]
    for snippet in rejected:
        found = find_token_storage_calls(snippet, "<synthetic>")
        assert found, f"expected a token-storage hit for {snippet!r}"

    allowed = [
        "sessionStorage.getItem('redirectAfterLogin')",
        'sessionStorage.removeItem("redirectAfterLogin")',
        '// localStorage.getItem("token")',
        '/* sessionStorage.setItem("jwt", "x") */',
        "const path = sessionStorage.getItem('redirectAfterLogin');"
        ' // localStorage.getItem("token")',
        "localStorage.getItem('theme')",
        "const note = 'localStorage.getItem(\"token\")';",
        """
        /**
         * localStorage JWT. tokens, not cookies or localStorage.
         */
        sessionStorage.getItem('redirectAfterLogin');
        """,
    ]
    for snippet in allowed:
        found = find_token_storage_calls(snippet, "<synthetic>")
        assert found == [], f"expected no hit for {snippet!r}, got {found}"

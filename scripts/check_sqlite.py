#!/usr/bin/env python3
"""Reject SQLite engine access outside reviewed test/migration/forensic paths.

This is a repository regression guard, not a sandbox. Indirect imports assembled
at runtime require ordinary code review; comments and Python docstrings are not
engine access. Run from any cwd; only tracked source in this repository is read.
"""
from __future__ import annotations

import ast
import fnmatch
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE_SUFFIXES = {'.py', '.sh', '.bash', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.mts', '.cts'}
ENGINES = {'sqlite3', '_sqlite3', 'pysqlite3', 'aiosqlite', 'apsw'}
OTHER_ENGINE = re.compile(r'(?<![\w-])(?:_?sqlite3?|pysqlite3|aiosqlite|apsw|better-sqlite3|node:sqlite)(?![\w-])')


def call_names(node: ast.AST, aliases: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Name):
        identities = aliases.get(node.id, {node.id})
        return identities | {'__import__'} if node.id == '__import__' else identities
    if isinstance(node, ast.Attribute):
        return {name + '.' + node.attr for name in call_names(node.value, aliases)}
    return set()


def argument(node: ast.Call, keyword: str) -> ast.AST | None:
    return node.args[0] if node.args else next(
        (item.value for item in node.keywords if item.arg == keyword), None)


def shell_engine(command: str) -> bool:
    """Inspect literal command positions, retaining quotes around diagnostic text.

    Comments, multiline programs, nested shells, substitutions, heredocs and
    shell control flow are outside this small grammar;
    refuse them rather than asserting that an unparsed shell program is clean.
    """
    if any(marker in command for marker in ('$(', '`', '<<', '\n', '#')):
        return True
    lexer = shlex.shlex(command, posix=False, punctuation_chars=';&|()<>')
    lexer.whitespace_split = True
    at_command = True
    try:
        tokens = list(lexer)
        diagnostic = False
        for index, token in enumerate(tokens):
            if token and set(token) <= set(';&|()'):
                at_command = True
                diagnostic = False
                continue
            if not at_command:
                if not diagnostic and OTHER_ENGINE.search(token):
                    return True
                continue
            if ('<' in token or '>' in token or
                    (token.isdigit() and index + 1 < len(tokens) and
                     any(char in tokens[index + 1] for char in '<>'))):
                return True  # Leading redirection grammar is not supported.
            words = shlex.split(token)
            word = words[0] if words else ''
            if token == '!' or re.match(r'^[A-Za-z_][A-Za-z_0-9]*=', word) or Path(word).name in {'command', 'exec', 'env', 'sudo', 'nohup'}:
                continue
            if word.startswith('-'):
                return True  # Unsupported wrapper options cannot certify a clean command.
            if word in {'if', 'then', 'else', 'elif', 'for', 'while', 'until', 'do', 'case', 'function', '{', '}'}:
                return True
            if Path(word).name in {'sqlite3', 'sqlite'}:
                return True
            if Path(word).name in {'sh', 'bash', 'dash', 'zsh'}:
                return True  # A nested interpreter is not part of this grammar.
            diagnostic = Path(word).name in {'echo', 'printf'}
            at_command = False
    except ValueError:
        return True
    return False


def _interesting_literal_target(node: ast.Call, name: str) -> bool:
    """Keep the explicit engine guard separate from general subprocess policy."""
    loaders = {'__import__', 'builtins.__import__', 'importlib.import_module'}
    if name in loaders:
        return True
    targets = {'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell',
               'subprocess.run', 'subprocess.Popen', 'subprocess.call', 'subprocess.check_call',
               'subprocess.check_output', 'subprocess.getoutput', 'subprocess.getstatusoutput',
               'os.system', 'os.popen'}
    if name not in targets and not name.startswith(('os.exec', 'os.spawn', 'os.posix_spawn')):
        return False
    return any(isinstance(item, ast.Constant) and isinstance(item.value, str)
               and OTHER_ENGINE.search(item.value) for item in ast.walk(node))


def literal_target_call(node: ast.Call, name: str) -> bool:
    if not _interesting_literal_target(node, name):
        return False
    if name in {'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell'}:
        value = argument(node, 'cmd' if name.endswith('_shell') else 'program')
        if name.endswith('_shell'):
            return isinstance(value, ast.Constant) and isinstance(value.value, str) and shell_engine(value.value)
        values = node.args or [value]
        return any(isinstance(item, ast.Constant) and isinstance(item.value, str)
                   and OTHER_ENGINE.search(item.value) for item in values)
    if name.startswith(('os.exec', 'os.spawn', 'os.posix_spawn')):
        # exec* takes path/file first; spawn* takes mode then path/file.
        # Inspect only literal arguments, with no claim about computed targets.
        offset = 1 if name.startswith('os.spawn') else 0
        values = list(node.args[offset:]) + [item.value for item in node.keywords
            if item.arg in {'path', 'file', 'args', 'argv'}]
        return any(isinstance(item, ast.Constant) and isinstance(item.value, str)
                   and OTHER_ENGINE.search(item.value) for value in values
                   for item in (value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]))
    if name in {'__import__', 'builtins.__import__', 'importlib.import_module'}:
        value = argument(node, 'name')
        return (isinstance(value, ast.Constant) and isinstance(value.value, str)
                and value.value.split('.')[0] in ENGINES)
    if name not in {'subprocess.run', 'subprocess.Popen', 'subprocess.call',
                    'subprocess.check_call', 'subprocess.check_output',
                    'subprocess.getoutput', 'subprocess.getstatusoutput', 'os.system', 'os.popen'}:
        return False
    shell_api = name in {'subprocess.getoutput', 'subprocess.getstatusoutput', 'os.system', 'os.popen'}
    if name.startswith('subprocess.') and not shell_api and len(node.args) > 1:
        return True  # Positional Popen options are not a certified launch form.
    keyword = 'cmd' if name in {'subprocess.getoutput', 'subprocess.getstatusoutput', 'os.popen'} else 'command' if name == 'os.system' else 'args'
    executable = next((item.value for item in node.keywords if item.arg == 'executable'), None)
    if isinstance(executable, ast.Constant) and isinstance(executable.value, str):
        if Path(executable.value).name in {'sqlite3', 'sqlite', 'sh', 'bash', 'dash', 'zsh', 'env', 'sudo', 'nohup'}:
            return True
    value = argument(node, keyword)
    if isinstance(value, (ast.List, ast.Tuple)):
        constants = [item.value if isinstance(item, ast.Constant) else None for item in value.elts]
        if constants and isinstance(constants[0], str) and Path(constants[0]).name in {'env', 'sudo', 'nohup'}:
            # Wrapper argument parsing is deliberately fail-closed, just like
            # unsupported shell wrapper options, even for a computed command.
            return True
        if constants and isinstance(constants[0], str) and Path(constants[0]).name in {'sh', 'bash', 'dash', 'zsh'}:
            for index, item in enumerate(constants[:-1]):
                if isinstance(item, str) and item.startswith('-') and 'c' in item:
                    program = constants[index + 1]
                    return shell_engine(program) if isinstance(program, str) else False
        if constants and isinstance(constants[0], str) and Path(constants[0]).name not in {'echo', 'printf'}:
            if any(isinstance(item, str) and OTHER_ENGINE.search(item) for item in constants):
                return True
        value = value.elts[0] if value.elts else None
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        if shell_api or any(
                item.arg == 'shell' and not (isinstance(item.value, ast.Constant) and item.value.value is False)
                for item in node.keywords):
            return shell_engine(value.value)
        try:
            words = shlex.split(value.value)
        except ValueError:
            return True  # An unparseable executable literal cannot establish a clean scan.
        return bool(words) and Path(words[0]).name in {'sqlite3', 'sqlite'}
    return False


def literal_engine_call(node: ast.Call, aliases: dict[str, set[str]]) -> bool:
    return any(literal_target_call(node, name) for name in call_names(node.func, aliases))


def sqlite_lines(path: str, text: str) -> list[int]:
    """Find explicit engine imports/references, including aliases and literal imports."""
    if Path(path).suffix in {'.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.mts', '.cts'}:
        # UI vocabulary, filename regexes and documentation do not load engines.
        # Match static/dynamic imports and require targets across line breaks.
        tokens = re.compile(r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|(/\*.*?\*/|//[^\n]*)''', re.DOTALL)
        code = tokens.sub(lambda match: match.group(1) if match.group(1) is not None
                          else '\n' * match.group().count('\n'), text)
        loader = re.compile(r'''(?:\b(?:from|import)\s*|\b(?:require|import)\s*\(\s*)["'](?:node:sqlite|better-sqlite3|sqlite3|sqlite|sql\.js|@journeyapps/sqlcipher)["']''')
        return sorted({code.count('\n', 0, match.start()) + 1 for match in loader.finditer(code)})
    if Path(path).suffix != '.py':
        return [i for i, line in enumerate(text.splitlines(), 1)
                if not line.lstrip().startswith(('#', '//')) and OTHER_ENGINE.search(line)]
    tree = ast.parse(text, filename=path)
    # Conservatively union import identities: imports in unrelated lexical scopes
    # must never erase an earlier engine loader. This is not runtime dataflow.
    aliases: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases.setdefault(item.asname or item.name.split('.')[0], set()).add(
                    item.name if item.asname else item.name.split('.')[0])
        elif isinstance(node, ast.ImportFrom):
            for item in node.names:
                aliases.setdefault(item.asname or item.name, set()).add((node.module or '') + '.' + item.name)
    lines = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split('.')[0] in ENGINES for alias in node.names):
                lines.add(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if ((node.module or '').split('.')[0] in ENGINES or
                    (node.module in {'builtins', 'importlib', 'subprocess', 'os', 'asyncio'} and
                     any(item.name == '*' for item in node.names))):
                lines.add(node.lineno)
        elif (isinstance(node, ast.Name) and node.id in ENGINES
              or isinstance(node, ast.Call) and literal_engine_call(node, aliases)):
            lines.add(node.lineno)
    return sorted(lines)


def allowed(path: str, policy: dict) -> bool:
    return path in policy['files'] or any(
        fnmatch.fnmatchcase(path, pattern) for pattern in policy['test_patterns'])


def scan(root: Path, paths: list[str], policy: dict) -> list[str]:
    failures = []
    for path in paths:
        if allowed(path, policy):
            continue
        try:
            source = root / path
            if Path(path).suffix not in SOURCE_SUFFIXES:
                # Extensionless executable entrypoints are ordinary source too.
                if Path(path).suffix:
                    continue
                with source.open('rb') as stream:
                    first = stream.readline(256)
                if not re.match(rb'^#![^\r\n]*\b(?:sh|bash|dash|zsh|python[0-9.]*|node|deno|bun)(?:\s|$)', first):
                    continue
                text = source.read_text(encoding='utf-8-sig')
                audit_path = path + '.py' if re.search(rb'\bpython[0-9.]*\b', first) else path
            else:
                text = source.read_text(encoding='utf-8-sig')
                audit_path = path
            lines = sqlite_lines(audit_path, text)
        except (OSError, UnicodeError, SyntaxError) as exc:
            failures.append(f'{path}: cannot audit source: {type(exc).__name__}')
            continue
        failures.extend(f'{path}:{line}: SQLite engine access is not allowlisted' for line in lines)
    return failures


def main() -> int:
    policy = json.loads((ROOT / 'scripts/sqlite_allowlist.json').read_text(encoding='utf-8-sig'))
    paths = subprocess.check_output(
        ['git', '-C', str(ROOT), 'ls-files', '-z'], text=True, timeout=30).split('\0')
    failures = scan(ROOT, [p for p in paths if p], policy)
    for failure in failures:
        print(failure, file=sys.stderr)
    if failures:
        print('Remove runtime SQLite access; do not baseline production fallbacks.', file=sys.stderr)
        return 1
    print('SQLite engine guard: no access outside explicit test/migration/forensic allowlist')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
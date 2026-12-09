"""Every node.json5 key that multipath.config accepts is documented.

The README tables (English and Japanese) are the user's specification and
examples/reference.json5 shows every field; a key added to the validator
without documentation fails here."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def accepted_keys():
    source = (ROOT / 'control/multipath/config.py').read_text()
    keys = set()
    for allowed in re.findall(r'_object\(.*?\{(\s*"[^}]*)\}', source, re.S):
        keys |= set(re.findall(r'"([a-z_0-9]+)"', allowed))
    assert {'node', 'peers', 'ssh', 'router_id', 'unlisted', 'reliable_compatibility'} <= keys
    return keys


def documented(text, key):
    # A section heading (`### key: ...`), or the key inside backticks:
    # `key`, `a.key`, `a.*.key`, `key.b` or `{a, key, b}`.
    return (re.search(r'^### ' + re.escape(key) + r'\b', text, re.M) is not None or
            re.search(r'`[^`\n]*?(?<![a-z_0-9])' + re.escape(key) + r'(?![a-z_0-9])[^`\n]*`', text) is not None)


def test_readme_tables_cover_every_key():
    for name in ('README.md', 'README.ja.md'):
        text = (ROOT / name).read_text()
        missing = sorted(k for k in accepted_keys() if not documented(text, k))
        assert not missing, f'{name} does not document: {missing}'


def test_reference_shows_every_key():
    text = (ROOT / 'examples/reference.json5').read_text()
    missing = sorted(k for k in accepted_keys() if not re.search(r'\b' + k + r'\b', text))
    assert not missing, f'reference.json5 does not show: {missing}'

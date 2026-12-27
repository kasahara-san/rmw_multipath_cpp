"""Every node.json5 key that multipath.config accepts is documented.

The docs/CONFIGURATION tables (English and Japanese) are the user's specification and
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
    # A section heading (`## key: ...`), or the key inside backticks:
    # `key`, `a.key`, `a.*.key`, `key.b` or `{a, key, b}`.
    return (re.search(r'^## `?' + re.escape(key) + r'\b', text, re.M) is not None or
            re.search(r'`[^`\n]*?(?<![a-z_0-9])' + re.escape(key) + r'(?![a-z_0-9])[^`\n]*`', text) is not None)


def test_configuration_tables_cover_every_key():
    for name in ('docs/CONFIGURATION.md', 'docs/CONFIGURATION.ja.md'):
        text = (ROOT / name).read_text()
        missing = sorted(k for k in accepted_keys() if not documented(text, k))
        assert not missing, f'{name} does not document: {missing}'


def test_reference_shows_every_key():
    text = (ROOT / 'examples/reference.json5').read_text()
    missing = sorted(k for k in accepted_keys() if not re.search(r'\b' + k + r'\b', text))
    assert not missing, f'reference.json5 does not show: {missing}'


def test_user_samples_are_ready_for_omr():
    """The samples in examples/README.md pass validation and what `omr` checks."""
    import sys
    sys.path.insert(0, str(ROOT/'control'))
    from multipath.config import load
    sample, fixtures = ROOT/'examples/control-pc.json5', ROOT/'tests/fixtures'
    for path in (sample, *(fixtures/f'multi-robot-{name}.json5' for name in ('control', 'a', 'b'))):
        name, data = path.name, load(path)
        assert data['omr']['management_interfaces'], name
        ids = {data['node']['id'], *(peer['id'] for peer in data['peers'])}
        for peer in data['peers']:
            assert 'mpquic' in peer['transports'], name
            if data['node']['role'] == 'server':
                assert peer.get('ssh'), name
        for rule in data['communication']['rules']:
            assert {rule['from'], rule['to']} <= ids, (name, rule['name'])


def test_the_sample_communication_also_fits_the_robot():
    """The sample tells the user to copy its communication section to the robot."""
    import json5
    from multipath.config import validate
    source = json5.loads((ROOT/'examples/control-pc.json5').read_text())
    source['node'] = {'id': 'robot1', 'role': 'router'}
    source['peers'] = [{'id': 'control'}]
    assert validate(source)['communication']['unlisted'] == 'deny'


def test_example_links_exist():
    """No document points at an example that was moved or removed."""
    for path in [*ROOT.glob('README*.md'), *(ROOT/'docs').glob('*.md'), *(ROOT/'examples').glob('*')]:
        text = path.read_text()
        prefix = 'examples/' if path.parent.name != 'examples' else ''
        for name in re.findall(r'\(' + r'(?:\.\./)?' + prefix + r'([A-Za-z0-9_-]+\.(?:json5|json|yaml|md))\)', text):
            assert (ROOT/'examples'/name).exists(), f'{path.name}: {name}'

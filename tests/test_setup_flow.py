"""Setup asks only what a person must decide; only the control PC needs codes."""
import importlib.util
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

import json5
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'control'))
from multipath import launcher, onboarding, provision as p
from multipath.config import ConfigError, load

COMMUNICATION = {'classes': {'default': {'priority': 3, 'reliability': 'reliable', 'transport': 'mptcp'}}}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.delenv('RMW_MULTIPATH_CONFIG_FILE', raising=False)
    monkeypatch.delenv('RMW_MULTIPATH_AUTO_APPLY', raising=False)
    monkeypatch.setenv('ROS_DOMAIN_ID', '10')
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path/'xdg'))
    monkeypatch.setenv('RMW_MULTIPATH_REPOSITORY', str(tmp_path/'repository'))
    monkeypatch.setattr(onboarding, 'default_route_interfaces', lambda: ['wlp1'])
    monkeypatch.setattr(onboarding, 'connected_interfaces', lambda: ['eno1', 'wlp1'])
    monkeypatch.setattr(onboarding, 'interface_addresses',
                        lambda names: ['192.168.11.40'] if 'wlp1' in names else [])


def answers(monkeypatch, *values):
    pending = list(values)
    def reply(prompt=''):
        if not pending:
            raise EOFError
        return pending.pop(0)
    monkeypatch.setattr('builtins.input', reply)
    return pending


def pc(tmp_path, name, **options):
    path = tmp_path/f'{name}.json5'
    onboarding.configure(node_id=name, output=str(path), **options)
    return path


def source(path):
    return json5.loads(path.read_text())


def test_a_robot_is_asked_its_role_only(monkeypatch, tmp_path):
    monkeypatch.setattr(onboarding, 'suggested_node_id', lambda: 'common-a3f2')
    left = answers(monkeypatch, '3', '2')
    path = tmp_path/'node.json5'
    onboarding.configure(interactive=True, output=str(path))
    assert left == []
    assert source(path)['node'] == {'id': 'common-a3f2', 'role': 'router', 'ros_domain_id': 10}
    assert source(path)['omr'] == {'interfaces': 'auto', 'management_interfaces': ['wlp1']}


def test_the_control_pc_is_asked_its_domain(monkeypatch, tmp_path):
    left = answers(monkeypatch, '1', 'x', '999', '42')
    path = tmp_path/'node.json5'
    onboarding.configure(interactive=True, output=str(path))
    assert left == [] and load(path)['node']['role'] == 'server'
    assert load(path)['node']['logical_domain'] == 42


def test_options_and_scripts_are_not_asked(monkeypatch, tmp_path):
    answers(monkeypatch)                         # any question raises EOFError
    onboarding.configure(role='router', node_id='r1', interactive=True, output=str(tmp_path/'a.json5'))
    onboarding.configure(role='server', output=str(tmp_path/'b.json5'))
    assert load(tmp_path/'b.json5')['node']['ros_domain_id'] == 10


def test_an_existing_file_is_never_replaced_silently(tmp_path):
    path = pc(tmp_path, 'control', role='server')
    with pytest.raises(ConfigError, match='already exists'):
        onboarding.configure(role='router', output=str(path))


def test_pcs_with_one_host_name_get_different_names(monkeypatch, tmp_path):
    monkeypatch.setattr(onboarding, 'default_node_id', lambda: 'a-very-long-host-name-of-a-robot')
    names = set()
    machine = tmp_path/'machine-id'
    machine.write_text('same image\n')
    for number in range(2):
        net = tmp_path/f'net{number}'
        (net/'eno1/device').mkdir(parents=True)
        (net/'eno1/address').write_text(f'02:00:00:00:00:0{number}\n')
        names.add(onboarding.suggested_node_id(net, machine))
        assert onboarding.suggested_node_id(net, machine) in names        # stable
    assert len(names) == 2
    # "<robot>-<control PC>" names a systemd service of at most 63 characters.
    assert all(len(name) <= 31 for name in names)


def test_the_control_pc_takes_whole_lines_and_reports_mistakes(monkeypatch, tmp_path, capsys):
    control = pc(tmp_path, 'control', role='server')
    lines = [f'  ./multipath pair add {onboarding.pairing_code(str(pc(tmp_path, name, role="router")))}  '
             for name in ('robot-a', 'robot-b')]
    left = answers(monkeypatch, lines[0], 'nonsense', lines[1].split()[-1], '', 'unread')
    assert onboarding.ask_robots(str(control)) == 2
    assert left == ['unread']
    assert [peer['id'] for peer in load(control)['peers']] == ['robot-a', 'robot-b']
    assert source(control)['peers'][0]['ssh']['host'] == '192.168.11.40'
    shown = capsys.readouterr().out
    assert 'added robot-a' in shown and 'not added: not an rmw_multipath pairing code' in shown


def test_a_code_that_reuses_a_name_from_another_address_is_pointed_out(monkeypatch, tmp_path):
    control = pc(tmp_path, 'control', role='server')
    robot = pc(tmp_path, 'robot', role='router')
    assert not onboarding.add_peer(onboarding.pairing_code(str(robot)), str(control))['updated']
    monkeypatch.setattr(onboarding, 'interface_addresses', lambda names: ['192.168.11.77'])
    result = onboarding.add_peer(onboarding.pairing_code(str(robot)), str(control))
    assert 'it was at 192.168.11.40' in onboarding.describe(result)


def test_a_robot_joins_without_anyone_pasting_there(monkeypatch, tmp_path):
    control = pc(tmp_path, 'control', role='server', domain=42)
    robot = pc(tmp_path, 'robot', role='router')
    code = onboarding.pairing_code(str(control))
    assert onboarding.join_control(code, 'robot', str(robot))['changed']
    data = load(robot)
    assert [peer['id'] for peer in data['peers']] == ['control'] and data['node']['role'] == 'router'
    # Its own nodes keep domain 10; on the network it is the control PC's 42.
    assert (data['node']['ros_domain_id'], data['node']['logical_domain']) == (10, 42)
    # A rerun of `multipath omr` leaves the file (and hand edits) alone ...
    edited = source(robot); edited['communication'] = COMMUNICATION
    robot.write_text(json.dumps(edited)); before = robot.read_text()
    assert not onboarding.join_control(code, 'robot', str(robot))['changed']
    assert robot.read_text() == before
    # ... until the control PC's domain changes.
    edited = source(control); edited['node']['ros_domain_id'] = 7; control.write_text(json.dumps(edited))
    assert onboarding.join_control(onboarding.pairing_code(str(control)), 'robot', str(robot))['changed']
    assert load(robot)['node']['logical_domain'] == 7
    assert source(robot)['communication'] == COMMUNICATION


def test_a_robot_is_not_taken_from_another_control_pc_silently(monkeypatch, tmp_path):
    first, second = (pc(tmp_path, name, role='server') for name in ('first', 'second'))
    robot = pc(tmp_path, 'robot', role='router')
    onboarding.join_control(onboarding.pairing_code(str(first)), 'robot', str(robot))
    before, code = robot.read_text(), onboarding.pairing_code(str(second))
    with pytest.raises(ConfigError, match="belongs to control PC 'first'"):
        onboarding.join_control(code, 'robot', str(robot))
    answers(monkeypatch, '')
    with pytest.raises(ConfigError, match='left with first'):
        onboarding.join_control(code, 'robot', str(robot), interactive=True)
    assert robot.read_text() == before
    answers(monkeypatch, 'y')
    result = onboarding.join_control(code, 'robot', str(robot), interactive=True)
    assert [peer['id'] for peer in load(robot)['peers']] == ['second']
    assert Path(result['backup']).read_text() == before


def test_join_refuses_the_wrong_pc(tmp_path):
    control, robot = pc(tmp_path, 'control', role='server'), pc(tmp_path, 'robot', role='router')
    code = onboarding.pairing_code(str(control))
    with pytest.raises(ConfigError, match="now named 'robot'"):
        onboarding.join_control(code, 'old-name', str(robot))
    with pytest.raises(ConfigError, match='set up as a control PC'):
        onboarding.join_control(code, 'other', str(pc(tmp_path, 'other', role='server')))
    with pytest.raises(ConfigError, match="not a control PC's code"):
        onboarding.join_control(onboarding.pairing_code(str(robot)), 'robot', str(robot))


def server_module():
    spec = importlib.util.spec_from_file_location('provision_server', ROOT/'bringup/provision-omr-server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('joined', [True, False])
def test_omr_registers_itself_on_the_robot_before_root_work(monkeypatch, tmp_path, joined):
    """Run the command that `omr` sends over SSH against a stand-in repository."""
    module = server_module()
    repository, programs, log = tmp_path/'robot repo', tmp_path/'bin', tmp_path/'log'
    repository.mkdir(); programs.mkdir()
    (repository/'multipath').write_text(
        f'#!/bin/sh\necho "$@" >> {log}\n[ "$2" != join ] || exit {0 if joined else 2}\n')
    (programs/'sudo').write_text(f'#!/bin/sh\n[ "$1" = -v ] || {{ echo sudo >> {log}; exec "$@"; }}\n')
    for program in (repository/'multipath', programs/'sudo'):
        program.chmod(0o755)
    def ssh(argv, input=None, **kwargs):
        if '-t' in argv:
            return subprocess.run(['bash', '-c', argv[-1]], capture_output=True, text=True,
                                  env=dict(os.environ, PATH=f'{programs}:{os.environ["PATH"]}'))
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(module.p, 'as_user', ssh)
    monkeypatch.setattr(module.p, 'invoking_user', lambda: pwd.getpwuid(os.getuid()))
    peer = {'id': 'robot', 'ssh': {'user': 'ros', 'host': '192.0.2.1', 'repository': str(repository)}}
    assert module.deliver(peer, b'bundle', 'rmwmp1-abc') is joined
    lines = log.read_text().splitlines()
    assert lines[0] == 'pair join rmwmp1-abc --as robot'
    assert lines[1:] == (['sudo', 'omr-router'] if joined else [])


class Units:
    """systemctl with a fixed set of running units."""
    def __init__(self, *running, stops=False):
        self.running, self.stops, self.calls = running, stops, []

    def __call__(self, argv, **kwargs):
        import fnmatch
        self.calls.append([str(a) for a in argv])
        patterns = [a for a in argv if str(a).endswith(('.service', '.path'))]
        if argv[1] in ('disable', 'stop') and self.stops:
            self.running = tuple(u for u in self.running if u not in argv)
        rows = [u for u in self.running if any(fnmatch.fnmatch(u, pattern) for pattern in patterns)]
        return subprocess.CompletedProcess(argv, 0, ''.join(f'{u} loaded active\n' for u in rows), '')

    def changes(self):
        return [c for c in self.calls if c[1] in ('stop', 'disable')]


ROBOT_UNITS = ('multipath-omr-links.service', 'rmw-multipath-omr-router.service',
               'multipath-backend-robot2-old-control.service')
CONTROL = {'node': {'id': 'control', 'role': 'server'}, 'peers': [{'id': 'robot'}]}


def test_a_role_change_stops_the_earlier_role_after_asking(monkeypatch):
    units = Units(*ROBOT_UNITS, 'multipath-backend-control-robot.service', 'multipath-addresses.service')
    monkeypatch.setattr(p.subprocess, 'run', units)
    monkeypatch.setattr(p.sys.stdin, 'isatty', lambda: True, raising=False)
    answers(monkeypatch, 'n')
    with pytest.raises(SystemExit, match='nothing was changed'):
        p.retire_leftovers(CONTROL)
    assert units.changes() == []
    answers(monkeypatch, '')
    p.retire_leftovers(CONTROL)
    assert units.changes() == [['systemctl', 'stop', 'multipath-peer-network.service'],
                               ['systemctl', 'disable', '--now', *ROBOT_UNITS]]


def test_without_a_terminal_nothing_is_stopped(monkeypatch):
    monkeypatch.setattr(p.sys.stdin, 'isatty', lambda: False, raising=False)
    units = Units(*ROBOT_UNITS)
    monkeypatch.setattr(p.subprocess, 'run', units)
    with pytest.raises(SystemExit, match='--yes'):
        p.retire_leftovers(CONTROL)
    # An old pairing alone does not block, as before.
    units.running = ROBOT_UNITS[2:]
    p.retire_leftovers(CONTROL)
    assert units.changes() == []
    p.retire_leftovers(CONTROL, assume_yes=True)
    assert units.changes() == [['systemctl', 'disable', '--now', ROBOT_UNITS[2]]]


def test_a_clean_pc_is_not_asked(monkeypatch):
    units = Units('multipath-backend-control-robot.service', 'multipath-server-l2.service')
    monkeypatch.setattr(p.subprocess, 'run', units)
    answers(monkeypatch)
    p.retire_leftovers(CONTROL)
    assert units.changes() == []


def test_closing_the_terminal_during_a_question_is_not_a_crash(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(launcher.sys.stdin, 'isatty', lambda: True, raising=False)
    answers(monkeypatch)
    assert launcher.main(['configure']) == 130
    assert not (tmp_path/'repository/config/node.json5').exists()


def uncomment_chatter(path):
    """What the user does: remove the slashes from `communication` to `},`."""
    text = path.read_text()
    start = text.index('  // communication: {')
    end = text.index('  // },\n', start) + len('  // },\n')
    path.write_text(text[:start] + text[start:end].replace('  // ', '  ') + text[end:])


def test_the_generated_file_passes_everything_until_the_example_is_enabled(tmp_path):
    from multipath.router import generate
    control = pc(tmp_path, 'control', role='server')
    robots = [pc(tmp_path, name, role='router') for name in ('robot-a', 'robot-b')]
    assert 'CONTROL-PC-NAME' in robots[0].read_text() and 'ROBOT-NAME' in control.read_text()
    for robot in robots:
        onboarding.add_peer(onboarding.pairing_code(str(robot)), str(control))
        onboarding.join_control(onboarding.pairing_code(str(control)), None, str(robot))
    files = [control, *robots]
    ports = []
    for path in files:
        assert '何も設定しなければ、すべての通信が' in path.read_text() and '-NAME' not in path.read_text()
        data = load(path)
        assert data['communication']['unlisted'] == 'allow' and data['communication']['rules'] == []
        ports.append({c['port'] for c in data['communication']['classes'].values()})
        uncomment_chatter(path)
        data = load(path)
        assert data['communication']['unlisted'] == 'deny'
        # The port that `omr` set up stays in use: no new root setup is needed.
        assert {c['port'] for c in data['communication']['classes'].values()} == ports[-1]
        generate(data, tmp_path/path.stem)
    rules = [[(r['name'], r['from'], r['to'], r['bidirectional']) for r in load(path)['communication']['rules']]
             for path in files]
    assert rules[1] == [('/chatter', 'control', 'robot-a', True)]
    assert rules[2] == [('/chatter', 'control', 'robot-b', True)]
    assert rules[0] == rules[1] + rules[2]
    # Both PCs let /chatter data in and out; nothing else has a data rule.
    for path, peers in ((control, {'robot-a', 'robot-b'}), (robots[0], {'control'}), (robots[1], {'control'})):
        assert topic_flows(path, tmp_path/'acl') == {
            (peer, '10/chatter/*/*'): {'ingress', 'egress'} for peer in peers}


def test_enabled_rules_survive_adding_a_robot(tmp_path):
    control = pc(tmp_path, 'control', role='server')
    onboarding.add_peer(onboarding.pairing_code(str(pc(tmp_path, 'robot-a', role='router'))), str(control))
    uncomment_chatter(control)
    onboarding.add_peer(onboarding.pairing_code(str(pc(tmp_path, 'robot-b', role='router'))), str(control))
    assert [r['to'] for r in load(control)['communication']['rules']] == ['robot-a']
    assert '// communication' not in control.read_text()


def topic_flows(path, output):
    """{(peer, key): directions in which the Router passes that topic's data}."""
    from multipath.router import generate
    manifest = generate(load(path), output)
    acl = json.loads(Path(manifest['files']['router.json5']).read_text())['access_control']
    assert acl['default_permission'] == 'deny'
    rules, flows = {rule['id']: rule for rule in acl['rules']}, {}
    for policy in acl['policies']:
        for rule in (rules[name] for name in policy['rules']):
            for key in rule['key_exprs']:
                if 'put' in rule['messages'] and not key.startswith('@') and '/@adv/' not in key \
                        and policy['subjects'] != ['local']:
                    flows.setdefault((policy['subjects'][0], key), set()).update(rule['flows'])
    return flows


def test_bidirectional_applies_to_topics_only(tmp_path):
    from multipath.config import expand_rules, validate
    def pairs(*rules):
        data = validate({'node': {'id': 'c', 'role': 'server'}, 'peers': [{'id': 'r'}],
                         'communication': {'rules': [dict({'from': 'c', 'to': 'r'}, **rule) for rule in rules]}})
        return [(rule['name'], rule['from'], rule['to']) for rule in expand_rules(data)]
    topic = dict(kind='topic', name='/t', type='std_msgs/msg/String')
    assert pairs(topic) == [('/t', 'c', 'r')]
    assert pairs(dict(topic, bidirectional=True)) == [('/t', 'c', 'r'), ('/t', 'r', 'c')]
    # An explicit rule for the reverse direction decides that direction.
    reverse = dict(topic, **{'from': 'r', 'to': 'c'})
    assert pairs(dict(topic, bidirectional=True), dict(reverse, allow=False)) == [('/t', 'c', 'r')]
    assert pairs(dict(topic, bidirectional=True), reverse) == [('/t', 'c', 'r'), ('/t', 'r', 'c')]
    # The robot must not gain the right to call the control PC's service.
    assert pairs(dict(kind='service', name='/s', type='std_srvs/srv/Trigger')) == [('/s', 'c', 'r')]


@pytest.mark.parametrize('node, role, peer', [('c', 'server', 'r'), ('r', 'router', 'c')])
def test_a_bidirectional_topic_is_rate_limited_on_both_pcs(tmp_path, node, role, peer):
    from multipath.config import validate
    from multipath.router import generate
    data = validate({'node': {'id': node, 'role': role}, 'peers': [{'id': peer}], 'communication': {
        'classes': {'slow': {'priority': 4, 'reliability': 'best_effort', 'transport': 'mpquic',
                             'maximum_frequency_hz': 5}},
        'rules': [{'kind': 'topic', 'name': '/t', 'type': 'std_msgs/msg/String', 'class': 'slow',
                   'from': 'c', 'to': 'r', 'bidirectional': True}]}})
    router = json.loads(Path(generate(data, tmp_path)['files']['router.json5']).read_text())
    assert [rule['freq'] for item in router['downsampling'] for rule in item['rules']] == [5]


def test_down_stops_every_service_of_this_program_and_no_other(monkeypatch):
    ours = ('rmw-multipath-apply.path', 'multipath-addresses.service', 'multipath-peer-network.service',
            'rmw-multipath-omr.service', 'multipath-server-l2.service', 'multipath-ss-auto-server.service',
            'multipath-mqvpn-auto-server-robot.service', 'systemd-nspawn@rmw-omr-server.service',
            'rmw-multipath-omr-server-network.service', 'multipath-server-autoip-fa1f.service', *ROBOT_UNITS)
    others = ('mptcp.service', 'ic120-omr.service', 'multipathd.service', 'systemd-nspawn@other.service')
    monkeypatch.setattr(p, 'exclusive', lambda: None)
    units = Units(*ours, *others, stops=True)
    monkeypatch.setattr(p.subprocess, 'run', units)
    p.stop_everything()
    assert units.running == others
    # The watch goes first, so that nothing is applied while stopping.
    assert units.changes()[0] == ['systemctl', 'disable', '--now', 'rmw-multipath-apply.path']
    before = len(units.changes())
    p.stop_everything()                                   # again: nothing left to do
    assert len(units.changes()) == before
    monkeypatch.setattr(p.subprocess, 'run', Units(*ours))  # refuses to stop
    with pytest.raises(SystemExit, match='still running'):
        p.stop_everything()


def test_down_prints_how_to_restore_the_overlays():
    spec = importlib.util.spec_from_file_location('down', ROOT/'bringup/down.py')
    down = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(down)
    block = '\n'.join(['source /other/install/local_setup.bash', down.BEGIN,
                       'source /repo/bringup/activate-rmw.sh', r'source /ws/my\ robot/install/local_setup.bash',
                       'export ROS_DOMAIN_ID=10', down.END])
    assert down.setup_command(block) == "./multipath setup --overlay '/ws/my robot'"
    assert down.setup_command('') == './multipath setup'


def test_after_down_registered_robots_need_no_new_line(monkeypatch, tmp_path):
    from multipath import launcher
    control = pc(tmp_path, 'control', role='server')
    ask = ['pair', 'ask', '--config', str(control)]
    answers(monkeypatch, '')
    assert launcher.main(ask) == 3        # no robot yet: nothing to set up
    onboarding.add_peer(onboarding.pairing_code(str(pc(tmp_path, 'robot', role='router'))), str(control))
    answers(monkeypatch, '')
    assert launcher.main(ask) == 0        # setup goes on to offer `omr`


def test_start_after_down_points_to_getting_started(tmp_path):
    import os
    import subprocess
    (tmp_path/'bin').mkdir()
    fake = tmp_path/'bin/systemctl'
    fake.write_text('#!/bin/sh\nexit 1\n')      # the user service is disabled
    fake.chmod(0o755)
    unit = tmp_path/'config/systemd/user/rmw-multipath-router.service'
    unit.parent.mkdir(parents=True)
    unit.touch()
    result = subprocess.run([str(ROOT/'multipath'), 'start'], capture_output=True, text=True, timeout=30,
                            env={**os.environ, 'PATH': f"{tmp_path/'bin'}:{os.environ['PATH']}",
                                 'XDG_CONFIG_HOME': str(tmp_path/'config')})
    assert result.returncode == 2 and 'Get started' in result.stderr


def test_the_control_pc_is_asked_once_about_the_robots_domain(monkeypatch, tmp_path, capsys):
    control = pc(tmp_path, 'control', role='server', domain=42)
    answers(monkeypatch)
    onboarding.ask_domains(str(control))                 # no robot yet: not asked
    onboarding.add_peer(onboarding.pairing_code(str(pc(tmp_path, 'robot', role='router'))), str(control))
    onboarding.ask_domains(str(control))                 # no answer: nothing is decided
    assert 'align_robot_domains' not in source(control)['node']
    left = answers(monkeypatch, 'maybe', 'NO')
    onboarding.ask_domains(str(control))
    assert left == [] and source(control)['node']['align_robot_domains'] is False
    onboarding.ask_domains(str(control))                 # decided: not asked again
    assert launcher.main(['domain', '--robots', 'same', '--config', str(control)]) == 0
    assert source(control)['node']['align_robot_domains'] is True
    assert 'sudo ./multipath omr' in capsys.readouterr().out
    assert launcher.main(['domain', '--robots', 'same', '--config', str(pc(tmp_path, 'r2', role='router'))]) == 2


def test_an_aligned_robot_takes_the_control_pcs_domain(tmp_path):
    control, robot = pc(tmp_path, 'control', role='server', domain=42), pc(tmp_path, 'robot', role='router')
    code = onboarding.pairing_code(str(control))
    onboarding.join_control(code, 'robot', str(robot))              # "no": it keeps 10
    assert load(robot)['node']['ros_domain_id'] == 10
    assert onboarding.join_control(code, 'robot', str(robot), domain=42)['changed']
    assert (load(robot)['node']['ros_domain_id'], load(robot)['node']['logical_domain']) == (42, 42)
    assert not onboarding.join_control(code, 'robot', str(robot), domain=42)['changed']


def test_one_pcs_domain_changes_without_touching_the_others(tmp_path):
    control, robot = pc(tmp_path, 'control', role='server', domain=42), pc(tmp_path, 'robot', role='router')
    onboarding.add_peer(onboarding.pairing_code(str(robot)), str(control))
    onboarding.join_control(onboarding.pairing_code(str(control)), 'robot', str(robot))
    for path in (control, robot):
        assert launcher.main(['domain', '7', '--config', str(path)]) == 0
        # The domain on the network stays, so the other PC still understands this one.
        assert (load(path)['node']['ros_domain_id'], load(path)['node']['logical_domain']) == (7, 42)
    assert onboarding.set_domain(7, str(robot)) is None
    assert launcher.main(['domain', '999', '--config', str(robot)]) == 2


@pytest.mark.parametrize('align', [True, False])
def test_omr_sends_the_domain_only_when_aligning(monkeypatch, tmp_path, align):
    module, sent = server_module(), []
    def ssh(argv, input=None, **kwargs):
        sent.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(module.p, 'as_user', ssh)
    monkeypatch.setattr(module.p, 'invoking_user', lambda: pwd.getpwuid(os.getuid()))
    peer = {'id': 'robot', 'ssh': {'user': 'ros', 'host': '192.0.2.1', 'repository': '/repo'}}
    assert module.deliver(peer, b'bundle', 'rmwmp1-abc', 42 if align else None)
    assert any('pair join rmwmp1-abc --as robot --domain 42 ||' in text for text in sent) is align


def test_refresh_changes_the_domain_and_keeps_overlays(tmp_path):
    rc, config = tmp_path/'bashrc', pc(tmp_path, 'robot', role='router', domain=42)
    script = ['bash', str(ROOT/'bringup/install-shell-env.sh')]
    overlay = tmp_path/'my ws/install/local_setup.bash'
    overlay.parent.mkdir(parents=True); overlay.touch()
    environment = dict(os.environ, RMW_MULTIPATH_BASHRC=str(rc), RMW_MULTIPATH_CONFIG_FILE=str(config))
    def run(*options):
        subprocess.run([*script, *options], env=environment, check=True, capture_output=True, timeout=60)
        return rc.read_text()
    rc.write_text('mine\n')
    assert run('--refresh') == 'mine\n'                     # --no-shell stays untouched
    before = run('--overlay', str(tmp_path/'my ws'))
    onboarding.set_domain(7, str(config))
    assert run('--refresh') == before.replace('ROS_DOMAIN_ID=42', 'ROS_DOMAIN_ID=7') != before

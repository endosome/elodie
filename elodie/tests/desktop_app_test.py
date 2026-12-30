"""The modules of the desktop app (app/), run with Node.js but without Electron."""
import json
import os
import shutil
import subprocess

import pytest

node = shutil.which('node')
pytestmark = pytest.mark.skipif(node is None, reason='Needs Node.js')
MODULES = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'app', 'modules')

# Print the program and arguments instead of running it. exec() would run a shell
BROADCAST = '''
var child = require('child_process'), calls = [], sent = [], output = process.stdout.write.bind(process.stdout);
console.log = function() {};
child.execFile = function(file, args, callback) { calls.push([file].concat(args)); callback(null, '{"a": 1}\\n', ''); };
child.exec = child.execSync = child.spawn = function() { calls.push('SHELL'); };
require(process.argv[1] + '/broadcast.js')[process.argv[2]](
  {sender: {send: function(name) { sent.push(name); }}}, JSON.parse(process.argv[3]));
output(JSON.stringify([calls, sent]));
'''
EVIL = ['/tmp/$(touch x) `id` "; rm -rf y; ".jpg', '-rf.jpg', "it's.jpg"]


def _broadcast(function, arguments):
    result = subprocess.run([node, '-e', BROADCAST, MODULES, function, json.dumps(arguments)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls, sent = json.loads(result.stdout)
    assert 'SHELL' not in calls
    return [call[1:] for call in calls], sent


def test_update_gives_names_and_values_as_they_are():
    calls, sent = _broadcast('updatePhotos', {
        'files': EVIL, 'location': '', 'album': '$(id)', 'datetime': '2020-01-01', 'title': '"; id; "'})
    assert calls == [['update', '--album=$(id)', '--time=2020-01-01', '--title="; id; "', '--'] + EVIL]
    assert sent == ['update-photos-success']


def test_import_gives_the_folders_as_they_are():
    calls, sent = _broadcast('importPhotos', {'source': EVIL[0], 'destination': '-x'})
    assert calls == [['import', '--source=' + EVIL[0], '--destination=-x']]
    assert sent == ['update-import-success']


@pytest.mark.parametrize('function, arguments', [
    ('updatePhotos', {'files': []}), ('updatePhotos', {}), ('importPhotos', {'source': 'a', 'destination': ''}),
    ('importPhotos', {'destination': 'a'})])
def test_nothing_is_run_without_files(function, arguments):
    assert _broadcast(function, arguments)[0] == []


def _save_key(home, config, key):
    (home / '.elodie').mkdir()
    path = home / '.elodie' / 'config.ini'
    if config:
        path.write_text(config)
    script = "require(process.argv[1] + '/config.js').writeConfig({mapQuestKey: process.argv[2]})"
    subprocess.run([node, '-e', script, MODULES, key], check=True, capture_output=True,
                   env=dict(os.environ, HOME=str(home), USERPROFILE=str(home)))
    return path.read_text()


@pytest.mark.parametrize('key', ['abc', '$&$1'])
@pytest.mark.parametrize('config', [None, '[MapQuest]\nkey=old\nprefer_english_names=True\n\n[Directory]\nyear=%Y\n'])
def test_saving_the_key_keeps_the_other_settings(tmp_path, config, key):
    written = _save_key(tmp_path, config, key)
    assert 'key=%s\n' % key in written + '\n'
    if config:
        assert written == config.replace('old', key)


@pytest.mark.parametrize('config, expected', [
    ('[Directory]\nyear=%Y', '[Directory]\nyear=%Y\n[MapQuest]\nkey=abc\n'),
    ('[MapQuest]\nprefer_english_names=True\n', '[MapQuest]\nkey=abc\nprefer_english_names=True\n'),
    ('[PluginX]\napi_key=1\n', '[PluginX]\napi_key=1\n[MapQuest]\nkey=abc\n')])
def test_saving_the_first_key(tmp_path, config, expected):
    assert _save_key(tmp_path, config, 'abc') == expected

"""File names which must do no harm."""
import os
import shutil
import subprocess
import sys

import pytest

from click.testing import CliRunner

import helper
from elodie.external.pyexiftool import ExifTool, file_argument
from elodie.tests.elodie_test import elodie, elodie_path

not_on_windows = pytest.mark.skipif(helper.is_windows(), reason='Windows does not allow such names')


def _import(source, destination, *options):
    return CliRunner().invoke(elodie._import, ['--destination', str(destination)] + list(options) + [str(source)])


def _imported(library):
    return sorted(os.path.relpath(str(p), str(library)) for p in library.rglob('*.*') if p.is_file())


@not_on_windows
def test_a_file_name_cannot_run_code(tmp_path, monkeypatch):
    # ExifTool reads one argument per line: -if in the name of a file ran Perl
    monkeypatch.chdir(tmp_path)
    source = tmp_path / 'source'
    source.mkdir()
    name = "a\n-if\nopen(F,chr(62).'PWNED')\n.jpg"
    shutil.copy(helper.get_file('plain.jpg'), str(source / name))
    shutil.copy(helper.get_file('with-title.jpg'), str(source / 'good.jpg'))

    script = [sys.executable, elodie_path]
    result = subprocess.run(script + ['import', '--destination', str(tmp_path / 'library'), str(source)],
                            capture_output=True, text=True)
    updated = subprocess.run(script + ['update', '--title', 'x', str(source / name)], capture_output=True, text=True)

    assert not (tmp_path / 'PWNED').exists()
    assert result.returncode == updated.returncode == 1
    assert 'contains a line break. Rename it' in result.stderr
    assert 'contains a line break. Rename it' in updated.stderr
    # The other files are imported
    assert len(_imported(tmp_path / 'library')) == 1


def test_no_argument_of_exiftool_can_contain_a_line_break():
    for value in (b'-ver\n-execute', b'x\r-ver'):
        with pytest.raises(ValueError):
            ExifTool().execute(value)
    for read in (ExifTool().get_metadata, lambda p: ExifTool().get_tag('XMP:Title', p)):
        with pytest.raises(ValueError):
            read('/tmp/a\n-ver.jpg')


def test_file_arguments(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = os.fsencode(os.getcwd())
    assert file_argument('/a/-b.jpg') == b'/a/-b.jpg'
    for name in ('-b.jpg', '#1.jpg', ' a.jpg', 'a/../b.jpg'):
        assert file_argument(name) == folder + b'/' + name.encode()


@not_on_windows
@pytest.mark.parametrize('name', ['#1.jpg', ' a.jpg', '-b.jpg', '$HOME `id` "q" \'s\' %d.jpg'])
def test_import_a_file_with_an_unusual_relative_name(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    name = os.fsdecode(name)
    shutil.copy(helper.get_file('plain.jpg'), name)

    result = CliRunner().invoke(elodie._import, ['--destination', str(tmp_path / 'library'), '--', name])

    assert 'Success                        1' in result.output, result.output
    (imported,) = _imported(tmp_path / 'library')
    assert ExifTool().get_tag('XMP:OriginalFileName', str(tmp_path / 'library' / imported)) is not None

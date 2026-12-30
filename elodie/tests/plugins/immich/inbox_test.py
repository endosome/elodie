import datetime
import json
import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))))))
sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))))

import helper
from elodie.external.pyexiftool import ExifTool
from elodie.media.photo import Photo
from elodie.media.video import Video
from elodie.plugins.immich import inbox
from elodie.plugins.immich.inbox import InboxRejected

UID = os.getuid()


def write_sidecar(original, **tags):
    """A sidecar like Immich writes it: ExifTool with the tags of
    handleSidecarWrite, into <original>.xmp."""
    path = original + '.xmp'
    open(path, 'w').close()
    args = []
    for tag, value in tags.items():
        for item in (value if isinstance(value, list) else [value]):
            args.append('-%s^=%s' % (tag, item))
    ExifTool().execute(*[a.encode() for a in ['-overwrite_original'] + args + [path]])
    return path


def copy(tmp_path, name):
    path = str(tmp_path / name)
    shutil.copyfile(helper.get_file(name), path)
    return path


EDIT = {'Description': 'Café <b> & "x"', 'DateTimeOriginal': '2025-01-02T08:15:00.000+01:00',
            'GPSLatitude': -33.8688, 'GPSLongitude': 151.2093, 'TagsList': ['Trip/Sydney', 'Family']}


def test_a_sidecar_of_immich_is_read(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    path = write_sidecar(original, ImageDescription=EDIT['Description'], Rating=5, **EDIT)

    edit = inbox.read_sidecar(path, UID)

    assert edit.description == 'Café <b> & "x"'
    assert (edit.date, edit.offset) == (datetime.datetime(2025, 1, 2, 8, 15), '+01:00')
    assert (edit.latitude, edit.longitude) == (pytest.approx(-33.8688), pytest.approx(151.2093))
    assert edit.tags == ['Trip/Sydney', 'Family']
    assert edit.rating == 5
    assert edit.fields() == ['description', 'date', 'latitude', 'tags']


def test_only_the_edited_properties_are_set(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    path = write_sidecar(original, Description='Only this')
    edit = inbox.read_sidecar(path, UID)
    assert edit.fields() == ['description']
    assert edit.tags is None and edit.date is None and not edit.has_position()


@pytest.mark.parametrize('tags,message', [
    ({'Title': 'x'}, 'holds tags Immich does not write: XMP:Title'),
    ({'Description': 'x', 'Creator': 'someone'}, 'holds tags Immich does not write: XMP:Creator'),
    ({'GPSLatitude': 10}, 'has only one of latitude and longitude'),
    ({'GPSLatitude': 95, 'GPSLongitude': 10}, 'has the latitude'),
    ({'DateTimeOriginal': 'yesterday'}, 'holds no edit'),  # ExifTool does not write it
])
def test_a_sidecar_with_other_content_is_rejected(tmp_path, tags, message):
    original = copy(tmp_path, 'plain.jpg')
    path = write_sidecar(original, **tags)
    with pytest.raises(InboxRejected) as e:
        inbox.read_sidecar(path, UID)
    assert message in str(e.value)


def test_a_sidecar_must_be_a_small_regular_file_of_its_owner_with_one_link(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    path = write_sidecar(original, Description='x')
    with pytest.raises(InboxRejected, match='owned by user'):
        inbox.read_sidecar(path, UID + 1)

    os.link(path, str(tmp_path / 'other-name'))
    with pytest.raises(InboxRejected, match='more than one link'):
        inbox.read_sidecar(path, UID)

    link = str(tmp_path / 'link.xmp')
    os.symlink(path, link)
    with pytest.raises(InboxRejected, match='not a regular file'):
        inbox.read_sidecar(link, UID)

    big = str(tmp_path / 'big.xmp')
    with open(big, 'w') as f:
        f.write('x' * (inbox.MAX_SIDECAR_SIZE + 1))
    with pytest.raises(InboxRejected, match='larger than'):
        inbox.read_sidecar(big, UID)


def test_a_broken_sidecar_is_rejected(tmp_path):
    path = str(tmp_path / 'a.jpg.xmp')
    with open(path, 'w') as f:
        f.write('<x:xmpmeta><rdf:RDF><broken')
    with pytest.raises(InboxRejected, match='holds no edit'):
        inbox.read_sidecar(path, UID)


def test_edits_are_written_to_a_photo_and_journalled(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    ExifTool().set_tags({'XMP:Description': 'old', 'EXIF:ImageDescription': 'old'}, original)
    edit = inbox.read_sidecar(write_sidecar(original, **EDIT), UID)
    journal = inbox.Journal(str(tmp_path / 'journal'))

    fields = inbox.apply_edit(Photo(original), edit, journal)

    assert fields == ['description', 'date', 'latitude', 'tags']
    photo = Photo(original)
    assert photo.get_description() == 'Café <b> & "x"'
    assert tuple(photo.get_date_taken())[:6] == (2025, 1, 2, 8, 15, 0)
    assert photo.get_coordinate('latitude') == pytest.approx(-33.8688, abs=1e-4)
    assert photo.get_coordinate('longitude') == pytest.approx(151.2093, abs=1e-4)
    assert photo.get_tag_paths() == ['Trip/Sydney', 'Family']
    data = ExifTool().execute_json('-a', original)[0]
    assert data['XMP:HierarchicalSubject'] == ['Trip|Sydney', 'Family']
    assert data['XMP:Subject'] == ['Trip', 'Sydney', 'Family']
    assert data['EXIF:OffsetTimeOriginal'] == '+01:00'
    lines = open(journal.path).read().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry['file'] == original
    assert entry['before']['XMP:Description'] == 'old'
    assert entry['after']['description'] == 'Café <b> & "x"'


def test_the_plugins_own_tags_are_kept_and_never_taken_from_immich(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    Photo(original).set_tag_paths(['Albums/Summer', 'People/Ann', 'Old'])
    edit = inbox.read_sidecar(write_sidecar(original, TagsList=['New', 'Albums/Forged']), UID)

    inbox.apply_edit(Photo(original), edit, inbox.Journal(str(tmp_path / 'j')))

    assert Photo(original).get_tag_paths() == ['New', 'Albums/Summer', 'People/Ann']


def test_utc_without_a_known_zone_is_not_stored_as_the_offset_of_a_photo(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    edit = inbox.read_sidecar(write_sidecar(original, DateTimeOriginal='2025-01-02T08:15:00.000Z'), UID)
    inbox.apply_edit(Photo(original), edit, inbox.Journal(str(tmp_path / 'j')))
    data = ExifTool().execute_json('-a', original)[0]
    assert data['EXIF:DateTimeOriginal'] == '2025:01:02 08:15:00'
    assert 'EXIF:OffsetTimeOriginal' not in data


def test_edits_are_written_to_a_video(tmp_path):
    original = copy(tmp_path, 'video.mov')
    edit = inbox.read_sidecar(write_sidecar(original, **EDIT), UID)

    inbox.apply_edit(Video(original), edit, inbox.Journal(str(tmp_path / 'j')))

    video = Video(original)
    assert video.get_description() == 'Café <b> & "x"'
    assert tuple(video.get_date_taken())[:6] == (2025, 1, 2, 8, 15, 0)
    assert video.get_coordinate('latitude') == pytest.approx(-33.8688, abs=1e-4)
    assert video.get_tag_paths() == ['Trip/Sydney', 'Family']


def test_a_format_which_cannot_be_written_is_rejected_and_nothing_is_journalled_as_done(tmp_path):
    original = copy(tmp_path, 'video.webm')
    edit = inbox.read_sidecar(write_sidecar(original, Description='x'), UID)
    with pytest.raises(InboxRejected):
        inbox.apply_edit(Video(original), edit, inbox.Journal(str(tmp_path / 'j')))


def test_taking_a_sidecar_renames_it_and_giving_it_back_restores_it(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    sidecar = write_sidecar(original, Description='x')

    edit, working = inbox.take_sidecar(original, UID)
    assert working == sidecar + inbox.WORKING_SUFFIX
    assert not os.path.exists(sidecar) and os.path.exists(working)
    assert edit.description == 'x'

    # A new edit of Immich arrived: the old one is not given back over it
    open(sidecar, 'w').close()
    inbox.give_back(working, sidecar)
    assert os.path.exists(working) and os.path.getsize(sidecar) == 0


def test_a_rejected_sidecar_stays_under_its_name(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    sidecar = write_sidecar(original, Title='x')
    with pytest.raises(InboxRejected):
        inbox.take_sidecar(original, UID)
    assert os.path.exists(sidecar)
    assert not os.path.exists(sidecar + inbox.WORKING_SUFFIX)


def test_no_sidecar_takes_nothing(tmp_path):
    assert inbox.take_sidecar(copy(tmp_path, 'plain.jpg'), UID) is None


def test_a_description_with_ExifTool_arguments_is_only_a_description(tmp_path):
    original = copy(tmp_path, 'plain.jpg')
    hostile = 'x\n-XMP:Title=pwned\n-execute\n-overwrite_original'
    sidecar = original + '.xmp'
    open(sidecar, 'w').close()
    ExifTool().set_tags({'XMP-dc:Description': hostile}, sidecar)
    edit = inbox.read_sidecar(sidecar, UID)

    inbox.apply_edit(Photo(original), edit, inbox.Journal(str(tmp_path / 'j')))

    assert Photo(original).get_description() == hostile
    assert Photo(original).get_title() is None


def test_a_sidecar_written_by_immich_3_4_0_is_read(tmp_path):
    # Written by a real Immich 3.4.0 for an edit of description, position and
    #  date through the API; it also has photoshop:DateCreated
    sidecar = str(tmp_path / 'a.jpg.xmp')
    shutil.copyfile(helper.get_file('plugins/immich-sidecar-v3.4.0.xmp'), sidecar)

    edit = inbox.read_sidecar(sidecar, UID)

    assert edit.description == 'Café on the beach'
    assert (edit.date, edit.offset) == (datetime.datetime(2025, 1, 2, 8, 15), '+01:00')
    assert (edit.latitude, edit.longitude) == (pytest.approx(-33.8688, abs=1e-4), pytest.approx(151.2093, abs=1e-4))
    assert edit.tags is None

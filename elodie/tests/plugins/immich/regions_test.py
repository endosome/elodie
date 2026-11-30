import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))))))
sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))))

import helper
from elodie.external.pyexiftool import ExifTool
from elodie.plugins.immich import regions


def immich_orient(x, y, w, h, orientation):
    """Immich's orientRegionInfo (metadata.service.ts, v3.4.0): the stored
    region to the one in the image as it is shown."""
    if orientation == 2:
        x = 1 - x
    elif orientation == 3:
        x, y = 1 - x, 1 - y
    elif orientation == 4:
        y = 1 - y
    elif orientation == 5:
        x, y = y, x
    elif orientation == 6:
        x, y = 1 - y, x
    elif orientation == 7:
        x, y = 1 - y, 1 - x
    elif orientation == 8:
        x, y = y, 1 - x
    if orientation in (5, 6, 7, 8):
        w, h = h, w
    return x, y, w, h


@pytest.mark.parametrize('orientation', range(1, 9))
@pytest.mark.parametrize('box', [(0.5, 0.5, 0.2, 0.1), (0.2, 0.7, 0.1, 0.3), (0.9, 0.1, 0.05, 0.05)])
def test_the_region_is_the_inverse_of_what_immich_does(orientation, box):
    stored = regions.to_stored(*immich_orient(*box, orientation), orientation)
    assert stored == pytest.approx(box)


def test_a_face_of_immich_becomes_a_region_in_the_stored_image():
    # A 1000 x 800 picture as shown; the file is rotated 90 degrees
    face = {'imageWidth': 1000, 'imageHeight': 800, 'boundingBoxX1': 100, 'boundingBoxY1': 80,
            'boundingBoxX2': 300, 'boundingBoxY2': 240}
    region = regions.face_to_region(face, 'Ann', 6)
    shown = immich_orient(*[region['Area'][k] for k in 'XYWH'], 6)
    assert shown == pytest.approx((0.2, 0.2, 0.2, 0.2))
    assert region['Description'] == regions.MARKER and region['Area']['Unit'] == 'normalized'


@pytest.mark.parametrize('name', ['Ann', 'A,B', 'A}B', 'A]B', 'A|B', 'x,y|z]}w', 'Zażółć Gęślą', "O'Neil", 'Q"uote', 'A&B <c>', 'A=B'])
def test_names_survive_a_round_trip_through_exiftool(tmp_path, name):
    path = str(tmp_path / 'a.jpg')
    shutil.copyfile(helper.get_file('plain.jpg'), path)
    face = {'imageWidth': 100, 'imageHeight': 80, 'boundingBoxX1': 10, 'boundingBoxY1': 8,
            'boundingBoxX2': 30, 'boundingBoxY2': 24}
    region = regions.face_to_region(face, name)
    argument = regions.struct_argument([region], 100, 80)

    ExifTool().set_tags({'XMP-mwg-rs:RegionInfo': argument}, path)

    info = ExifTool().execute_json('-struct', '-XMP-mwg-rs:RegionInfo', path)[0]['XMP:RegionInfo']
    assert info['AppliedToDimensions'] == {'W': 100, 'H': 80, 'Unit': 'pixel'}
    got = info['RegionList'] if isinstance(info['RegionList'], list) else [info['RegionList']]
    assert [r['Name'] for r in got] == [name]
    assert got[0]['Description'] == regions.MARKER
    assert float(got[0]['Area']['X']) == pytest.approx(0.2)
    assert float(got[0]['Area']['W']) == pytest.approx(0.2)


def test_foreign_regions_are_kept():
    ours = regions.face_to_region({'imageWidth': 10, 'imageHeight': 10, 'boundingBoxX1': 0,
                                   'boundingBoxY1': 0, 'boundingBoxX2': 5, 'boundingBoxY2': 5}, 'Ann')
    foreign = {'Name': 'Carl', 'Type': 'Face', 'Area': {'X': 0.5, 'Y': 0.5, 'W': 0.1, 'H': 0.1, 'Unit': 'normalized'}}
    old = dict(ours, Name='Old')
    assert regions.merge_regions([foreign, old], [ours]) == [foreign, ours]

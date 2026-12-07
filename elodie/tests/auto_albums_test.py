import unittest

from elodie import auto_albums
from elodie.auto_albums import AutoAlbumsConfig

CONFIG = AutoAlbumsConfig()
PNG = {'File:FileType': 'PNG', 'PNG:ImageWidth': 1170, 'PNG:ImageHeight': 2532}


class AutoAlbumsTest(unittest.TestCase):
    def test_tag_in_exif_or_xmp(self):
        self.assertEqual(auto_albums.match({'EXIF:UserComment': 'Screenshot'}, CONFIG), 'tag')
        self.assertEqual(auto_albums.match({'XMP:UserComment': 'Screenshot'}, CONFIG), 'tag')
        self.assertIsNone(auto_albums.match({'EXIF:UserComment': 'A screenshot of'}, CONFIG))

    def test_tag_switch(self):
        config = AutoAlbumsConfig(tag=False)
        self.assertIsNone(auto_albums.match({'EXIF:UserComment': 'Screenshot'}, config))

    def test_size_both_orientations_without_camera(self):
        self.assertEqual(auto_albums.match(PNG, CONFIG), 'size')
        landscape = dict(PNG, **{'PNG:ImageWidth': 2532, 'PNG:ImageHeight': 1170})
        self.assertEqual(auto_albums.match(landscape, CONFIG), 'size')
        self.assertIsNone(auto_albums.match(dict(PNG, **{'PNG:ImageWidth': 1280, 'PNG:ImageHeight': 800}), CONFIG))

    def test_size_not_with_camera_data_or_a_different_comment(self):
        self.assertIsNone(auto_albums.match(dict(PNG, **{'EXIF:Make': 'Apple'}), CONFIG))
        self.assertIsNone(auto_albums.match(dict(PNG, **{'EXIF:UserComment': 'Something'}), CONFIG))

    def test_size_only_png(self):
        self.assertIsNone(auto_albums.match(dict(PNG, **{'File:FileType': 'JPEG'}), CONFIG))

    def test_tool(self):
        attributes = {'File:FileType': 'PNG', 'PNG:Software': 'Greenshot', 'PNG:ImageWidth': 1920, 'PNG:ImageHeight': 1080}
        self.assertEqual(auto_albums.match(attributes, CONFIG), 'tool')
        attributes['PNG:Software'] = 'GIMP'
        self.assertIsNone(auto_albums.match(attributes, CONFIG))

    def test_name(self):
        for name in ('Screenshot_20240101.png', 'Screenshot 2024-01-01 at 10.00.00.png', 'Screen Shot 2019-01-01.png',
                     'screenshot-from-2024.png'):
            self.assertEqual(auto_albums.match({'File:FileType': 'JPEG'}, CONFIG, file_name='/x/' + name), 'name', name)
        self.assertIsNone(auto_albums.match({'File:FileType': 'JPEG'}, CONFIG, file_name='/x/IMG_0001.jpg'))
        self.assertIsNone(auto_albums.match({'EXIF:Make': 'Apple'}, CONFIG, file_name='/x/Screenshot_1.jpg'))

    def test_original_name_wins_over_the_file_name(self):
        attributes = {'XMP:OriginalFileName': 'Screenshot_1.png'}
        self.assertEqual(auto_albums.match(attributes, CONFIG, file_name='/x/2024-01-01_10-00-00-screenshot_1.png'), 'name')

    def test_merge_appends_and_never_duplicates(self):
        self.assertEqual(auto_albums.merge_album(None, 'Screenshots'), 'Screenshots')
        self.assertEqual(auto_albums.merge_album('Trip;Family', 'Screenshots'), 'Trip;Family;Screenshots')
        self.assertIsNone(auto_albums.merge_album('Screenshots;Trip', 'Screenshots'))

    def test_marker_stops_a_second_application(self):
        attributes = {'EXIF:UserComment': 'Screenshot', 'XMP-elodie:AutoAlbums': auto_albums.MARKER}
        self.assertIsNone(auto_albums.plan(attributes, CONFIG))
        self.assertEqual(auto_albums.plan({'EXIF:UserComment': 'Screenshot', 'XMP:Album': 'Trip'}, CONFIG),
                         ('Trip;Screenshots', auto_albums.MARKER))

    def test_no_marker_for_a_file_no_rule_matches(self):
        self.assertIsNone(auto_albums.plan({'EXIF:Make': 'Apple'}, CONFIG))

    def test_config_from_section(self):
        self.assertIsNone(AutoAlbumsConfig.from_section({}))
        self.assertIsNone(AutoAlbumsConfig.from_section({'screenshots_album': ''}))
        config = AutoAlbumsConfig.from_section({'screenshots_album': 'Shots', 'screenshots_tag': 'false',
                                                'screenshots_sizes': '100 x 200, 300x400',
                                                'screenshots_names': 'Shot_*'})
        self.assertEqual((config.album, config.tag, config.sizes, config.names),
                         ('Shots', False, ('100x200', '300x400'), ('Shot_*',)))


if __name__ == '__main__':
    unittest.main()

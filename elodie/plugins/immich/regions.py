"""
Face regions of the Metadata Working Group (``XMP-mwg-rs:RegionInfo``).

The regions of a file are relative to the image as it is stored, Immich
rotates them by the EXIF orientation when it imports them (metadata.service.ts,
``orientRegionInfo``). Its own faces are boxes in the image as it is shown.
:func:`face_to_region` is the inverse of Immich's transform.

The plugin marks the regions it writes with a description, and only replaces
those: regions which other programs wrote are never changed.
"""

#: ``RegionDescription`` of the regions of this plugin.
MARKER = 'elodie-immich'

#: EXIF orientations which show the image turned by a quarter: the stored
#: width and height are swapped.
SIDEWARDS = (5, 6, 7, 8)


def to_stored(x, y, w, h, orientation):
    """Turn the centre and size of a box in the image as it is shown into the
    ones in the image as it is stored (all normalized to 0..1).

    :param int orientation: EXIF Orientation of the file, 1-8.
    :returns: tuple of (x, y, w, h)
    """
    if orientation == 2:        # mirrored horizontally
        x = 1 - x
    elif orientation == 3:      # rotated 180
        x, y = 1 - x, 1 - y
    elif orientation == 4:      # mirrored vertically
        y = 1 - y
    elif orientation == 5:      # mirrored and rotated 270 CW
        x, y = y, x
    elif orientation == 6:      # rotated 90 CW
        x, y = y, 1 - x
    elif orientation == 7:      # mirrored and rotated 90 CW
        x, y = 1 - y, 1 - x
    elif orientation == 8:      # rotated 270 CW
        x, y = 1 - y, x
    if orientation in SIDEWARDS:
        w, h = h, w
    return x, y, w, h


def to_shown(x, y, w, h, orientation):
    """The inverse of to_stored(): a box of the stored image in the image as
    it is shown, like Immich reads regions."""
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
    if orientation in SIDEWARDS:
        w, h = h, w
    return x, y, w, h


def region_to_face_box(region, size, orientation=1):
    """The box of a region in pixels of the image as it is shown.

    :param tuple size: Width and height of the stored image.
    :returns: tuple of (image width, image height, x, y, width, height)
    """
    area = region['Area']
    x, y, w, h = to_shown(float(area['X']), float(area['Y']),
                          float(area['W']), float(area['H']), orientation)
    width, height = size
    if orientation in SIDEWARDS:
        width, height = height, width
    return (width, height,
            int(round((x - w / 2.0) * width)),
            int(round((y - h / 2.0) * height)),
            int(round(w * width)), int(round(h * height)))


def face_to_region(face, name, orientation=1):
    """The MWG region of a face of Immich.

    :param dict face: A face of ``GET /faces``: bounding box corners in pixels
        of an image of imageWidth x imageHeight as it is shown.
    :returns: dict with Name, Type, Description and a normalized Area, in the
        stored image
    """
    width = float(face['imageWidth'])
    height = float(face['imageHeight'])
    x = (face['boundingBoxX1'] + face['boundingBoxX2']) / 2.0 / width
    y = (face['boundingBoxY1'] + face['boundingBoxY2']) / 2.0 / height
    w = (face['boundingBoxX2'] - face['boundingBoxX1']) / width
    h = (face['boundingBoxY2'] - face['boundingBoxY1']) / height
    x, y, w, h = to_stored(x, y, w, h, orientation or 1)
    return {
        'Name': name, 'Type': 'Face', 'Description': MARKER,
        'Area': {'X': round(x, 6), 'Y': round(y, 6), 'W': round(w, 6),
                 'H': round(h, 6), 'Unit': 'normalized'},
    }


def escape(value):
    """Escape a value of ExifTool's structure syntax: ``|`` precedes the
    characters which end or separate a value."""
    return ''.join('|' + c if c in ']|,}' else c for c in str(value))


#: The fields of a region which struct_argument() writes back unchanged. A
#: region of another program with more (i.e. Extensions) cannot be preserved.
PRESERVED_FIELDS = ('Name', 'Type', 'Description', 'Rotation', 'FocusUsage',
                    'BarCodeValue')
AREA_FIELDS = ('X', 'Y', 'W', 'H', 'D', 'Unit')


def can_preserve(region):
    """Whether struct_argument() writes a region without losing anything."""
    return (set(region) <= set(PRESERVED_FIELDS) | {'Area'} and
            set(region.get('Area') or {}) <= set(AREA_FIELDS))


def struct_argument(regions, width, height):
    """The value of the tag ``XMP-mwg-rs:RegionInfo`` for ExifTool, an empty
    string (which removes the tag) without regions.

    :param list regions: Region dicts like face_to_region() makes them.
    :param int width: Stored width of the image, for AppliedToDimensions.
    """
    if not regions:
        return ''
    items = []
    for region in regions:
        fields = ['%s=%s' % (key, escape(region[key]))
                  for key in PRESERVED_FIELDS if key in region]
        area = region['Area']
        fields.append('Area={%s}' % ','.join(
            '%s=%s' % (key, escape(area[key]))
            for key in AREA_FIELDS if key in area))
        items.append('{%s}' % ','.join(fields))
    return ('{AppliedToDimensions={W=%d,H=%d,Unit=pixel},RegionList=[%s]}'
            % (width, height, ','.join(items)))


def merge_regions(existing, ours):
    """The regions to write: the ones other programs wrote stay, those of the
    plugin are replaced by the current ones.

    :param list existing: The RegionList of the file, dicts.
    :param list ours: Regions made by face_to_region().
    """
    foreign = [r for r in existing
               if r.get('Description') != MARKER]
    return foreign + list(ours)

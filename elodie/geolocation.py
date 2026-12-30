"""Look up geolocation information for media objects."""

import json
import logging
from os import path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import urllib.request
import urllib.parse
import urllib.error

from elodie.config import load_config
from elodie import constants
from elodie import log
from elodie.localstorage import Db
from elodie.external.pyexiftool import ExifTool

__KEY__ = None
__DEFAULT_LOCATION__ = 'Unknown Location'
__PREFER_ENGLISH_NAMES__ = None
__EXIFTOOL_AVAILABLE__ = None

#: The key in config.ini-sample, which is no key.
__KEY_PLACEHOLDER__ = 'your-api-key-goes-here'

#: Seconds to wait for a response of MapQuest.
__TIMEOUT__ = 30
# A lookup is repeated after 1, 2 and 4 seconds when the connection fails or
#  MapQuest is busy, otherwise a photo would be filed as Unknown Location.
__RETRIES__ = 3
__RETRY_BACKOFF__ = 1

#: The abbreviations people write behind a city
__US_STATES__ = {
    'AL': 'Alabama', 'AK': 'Alaska', 'AZ': 'Arizona', 'AR': 'Arkansas',
    'CA': 'California', 'CO': 'Colorado', 'CT': 'Connecticut',
    'DE': 'Delaware', 'DC': 'District of Columbia', 'FL': 'Florida',
    'GA': 'Georgia', 'HI': 'Hawaii', 'ID': 'Idaho', 'IL': 'Illinois',
    'IN': 'Indiana', 'IA': 'Iowa', 'KS': 'Kansas', 'KY': 'Kentucky',
    'LA': 'Louisiana', 'ME': 'Maine', 'MD': 'Maryland',
    'MA': 'Massachusetts', 'MI': 'Michigan', 'MN': 'Minnesota',
    'MS': 'Mississippi', 'MO': 'Missouri', 'MT': 'Montana',
    'NE': 'Nebraska', 'NV': 'Nevada', 'NH': 'New Hampshire',
    'NJ': 'New Jersey', 'NM': 'New Mexico', 'NY': 'New York',
    'NC': 'North Carolina', 'ND': 'North Dakota', 'OH': 'Ohio',
    'OK': 'Oklahoma', 'OR': 'Oregon', 'PA': 'Pennsylvania',
    'RI': 'Rhode Island', 'SC': 'South Carolina', 'SD': 'South Dakota',
    'TN': 'Tennessee', 'TX': 'Texas', 'UT': 'Utah', 'VT': 'Vermont',
    'VA': 'Virginia', 'WA': 'Washington', 'WV': 'West Virginia',
    'WI': 'Wisconsin', 'WY': 'Wyoming',
}

#: Meters around a location in the database which have its name.
__PLACE_RADIUS__ = 3000

#: Parts of a place name from the most to the least specific.
__PLACE_NAME_PARTS__ = ('city', 'town', 'state', 'country')


def coordinates_by_name(name):
    """The coordinates of a place. They are looked up once per run and not
    for each file, a request to MapQuest costs money.

    :returns: dict or None
    """
    db = Db.shared()
    found = db.coordinates_of_names.get(name)
    if found is None:
        found = _coordinates_by_name(name, db)
        if found is not None:
            db.coordinates_of_names[name] = found
    return dict(found) if found is not None else None


def _coordinates_by_name(name, db):
    # Try to get cached location first
    cached_coordinates = db.get_location_coordinates(name)
    if(cached_coordinates is not None):
        return {
            'latitude': cached_coordinates[0],
            'longitude': cached_coordinates[1]
        }

    # Use MapQuest if key is available, otherwise use ExifTool
    key = get_key()
    if key is not None:
        # Use MapQuest
        geolocation_info = lookup(location=name)

        if(geolocation_info is not None):
            if(
                'results' in geolocation_info and
                len(geolocation_info['results']) != 0 and
                'locations' in geolocation_info['results'][0] and
                len(geolocation_info['results'][0]['locations']) != 0
            ):

                # By default we use the first entry unless we find one with
                #   geocodeQuality=city.
                geolocation_result = geolocation_info['results'][0]
                use_location = geolocation_result['locations'][0]['latLng']
                # Loop over the locations to see if we come accross a
                #   geocodeQuality=city.
                # If we find a city we set that to the use_location and break
                for location in geolocation_result['locations']:
                    if(
                        'latLng' in location and
                        'lat' in location['latLng'] and
                        'lng' in location['latLng'] and
                        location['geocodeQuality'].lower() == 'city'
                    ):
                        use_location = location['latLng']
                        break

                return {
                    'latitude': use_location['lat'],
                    'longitude': use_location['lng']
                }
    else:
        # Use ExifTool as alternative when MapQuest key is not configured
        exiftool_result = exiftool_coordinates_by_name(name)
        if exiftool_result is not None:
            return exiftool_result

    return None


def decimal_to_dms(decimal):
    decimal = float(decimal)
    decimal_abs = abs(decimal)
    minutes, seconds = divmod(decimal_abs*3600, 60)
    degrees, minutes = divmod(minutes, 60)
    degrees = degrees
    sign = 1 if decimal >= 0 else -1
    return (degrees, minutes, seconds, sign)


def dms_to_decimal(degrees, minutes, seconds, direction=' '):
    sign = 1
    if(direction[0] in 'WSws'):
        sign = -1
    return (
        float(degrees) + (float(minutes) / 60) +
        (float(seconds) / 3600)
    ) * sign


def dms_string(decimal, type='latitude'):
    # Example string -> 38 deg 14' 27.82" S
    dms = decimal_to_dms(decimal)
    if type == 'latitude':
        direction = 'N' if decimal >= 0 else 'S'
    elif type == 'longitude':
        direction = 'E' if decimal >= 0 else 'W'
    return '{} deg {}\' {}" {}'.format(dms[0], dms[1], dms[2], direction)


def is_exiftool_available():
    """Check if ExifTool geolocation functionality is available."""
    global __EXIFTOOL_AVAILABLE__
    if __EXIFTOOL_AVAILABLE__ is not None:
        return __EXIFTOOL_AVAILABLE__
    
    try:
        et = ExifTool()
        # Test if geolocation database is available by doing a simple lookup
        result = et.execute_json(b"-api", b"geolocation=40.7128,-74.0060")  # NYC coordinates
        __EXIFTOOL_AVAILABLE__ = result and len(result) > 0 and 'ExifTool:GeolocationCity' in result[0]
    except Exception:
        __EXIFTOOL_AVAILABLE__ = False
    
    return __EXIFTOOL_AVAILABLE__


def exiftool_coordinates_by_name(name):
    """Look up coordinates for a location name using ExifTool's geolocation API."""
    if not is_exiftool_available():
        return None
    
    names = [name]
    # ExifTool knows Nevada but not NV. A name which is found as it is comes
    #  first, i.e. the CA of "Toronto, CA" is Canada.
    city, separator, region = name.rpartition(',')
    if separator and region.strip().upper() in __US_STATES__:
        # New York is called New York City
        names += ['{},{},United States'.format(
            candidate, __US_STATES__[region.strip().upper()])
            for candidate in (city, city + ' City')]
    for candidate in names:
        place = _exiftool_geolocation(candidate)
        if place is not None:
            # Position format is "lat lon"
            lat, lon = place['ExifTool:GeolocationPosition'].split()
            return {'latitude': float(lat), 'longitude': float(lon)}

    # -m is needed to get the largest of the cities with the name. It is not
    #  used, the position is written to the files.
    place = _exiftool_geolocation(name, b'-m')
    if place is not None:
        log.error('There is more than one %s, add the region or country, '
                  'i.e. "%s, %s, %s"' % (
                      name, place.get('ExifTool:GeolocationCity'),
                      place.get('ExifTool:GeolocationRegion'),
                      place.get('ExifTool:GeolocationCountry')))
    return None


def _exiftool_geolocation(name, *options):
    """What ExifTool knows about the city with a name.

    :returns: dict or None if there is none, or more than one
    """
    try:
        output = ExifTool().execute(
            b'-j', *options, b'-api', f'geolocation={name}'.encode('utf-8'))
        # Nothing is printed if it is not found
        result = json.loads(output) if output.strip() else []
    except Exception as e:
        log.error(f"ExifTool geolocation lookup failed: {e}")
        return None
    if result and 'ExifTool:GeolocationPosition' in result[0]:
        return result[0]
    return None


def exiftool_place_name(lat, lon):
    """Look up place name for coordinates using ExifTool's geolocation API."""
    if not is_exiftool_available():
        return None
    
    try:
        et = ExifTool()
        # Use ExifTool's reverse geolocation API
        result = et.execute_json(b"-api", f"geolocation={lat},{lon}".encode('utf-8'))
        if result and len(result) > 0:
            data = result[0]
            location_data = {}
            
            # Build location data following the priority: City, Region, Subregion, Country
            if 'ExifTool:GeolocationCity' in data and data['ExifTool:GeolocationCity'].strip():
                location_data['city'] = data['ExifTool:GeolocationCity']
                if 'default' not in location_data:
                    location_data['default'] = data['ExifTool:GeolocationCity']
            
            if 'ExifTool:GeolocationRegion' in data and data['ExifTool:GeolocationRegion'].strip():
                location_data['state'] = data['ExifTool:GeolocationRegion']
                if 'default' not in location_data:
                    location_data['default'] = data['ExifTool:GeolocationRegion']
            
            if 'ExifTool:GeolocationCountry' in data and data['ExifTool:GeolocationCountry'].strip():
                location_data['country'] = data['ExifTool:GeolocationCountry']
                if 'default' not in location_data:
                    location_data['default'] = data['ExifTool:GeolocationCountry']
            
            if location_data:
                return location_data
                
    except Exception as e:
        log.error(f"ExifTool place name lookup failed: {e}")
    
    return None


def get_key():
    global __KEY__
    if __KEY__ is not None:
        return __KEY__

    if constants.mapquest_key is not None:
        __KEY__ = constants.mapquest_key
        return __KEY__

    config = load_config()
    if('MapQuest' not in config):
        return None

    # Without a key, i.e. the one of config.ini-sample, ExifTool is used
    key = config['MapQuest'].get('key', '').strip()
    if not key or key == __KEY_PLACEHOLDER__:
        return None

    __KEY__ = key
    return __KEY__

def get_prefer_english_names():
    global __PREFER_ENGLISH_NAMES__
    if __PREFER_ENGLISH_NAMES__ is not None:
        return __PREFER_ENGLISH_NAMES__

    config_file = '%s/config.ini' % constants.application_directory()
    if not path.exists(config_file):
        return False

    config = load_config()
    if('MapQuest' not in config):
        return False

    if('prefer_english_names' not in config['MapQuest']):
        return False

    # bool('False') is True
    value = config['MapQuest']['prefer_english_names'].strip().lower()
    __PREFER_ENGLISH_NAMES__ = value in ('true', 'yes', 'on', '1')
    return __PREFER_ENGLISH_NAMES__

def place_name(lat, lon):
    lookup_place_name_default = {'default': __DEFAULT_LOCATION__}
    if(lat is None or lon is None):
        return lookup_place_name_default

    # Convert lat/lon to floats
    if(not isinstance(lat, float)):
        lat = float(lat)
    if(not isinstance(lon, float)):
        lon = float(lon)

    # Try to get cached location first
    db = Db.shared()
    # 3km distace radious for a match
    cached_place_name = db.get_location_name(lat, lon, __PLACE_RADIUS__)
    # We check that it's a dict to coerce an upgrade of the location
    #  db from a string location to a dictionary. See gh-160.
    if(isinstance(cached_place_name, dict)):
        cached_place_name = normalize_place_name(cached_place_name)
        if cached_place_name:
            return cached_place_name

    lookup_place_name = {}
    
    # Use MapQuest if key is available, otherwise use ExifTool
    key = get_key()
    if key is not None:
        # Use MapQuest
        geolocation_info = lookup(lat=lat, lon=lon)
        if(geolocation_info is not None and 'address' in geolocation_info):
            address = geolocation_info['address']
            # gh-386 adds support for town
            # taking precedence after city for backwards compatability
            for loc in __PLACE_NAME_PARTS__:
                if(address.get(loc)):
                    lookup_place_name[loc] = address[loc]
    else:
        # Use ExifTool as alternative when MapQuest key is not configured
        exiftool_result = db.places_ahead.pop((lat, lon), None)
        if exiftool_result is None:
            exiftool_result = exiftool_place_name(lat, lon)
        if exiftool_result is not None:
            lookup_place_name = exiftool_result

    lookup_place_name = normalize_place_name(lookup_place_name)
    if(lookup_place_name):
        db.add_location(lat, lon, lookup_place_name)
        # Written every few changes and at exit, not for each place
        db.update_location_db(periodically=True)

    if('default' not in lookup_place_name):
        lookup_place_name = lookup_place_name_default

    return lookup_place_name


def look_up_ahead(lat, lon):
    """Look up the name of a place which place_name() will need, in a thread
    which prepares files. Only with ExifTool, requests to MapQuest cost money.
    """
    if lat is None or lon is None or get_key() is not None:
        return
    lat, lon = float(lat), float(lon)
    db = Db.shared()
    if db.get_location_name(lat, lon, __PLACE_RADIUS__) is None:
        found = exiftool_place_name(lat, lon)
        if found is not None:
            db.places_ahead[(lat, lon)] = found


def normalize_place_name(place):
    """Remove the parts of a place name which are empty and set its
    default to the most specific part, i.e. for a place without a city or
    one cached by an older version.

    :returns: dict, empty if no part is known
    """
    place = {key: value for key, value in place.items() if value}
    if not place.get('default'):
        for part in __PLACE_NAME_PARTS__:
            if place.get(part):
                place['default'] = place[part]
                break
    if 'default' not in place:
        return {}
    return place


def _without_key(message):
    """Remove the MapQuest key from a message, i.e. of an error which contains
    the URL: messages end up in log files and bug reports."""
    message = str(message)
    key = get_key()
    if key:
        for secret in (key, urllib.parse.quote_plus(key)):
            message = message.replace(secret, '***')
    return message


class _KeyFilter(logging.Filter):
    """urllib3 logs the URL with the key when it repeats a request."""

    def filter(self, record):
        record.msg, record.args = _without_key(record.getMessage()), ()
        return True


for _logger in ('urllib3.connectionpool', 'urllib3.util.retry'):
    logging.getLogger(_logger).addFilter(_KeyFilter())


def lookup(**kwargs):
    if(
        'location' not in kwargs and
        'lat' not in kwargs and
        'lon' not in kwargs
    ):
        return None

    if('lat' in kwargs and 'lon' in kwargs):
        kwargs['location'] = '{},{}'.format(kwargs['lat'], kwargs['lon'])

    key = get_key()
    prefer_english_names = get_prefer_english_names()

    # Only proceed with MapQuest if key is available
    if(key is None):
        return None

    try:
        headers = {}
        params = {'format': 'json', 'key': key}
        if(prefer_english_names):
            headers = {'Accept-Language':'en-EN,en;q=0.8'}
            params['locale'] = 'en_US'
        params.update(kwargs)
        path = '/geocoding/v1/address'
        if('lat' in kwargs and 'lon' in kwargs):
            path = '/geocoding/v1/reverse'
        url = '%s%s?%s' % (
                    constants.mapquest_base_url,
                    path,
                    urllib.parse.urlencode(params)
              )
        # log the MapQuest url gh-446
        log.info('MapQuest url: %s' % _without_key(url))
        r = _get(url, headers)
    except requests.exceptions.RequestException as e:
        log.error('MapQuest lookup failed: %s' % _without_key(e))
        return None

    if r.status_code != 200:
        log.error('MapQuest lookup failed: HTTP %d %s' % (
            r.status_code, _without_key(r.text)[:200]))
        return None

    try:
        return parse_result(r.json())
    except ValueError as e:
        log.error('MapQuest lookup failed: %s %s' % (
            e, _without_key(r.text)[:200]))
        return None


def _get(url, headers):
    retry = Retry(
        total=__RETRIES__,
        backoff_factor=__RETRY_BACKOFF__,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=('GET',),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    with requests.Session() as session:
        session.mount('http://', HTTPAdapter(max_retries=retry))
        session.mount('https://', HTTPAdapter(max_retries=retry))
        return session.get(url, headers=headers, timeout=__TIMEOUT__)


def parse_result(result):
    # gh-421
    # Return None if statusCode is not 0
    #   https://developer.mapquest.com/documentation/geocoding-api/status-codes/
    if( 'info' not in result or
        'statuscode' not in result['info'] or
        result['info']['statuscode'] != 0
       ):
        return None

    if( 'results' in result and
        len(result['results']) > 0 and
        'locations' in result['results'][0] and
        len(result['results'][0]['locations']) > 0 and
        # Return None if source is FALLBACK (invalid location)
        'source' in result['results'][0]['locations'][0] and
        result['results'][0]['locations'][0]['source'] == 'FALLBACK'
       ):
        return None

    address = parse_result_address(result)
    if(address is None):
        return None

    result['address'] = address
    result['latLng'] = parse_result_latlon(result)

    return result

def parse_result_address(result):
    # We want to store the city, state and country
    # The only way determined to identify an unfound address is 
    #   that none of the indicies were found
    if( 'results' not in result or
        len(result['results']) == 0 or
        'locations' not in result['results'][0] or
        len(result['results'][0]['locations']) == 0
        ):
        return None

    index_found = False
    # Only the ones which are found, i.e. a place can have no city
    addresses = {}
    types = ('city', 'state', 'country')
    result_compat = {}
    result_compat['address'] = {}


    locations = result['results'][0]['locations'][0]
    # We are looping over locations to find the adminAreaNType key which
    #   has a value of City, State or Country.
    # Once we find it then we obtain the value from the key adminAreaN
    #   where N is a numeric index.
    # For example
    #   * adminArea1Type = 'City'
    #   * adminArea1 = 'Sunnyvale'
    for key in locations:
        # Check if the key is of the form adminArea1Type
        if(key[-4:] == 'Type'):
            # If it's a type then check if it corresponds to one we are intereated in
            #   and store the index by parsing the key
            key_prefix = key[:-4]
            key_index = key[-5:-4]
            if(locations[key].lower() in types and
                    locations.get(key_prefix)):
                addresses[locations[key].lower()] = locations[key_prefix]
                index_found = True

    if(index_found is False):
        return None

    return addresses

def parse_result_latlon(result):
    if( 'results' not in result or
        len(result['results']) == 0 or
        'locations' not in result['results'][0] or
        len(result['results'][0]['locations']) == 0 or
        'latLng' not in result['results'][0]['locations'][0]
        ):
        return None

    latLng = result['results'][0]['locations'][0]['latLng'];

    return {'lat': latLng['lat'], 'lon': latLng['lng']}

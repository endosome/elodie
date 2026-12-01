import pytest
# Project imports
import unittest.mock as mock
import os
import random
import re
import sys
from unittest.mock import patch
from tempfile import gettempdir


sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))))

from . import helper
from elodie import geolocation
from elodie import constants
from elodie.localstorage import Db


def test_decimal_to_dms():

    for x in range(0, 1000):
        target_decimal_value = random.uniform(0.0, 180.0)
        if(x % 2 == 1):
            target_decimal_value = target_decimal_value * -1

        dms = geolocation.decimal_to_dms(target_decimal_value)

        check_value = (dms[0] + dms[1] / 60 + dms[2] / 3600) * dms[3]

        target_decimal_value = round(target_decimal_value, 8)
        check_value = round(check_value, 8)

        assert target_decimal_value == check_value, '%s does not match %s' % (check_value, target_decimal_value)

def test_dms_to_decimal_positive_sign():
    decimal = geolocation.dms_to_decimal(10, 20, 100, 'NE')
    assert helper.isclose(decimal, 10.3611111111)

    decimal = geolocation.dms_to_decimal(10, 20, 100, 'ne')
    assert helper.isclose(decimal, 10.3611111111)

def test_dms_to_decimal_negative_sign():
    decimal = geolocation.dms_to_decimal(10, 20, 100, 'SW')
    assert helper.isclose(decimal, -10.3611111111)

    decimal = geolocation.dms_to_decimal(10, 20, 100, 'sw')
    assert helper.isclose(decimal, -10.3611111111)

def test_dms_string_latitude():

    for x in range(0, 5):
        target_decimal_value = random.uniform(0.0, 180.0)
        if(x % 2 == 1):
            target_decimal_value = target_decimal_value * -1

        dms = geolocation.decimal_to_dms(target_decimal_value)
        dms_string = geolocation.dms_string(target_decimal_value, 'latitude')

        check_value = 'N' if target_decimal_value >= 0 else 'S'

        assert check_value in dms_string, '%s not in %s' % (check_value, dms_string)
        assert str(dms[0]) in dms_string, '%s not in %s' % (dms[0], dms_string)

def test_dms_string_longitude():

    for x in range(0, 5):
        target_decimal_value = random.uniform(0.0, 180.0)
        if(x % 2 == 1):
            target_decimal_value = target_decimal_value * -1

        dms = geolocation.decimal_to_dms(target_decimal_value)
        dms_string = geolocation.dms_string(target_decimal_value, 'longitude')

        check_value = 'E' if target_decimal_value >= 0 else 'W'

        assert check_value in dms_string, '%s not in %s' % (check_value, dms_string)
        assert str(dms[0]) in dms_string, '%s not in %s' % (dms[0], dms_string)

def test_exiftool_coordinates_by_name_sunnyvale():
    """Test ExifTool coordinates lookup for Sunnyvale, California."""
    result = geolocation.exiftool_coordinates_by_name("Sunnyvale, California")
    
    assert result is not None, "Should find coordinates for Sunnyvale, California"
    assert 'latitude' in result and 'longitude' in result, "Should include lat/lon"
    assert abs(result['latitude'] - 37.3688) < 0.01, f"Latitude should be ~37.3688, got {result['latitude']}"
    assert abs(result['longitude'] - (-122.0365)) < 0.01, f"Longitude should be ~-122.0365, got {result['longitude']}"

def test_exiftool_coordinates_by_name_invalid():
    """Test ExifTool coordinates lookup with invalid location name."""
    result = geolocation.exiftool_coordinates_by_name("INVALIDLOCATIONNAME12345")
    assert result is None, "Should return None for invalid location names"

@mock.patch('elodie.geolocation.is_exiftool_available')
def test_exiftool_coordinates_unavailable(mock_available):
    """Test ExifTool coordinates when ExifTool is not available."""
    mock_available.return_value = False
    
    result = geolocation.exiftool_coordinates_by_name("Sunnyvale, California")
    assert result is None, "Should return None when ExifTool is unavailable"

def test_exiftool_is_available():
    """Test if ExifTool geolocation is available."""
    available = geolocation.is_exiftool_available()
    assert available == True, "ExifTool geolocation should be available"

def test_exiftool_place_name_sunnyvale():
    """Test ExifTool place name lookup with known Sunnyvale coordinates."""
    lat, lon = 37.3688, -122.0365
    result = geolocation.exiftool_place_name(lat, lon)
    
    assert result is not None, "Should find a location for Sunnyvale coordinates"
    assert 'city' in result, "Should include city information"
    assert 'default' in result, "Should include default location"
    assert result['city'] == 'Sunnyvale', f"City should be Sunnyvale, got {result['city']}"
    assert result['state'] == 'California', f"State should be California, got {result['state']}"
    assert result['country'] == 'United States', f"Country should be United States, got {result['country']}"

@mock.patch('elodie.geolocation.is_exiftool_available')
def test_exiftool_place_name_unavailable(mock_available):
    """Test ExifTool place name when ExifTool is not available."""
    mock_available.return_value = False
    
    result = geolocation.exiftool_place_name(37.3688, -122.0365)
    assert result is None, "Should return None when ExifTool is unavailable"

# get_key() loads the key again if __KEY__ is None so we patch it instead
@mock.patch('elodie.geolocation.get_key', return_value=None)
def test_coordinates_by_name_fallback_to_exiftool(mock_get_key):
    """Test that coordinates_by_name falls back to ExifTool when MapQuest key is not available."""
    result = geolocation.coordinates_by_name("Sunnyvale, California")
    
    assert result is not None, "Should return coordinates using ExifTool fallback"
    assert 'latitude' in result and 'longitude' in result, "Should include lat/lon"
    assert abs(result['latitude'] - 37.3688) < 0.01, f"Should get correct latitude from ExifTool"
    assert abs(result['longitude'] - (-122.0365)) < 0.01, f"Should get correct longitude from ExifTool"

def test_reverse_lookup_with_valid_key():
    res = geolocation.lookup(lat=37.368, lon=-122.03)
    assert res['address']['city'] == 'Sunnyvale', res

def test_reverse_lookup_with_invalid_lat_lon():
    res = geolocation.lookup(lat=999, lon=999)
    assert res is None, res

@mock.patch('elodie.geolocation.__KEY__', 'invalid_key')
def test_reverse_lookup_with_invalid_key():
    res = geolocation.lookup(lat=37.368, lon=-122.03)
    assert res is None, res

def test_lookup_with_valid_key():
    res = geolocation.lookup(location='Sunnyvale, CA')
    latLng = res['results'][0]['locations'][0]['latLng']
    assert latLng['lat'] == 37.37188, latLng
    assert latLng['lng'] == -122.03751, latLng

def test_lookup_with_invalid_location():
    res = geolocation.lookup(location='foobar dne')
    # Return None for FALLBACK sources (invalid locations)
    assert res is None, res

# MapQuest no longer answers in English for these coordinates (gh-425), so
#  the request is checked instead of the answer.
@mock.patch('elodie.geolocation.__KEY__', 'key')
@mock.patch('elodie.geolocation.__PREFER_ENGLISH_NAMES__', True)
def test_lookup_with_prefer_english_names_true():
    with mock.patch('elodie.geolocation._get') as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {'info': {'statuscode': 400}}
        geolocation.lookup(lat=55.66333, lon=37.61583)
    url, headers = get.call_args[0]
    assert 'locale=en_US' in url, url
    assert headers.get('Accept-Language', '').startswith('en'), headers

@mock.patch('elodie.geolocation.__KEY__', 'key')
@mock.patch('elodie.geolocation.__PREFER_ENGLISH_NAMES__', False)
def test_lookup_with_prefer_english_names_false():
    with mock.patch('elodie.geolocation._get') as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {'info': {'statuscode': 400}}
        geolocation.lookup(lat=55.66333, lon=37.61583)
    url, headers = get.call_args[0]
    assert 'locale=' not in url, url
    assert 'Accept-Language' not in headers, headers

@mock.patch('elodie.constants.debug', True)
@mock.patch('elodie.geolocation.__KEY__', 'key')
def test_lookup_debug_mapquest_url(capsys):
    with mock.patch('elodie.geolocation.requests.Session.get') as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {'info': {'statuscode': 400}}
        geolocation.lookup(location='Sunnyvale, CA')
    output = capsys.readouterr().out
    assert 'MapQuest url:' in output, output

@mock.patch('elodie.constants.location_db', return_value='%s/location.json-place-name-deprecated-string-cached' % gettempdir())
def test_place_name_deprecated_string_cached(mock_location_db):
    # See gh-160 for backwards compatability needed when a string is stored instead of a dict
    helper.reset_dbs()
    with open(mock_location_db.return_value, 'w') as f:
        f.write("""
[{"lat": 37.3667027222222, "long": -122.033383611111, "name": "OLDVALUE"}]
"""
    )
    place_name = geolocation.place_name(37.3667027222222, -122.033383611111)
    helper.restore_dbs()

    assert place_name['city'] == 'Sunnyvale', place_name

@mock.patch('elodie.constants.location_db', return_value='%s/location.json-place-name-cached' % gettempdir())
def test_place_name_cached(mock_location_db):
    helper.reset_dbs()
    with open(mock_location_db.return_value, 'w') as f:
        f.write("""
[{"lat": 37.3667027222222, "long": -122.033383611111, "name": {"city": "UNITTEST"}}]
"""
    )
    place_name = geolocation.place_name(37.3667027222222, -122.033383611111)
    helper.restore_dbs()

    assert place_name['city'] == 'UNITTEST', place_name

def test_place_name_no_default():
    # See gh-160 for backwards compatability needed when a string is stored instead of a dict
    helper.reset_dbs()
    place_name = geolocation.place_name(123456.000, 123456.000)
    helper.restore_dbs()

    assert place_name['default'] == 'Unknown Location', place_name

# get_key() loads the key again if __KEY__ is None so we patch it instead
@mock.patch('elodie.geolocation.get_key', return_value=None)
def test_place_name_fallback_to_exiftool(mock_get_key):
    """Test that place_name falls back to ExifTool when MapQuest key is not available."""
    # Test with known coordinates for Sunnyvale
    lat, lon = 37.3688, -122.0365
    result = geolocation.place_name(lat, lon)
    
    assert result is not None, "Should return a result using ExifTool fallback"
    assert 'default' in result, "Should have default location"
    # Should get results from ExifTool, not the default "Unknown Location"
    assert result['default'] != 'Unknown Location', f"Should not return Unknown Location, got {result}"
    assert 'city' in result, "Should include city from ExifTool"

@mock.patch('elodie.geolocation.__KEY__', 'invalid_key')
def test_lookup_with_invalid_key():
    res = geolocation.lookup(location='Sunnyvale, CA')
    assert res is None, res

@mock.patch('elodie.geolocation.__KEY__', '')
def test_lookup_with_no_key():
    res = geolocation.lookup(location='Sunnyvale, CA')
    assert res is None, res

def test_parse_result_with_error():
    res = geolocation.parse_result({'error': 'foo'})
    assert res is None, res

def test_parse_result_with_city():
    # https://www.mapquestapi.com/geocoding/v1/reverse?location=37.37188,-122.03751&key=key_goes_here&format=json
    results = {"info":{"statuscode":0,"copyright":{"text":"© 2022 MapQuest, Inc.","imageUrl":"http://api.mqcdn.com/res/mqlogo.gif","imageAltText":"© 2022 MapQuest, Inc."},"messages":[]},"options":{"maxResults":1,"ignoreLatLngInput":False},"results":[{"providedLocation":{"latLng":{"lat":37.368,"lng":-122.03}},"locations":[{"street":"312 Old San Francisco Rd","adminArea6":"Heritage District","adminArea6Type":"Neighborhood","adminArea5":"Sunnyvale","adminArea5Type":"City","adminArea4":"Santa Clara","adminArea4Type":"County","adminArea3":"CA","adminArea3Type":"State","adminArea1":"US","adminArea1Type":"Country","postalCode":"94086","geocodeQualityCode":"P1AAA","geocodeQuality":"POINT","dragPoint":False,"sideOfStreet":"R","linkId":"0","unknownInput":"","type":"s","latLng":{"lat":37.36798,"lng":-122.03018},"displayLatLng":{"lat":37.36785,"lng":-122.03021},"mapUrl":""}]}]}

    res = geolocation.parse_result(results)
    assert res == results, res

def test_parse_result_with_lat_lon():
    # https://www.mapquestapi.com/geocoding/v1/address?format=json&key=key_goes_here&locale=en_US&location=Sunnyvale,CA
    results = {"info":{"statuscode":0,"copyright":{"text":"© 2022 MapQuest, Inc.","imageUrl":"http://api.mqcdn.com/res/mqlogo.gif","imageAltText":"© 2022 MapQuest, Inc."},"messages":[]},"options":{"maxResults":-1,"ignoreLatLngInput":False},"results":[{"providedLocation":{"location":"Sunnyvale,CA"},"locations":[{"street":"","adminArea6":"","adminArea6Type":"Neighborhood","adminArea5":"Sunnyvale","adminArea5Type":"City","adminArea4":"Santa Clara","adminArea4Type":"County","adminArea3":"CA","adminArea3Type":"State","adminArea1":"US","adminArea1Type":"Country","postalCode":"","geocodeQualityCode":"A5XAX","geocodeQuality":"CITY","dragPoint":False,"sideOfStreet":"N","linkId":"0","unknownInput":"","type":"s","latLng":{"lat":37.37188,"lng":-122.03751},"displayLatLng":{"lat":37.37188,"lng":-122.03751},"mapUrl":""}]}]}

    res = geolocation.parse_result(results)
    assert res == results, res

def test_parse_result_with_unknown_lat_lon():
    # https://www.mapquestapi.com/geocoding/v1/address?format=json&key=key_goes_here&locale=en_US&location=ABCDEFGHIJKLMNOPQRSTUVWXYZ
    results = {"info":{"statuscode":0,"copyright":{"text":"© 2022 MapQuest, Inc.","imageUrl":"http://api.mqcdn.com/res/mqlogo.gif","imageAltText":"© 2022 MapQuest, Inc."},"messages":[]},"options":{"maxResults":-1,"ignoreLatLngInput":False},"results":[{"providedLocation":{"location":"ABCDEFGHIJKLMNOPQRSTUVWXYZ"},"locations":[{"street":"","adminArea6":"","adminArea5":"","adminArea4":"","adminArea3":"","adminArea1":"US","postalCode":"","geocodeQualityCode":"A1XAX","geocodeQuality":"COUNTRY","dragPoint":False,"sideOfStreet":"N","linkId":"0","unknownInput":"","type":"s","latLng":{"lat":38.89037,"lng":-77.03196},"displayLatLng":{"lat":38.89037,"lng":-77.03196},"mapUrl":""}]}]}

    res = geolocation.parse_result(results)
    assert res is None, res


# A reverse geocoding result of MapQuest without a city, i.e. in the
#  countryside
NO_CITY = {'info': {'statuscode': 0}, 'results': [{'locations': [{
    'adminArea1Type': 'Country', 'adminArea1': 'US', 'adminArea3Type': 'State', 'adminArea3': 'Nevada',
    'adminArea5Type': 'City', 'adminArea5': '', 'latLng': {'lat': 38.5, 'lng': -117.0}}]}]}

@mock.patch('elodie.geolocation.__KEY__', 'key')
def test_place_name_without_a_city():
    with mock.patch('elodie.geolocation.requests.Session.get') as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = NO_CITY
        place = geolocation.place_name(38.5, -117.0)
        # Cached with a default
        cached = geolocation.place_name(38.5, -117.0)

    assert place == {'state': 'Nevada', 'country': 'US', 'default': 'Nevada'}, place
    assert cached == place, cached
    assert get.call_count == 1

@pytest.mark.parametrize('cached,expected', [
    # Cached by older versions: without a default or with empty parts
    ({'city': 'Sunnyvale'}, {'city': 'Sunnyvale', 'default': 'Sunnyvale'}),
    ({'city': None, 'state': 'Nevada', 'default': None}, {'state': 'Nevada', 'default': 'Nevada'}),
])
def test_place_name_cached_by_older_versions(cached, expected):
    db = Db()
    db.add_location(38.5, -117.0, cached, True)

    assert geolocation.place_name(38.5, -117.0) == expected

@pytest.mark.parametrize('config,expected', [
    ('[MapQuest]\nkey=abc\n', 'abc'),
    # config.ini-sample
    ('[MapQuest]\nkey=your-api-key-goes-here\n', None),
    ('[MapQuest]\nkey=\n', None),
    ('[MapQuest]\nprefer_english_names=True\n', None),
    ('', None),
])
def test_get_key(monkeypatch, config, expected):
    monkeypatch.setattr(constants, 'mapquest_key', None)
    with open('%s/config.ini' % constants.application_directory(), 'w') as f:
        f.write(config)

    assert geolocation.get_key() == expected

@pytest.mark.parametrize('value,expected', [
    ('True', True), ('true', True), ('yes', True), ('1', True),
    ('False', False), ('false', False), ('no', False), ('0', False),
])
def test_get_prefer_english_names(value, expected):
    with open('%s/config.ini' % constants.application_directory(), 'w') as f:
        f.write('[MapQuest]\nprefer_english_names=%s\n' % value)

    assert geolocation.get_prefer_english_names() is expected

@mock.patch('elodie.geolocation.__KEY__', 'key')
def test_lookup_has_a_timeout():
    # An unresponsive server must not stop an import forever
    with mock.patch('elodie.geolocation.requests.Session.get') as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {'info': {'statuscode': 400}}
        geolocation.lookup(location='Sunnyvale, CA')

    assert get.call_args[1]['timeout'] == 30

@mock.patch('elodie.geolocation.__KEY__', 'key')
def test_lookup_with_an_invalid_response(capsys):
    with mock.patch('elodie.geolocation.requests.Session.get') as get:
        get.return_value.status_code = 200
        get.return_value.json.side_effect = ValueError('Expecting value')
        get.return_value.text = '<html>Service Unavailable</html>'
        res = geolocation.lookup(location='Sunnyvale, CA')

    assert res is None
    assert 'MapQuest lookup failed: Expecting value <html>Service Unavailable</html>' in capsys.readouterr().err

@mock.patch('elodie.geolocation.__KEY__', 'key')
def test_lookup_when_mapquest_is_not_reachable(capsys):
    import requests
    with mock.patch('elodie.geolocation.requests.Session.get', side_effect=requests.ConnectionError('refused')):
        res = geolocation.lookup(location='Sunnyvale, CA')

    assert res is None
    assert 'MapQuest lookup failed: refused' in capsys.readouterr().err

class _MapQuest(object):
    """A local MapQuest which answers with the given responses one after
    another: 'drop' closes the connection without a response, a number is
    an HTTP status and a dict is returned as JSON."""
    def __init__(self, *responses):
        import http.server
        import json
        import threading
        self.requests = 0
        mapquest = self
        responses = list(responses)

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                mapquest.requests += 1
                response = responses.pop(0) if len(responses) > 1 else responses[0]
                if response == 'drop':
                    self.close_connection = True
                    return
                body = json.dumps(response if isinstance(response, dict) else {}).encode()
                self.send_response(response if isinstance(response, int) else 200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d' % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def __enter__(self):
        self.patches = [
            mock.patch('elodie.constants.mapquest_base_url', self.url),
            mock.patch('elodie.geolocation.__KEY__', 'key'),
            mock.patch('elodie.geolocation.__RETRY_BACKOFF__', 0),
        ]
        for patcher in self.patches:
            patcher.start()
        return self

    def __exit__(self, *args):
        for patcher in self.patches:
            patcher.stop()
        self.server.shutdown()
        self.server.server_close()

SUNNYVALE = {'info': {'statuscode': 0}, 'results': [{'locations': [{
    'adminArea5Type': 'City', 'adminArea5': 'Sunnyvale', 'adminArea3Type': 'State', 'adminArea3': 'California',
    'adminArea1Type': 'Country', 'adminArea1': 'US', 'latLng': {'lat': 37.37, 'lng': -122.04},
    'geocodeQuality': 'CITY'}]}]}

@pytest.mark.parametrize('failures', [
    # The server closed the connection without a response
    ['drop'],
    ['drop', 'drop', 'drop'],
    # Busy
    [429, 503],
    [500, 502, 504],
])
def test_lookup_is_repeated_when_it_fails(failures):
    with _MapQuest(*(failures + [SUNNYVALE])) as mapquest:
        res = geolocation.lookup(location='Sunnyvale, CA')

    assert res is not None and res['results'][0]['locations'][0]['latLng']['lat'] == 37.37, res
    assert mapquest.requests == len(failures) + 1

@pytest.mark.parametrize('failure,message', [
    ('drop', 'Max retries exceeded'),
    (503, 'HTTP 503'),
])
def test_lookup_gives_up_after_three_retries(capsys, failure, message):
    with _MapQuest(failure) as mapquest:
        res = geolocation.lookup(location='Sunnyvale, CA')

    assert res is None
    assert mapquest.requests == 4
    err = capsys.readouterr().err
    assert 'MapQuest lookup failed: ' in err and message in err, err

@pytest.mark.parametrize('status', [400, 401, 403, 404])
def test_lookup_is_not_repeated_for_an_invalid_request(status):
    # i.e. an invalid key
    with _MapQuest(status) as mapquest:
        res = geolocation.lookup(location='Sunnyvale, CA')

    assert res is None
    assert mapquest.requests == 1

def test_place_name_is_found_after_a_failed_connection():
    # The photo was filed as Unknown Location
    helper.reset_dbs()
    with _MapQuest('drop', SUNNYVALE):
        place = geolocation.place_name(37.371, -122.041)

    assert place['default'] == 'Sunnyvale', place

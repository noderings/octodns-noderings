#
#
#

import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import requests_mock

from octodns.provider import SupportsException
from octodns.record import Record
from octodns.zone import Zone

from octodns_noderings import (
    NodeRingsClient,
    NodeRingsClientException,
    NodeRingsClientNotFound,
    NodeRingsClientUnauthorized,
    NodeRingsProvider,
)

BASE = 'https://api.noderings.com/v1'


class FakeAPI(object):
    '''In-memory stand-in for the NodeRings DNS API, wired to requests_mock.'''

    def __init__(self, mock):
        self.zones = {}
        self.requests = []
        mock.register_uri(requests_mock.ANY, requests_mock.ANY, json=self)

    def add_zone(self, name, id=None):
        id = id or f'z{len(self.zones) + 1}'
        self.zones[id] = {
            'zone': {'id': id, 'name': name, 'state': 'DNS_ZONE_STATE_ACTIVE'},
            'records': {
                ('@', 'SOA'): {
                    'name': '@',
                    'type': 'SOA',
                    'ttl': '3600',
                    'rdata': [
                        'ans1.nrings.io. hostmaster.nrings.io. 1 10800 3600 604800 3600'
                    ],
                    'system': True,
                },
                ('@', 'NS'): {
                    'name': '@',
                    'type': 'NS',
                    'ttl': '3600',
                    'rdata': ['ans1.nrings.io.', 'ans2.nrings.io.'],
                    'system': True,
                },
            },
        }
        return id

    def add(self, zone_id, name, _type, ttl, rdata, **extra):
        rec = {'name': name, 'type': _type, 'ttl': str(ttl), 'rdata': rdata}
        rec.update(extra)
        self.zones[zone_id]['records'][(name, _type)] = rec

    def __call__(self, request, context):
        url = urlparse(request.url)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = url.path.split('/')[3:]  # drop '', 'v1', 'dns'
        body = json.loads(request.body) if request.body else None
        self.requests.append((request.method, url.path, query, body))

        def page(items, key):
            size = int(query.get('pageSize', 25))
            start = int(query.get('page', 0)) * size
            return {key: items[start : start + size], 'totalCount': len(items)}

        if parts == ['zones']:
            if request.method == 'POST':
                id = self.add_zone(body['name'])
                return {'zone': self.zones[id]['zone']}
            return page([z['zone'] for z in self.zones.values()], 'zones')
        zone = self.zones.get(parts[1])
        if zone is None:
            context.status_code = 404
            return {'code': 5, 'message': 'zone not found'}
        records = zone['records']
        if request.method == 'GET':
            return page(list(records.values()), 'records')
        if request.method == 'PUT':
            rec = dict(body['record'])
            records[(rec['name'], rec['type'])] = rec
            return rec
        records.pop((query['name'], query['type']), None)
        return {'success': True}


class TestNodeRingsClient(TestCase):
    def test_headers_and_errors(self):
        client = NodeRingsClient(
            'tok', organization_id='org-1', endpoint='https://example.test/'
        )
        self.assertEqual('https://example.test/v1', client.base)
        self.assertEqual('Bearer tok', client._sess.headers['Authorization'])
        self.assertEqual('org-1', client._sess.headers['X-Organization-ID'])

        client = NodeRingsClient('tok')
        self.assertNotIn('X-Organization-ID', client._sess.headers)

        with requests_mock.Mocker() as mock:
            mock.get(
                f'{BASE}/dns/zones',
                status_code=401,
                json={'code': 16, 'message': 'Authentication required.'},
            )
            with self.assertRaises(NodeRingsClientUnauthorized) as ctx:
                client.zones()
            self.assertEqual(
                'NodeRings API: Authentication required. (HTTP 401)',
                str(ctx.exception),
            )

        with requests_mock.Mocker() as mock:
            mock.get(f'{BASE}/dns/zones/x/records', status_code=404, json={})
            with self.assertRaises(NodeRingsClientNotFound):
                client.records('x')

        with requests_mock.Mocker() as mock:
            mock.get(
                f'{BASE}/dns/zones', status_code=500, text='<html>boom</html>'
            )
            with self.assertRaises(NodeRingsClientException) as ctx:
                client.zones()
            self.assertEqual(500, ctx.exception.status)
            self.assertIn('<html>boom</html>', str(ctx.exception))

    @patch('octodns_noderings.time.sleep')
    def test_retries(self, sleep):
        client = NodeRingsClient('tok', retries=2)
        with requests_mock.Mocker() as mock:
            mock.get(
                f'{BASE}/dns/zones',
                [
                    {'status_code': 429, 'json': {'message': 'slow down'}},
                    {'status_code': 503, 'json': {}},
                    {'json': {'zones': [], 'totalCount': '0'}},
                ],
            )
            self.assertEqual([], client.zones())
        self.assertEqual(2, sleep.call_count)

        with requests_mock.Mocker() as mock:
            mock.get(
                f'{BASE}/dns/zones',
                status_code=429,
                json={'message': 'slow down'},
            )
            with self.assertRaises(NodeRingsClientException) as ctx:
                client.zones()
            self.assertEqual(429, ctx.exception.status)

    def test_delete_empty_body(self):
        client = NodeRingsClient('tok')
        with requests_mock.Mocker() as mock:
            mock.delete(f'{BASE}/dns/zones/z1/records', text='')
            self.assertEqual({}, client.rrset_delete('z1', 'www', 'A'))


class TestNodeRingsProvider(TestCase):
    def setUp(self):
        self.provider = NodeRingsProvider(
            'test', 'token', strict_supports=False
        )

    def test_populate(self):
        with requests_mock.Mocker() as mock:
            api = FakeAPI(mock)
            zid = api.add_zone('example.com.')
            api.add(zid, '@', 'A', 300, ['192.0.2.1', '192.0.2.2'])
            api.add(zid, '@', 'MX', 300, ['10 mx1.example.com.'])
            api.add(zid, '@', 'TXT', 300, ['"v=spf1 -all"', '"a;b" "c"'])
            api.add(zid, '@', 'CAA', 3600, ['0 issue "letsencrypt.org"'])
            api.add(zid, 'www', 'CNAME', 300, ['example.com.'])
            api.add(zid, 'www.example.com.', 'AAAA', 300, ['2001:db8::1'])
            api.add(zid, 'sub', 'NS', 300, ['ns1.other.net.'])
            api.add(
                zid, '_sip._tcp', 'SRV', 300, ['10 20 5060 sip.example.com.']
            )
            api.add(zid, 'odd', 'SPF', 300, ['"v=spf1 -all"'])
            api.add(zid, 'ds', 'DS', 300, ['1 13 2 ABCD'], system=True)
            # apex NS is skipped even when it is not flagged as a system record
            api.zones[zid]['records'][('@', 'NS')]['system'] = False

            zone = Zone('example.com.', [])
            self.assertTrue(self.provider.populate(zone))
            records = {(r.name, r._type): r for r in zone.records}
            self.assertEqual(
                {
                    ('', 'A'),
                    ('', 'MX'),
                    ('', 'TXT'),
                    ('', 'CAA'),
                    ('www', 'CNAME'),
                    ('www', 'AAAA'),
                    ('sub', 'NS'),
                    ('_sip._tcp', 'SRV'),
                },
                set(records),
            )
            self.assertEqual(
                ['a\\;bc', 'v=spf1 -all'], records[('', 'TXT')].values
            )
            self.assertEqual('example.com.', records[('www', 'CNAME')].value)

            # page size is 100, so 2 zones do not need a second page
            zone = Zone('missing.com.', [])
            self.assertFalse(self.provider.populate(zone))
            self.assertEqual(['example.com.'], self.provider.list_zones())

    def test_hostname(self):
        zone = Zone('example.com.', [])
        hostname = self.provider._hostname
        self.assertEqual('', hostname(zone, '@'))
        self.assertEqual('', hostname(zone, ''))
        self.assertEqual('', hostname(zone, 'example.com.'))
        self.assertEqual('www', hostname(zone, 'WWW'))
        self.assertEqual('a.b', hostname(zone, 'a.b.example.com.'))
        self.assertEqual('a.b', hostname(zone, 'a.b.example.com'))

    def test_pagination(self):
        with requests_mock.Mocker() as mock:
            api = FakeAPI(mock)
            zid = api.add_zone('example.com')
            for i in range(150):
                api.add(zid, f'h{i}', 'A', 300, [f'192.0.2.{i % 250}'])
            zone = Zone('example.com.', [])
            self.provider.populate(zone)
            self.assertEqual(150, len(zone.records))
            pages = [
                q.get('page') for m, p, q, b in api.requests if 'records' in p
            ]
            self.assertEqual(['0', '1'], pages)

    def _desired(self):
        desired = Zone('example.com.', [])
        for name, data in (
            ('', {'type': 'A', 'ttl': 300, 'values': ['192.0.2.1']}),
            ('', {'type': 'TXT', 'ttl': 300, 'value': 'v=spf1 include:x -all'}),
            ('www', {'type': 'CNAME', 'ttl': 300, 'value': 'example.com.'}),
            (
                'mail',
                {
                    'type': 'MX',
                    'ttl': 300,
                    'value': {'preference': 10, 'exchange': 'mx.example.com.'},
                },
            ),
        ):
            desired.add_record(Record.new(desired, name, data))
        return desired

    def test_apply_new_zone(self):
        with requests_mock.Mocker() as mock:
            api = FakeAPI(mock)
            desired = self._desired()
            plan = self.provider.plan(desired)
            self.assertFalse(plan.exists)
            self.assertEqual(4, len(plan.changes))
            self.assertEqual(4, self.provider.apply(plan))

            self.assertEqual(
                ('POST', '/v1/dns/zones', {}, {'name': 'example.com'}),
                api.requests[1],
            )
            records = api.zones['z1']['records']
            self.assertEqual(['192.0.2.1'], records[('@', 'A')]['rdata'])
            self.assertEqual(
                ['"v=spf1 include:x -all"'], records[('@', 'TXT')]['rdata']
            )
            self.assertEqual(
                ['example.com.'], records[('www', 'CNAME')]['rdata']
            )
            self.assertEqual(
                ['10 mx.example.com.'], records[('mail', 'MX')]['rdata']
            )

            # a second plan sees no changes
            provider = NodeRingsProvider('test', 'token')
            self.assertIsNone(provider.plan(self._desired()))

    def test_apply_changes(self):
        with requests_mock.Mocker() as mock:
            api = FakeAPI(mock)
            zid = api.add_zone('example.com.')
            api.add(zid, '@', 'A', 300, ['192.0.2.9'])
            api.add(zid, 'www', 'A', 300, ['192.0.2.1'])
            api.add(zid, 'old', 'TXT', 300, ['"bye"'])

            plan = self.provider.plan(self._desired())
            kinds = sorted(c.__class__.__name__ for c in plan.changes)
            self.assertEqual(
                ['Create', 'Create', 'Create', 'Delete', 'Delete', 'Update'],
                kinds,
            )
            self.provider.apply(plan)

            writes = [
                (m, q.get('name') or b['record']['name'])
                for m, p, q, b in api.requests
                if m in ('PUT', 'DELETE')
            ]
            # deletes first so that www can turn from A into a CNAME
            self.assertEqual('DELETE', writes[0][0])
            self.assertEqual('DELETE', writes[1][0])
            self.assertEqual({'old', 'www'}, {writes[0][1], writes[1][1]})
            records = api.zones[zid]['records']
            self.assertNotIn(('www', 'A'), records)
            self.assertNotIn(('old', 'TXT'), records)
            self.assertEqual(['192.0.2.1'], records[('@', 'A')]['rdata'])
            self.assertIn(('@', 'SOA'), records)
            self.assertIn(('@', 'NS'), records)

    def test_process_desired_zone(self):
        desired = Zone('example.com.', [])
        desired.add_record(
            Record.new(
                desired, 'low', {'type': 'A', 'ttl': 5, 'value': '192.0.2.1'}
            )
        )
        desired.add_record(
            Record.new(
                desired,
                'high',
                {'type': 'A', 'ttl': 999999, 'value': '192.0.2.1'},
            )
        )
        desired.add_record(
            Record.new(
                desired,
                '',
                {
                    'type': 'DS',
                    'ttl': 300,
                    'value': {
                        'key_tag': 1,
                        'algorithm': 13,
                        'digest_type': 2,
                        'digest': 'abcd',
                    },
                },
            )
        )
        desired.add_record(
            Record.new(
                desired,
                'child',
                {
                    'type': 'DS',
                    'ttl': 300,
                    'value': {
                        'key_tag': 1,
                        'algorithm': 13,
                        'digest_type': 2,
                        'digest': 'abcd',
                    },
                },
            )
        )
        got = self.provider._process_desired_zone(desired.copy())
        records = {(r.name, r._type): r for r in got.records}
        self.assertEqual(30, records[('low', 'A')].ttl)
        self.assertEqual(86400, records[('high', 'A')].ttl)
        self.assertNotIn(('', 'DS'), records)
        self.assertIn(('child', 'DS'), records)

        strict = NodeRingsProvider('test', 'token', strict_supports=True)
        with self.assertRaises(SupportsException):
            strict._process_desired_zone(desired.copy())

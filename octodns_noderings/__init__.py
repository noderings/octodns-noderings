#
# octoDNS provider for NodeRings DNS
#

import logging
import time
from collections import defaultdict

from requests import Session

from octodns import __version__ as octodns_version
from octodns.provider import ProviderException
from octodns.provider.base import BaseProvider
from octodns.record import Record, Rrset

__version__ = '0.1.0'


class NodeRingsClientException(ProviderException):
    def __init__(self, status, message):
        super().__init__(f'NodeRings API: {message} (HTTP {status})')
        self.status = status


class NodeRingsClientNotFound(NodeRingsClientException):
    pass


class NodeRingsClientUnauthorized(NodeRingsClientException):
    pass


class NodeRingsClient(object):
    '''Small client for the zones and record sets of the NodeRings DNS API.

    Record names are relative to the zone ("@" is the apex) and every record
    set carries all of its values, so a write replaces the whole set.'''

    DEFAULT_ENDPOINT = 'https://api.noderings.com'
    PAGE_SIZE = 100
    RETRY_STATUSES = (429, 502, 503, 504)

    def __init__(
        self,
        token,
        organization_id=None,
        endpoint=None,
        timeout=30,
        retries=3,
        backoff=0.5,
    ):
        self.log = logging.getLogger('NodeRingsClient')
        sess = Session()
        sess.headers.update(
            {
                'Authorization': f'Bearer {token}',
                'Accept': 'application/json',
                'User-Agent': f'octodns/{octodns_version} '
                f'octodns-noderings/{__version__}',
            }
        )
        if organization_id:
            sess.headers['X-Organization-ID'] = str(organization_id)
        self._sess = sess
        self.base = f'{(endpoint or self.DEFAULT_ENDPOINT).rstrip("/")}/v1'
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff

    def _request(self, method, path, params=None, data=None):
        url = f'{self.base}{path}'
        attempt = 0
        while True:
            resp = self._sess.request(
                method, url, params=params, json=data, timeout=self.timeout
            )
            if (
                resp.status_code in self.RETRY_STATUSES
                and attempt < self.retries
            ):
                attempt += 1
                delay = self.backoff * 2 ** (attempt - 1)
                self.log.debug(
                    '_request: %s %s got %d, retrying in %.1fs',
                    method,
                    path,
                    resp.status_code,
                    delay,
                )
                time.sleep(delay)
                continue
            break
        if resp.status_code // 100 == 2:
            return resp.json() if resp.content else {}
        try:
            message = resp.json().get('message') or resp.reason
        except ValueError:
            message = resp.text[:300] or resp.reason
        if resp.status_code in (401, 403):
            raise NodeRingsClientUnauthorized(resp.status_code, message)
        if resp.status_code == 404:
            raise NodeRingsClientNotFound(resp.status_code, message)
        raise NodeRingsClientException(resp.status_code, message)

    def _paged(self, path, key, params=None):
        params = dict(params or {})
        page = 0
        ret = []
        while True:
            params.update({'page': page, 'pageSize': self.PAGE_SIZE})
            data = self._request('GET', path, params=params)
            items = data.get(key) or []
            ret += items
            total = int(data.get('totalCount') or 0)
            if not items or len(ret) >= total:
                return ret
            page += 1

    def zones(self):
        return self._paged('/dns/zones', 'zones')

    def zone_create(self, name):
        return self._request('POST', '/dns/zones', data={'name': name})['zone']

    def records(self, zone_id):
        return self._paged(f'/dns/zones/{zone_id}/records', 'records')

    def rrset_put(self, zone_id, name, _type, ttl, rdatas):
        data = {
            'record': {
                'name': name,
                'type': _type,
                'ttl': ttl,
                'rdata': list(rdatas),
            }
        }
        return self._request('PUT', f'/dns/zones/{zone_id}/records', data=data)

    def rrset_delete(self, zone_id, name, _type):
        params = {'name': name, 'type': _type}
        return self._request(
            'DELETE', f'/dns/zones/{zone_id}/records', params=params
        )


def _no_dot(name):
    return name.rstrip('.').lower()


class NodeRingsProvider(BaseProvider):
    '''
    NodeRings DNS provider

    noderings:
        class: octodns_noderings.NodeRingsProvider
        # A NodeRings API token (required)
        token: env/NODERINGS_TOKEN
        # The organization the zones belong to (optional, only needed when the
        # token can reach more than one organization)
        organization_id: env/NODERINGS_ORGANIZATION_ID
    '''

    SUPPORTS_GEO = False
    SUPPORTS_DYNAMIC = False
    # The apex NS records are managed by NodeRings and can't be changed.
    SUPPORTS_ROOT_NS = False
    SUPPORTS = set(
        (
            'A',
            'AAAA',
            'ALIAS',
            'CAA',
            'CNAME',
            'DNAME',
            'DS',
            'HTTPS',
            'LOC',
            'MX',
            'NAPTR',
            'NS',
            'OPENPGPKEY',
            'PTR',
            'SRV',
            'SSHFP',
            'SVCB',
            'TLSA',
            'TXT',
        )
    )

    MIN_TTL = 30
    MAX_TTL = 86400

    def __init__(
        self,
        id,
        token,
        organization_id=None,
        endpoint=None,
        timeout=30,
        *args,
        **kwargs,
    ):
        self.log = logging.getLogger(f'NodeRingsProvider[{id}]')
        self.log.debug(
            '__init__: id=%s, token=***, organization_id=%s',
            id,
            organization_id,
        )
        super().__init__(id, *args, **kwargs)
        self._client = NodeRingsClient(
            token,
            organization_id=organization_id,
            endpoint=endpoint,
            timeout=timeout,
        )
        self._zone_ids = None

    @property
    def zone_ids(self):
        if self._zone_ids is None:
            self._zone_ids = {
                f'{_no_dot(z["name"])}.': z['id'] for z in self._client.zones()
            }
        return self._zone_ids

    def list_zones(self):
        return sorted(self.zone_ids.keys())

    def _hostname(self, zone, name):
        '''API name ("@", "www" or an absolute "www.example.com.") to an
        octoDNS hostname relative to zone.'''
        name = name.strip().lower()
        if name in ('', '@'):
            return ''
        zone_name = _no_dot(zone.name)
        if name.endswith('.'):
            name = name[:-1]
        if name == zone_name:
            return ''
        if name.endswith(f'.{zone_name}'):
            return name[: -len(zone_name) - 1]
        return name

    def populate(self, zone, target=False, lenient=False):
        self.log.debug(
            'populate: name=%s, target=%s, lenient=%s',
            zone.name,
            target,
            lenient,
        )

        zone_id = self.zone_ids.get(zone.name.lower())
        if zone_id is None:
            self.log.info('populate:   zone %s not found', zone.name)
            return False

        before = len(zone.records)
        for rec in self._client.records(zone_id):
            _type = rec['type'].upper()
            if rec.get('system') or _type not in self.SUPPORTS:
                continue
            hostname = self._hostname(zone, rec['name'])
            if _type == 'NS' and hostname == '':
                # apex NS records belong to NodeRings
                continue
            fqdn = f'{hostname}.{zone.name}' if hostname else zone.name
            rrset = Rrset(fqdn, _type, int(rec['ttl']), rec['rdata'])
            record = Record.from_rrset(
                zone, rrset, source=self, lenient=lenient
            )
            zone.add_record(record, lenient=lenient)

        self.log.info(
            'populate:   found %s records, exists=True',
            len(zone.records) - before,
        )
        return True

    def _process_desired_zone(self, desired):
        for record in desired.records:
            if record._type == 'DS' and record.name == '':
                msg = f'DS records at the apex are managed by NodeRings DNSSEC: {record.fqdn}'
                self.supports_warn_or_except(msg, 'ignoring the record.')
                desired.remove_record(record)
            elif not self.MIN_TTL <= record.ttl <= self.MAX_TTL:
                ttl = min(max(record.ttl, self.MIN_TTL), self.MAX_TTL)
                msg = (
                    f'TTL {record.ttl} for {record.fqdn} {record._type} is '
                    f'outside {self.MIN_TTL}-{self.MAX_TTL}'
                )
                fallback = f'using {ttl} instead.'
                self.supports_warn_or_except(msg, fallback)
                record = record.copy()
                record.ttl = ttl
                desired.add_record(record, replace=True)
        return super()._process_desired_zone(desired)

    def _apply(self, plan):
        desired = plan.desired
        changes = plan.changes
        self.log.debug(
            '_apply: zone=%s, len(changes)=%d', desired.name, len(changes)
        )

        zone_id = self.zone_ids.get(desired.name.lower())
        if zone_id is None:
            self.log.info('_apply:   creating zone %s', desired.name)
            created = self._client.zone_create(_no_dot(desired.name))
            zone_id = created['id']
            self._zone_ids[desired.name.lower()] = zone_id

        # Deletes go first so that a name can move from one type to another
        # (A to CNAME, for example) without the API seeing a conflict.
        ordered = defaultdict(list)
        for change in changes:
            ordered[change.__class__.__name__].append(change)

        for change in ordered['Delete']:
            record = change.existing
            self._client.rrset_delete(zone_id, record.name or '@', record._type)
        for change in ordered['Create'] + ordered['Update']:
            record = change.new
            rrset = record.to_rrset()
            self._client.rrset_put(
                zone_id,
                record.name or '@',
                record._type,
                record.ttl,
                rrset.rdatas,
            )

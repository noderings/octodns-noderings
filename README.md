## NodeRings DNS provider for octoDNS

An [octoDNS](https://github.com/octodns/octodns/) provider that targets
[NodeRings DNS](https://noderings.com/geodns), the free authoritative DNS service
(with GeoDNS) that comes with every NodeRings account.

### Installation

```console
pip install octodns-noderings
```

#### requirements.txt / setup.py

Pinning specific versions or SHAs is recommended to avoid unplanned upgrades.

##### Versions

```
# Start with the latest versions and don't just copy what's here
octodns==1.22.0
octodns-noderings==0.1.0
```

##### SHAs

```
# Start with the latest/specific versions and don't just copy what's here
-e git+https://git@github.com/octodns/octodns.git@<sha>#egg=octodns
-e git+https://git@github.com/noderings/octodns-noderings.git@<sha>#egg=octodns_noderings
```

### Configuration

```yaml
providers:
  noderings:
    class: octodns_noderings.NodeRingsProvider
    # A NodeRings service account token that can manage DNS. Required.
    token: env/NODERINGS_TOKEN
    # Organization ID. Only needed when the token can see more than one
    # organization.
    organization_id: env/NODERINGS_ORGANIZATION_ID
    # Optional: API endpoint and request timeout in seconds.
    #endpoint: https://api.noderings.com
    #timeout: 30
```

### Support Information

#### Records

NodeRingsProvider supports A, AAAA, ALIAS, CAA, CNAME, DNAME, DS, HTTPS, LOC,
MX, NAPTR, NS, OPENPGPKEY, PTR, SRV, SSHFP, SVCB, TLSA and TXT.

#### Root NS Records

NodeRingsProvider does not manage root NS records. The apex NS records (and
the apex DS record when DNSSEC is on) are managed by NodeRings and are left out
of plans. NS records for delegated subdomains are supported.

#### TTLs

The API accepts TTLs between 30 and 86400 seconds. With
`strict_supports: false` a TTL outside that range is clamped with a warning,
otherwise the plan fails.

#### Dynamic

NodeRingsProvider does not support dynamic records yet. GeoDNS records made in
the NodeRings dashboard are not touched by octoDNS.

#### Zones

`octodns-sync` creates a zone that does not exist yet. The zone becomes active
once its domain is delegated to the NodeRings name servers shown in the
dashboard. `list_zones` is supported, so dynamic zone config works too.

### How it works

The API stores whole record sets (every value for one name and type), so each
change in a plan is a single `PUT` or `DELETE`. Deletes run first, which lets
a name switch types (an `A` record turning into a `CNAME`) in one sync.

### Development

```console
python -m venv env && . env/bin/activate
pip install -e '.[dev]'
pytest --cov=octodns_noderings
black --check octodns_noderings tests && isort --check octodns_noderings tests
```

### License

MIT

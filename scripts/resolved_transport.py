#!/usr/bin/env python3
"""Read immutable upper contracts and canonical vendor discovery into a run plan.

Only the hosted workflow calls this transport. Tests inject readers; local
validation never downloads package bodies implicitly.
"""
import hashlib
import json
from pathlib import Path
import subprocess
import re
import selectors
import sys
import time
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from publication_contract import read_job_log, verify_validation_log
from release_asset_repair import GitHub, digest as file_digest
from resolved_inventory import (ARCHES, MAX_CONTROL, canonical, digest, file_facts,
    object_bytes, package_plan, require, source_contract, vendor_base, vendor_inventory)
from runtime_contract import byte_facts, validate, validate_configuration

UPSTREAM = 'HandSonic/1Panel-Build-v2'


class ControlGitHub(GitHub):
    def asset_bytes(self, asset, limit=MAX_CONTROL):
        from resolved_frontend_lock import MAX_LOCK, SIDECAR
        require(limit == MAX_CONTROL or (limit == MAX_LOCK and asset.get('name') == SIDECAR),
                'Unexpected upstream control size allowance')
        require(type(asset.get('id')) is int and asset['id'] > 0 and
                type(asset.get('size')) is int and 0 < asset['size'] <= limit,
                'Invalid small upstream control asset')
        endpoint = f'repos/{self.repo}/releases/assets/{asset["id"]}'
        with tempfile.TemporaryFile() as errors:
            with subprocess.Popen(['gh', 'api', '-H', 'Accept: application/octet-stream', endpoint],
                                  stdout=subprocess.PIPE, stderr=errors) as process:
                try:
                    chunks,total,deadline = [],0,time.monotonic()+90
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout,selectors.EVENT_READ)
                        while True:
                            remaining=deadline-time.monotonic()
                            require(remaining>0 and selector.select(remaining), 'Upstream control download timed out')
                            block=process.stdout.read1(min(65536,asset['size']+1-total))
                            if not block:break
                            chunks.append(block);total+=len(block)
                            require(total<=asset['size'], 'Upstream control exceeds pinned size')
                    raw=b''.join(chunks)
                    require(len(raw) == asset['size'] and process.wait(timeout=max(0.01,deadline-time.monotonic())) == 0,
                            'Upstream control download size/status mismatch')
                except BaseException:
                    process.kill(); process.wait()
                    raise
        require(asset.get('digest') == 'sha256:' + hashlib.sha256(raw).hexdigest(),
                'Upstream control differs from immutable GitHub asset digest')
        return raw


def _open_canonical(request):
    if request.get_method() == 'GET' and request.full_url.startswith('https://raw.githubusercontent.com/1Panel-dev/'):
        for delay in (1, 2):
            try:
                return urlopen(request, timeout=60)
            except HTTPError as error:
                if error.code not in (500, 502, 503, 504):
                    raise
                error.close()
                print(f'Source GET returned HTTP {error.code}, retrying in {delay}s', file=sys.stderr)
                time.sleep(delay)
    return urlopen(request, timeout=60)


def canonical_read(url, method='GET', limit=MAX_CONTROL):
    request = Request(url, method=method, headers={'User-Agent': '1Panel-offline-input-validator'})
    try:
        with _open_canonical(request) as response:
            require(response.geturl() == url and response.status == 200,
                    'Canonical vendor/source endpoint redirected or changed status')
            if method == 'HEAD':
                length = response.headers.get('Content-Length', '')
                require(length.isdigit() and int(length) > 0, 'Canonical archive size unavailable')
                return {'status': 200, 'bytes': int(length)}
            raw = response.read(limit + 1)
            require(len(raw) <= limit, 'Control response exceeds bounded size')
            return {'status': 200, 'body': raw}
    except HTTPError as error:
        if error.code == 404:
            return {'status': 404, **({'bytes': None} if method == 'HEAD' else {'body': b''})}
        raise ValueError('Canonical endpoint unavailable: HTTP ' + str(error.code)) from None


def discover_vendor(version, mode, source, read=canonical_read):
    from runtime_inventory import vendor
    base = vendor_base(version, mode, source)
    def observed(url, method='GET'):
        try:
            return read(url, method=method)
        except (OSError, ValueError, TimeoutError):
            return {'status': 0, **({'bytes': None} if method == 'HEAD' else {'body': b''})}
    checksum = {'url': base + 'checksums.txt', **observed(base + 'checksums.txt')}
    probes = {arch: {'url': base + f'1panel-{version}-linux-{arch}.tar.gz',
                     **observed(base + f'1panel-{version}-linux-{arch}.tar.gz', method='HEAD')}
              for arch in ARCHES}
    return vendor(version, mode, source, checksum, probes)


def acquire_origin(pin, cache):
    """Bounded official GeoIP origin download, used only by package jobs."""
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / ('geoip-origin-' + pin['sha256'] + '.tar.gz')
    if target.exists():
        require(target.is_file() and not target.is_symlink(), 'Unsafe cached origin archive')
        # The protected archive validator rechecks full content before use.
        return target
    partial = target.with_suffix('.part')
    require(not partial.exists() and not partial.is_symlink(), 'Stale GeoIP origin partial file')
    try:
        with urlopen(Request(pin['url']), timeout=60) as response, partial.open('xb') as output:
            require(response.status == 200 and response.geturl() == pin['url'], 'GeoIP origin endpoint changed')
            checksum, total = hashlib.sha256(), 0
            while True:
                block = response.read(min(1024 * 1024, pin['bytes'] + 1 - total))
                if not block:
                    break
                total += len(block)
                require(total <= pin['bytes'] <= 512 * 1024 ** 2, 'GeoIP origin archive exceeds pinned size')
                checksum.update(block); output.write(block)
            require(total == pin['bytes'] and checksum.hexdigest() == pin['sha256'], 'GeoIP origin archive pin mismatch')
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def verify_current_validation(client, proof, receipt_sha):
    """Bind dynamic receipt bytes to one successful job of its exact attempt."""
    run_id,attempt=proof['workflow_run_id'],proof['workflow_run_attempt']
    require(type(run_id) is int and run_id>0 and type(attempt) is int and attempt>0,
            'Invalid dynamic validation run identity')
    jobs=[]
    for page in range(1,101):
        response=object_bytes(client.run('api',f'repos/{UPSTREAM}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page={page}').encode())
        rows=response.get('jobs')
        require(isinstance(rows,list) and all(isinstance(row,dict) for row in rows),
                'Invalid validation jobs response')
        jobs.extend(rows)
        if len(rows)<100:
            require(response.get('total_count')==len(jobs),'Truncated validation job collection');break
    else:raise ValueError('Validation job page limit exceeded')
    matched=[]
    for job in jobs:
        if job.get('name') not in ('build','publication_prepare') or job.get('conclusion')!='success':continue
        require(type(job.get('id')) is int and job['id']>0 and job.get('run_id')==run_id and
                job.get('run_attempt')==attempt and job.get('head_sha')==proof['workflow_commit'] and
                job.get('status')=='completed','Receipt validator job identity mismatch')
        marks=re.findall(r'(?m)^(?:[0-9T:.-]+Z )?VERIFIED_RELEASE_RECEIPT_SHA256=([0-9a-f]{64})[ \t]*$',read_job_log(client,job['id']))
        require(len(marks)<=1,'Ambiguous receipt validation markers')
        if marks==[receipt_sha]:matched.append(job['id'])
    require(len(matched)==1,'Receipt is not bound to exactly one successful validation job')


def public_controls(version, mode, client=None, *, selected_arch=None, payload_architectures=None,
                    custom_architectures=None):
    require(selected_arch is None or selected_arch in ARCHES, 'Invalid selected original source architecture')
    require(payload_architectures is None or (selected_arch is None and
            isinstance(payload_architectures, tuple) and len(payload_architectures) <= 1 and
            all(arch in ARCHES for arch in payload_architectures)),
            'Invalid independent payload validation scope')
    client = client or ControlGitHub(UPSTREAM, version)
    require(client.repo == UPSTREAM and client.tag == version, 'Wrong upstream transport target')
    release = client.release()
    require(type(release.get('id')) is int and release['id'] > 0 and
            release.get('tag_name') == version and release.get('draft') is False and
            release.get('prerelease') == (mode != 'stable'), 'Upstream canonical release identity mismatch')
    assets = {row['name']: row for row in release['assets']}
    require(len(assets) == len(release['assets']), 'Ambiguous upstream assets')
    if not {'resolved-source.json', 'release-validation.json', 'build-manifest.json', 'build-inputs.env', 'checksums.txt'} & set(assets):
        from package_public_source import controls as package_controls
        chosen = selected_arch or (payload_architectures[0] if payload_architectures else None)
        return package_controls(client, release, mode, chosen, architectures=custom_architectures)
    controls = ('release-validation.json', 'resolved-source.json', 'build-manifest.json', 'checksums.txt')
    require(set(controls) <= set(assets), 'Resolved upstream contract has not been published')
    bodies = {name: client.asset_bytes(assets[name]) for name in controls}
    proof = object_bytes(bodies['release-validation.json'])
    manifest = object_bytes(bodies['build-manifest.json'])
    contract_sha = hashlib.sha256(bodies['resolved-source.json']).hexdigest()
    contract = source_contract(bodies['resolved-source.json'], contract_sha, version, mode)
    from resolved_frontend_lock import required_sidecars, validate_payload, MAX_LOCK
    sidecars = required_sidecars(contract)
    require(type(manifest.get('schema_version')) is int and manifest['schema_version'] in (1, 2, 3),
            'Unsupported upstream aggregate schema')
    matrix = manifest if manifest.get('schema_version') in (2, 3) else None
    lineage = matrix is not None and matrix.get('schema_version') == 3
    if lineage:
        from upstream_lineage import validate as validate_lineage
        accepted = validate_lineage(matrix, version)
    elif matrix is not None:
        from upstream_outcomes import validate as validate_matrix
        accepted = validate_matrix(matrix, version)
    else:
        accepted = list(ARCHES)
    expected = {f'1panel-{version}-linux-{a}.tar.gz' for a in accepted}
    expected |= {name + '.sha256' for name in tuple(expected)}
    expected |= {'resolved-source.json', 'build-manifest.json', 'build-inputs.env', 'checksums.txt'}
    expected |= set(sidecars)
    require(type(proof.get('schema')) is int and proof.get('schema') == (3 if lineage else 2 if matrix is not None else 1) and
            proof.get('contract') == ('upstream-matrix' if matrix is not None else 'upstream7') and
            proof.get('version') == version and proof.get('release_tag') == version and
            proof.get('repository') == UPSTREAM and isinstance(proof.get('files'), dict) and
            set(proof['files']) == expected,
            'Upstream receipt identity or full architecture inventory mismatch')
    require(selected_arch is None or selected_arch in accepted, 'Selected original source architecture was not published')
    # Original receipt/control authentication still covers its entire matrix.
    # Only another architecture's raw/sidecar transport may have disappeared.
    optional_raw = {f'1panel-{version}-linux-{arch}.tar.gz' for arch in accepted if arch != selected_arch} if selected_arch else set()
    optional_raw |= {name + '.sha256' for name in optional_raw}
    if payload_architectures is not None:
        require(set(payload_architectures) <= set(accepted), 'Selected payload architecture was not published')
        deferred = {f'1panel-{version}-linux-{arch}.tar.gz' for arch in accepted
                    if arch not in payload_architectures}
        deferred |= {name + '.sha256' for name in deferred}
    else:
        deferred = set()
    for name, pin in proof['files'].items():
        file_facts(pin)
        # Planning authenticates complete control inventory, while each package
        # job separately checks its own physical raw archive and sidecar.
        if name in deferred:
            continue
        if name in optional_raw and name not in assets:
            continue
        require(name in assets and assets[name].get('size') == pin['bytes'] and
                assets[name].get('digest') == 'sha256:' + pin['sha256'],
                'Upstream receipt differs from current canonical asset: ' + name)
    for name in controls[1:]:
        require(byte_facts(bodies[name]) == proof['files'][name], 'Upstream control is not receipt-bound')
    for name in sidecars:
        body = client.asset_bytes(assets[name], limit=MAX_LOCK)
        require(byte_facts(body) == proof['files'][name], 'Resolved lock sidecar is not receipt-bound')
        validate_payload(body, contract)
    attempt=proof.get('workflow_run_attempt')
    require(matrix is None or (type(attempt) is int and attempt>0), 'Exact receipt validation attempt required')
    run_endpoint=f'repos/{UPSTREAM}/actions/runs/{proof["workflow_run_id"]}' + (f'/attempts/{attempt}' if matrix else '')
    run = object_bytes(client.run('api', run_endpoint).encode())
    require(run.get('id') == proof['workflow_run_id'] and run.get('head_sha') == proof.get('workflow_commit') and
            (matrix is None or run.get('run_attempt')==attempt) and
            run.get('status') == 'completed' and run.get('conclusion') in (('success', 'failure') if matrix else ('success',)) and
            isinstance(run.get('path'), str) and
            run.get('path', '').split('@')[0] == '.github/workflows/build.yml' and
            run.get('event') in ('push', 'schedule', 'workflow_dispatch') and
            all(isinstance(run.get(key), dict) and run[key].get('full_name') == UPSTREAM
                for key in ('repository', 'head_repository')),
            'Upstream receipt is not a successful trusted repository workflow')
    receipt_sha = hashlib.sha256(bodies['release-validation.json']).hexdigest()
    (verify_current_validation if matrix is not None else verify_validation_log)(client, proof, receipt_sha)
    rows = manifest.get('artifacts')
    require(isinstance(rows, list) and len(rows) == len(accepted) and rows and
            all(isinstance(r, dict) and isinstance(r.get('architecture'), str) and
                r.get('file') == f'1panel-{version}-linux-{r["architecture"]}.tar.gz' for r in rows) and
            {r.get('architecture') for r in rows} == set(accepted), 'Incomplete upstream aggregate')
    if lineage:
        from upstream_lineage import authenticate, receipt_binding
        authenticate(matrix, version, client)
        receipt_binding(proof, matrix, accepted)
    elif matrix is not None:
        from upstream_outcomes import verify_jobs
        verify_jobs(matrix, version, rows[0]['build_repository_commit'], client)
        require(proof.get('requested_architectures') == matrix['requested_architectures'] and
                proof.get('successful_architectures') == accepted and proof.get('outcomes') == matrix['outcomes'] and
                proof.get('producer_run_id') == matrix['producer_run_id'] and
                proof.get('producer_run_attempt') == matrix['producer_run_attempt'] and
                proof.get('producer_head_sha') == matrix['producer_head_sha'],
                'Upstream receipt outcomes differ from validated producer matrix')
    records = {r['architecture']: r for r in rows}
    for row in rows:
        require(proof['files'].get(row.get('file')) == {'bytes': row.get('size'), 'sha256': row.get('sha256')},
                'Upstream aggregate archive differs from receipt')
    sums = {}
    for line in bodies['checksums.txt'].decode().splitlines():
        sha, name = line.split('  ', 1)
        require(name not in sums, 'Duplicate upper checksum row')
        sums[name] = sha
    require(sums == {r['file']: r['sha256'] for r in rows}, 'Upper checksums differ from aggregate')
    contract_sha = proof['files']['resolved-source.json']['sha256']
    contract = source_contract(bodies['resolved-source.json'], contract_sha, version, mode)
    require(canonical(contract) == bodies['resolved-source.json'], 'Upper resolved source must have canonical bytes')
    # Asset IDs, immutable hashes and identity must remain unchanged across reads.
    after = client.release()
    keys = ('id', 'name', 'size', 'digest')
    require(after.get('id') == release['id'] and after.get('tag_name') == version and
            after.get('draft') is False and
            {a['name']: {k: a.get(k) for k in keys} for a in after['assets']} ==
            {name: {k: a.get(k) for k in keys} for name, a in assets.items()},
            'Upstream release changed during resolution')
    return contract, contract_sha, {'repository': UPSTREAM, 'source_kind': 'verified-public-release',
        'validation_sha256': receipt_sha, 'validation_run_id': proof['workflow_run_id'],
        'validation_commit': proof['workflow_commit'], 'producer_commit': None if lineage else rows[0]['build_repository_commit'],
        'records': records, 'matrix_manifest': matrix}


def ci_controls(directory, version, mode, provenance):
    """The caller has authenticated the exact ZIP and its successful producer."""
    directory = Path(directory)
    raw = (directory / 'resolved-source.json').read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    contract = source_contract(raw, sha, version, mode)
    require(raw == canonical(contract), 'CI source contract is not canonical')
    from resolved_frontend_lock import required_sidecars, read_payload
    read_payload(directory, contract)
    manifest = object_bytes((directory / 'build-manifest.json').read_bytes())
    require(type(manifest.get('schema_version')) is int and manifest['schema_version'] in (1, 2),
            'CI build inputs require one original producer aggregate')
    matrix = manifest if manifest.get('schema_version') == 2 else None
    if matrix is not None:
        from upstream_outcomes import verify_jobs
        accepted = verify_jobs(matrix, version, provenance['build_repository_commit'], ControlGitHub(UPSTREAM, version))
        require(matrix['producer_run_id'] == provenance['run_id'], 'CI matrix producer run differs from exact input')
    else:
        accepted = list(ARCHES)
    rows = manifest.get('artifacts')
    require(isinstance(rows, list) and len(rows) == len(accepted) and rows and
            all(isinstance(r, dict) and isinstance(r.get('architecture'), str) and
                r.get('file') == f'1panel-{version}-linux-{r["architecture"]}.tar.gz' for r in rows) and
            {r.get('architecture') for r in rows} == set(accepted), 'CI aggregate architecture inventory mismatch')
    records = {r['architecture']: r for r in rows}
    wanted = {f'1panel-{version}-linux-{arch}.tar.gz' for arch in accepted}
    expected = wanted | {name + '.sha256' for name in wanted} | {
        'resolved-source.json', 'build-manifest.json', 'build-inputs.env', 'checksums.txt'}
    expected |= set(required_sidecars(contract))
    require({p.name for p in directory.iterdir()} == expected and
            all(p.is_file() and not p.is_symlink() for p in directory.iterdir()),
            'CI aggregate file inventory mismatch')
    sums = {}
    for line in (directory / 'checksums.txt').read_text().splitlines():
        value, name = line.split('  ', 1)
        require(name not in sums, 'Duplicate CI aggregate checksum')
        sums[name] = value
    require(sums == {row['file']: row['sha256'] for row in rows}, 'CI aggregate checksum set mismatch')
    for row in rows:
        require(row['file'] in wanted and row.get('build_repository_commit') == provenance['build_repository_commit'] and
                row.get('resolved_contract_sha256') == sha, 'CI aggregate producer/contract identity mismatch')
        require(file_digest(directory / row['file']) == {'sha256': row['sha256'], 'bytes': row['size']},
                'CI aggregate archive differs from authenticated manifest')
        require((directory / (row['file'] + '.sha256')).read_text().strip() == row['sha256'] + '  ' + row['file'],
                'CI archive sidecar differs from aggregate')
    return contract, sha, {'repository': UPSTREAM, 'source_kind': 'verified-ci-artifact',
        'validation_sha256': provenance['artifact_sha256'], 'validation_run_id': provenance['run_id'],
        'validation_commit': provenance['build_repository_commit'],
        'producer_commit': provenance['build_repository_commit'], 'records': records, 'matrix_manifest': matrix}


def verify_public_payload(runtime, arch, client=None):
    """Reauthenticate shared controls and only this package's physical assets.

    Missing or changed sibling payloads remain requested branches, never claims
    of product absence. Each sibling performs this same check independently.
    """
    require(runtime['upstream']['source_kind'] in ('verified-public-release', 'trusted-package-release'),
            'Public payload verification requires a public source')
    if runtime['upstream']['source_kind'] == 'trusted-package-release':
        from package_public_source import verify_selected
        return verify_selected(runtime, arch, client or ControlGitHub(UPSTREAM, runtime['version']))
    contract, sha, upstream = public_controls(runtime['version'], runtime['mode'], client,
                                             payload_architectures=(arch,))
    require(upstream == runtime['upstream'], 'Upstream source changed after authenticated planning')
    require(contract == runtime['source_contract'] and sha == runtime['source_contract_sha256'],
            'Upstream contract changed after planning')
    return upstream['records'][arch]


def resolve(version, mode, root, *, client=None, read=canonical_read,
            upstream_directory=None, provenance=None, custom_error=None,
            vendor_inputs=None, custom_architectures=None):
    contract, sha, upstream, sources, failure = None, None, None, {}, None
    responses = {}
    # These independent inputs are outside the custom-origin failure boundary.
    require(custom_architectures is None or (isinstance(custom_architectures, tuple) and
            all(isinstance(arch, str) and arch in ARCHES for arch in custom_architectures) and
            len(set(custom_architectures)) == len(custom_architectures)), 'Invalid requested custom architectures')
    if vendor_inputs is None:
        official = discover_vendor(version, mode, 'official', read)
        enterprise = discover_vendor(version, mode, 'enterprise', read)
    else:
        require(isinstance(vendor_inputs, tuple) and len(vendor_inputs) == 2, 'Invalid vendor discovery inputs')
        official, enterprise = vendor_inputs
    dependencies = {name: object_bytes((root / (name + '-sources.json')).read_bytes())
                    for name in ('docker', 'compose')}

    def finish():
        from runtime_inventory import plan as runtime_plan
        inventory, _ = runtime_plan(version, mode, contract, sha, official, enterprise,
                                    dependencies['docker'], dependencies['compose'])
        value = {'schema': 1, 'kind': '1panel-resolved-offline-inputs', 'version': version,
                 'mode': mode, 'source_contract': contract, 'source_contract_sha256': sha,
                 'inventory': inventory, 'upstream': upstream, 'configuration_sources': sources}
        if failure:value['custom_failure'] = failure
        return validate(value, version, root)

    def immutable(url, facts, message):
        if url not in responses:
            responses[url] = read(url)
        response = responses[url]
        require(response['status'] == 200 and byte_facts(response['body']) == facts, message)
        return response['body']

    def configuration_sources(selected):
        result = {}
        for component, profile in selected['configuration'].items():
            url = ('https://raw.githubusercontent.com/1Panel-dev/1Panel/' +
                   selected['source']['commit'] + '/' + profile['path'])
            result[component] = immutable(url,
                {'sha256': profile['source_sha256'], 'bytes': profile['source_bytes']},
                'Immutable official source configuration mismatch').decode('utf-8')
        return result

    if custom_architectures == ():
        failure = 'Custom source not requested by pending products'
        return finish()

    try:
        if custom_error:raise ValueError(custom_error)
        if upstream_directory is None:
            contract, sha, upstream = public_controls(version, mode, client, payload_architectures=(),
                                                      custom_architectures=custom_architectures)
        else:
            contract, sha, upstream = ci_controls(upstream_directory, version, mode, provenance)
        if upstream.get('source_kind') == 'trusted-package-release':
            last_error = None
            for arch, inputs in list(upstream['source_inputs'].items()):
                try:
                    own_contract = inputs['source_contract']
                    inputs['configuration_sources'] = configuration_sources(own_contract)
                    validate_configuration(inputs['configuration_sources'], own_contract, version, mode)
                    for name, facts in own_contract['installer']['resources'].items():
                        immutable('https://raw.githubusercontent.com/1Panel-dev/installer/' +
                                  own_contract['installer']['commit'] + '/' + name, facts,
                                  'Immutable official installer resource mismatch: ' + name)
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                    last_error = error
                    for key in ('source_inputs', 'records', 'assets'):
                        del upstream[key][arch]
            require(upstream['records'], 'No usable package sources: ' + str(last_error))
            first = next(iter(upstream['records']))
            contract = upstream['source_inputs'][first]['source_contract']
            sha = upstream['records'][first]['resolved_contract_sha256']
            sources = upstream['source_inputs'][first]['configuration_sources']
        else:
            sources = configuration_sources(contract)
        # Receipt/ZIP authentication does not replace the final source semantics.
        # A malformed custom record must not prevent independent vendor plans.
        return finish()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        # This origin has no authority over independent canonical vendor bytes.
        detail = ' '.join(str(error).split())[:384] if isinstance(error, ValueError) else type(error).__name__
        failure = 'Custom input authentication failed: ' + detail
        contract, sha, upstream, sources = None, None, None, {}
    # Rebuild with explicit custom failure and retain every shared validator.
    # A dependency/vendor/shared-validation error still fails outside the catch.
    return finish()

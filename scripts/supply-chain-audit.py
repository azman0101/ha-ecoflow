#!/usr/bin/env python3
"""Fail-closed, offline checks for supply-chain policy and incident IoCs."""

import argparse
from dataclasses import asdict, dataclass
from datetime import date
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlparse

DEFAULT_POLICY = '.github/supply-chain-policy.json'
SHA256 = re.compile(r'^sha256:[0-9a-f]{64}$')
ACTION_SHA = re.compile(r'^[0-9a-f]{40}$')
FROM = re.compile(r'^\s*FROM\s+(?:(?:--platform=\S+)\s+)?(\S+)', re.MULTILINE | re.IGNORECASE)
USES = re.compile(r'^\s*-?\s*uses:\s*["\']?([^\s"\'#]+)', re.MULTILINE)
URL = re.compile(r'https?://[^\s"\'<>]+', re.IGNORECASE)
PROVIDER_SOURCE = re.compile(r'\bsource\s*=\s*["\']([^"\']+)["\']')
LOCK_PROVIDER = re.compile(
    r'provider\s+["\']([^"\']+)["\']\s*\{(.*?)\n\}', re.DOTALL
)
CHECKSUM_COMMANDS = ('sha256sum', 'shasum -a 256', 'openssl dgst -sha256')
MAX_TEXT_SIZE = 20 * 1024 * 1024


@dataclass(frozen=True, order=True)
class Finding:
    severity: str
    code: str
    message: str
    path: str = ''
    line: int = 0
    incident: str = ''


def load_policy(path):
    policy = json.loads(path.read_text(encoding='utf-8'))
    if policy.get('schema_version') != 1:
        raise ValueError('unsupported supply-chain policy schema')
    incidents = policy.get('incidents')
    if not isinstance(incidents, list):
        raise ValueError('policy incidents must be a list')
    for incident in incidents:
        required = {'id', 'status', 'enforcement', 'review_after', 'affected', 'indicators'}
        missing = required - incident.keys()
        if missing:
            raise ValueError(f"incident is missing: {', '.join(sorted(missing))}")
        if incident['status'] not in {'active', 'monitoring', 'resolved'}:
            raise ValueError(f"invalid status for {incident['id']}")
        if incident['enforcement'] not in {'block', 'warn'}:
            raise ValueError(f"invalid enforcement for {incident['id']}")
    return policy


def tracked_files(root):
    try:
        output = subprocess.run(
            ['git', '-C', str(root), 'ls-files', '--cached', '--others',
             '--exclude-standard', '-z'], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return sorted(
            path for path in root.rglob('*')
            if path.is_file() and '.git' not in path.parts
        )
    return [root / item.decode() for item in output.split(b'\0') if item]


def text_of(path):
    try:
        if path.stat().st_size > MAX_TEXT_SIZE:
            return None
        return path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None


def display_path(path, root):
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


def line_of(text, start):
    return text.count('\n', 0, start) + 1


def severity_for(incident):
    return 'error' if incident['enforcement'] == 'block' else 'warning'


def active_incidents(policy):
    return [item for item in policy['incidents'] if item['status'] in {'active', 'monitoring'}]


def incident_finding(incident, code, message, path='', line=0):
    return Finding(severity_for(incident), code, message, path, line, incident['id'])


def normalize_iocs(text):
    return re.sub(r'\[\.\]|\(\.\)|\{\.\}', '.', text, flags=re.IGNORECASE)


def scan_iocs(path, text, incidents, shown_path):
    findings = []
    normalized = normalize_iocs(text)
    for incident in incidents:
        for item in incident['indicators']:
            value = item['value'].lower()
            pattern = re.compile(
                rf'(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])', re.IGNORECASE
            )
            for match in pattern.finditer(normalized):
                findings.append(incident_finding(
                    incident, 'IOC_MATCH',
                    f"indicator {item['type']} {value} found",
                    shown_path, line_of(normalized, match.start()),
                ))
    return findings


def scan_actions(path, text, shown_path):
    findings = []
    for match in USES.finditer(text):
        reference = match.group(1)
        if reference.startswith('./'):
            continue
        if reference.startswith('docker://'):
            digest = reference.rsplit('@', 1)[-1] if '@' in reference else ''
            valid = bool(SHA256.fullmatch(digest))
        else:
            revision = reference.rsplit('@', 1)[-1] if '@' in reference else ''
            valid = bool(ACTION_SHA.fullmatch(revision))
        if not valid:
            findings.append(Finding(
                'error', 'ACTION_NOT_SHA_PINNED',
                f'GitHub Action must use an immutable commit SHA: {reference}',
                shown_path, line_of(text, match.start()),
            ))
    return findings


def docker_references(text):
    for match in FROM.finditer(text):
        yield match.group(1), match.start()


def scan_dockerfile(text, shown_path):
    findings = []
    for reference, start in docker_references(text):
        if reference.lower() == 'scratch':
            continue
        if '$' in reference:
            findings.append(Finding(
                'error', 'CONTAINER_DYNAMIC_REFERENCE',
                f'base image must be statically auditable: {reference}',
                shown_path, line_of(text, start),
            ))
            continue
        digest = reference.rsplit('@', 1)[-1] if '@' in reference else ''
        if not SHA256.fullmatch(digest):
            findings.append(Finding(
                'error', 'CONTAINER_NOT_DIGEST_PINNED',
                f'base image must be pinned by sha256 digest: {reference}',
                shown_path, line_of(text, start),
            ))
    return findings


def namespace_of_container(reference):
    image = reference.split('@', 1)[0].split(':', 1)[0]
    parts = image.split('/')
    if len(parts) == 1:
        return 'library'
    if '.' in parts[0] or ':' in parts[0] or parts[0] == 'localhost':
        return parts[1] if len(parts) > 2 else ''
    return parts[0]


def provider_namespace(source):
    parts = source.removeprefix('registry.terraform.io/').split('/')
    return parts[-2] if len(parts) >= 2 else ''


def scan_incident_dependencies(path, text, shown_path, incidents):
    findings = []
    containers = list(docker_references(text)) if path.name == 'Dockerfile' else []
    providers = list(PROVIDER_SOURCE.finditer(text)) if path.suffix == '.tf' else []
    actions = list(USES.finditer(text)) if shown_path.startswith('.github/') else []
    urls = list(URL.finditer(text)) if path.suffix in {'.sh', '.yml', '.yaml'} or path.name == 'Dockerfile' else []
    for incident in incidents:
        affected = incident['affected']
        for reference, start in containers:
            if namespace_of_container(reference).lower() in {
                item.lower() for item in affected.get('container_namespaces', [])
            }:
                findings.append(incident_finding(
                    incident, 'INCIDENT_CONTAINER_BLOCKED',
                    f'container reference is quarantined during {incident["id"]}: {reference}',
                    shown_path, line_of(text, start),
                ))
        for match in providers:
            source = match.group(1)
            if provider_namespace(source).lower() in {
                item.lower() for item in affected.get('terraform_provider_namespaces', [])
            }:
                findings.append(incident_finding(
                    incident, 'INCIDENT_TERRAFORM_PROVIDER_BLOCKED',
                    f'Terraform provider is quarantined during {incident["id"]}: {source}',
                    shown_path, line_of(text, match.start()),
                ))
        for match in actions:
            reference = match.group(1)
            if reference.startswith('docker://'):
                blocked = namespace_of_container(reference.removeprefix('docker://')).lower() in {
                    item.lower() for item in affected.get('container_namespaces', [])
                }
            else:
                owner = reference.split('/', 1)[0].lower()
                blocked = owner in {
                    item.lower() for item in affected.get('github_owners', [])
                }
            if blocked:
                findings.append(incident_finding(
                    incident, 'INCIDENT_ACTION_BLOCKED',
                    f'GitHub Action owner is quarantined during {incident["id"]}: {reference}',
                    shown_path, line_of(text, match.start()),
                ))
        for match in urls:
            parsed = urlparse(match.group(0).rstrip(').,;'))
            host = (parsed.hostname or '').lower()
            if host in {item.lower() for item in affected.get('download_hosts', [])}:
                findings.append(incident_finding(
                    incident, 'INCIDENT_DOWNLOAD_BLOCKED',
                    f'download host is quarantined during {incident["id"]}: {host}',
                    shown_path, line_of(text, match.start()),
                ))
    return findings


def scan_hashicorp_download_integrity(path, text, shown_path):
    if path.suffix not in {'.sh', '.yml', '.yaml'} and path.name != 'Dockerfile':
        return []
    hosts = {
        (urlparse(match.group(0).rstrip(').,;')).hostname or '').lower()
        for match in URL.finditer(text)
    }
    if 'releases.hashicorp.com' not in hosts:
        return []
    if any(command in text.lower() for command in CHECKSUM_COMMANDS):
        return []
    return [Finding(
        'error', 'HASHICORP_DOWNLOAD_NOT_VERIFIED',
        'HashiCorp release download must be followed by an explicit SHA-256 verification',
        shown_path,
    )]


def scan_terraform(root, files):
    findings = []
    directories = sorted({path.parent for path in files if path.suffix == '.tf'})
    for directory in directories:
        sources = set()
        for path in directory.glob('*.tf'):
            text = text_of(path) or ''
            sources.update(PROVIDER_SOURCE.findall(text))
        if not sources:
            continue
        lock = directory / '.terraform.lock.hcl'
        shown_lock = display_path(lock, root)
        if not lock.is_file():
            findings.append(Finding(
                'error', 'TERRAFORM_LOCK_MISSING',
                f'Terraform directory with providers requires .terraform.lock.hcl ({directory})',
                shown_lock,
            ))
            continue
        lock_text = text_of(lock) or ''
        blocks = {name: body for name, body in LOCK_PROVIDER.findall(lock_text)}
        for source in sorted(sources):
            full_source = source if source.startswith('registry.terraform.io/') else f'registry.terraform.io/{source}'
            body = blocks.get(full_source)
            if body is None:
                findings.append(Finding(
                    'error', 'TERRAFORM_PROVIDER_UNLOCKED',
                    f'provider missing from dependency lock file: {full_source}', shown_lock,
                ))
                continue
            if 'h1:' not in body or 'zh:' not in body:
                findings.append(Finding(
                    'error', 'TERRAFORM_LOCK_HASHES_INCOMPLETE',
                    f'provider lock needs both h1 and zh checksums: {full_source}', shown_lock,
                ))
    return findings


def scan_policy_dates(policy, today):
    findings = []
    for incident in active_incidents(policy):
        if today > date.fromisoformat(incident['review_after']):
            findings.append(incident_finding(
                incident, 'INCIDENT_REVIEW_OVERDUE',
                f'incident policy review was due on {incident["review_after"]}; review before unblocking',
            ))
    return findings


def iter_extra_files(paths):
    for item in paths:
        path = item.resolve()
        if path.is_file():
            yield path
        elif path.is_dir():
            yield from sorted(child for child in path.rglob('*') if child.is_file())
        else:
            raise FileNotFoundError(path)


def audit(root, policy_path, extra_paths=(), today=None, stdin_text=None):
    root = root.resolve()
    policy_path = policy_path.resolve()
    policy = load_policy(policy_path)
    incidents = active_incidents(policy)
    ioc_incidents = policy['incidents']
    files = [path for path in tracked_files(root) if path.is_file()]
    findings = scan_policy_dates(policy, today or date.today())
    for path in files:
        text = text_of(path)
        if text is None:
            continue
        shown = display_path(path, root)
        if path.resolve() != policy_path:
            findings.extend(scan_iocs(path, text, ioc_incidents, shown))
        if shown.startswith('.github/') and path.suffix in {'.yml', '.yaml'}:
            findings.extend(scan_actions(path, text, shown))
        if path.name == 'Dockerfile':
            findings.extend(scan_dockerfile(text, shown))
        findings.extend(scan_incident_dependencies(path, text, shown, incidents))
        findings.extend(scan_hashicorp_download_integrity(path, text, shown))
    findings.extend(scan_terraform(root, files))
    extra_files = list(iter_extra_files(extra_paths))
    for path in extra_files:
        text = text_of(path)
        if text is not None:
            # IoCs remain useful after an incident is resolved; only dependency
            # quarantine is lifted by changing the incident status.
            findings.extend(scan_iocs(path, text, ioc_incidents, str(path)))
    if stdin_text is not None:
        findings.extend(scan_iocs(
            Path('<stdin>'), stdin_text, ioc_incidents, '<stdin>',
        ))
        extra_files.append(Path('<stdin>'))
    return policy, files, extra_files, sorted(set(findings))


def annotation(finding):
    message = finding.message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
    location = f' file={finding.path}' if finding.path else ''
    if finding.line:
        location += f',line={finding.line}'
    return f'::{finding.severity}{location}::{finding.code}: {message}'


def print_text(policy, files, extra_files, findings):
    incidents = active_incidents(policy)
    print('Supply-chain audit')
    print('Active incidents:', ', '.join(item['id'] for item in incidents) or 'none')
    print(f'Scanned: {len(files)} repository files, {len(extra_files)} external files')
    for finding in findings:
        where = f'{finding.path}:{finding.line}' if finding.path and finding.line else finding.path
        context = f' ({finding.incident})' if finding.incident else ''
        print(f'[{finding.severity.upper()}] {finding.code}{context} {where}: {finding.message}'.rstrip())
        if os.environ.get('GITHUB_ACTIONS') == 'true':
            print(annotation(finding))
    errors = sum(item.severity == 'error' for item in findings)
    warnings = sum(item.severity == 'warning' for item in findings)
    print(f'Result: {errors} error(s), {warnings} warning(s)')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--policy', type=Path)
    parser.add_argument(
        '--scan-path', action='append', type=Path, default=[],
        help='additional log file or directory to scan for configured IoCs (repeatable)',
    )
    parser.add_argument(
        '--scan-stdin', action='store_true',
        help='scan standard input for configured IoCs (for example GitHub Actions logs)',
    )
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument('--fail-on-warning', action='store_true')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    policy_path = (args.policy or root / DEFAULT_POLICY).resolve()
    try:
        stdin_text = sys.stdin.read() if args.scan_stdin else None
        policy, files, extra_files, findings = audit(
            root, policy_path, args.scan_path, stdin_text=stdin_text,
        )
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f'supply-chain-audit: {error}', file=sys.stderr)
        return 2
    if args.format == 'json':
        print(json.dumps({
            'active_incidents': [item['id'] for item in active_incidents(policy)],
            'repository_files_scanned': len(files),
            'external_files_scanned': len(extra_files),
            'findings': [asdict(item) for item in findings],
        }, indent=2))
    else:
        print_text(policy, files, extra_files, findings)
    if any(item.severity == 'error' for item in findings):
        return 1
    if args.fail_on_warning and findings:
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

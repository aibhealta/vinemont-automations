#!/usr/bin/env python3
"""Invoke the fixed host cleanup capability and publish an Aerie result."""
import datetime
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    mode = os.environ.get('RD_OPTION_MODE', 'clean')
    result = {
        'schema': 'aerie.automation.result.v1', 'automation_id': 'docker-cleanup',
        'execution_id': os.environ.get('RD_JOB_EXECID', 'unknown'),
        'status': 'failure', 'summary': {'label': 'Cleanup', 'value': 'failed'}, 'blocks': [],
    }
    code = 1
    try:
        if mode not in ('preview', 'clean'):
            raise ValueError('mode must be preview or clean')
        proc = subprocess.run([
            '/usr/bin/ssh', '-T', '-i', '/home/rundeck/.ssh/docker_cleanup',
            '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
            '-o', 'ConnectTimeout=10',
            '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3',
            'root@10.0.0.1', mode,
        ], check=True, capture_output=True, text=True, timeout=3600)
        print(proc.stdout, flush=True)
        available = int(re.findall(r'MemAvailable:\s+(\d+) kB', proc.stdout)[-1]) / 1024**2
        result['status'] = 'success'
        result['summary']['value'] = 'preview' if mode == 'preview' else 'complete'
        result['blocks'] = [{'type': 'message', 'text': (
            f'{mode.capitalize()} complete. Available host RAM: {available:.1f} GiB. '
            'Persistent volumes and all containers preserved. '
            'No services restarted and no kernel caches forcibly dropped. '
            'Before/after Docker disk usage and action details are in the Rundeck log.'
        )}]
        code = 0
    except Exception as exc:
        detail = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            print(exc.stdout or '', flush=True)
            detail += ': ' + (exc.stderr or '')[-3000:]
        result['blocks'] = [{'type': 'message', 'text': detail + '\nCleanup may be partial; inspect the Rundeck log before retrying.'}]
        print(detail, file=sys.stderr)
    result['completed_at'] = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    directory = Path('/opt/automations/docker-cleanup/results')
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False) as handle:
        json.dump(result, handle)
        temp = handle.name
    os.replace(temp, directory / 'latest.json')
    return code


if __name__ == '__main__':
    sys.exit(main())

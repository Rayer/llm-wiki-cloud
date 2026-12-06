"""Production adapters. Tests replace subprocess executables, never these adapters."""
import copy
import hashlib
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import stat
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.error
import urllib.request
import tomllib

from support import (ROOT, Breakpoint, InputShapeError, digest, is_frontend_quota_rejection,
                     read, require, run, release_source_mode, safe_error_message,
                     structured_cause, write)
import gat4_ci_artifact
sys.path.insert(0, str(ROOT / 'deploy/components'))
import auth_config
import frontend_build_config
import pipeline_config as pipeline_config_contract

CLOUD_BUILD_LOCATION = 'global'
BUILD_POLL_INTERVAL_SECONDS = 5
BUILD_POLL_TIMEOUT_SECONDS = 600
BUILD_POLL_MAX_READS = 120
BUILD_READ_TIMEOUT_SECONDS = 30
FRONTEND_BUILD_STREAM_MAX_BYTES = 32 * 1024
FRONTEND_DEPLOYMENT_PAGE_SIZE = 100
FRONTEND_DEPLOYMENT_MAX_PAGES = 1000
BUILD_ID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)
BUILD_NAME_RE = re.compile(r'^projects/([^/]+)/locations/([^/]+)/builds/([^/]+)$')
GCP_PROJECT_NUMBER_RE = re.compile(r'^[1-9][0-9]{5,19}$')
BUILD_STATUSES = {'PENDING', 'QUEUED', 'WORKING', 'SUCCESS', 'FAILURE',
                  'INTERNAL_ERROR', 'TIMEOUT', 'CANCELLED', 'EXPIRED', 'STATUS_UNKNOWN'}
BUILD_TERMINAL_FAILURES = {'FAILURE', 'INTERNAL_ERROR', 'TIMEOUT', 'CANCELLED', 'EXPIRED'}


class _AuthConfigNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Providers:
    @staticmethod
    def query_isolation_capabilities():
        # LWC-500: no live create/delete, OAuth, pricing or durable budget
        # adapter is verified. The canonical Actions branch must stop UNKNOWN;
        # never substitute existing shared BFF deployment/rollback methods.
        return {}

    def __init__(self, plan, directory):
        self.plan, self.p, self.directory = plan, plan['normalized'], Path(directory)
        self.profiles = read(ROOT / 'deploy/engine/profiles.json')
        self._gcp_project_number = None
        self._frontend_prepare_commands = None

    def prepare_pipeline_config(self):
        target = {'development': 'dev', 'production': 'prod'}.get(self.p.get('environment'))
        require(target is not None, 'pipeline-config-environment-invalid')
        timeout = os.environ.get('LWC_PIPELINE_RUN_TIMEOUT_SECONDS', '').strip()
        require(re.fullmatch(r'[1-9][0-9]*', timeout) is not None,
                'verified-pipeline-run-timeout-required')
        with tempfile.TemporaryDirectory(prefix='lwc-pipeline-config-') as temp:
            run(['make', 'config-'+target, 'CAC_OUTPUT_DIR='+temp], cwd=ROOT,
                timeout=600, stage='pipeline-config-prepare')
            try:
                config = pipeline_config_contract.rendered_pipeline_config(
                    Path(temp) / target, target)
            except (OSError, TypeError, ValueError):
                raise Breakpoint('pipeline-config-render-invalid', 'failed', False,
                                 'inspect-pipeline-config-prepare') from None
        require(config['timeout_seconds'] == int(timeout), 'pipeline-config-timeout-mismatch')
        require(config['bucket'] == self.p['worker']['bucket'], 'pipeline-config-bucket-mismatch')
        return config

    def prepare_bff_config_version(self, candidate, save):
        inputs = self.p['bff'].get('runtime_inputs')
        require(isinstance(inputs, dict), 'bff-runtime-inputs-missing')
        resource = inputs.get('config_secret_resource')
        require(isinstance(resource, str) and re.fullmatch(
            r'projects/[A-Za-z0-9.-]+/secrets/[A-Za-z0-9_-]+', resource),
            'bff-config-secret-resource-invalid')
        project_id = self.p['gcp']['project_id']
        require(resource.split('/')[1] == project_id, 'bff-config-secret-project-mismatch')
        record = candidate.get('bff_config')
        if record is None:
            record = {'status': 'preparing'}
            candidate['bff_config'] = record
            save()
        version_resource = record.get('version_resource')
        if record.get('status') == 'published':
            require(isinstance(version_resource, str) and version_resource.startswith(resource + '/versions/') and
                    re.fullmatch(re.escape(resource) + r'/versions/[1-9][0-9]*', version_resource),
                    'bff-config-version-checkpoint-invalid')
            return version_resource.rsplit('/', 1)[1]
        if record.get('status') in ('publishing', 'unconfirmed'):
            raise Breakpoint('bff-config-publication-unconfirmed', 'unknown', True,
                             'inspect-retained-checkpoint', stage='bff-config-publish')
        require(record.get('status') == 'preparing' and version_resource is None,
                'bff-config-version-checkpoint-invalid')

        environment = self.p['environment']
        target = {'development': 'dev', 'production': 'prod'}.get(environment)
        require(target is not None, 'bff-config-environment-invalid')
        project_number = self.gcp_project_number()
        temp_root = Path(os.environ.get('RUNNER_TEMP') or tempfile.gettempdir()).resolve()
        require(temp_root != ROOT and ROOT not in temp_root.parents and
                temp_root != self.directory and self.directory not in temp_root.parents,
                'bff-config-temp-location-invalid')
        try:
            temp_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise Breakpoint('bff-config-temp-unavailable', 'failed', False,
                             'inspect-bff-config-prepare', stage='bff-config-prepare') from None
        with tempfile.TemporaryDirectory(prefix='lwc-bff-runtime-config-', dir=temp_root) as temporary:
            private = Path(temporary)
            os.chmod(private, 0o700)
            descriptor_dir = private / 'descriptor'
            runtime_dir = private / 'runtime'
            descriptor_dir.mkdir(mode=0o700)
            runtime_dir.mkdir(mode=0o700)
            env = dict(os.environ, LWC_REPOSITORY_ROOT=str(ROOT))
            command_base = ['go', 'run', './cmd/pipeline_config', 'prepare', '--target', 'bff',
                            '--environment', target]
            run(command_base + ['--descriptor', '--output', str(descriptor_dir)],
                cwd=ROOT / 'apps/bff', env=env, timeout=180, stage='bff-config-descriptor')
            try:
                descriptor = json.loads((descriptor_dir / 'bff-inputs.json').read_text())
            except (OSError, TypeError, ValueError):
                raise Breakpoint('bff-config-descriptor-unreadable', 'failed', False,
                                 'inspect-bff-config-prepare', stage='bff-config-descriptor') from None
            if descriptor != inputs:
                raise Breakpoint('bff-config-source-descriptor-mismatch', 'failed', False,
                                 'inspect-bff-config-prepare', stage='bff-config-descriptor')
            run(command_base + ['--output', str(runtime_dir)], cwd=ROOT / 'apps/bff',
                env=env, timeout=180, stage='bff-config-materialize')
            config_path = runtime_dir / 'bff.json'
            try:
                info = config_path.lstat()
                if not (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and
                        0 < info.st_size <= 64 * 1024):
                    raise Breakpoint('bff-config-file-invalid', 'failed', False,
                                     'inspect-bff-config-prepare', stage='bff-config-materialize')
            except OSError:
                raise Breakpoint('bff-config-file-unavailable', 'failed', False,
                                 'inspect-bff-config-prepare', stage='bff-config-materialize') from None
            try:
                generated_config = json.loads(config_path.read_text())
            except (OSError, TypeError, ValueError):
                generated_config = {}
            sensitive_values = tuple(
                generated_config.get(key) for key in
                ('jwt_secret', 'deepseek_api_key', 'typesafe_api_key')
                if isinstance(generated_config, dict) and
                isinstance(generated_config.get(key), str) and generated_config[key])
            record['status'] = 'publishing'
            save()
            secret_name = resource.split('/')[3]
            try:
                output = run(['gcloud', 'secrets', 'versions', 'add', secret_name,
                              '--project', self.p['gcp']['project_id'], '--data-file', str(config_path),
                              '--format=json', '--quiet'], timeout=120, mutation=True,
                             stage='bff-config-publish', sensitive_values=sensitive_values)
            except Breakpoint as exc:
                record['status'] = 'unconfirmed'
                save()
                raise Breakpoint('bff-config-publication-unconfirmed', 'unknown', True,
                                 'inspect-retained-checkpoint', stage='bff-config-publish',
                                 exit_code=exc.exit_code, timeout_class=exc.timeout_class,
                                 cause=exc.cause) from None
            try:
                result = json.loads(output)
                returned = result.get('name') if isinstance(result, dict) else None
                match = (re.fullmatch(
                    r'projects/([A-Za-z0-9.-]+)/secrets/([A-Za-z0-9_-]+)/versions/([1-9][0-9]*)', returned)
                    if isinstance(returned, str) else None)
                if (match is None or match.group(1) not in (project_id, project_number) or
                        match.group(2) != secret_name):
                    raise ValueError('numeric version resource missing')
            except (TypeError, ValueError):
                record['status'] = 'unconfirmed'
                save()
                raise Breakpoint('bff-config-publication-unconfirmed', 'unknown', True,
                                 'inspect-retained-checkpoint', stage='bff-config-publish', exit_code=0) from None
            record['status'] = 'published'
            record['version_resource'] = resource + '/versions/' + match.group(3)
            save()
            return match.group(3)

    def prepare_auth_config_version(self, candidate, save):
        inputs = self.p['auth'].get('runtime_inputs')
        require(isinstance(inputs, dict), 'auth-runtime-inputs-missing')
        resource = inputs.get('config_secret_resource')
        require(isinstance(resource, str) and re.fullmatch(
            r'projects/[A-Za-z0-9.-]+/secrets/[A-Za-z0-9_-]+', resource),
            'auth-config-secret-resource-invalid')
        project_id = self.p['gcp']['project_id']
        require(resource.split('/')[1] == project_id, 'auth-config-secret-project-mismatch')
        project_number = self.gcp_project_number()
        record = candidate.get('auth_config')
        if record is None:
            record = {
                'status': 'preparing', 'publication_status': 'not_started',
                'config_id': inputs['config_id'], 'secret_resource': resource,
                'project_id': project_id, 'project_number': project_number,
                'mount_path': auth_config.AUTH_CONFIG_PATH, 'materialization_schema': 1,
            }
            candidate['auth_config'] = record
            save()
        require(record.get('config_id') == inputs.get('config_id') and
                record.get('secret_resource') == resource and
                record.get('mount_path') == auth_config.AUTH_CONFIG_PATH and
                record.get('materialization_schema') == 1,
                'auth-config-checkpoint-identity-mismatch')
        version_resource = record.get('version_resource')
        if record.get('status') in ('publishing', 'unconfirmed'):
            raise Breakpoint('auth-config-publication-unconfirmed', 'unknown', True,
                             'inspect-retained-checkpoint', stage='auth-config-publish')
        if record.get('project_id') is None and record.get('project_number') is None:
            # Migrate a known pre-repair checkpoint without replaying publication.
            require(record.get('status') in ('preparing', 'published'),
                    'auth-config-checkpoint-identity-mismatch')
            record['project_id'] = project_id
            record['project_number'] = project_number
            save()
        require(record.get('project_id') == project_id and
                record.get('project_number') == project_number,
                'auth-config-checkpoint-project-mismatch')
        if record.get('status') == 'published':
            require(isinstance(version_resource, str) and
                    re.fullmatch(re.escape(resource) + r'/versions/[1-9][0-9]*', version_resource) and
                    record.get('publication_status') == 'known',
                    'auth-config-version-checkpoint-invalid')
            return version_resource.rsplit('/', 1)[1]
        require(record.get('status') == 'preparing' and version_resource is None and
                record.get('publication_status') == 'not_started',
                'auth-config-version-checkpoint-invalid')

        temp_root = Path(os.environ.get('RUNNER_TEMP') or tempfile.gettempdir()).resolve()
        require(temp_root != ROOT and ROOT not in temp_root.parents and
                temp_root != self.directory and self.directory not in temp_root.parents,
                'auth-config-temp-location-invalid')
        try:
            temp_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise Breakpoint('auth-config-temp-unavailable', 'failed', False,
                             'inspect-auth-config-prepare', stage='auth-config-materialize') from None
        with tempfile.TemporaryDirectory(prefix='lwc-auth-runtime-config-', dir=temp_root) as temporary:
            private = Path(temporary)
            os.chmod(private, 0o700)
            inputs_path = private / 'auth-inputs.json'
            config_path = private / 'auth.json'
            write(inputs_path, inputs)
            os.chmod(inputs_path, 0o600)
            env = dict(os.environ, LWC_REPOSITORY_ROOT=str(ROOT))
            try:
                run(['go', 'run', './cmd/pipeline_config', 'materialize-auth',
                     '--inputs', str(inputs_path), '--output', str(config_path)],
                    cwd=ROOT / 'apps/bff', env=env, timeout=180, stage='auth-config-materialize')
                info = config_path.lstat()
                require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and
                        0 < info.st_size <= 64 * 1024,
                        'auth-config-file-invalid')
            except (OSError, KeyError, TypeError, ValueError):
                raise Breakpoint('auth-config-file-unavailable', 'failed', False,
                                 'inspect-auth-config-prepare', stage='auth-config-materialize') from None

            record['status'] = 'publishing'
            record['publication_status'] = 'publishing'
            save()
            secret_name = resource.split('/')[3]
            try:
                output = run(['gcloud', 'secrets', 'versions', 'add', secret_name,
                              '--project', self.p['gcp']['project_id'], '--data-file', str(config_path),
                              '--format=json', '--quiet'], timeout=120, mutation=True,
                             stage='auth-config-publish')
            except Breakpoint as exc:
                record['status'] = 'unconfirmed'
                record['publication_status'] = 'unknown'
                save()
                raise Breakpoint('auth-config-publication-unconfirmed', 'unknown', True,
                                 'inspect-retained-checkpoint', stage='auth-config-publish',
                                 exit_code=exc.exit_code, timeout_class=exc.timeout_class) from None
            try:
                result = json.loads(output)
                returned = result.get('name') if isinstance(result, dict) else None
                match = (re.fullmatch(
                    r'projects/([A-Za-z0-9.-]+)/secrets/([A-Za-z0-9_-]+)/versions/([1-9][0-9]*)', returned)
                    if isinstance(returned, str) else None)
                if (match is None or match.group(1) not in (project_id, project_number) or
                        match.group(2) != resource.split('/')[3]):
                    raise ValueError('numeric version resource missing')
            except (TypeError, ValueError):
                record['status'] = 'unconfirmed'
                record['publication_status'] = 'unknown'
                save()
                raise Breakpoint('auth-config-publication-unconfirmed', 'unknown', True,
                                 'inspect-retained-checkpoint', stage='auth-config-publish', exit_code=0) from None
            record['status'] = 'published'
            record['publication_status'] = 'known'
            # Keep checkpoints canonical even when the producer returns the
            # selected project's legal numeric resource name.
            record['version_resource'] = resource + '/versions/' + match.group(3)
            save()
            return match.group(3)

    def _auth_config_project_number(self, record, inputs, *, allow_legacy=False):
        project_id = self.p['gcp']['project_id']
        resource = inputs.get('config_secret_resource')
        require(isinstance(resource, str) and re.fullmatch(
            r'projects/[A-Za-z0-9.-]+/secrets/[A-Za-z0-9_-]+', resource) and
            resource.split('/')[1] == project_id,
            'auth-config-secret-project-mismatch')
        project_number = self.gcp_project_number()
        stored_id = record.get('project_id')
        stored_number = record.get('project_number')
        if stored_id is None and stored_number is None and allow_legacy:
            version_resource = record.get('version_resource')
            require(isinstance(version_resource, str) and re.fullmatch(
                re.escape(resource) + r'/versions/[1-9][0-9]*', version_resource),
                'auth-config-checkpoint-project-mismatch')
            return project_number
        require(stored_id == project_id and stored_number == project_number,
                'auth-config-checkpoint-project-mismatch')
        return project_number

    def pipeline_config_object(self, pipeline_config):
        try:
            return pipeline_config_contract.pipeline_config_uri(pipeline_config['bucket'])
        except (KeyError, TypeError, ValueError):
            raise Breakpoint('pipeline-config-bucket-invalid') from None

    @staticmethod
    def _pipeline_config_object_missing(exc, command, uri):
        if not isinstance(exc, Breakpoint) or exc.reason != 'command-failed':
            return False
        cause = exc.cause
        stage = {'cat': 'pipeline-config-object-read',
                 'rm': 'pipeline-config-object-delete'}.get(command)
        if (not isinstance(cause, dict) or stage is None or
                cause.get('stage') != stage or
                cause.get('code') != 'child-command-failed' or
                cause.get('message_truncated') is not False):
            return False
        message = cause.get('message')
        if not isinstance(message, str):
            return False
        lines = [line.strip() for line in message.splitlines() if line.strip()]
        prefix = f'ERROR: (gcloud.storage.{command}) '
        return lines in ([prefix + 'One or more URLs matched no objects.'],
                         [prefix + 'The following URLs matched no objects or files:', uri])

    def read_pipeline_config_object(self, pipeline_config, *, allow_absent=False):
        uri = self.pipeline_config_object(pipeline_config)
        try:
            raw = run(['gcloud', 'storage', 'cat', uri], timeout=60,
                      stage='pipeline-config-object-read', preserve_stdout_bytes=True)
        except Breakpoint as exc:
            if (allow_absent and exc.reason == 'command-failed' and
                    self._pipeline_config_object_missing(exc, 'cat', uri)):
                return None
            raise
        if isinstance(raw, bytes):
            try:
                raw = raw.decode('utf-8')
            except UnicodeDecodeError:
                raise Breakpoint('pipeline-config-object-invalid') from None
        if not raw or len(raw.encode('utf-8')) > pipeline_config_contract.MAX_CONFIG_BYTES:
            raise Breakpoint('pipeline-config-object-invalid', 'failed', False,
                             'inspect-pipeline-config-object')
        return raw

    def delete_pipeline_config_object(self, pipeline_config):
        uri = self.pipeline_config_object(pipeline_config)
        try:
            run(['gcloud', 'storage', 'rm', '--quiet', uri], timeout=60,
                mutation=True, stage='pipeline-config-object-delete')
        except Breakpoint as exc:
            if not (exc.reason == 'command-failed' and
                    self._pipeline_config_object_missing(exc, 'rm', uri)):
                raise
        require(self.read_pipeline_config_object(pipeline_config, allow_absent=True) is None,
                'pipeline-config-rollback-readback-mismatch')

    def upload_pipeline_config(self, pipeline_config):
        try:
            config = pipeline_config_contract.parse_synto_toml(pipeline_config['toml'])
            expected_timeout = pipeline_config.get(
                'timeout_seconds', config['pipeline']['run_timeout_seconds'])
            if config['pipeline']['run_timeout_seconds'] != expected_timeout:
                raise ValueError
        except (KeyError, TypeError, ValueError, tomllib.TOMLDecodeError):
            raise Breakpoint('pipeline-config-render-invalid') from None
        with tempfile.TemporaryDirectory(prefix='lwc-pipeline-config-') as temp:
            source = Path(temp) / 'synto.toml'
            source.write_text(pipeline_config['toml'], encoding='utf-8')
            run(['gcloud', 'storage', 'cp', '--quiet', source,
                 self.pipeline_config_object(pipeline_config)], timeout=120,
                mutation=True, stage='unknown')

    def gcp_project_number(self):
        """Resolve the authoritative number for this configured project ID."""
        if self._gcp_project_number is not None:
            return self._gcp_project_number
        project_id = self.p['gcp']['project_id']
        try:
            output = run(['gcloud', 'projects', 'describe', project_id,
                          '--format=json', '--quiet'], timeout=30,
                         stage='build-project-identity')
            identity = json.loads(output)
        except Breakpoint as exc:
            reason = 'permission-denied' if exc.reason == 'permission-denied' else 'gcp-project-identity-unavailable'
            action = 'restore-existing-principal-permission' if reason == 'permission-denied' else 'verify-project-identity'
            raise Breakpoint(reason, exc.status, False, action, stage='build-project-identity',
                             exit_code=exc.exit_code, timeout_class=exc.timeout_class) from None
        except (TypeError, ValueError):
            raise Breakpoint('gcp-project-identity-unreadable', 'failed', False,
                             'verify-project-identity', stage='build-project-identity') from None
        project_number = identity.get('projectNumber') if isinstance(identity, dict) else None
        if isinstance(project_number, int):
            project_number = str(project_number)
        if (not isinstance(identity, dict) or identity.get('projectId') != project_id or
                not isinstance(project_number, str) or
                not GCP_PROJECT_NUMBER_RE.fullmatch(project_number)):
            raise Breakpoint('gcp-project-identity-mismatch', 'failed', False,
                             'verify-project-identity', stage='build-project-identity', exit_code=0)
        self._gcp_project_number = project_number
        return project_number

    def cloud(self, c, *args, mutation=False, stage=None):
        key = {'exportjob': 'export_job', 'documentimport': 'document_import_job'}.get(c, c)
        cfg = self.p[key]
        region = cfg.get('location', self.p['gcp']['region'])
        return run(['gcloud', 'run', *args, '--project', self.p['gcp']['project_id'],
                    '--region', region, '--format=json', '--quiet'], mutation=mutation, stage=stage)

    def resource(self, c):
        cfg = {'exportjob': 'export_job', 'documentimport': 'document_import_job'}.get(c, c)
        cfg = self.p[cfg]
        kind = 'services' if c in ('auth', 'bff') else 'jobs'
        return kind, cfg['service_name' if kind == 'services' else 'job_name']

    def describe(self, c):
        kind, name = self.resource(c)
        return json.loads(self.cloud(c, kind, 'describe', name))

    def revision(self, c, revision):
        require(re.fullmatch(r'[a-z][a-z0-9-]+', revision), 'invalid-revision')
        return json.loads(self.cloud(c, 'revisions', 'describe', revision))

    def api(self, endpoint, body=None, output=False, stage=None):
        token = os.environ.get('VERCEL_TOKEN')
        team = os.environ.get('VERCEL_TEAM_ID', '')
        require(token and re.fullmatch(r'team_[A-Za-z0-9]+', team), 'missing-vercel-authority')
        # Credentials travel on stdin, not command output or an argument list.
        require('\n' not in token and '"' not in token, 'invalid-token')
        args = ['curl', '--disable', '--fail', '--silent', '--show-error', '--max-time', '30',
                '--config', '-', 'https://api.vercel.com' + endpoint +
                ('&' if '?' in endpoint else '?') + 'teamId=' + team]
        if body is not None:
            args += ['--request', 'POST', '--header', 'Content-Type: application/json', '--data', json.dumps(body)]
        if output:
            args += ['--max-filesize', '8192']
        try:
            raw = run(args, input='header = "Authorization: Bearer '+token+'"\n',
                      mutation=body is not None, stage=stage,
                      preserve_stdout_bytes=output)
        except Breakpoint as exc:
            if stage == 'frontend-project-readback' and self._frontend_prepare_commands is not None:
                self._frontend_prepare_commands[stage] = {
                    'status': 'timeout' if exc.reason == 'provider-timeout' else 'typed-fail',
                    'exit_code': exc.exit_code, 'timeout_class': exc.timeout_class}
            raise
        else:
            if stage == 'frontend-project-readback' and self._frontend_prepare_commands is not None:
                self._frontend_prepare_commands[stage] = {
                    'status': 'exit0', 'exit_code': 0, 'timeout_class': None}
        return json.loads(frontend_build_config.document(raw) if output else raw)

    @staticmethod
    def _root_label(value, expected):
        if value == '':
            return 'empty'
        if value == expected:
            return 'matches-config'
        return 'other'

    @staticmethod
    def _frontend_config_matches(document, expected):
        return (isinstance(document, dict) and set(document) == set(expected) and
                type(document.get('schema_version')) is int and
                document.get('schema_version') == expected.get('schema_version') and
                isinstance(document.get('config_url'), str) and
                document.get('config_url') == expected.get('config_url'))

    @staticmethod
    def _frontend_build_config(output):
        """Read only the exact Static file or pinned Vercel Prerender representation."""
        static_path = output / 'static/build-config.json'
        functions = output / 'functions'
        func_path = functions / 'build-config.json.func'
        descriptor_path = functions / 'build-config.json.prerender-config.json'
        fallback_path = functions / 'build-config.json.prerender-fallback.body'

        def kind(path):
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                return None
            if stat.S_ISREG(mode):
                return 'file'
            if stat.S_ISDIR(mode):
                return 'directory'
            if stat.S_ISLNK(mode):
                return 'symlink'
            return 'other'

        try:
            if not stat.S_ISDIR(output.lstat().st_mode):
                return None
        except FileNotFoundError:
            raise
        output_root = output.resolve(strict=True)

        def contained(path):
            try:
                path.resolve(strict=True).relative_to(output_root)
            except (FileNotFoundError, ValueError):
                return False
            return True

        static_kind = kind(static_path)
        prerender_paths = (func_path, descriptor_path, fallback_path)
        prerender_present = any(kind(path) is not None for path in prerender_paths)
        if static_kind is not None and prerender_present:
            return None
        if static_kind is not None:
            if static_kind != 'file' or not contained(static_path):
                return None
            return read(static_path)
        if not prerender_present:
            raise FileNotFoundError(static_path)

        func_kind = kind(func_path)
        if (func_kind not in ('directory', 'symlink') or kind(descriptor_path) != 'file' or
                kind(fallback_path) != 'file' or
                not all(contained(path) for path in (func_path, descriptor_path, fallback_path))):
            return None
        try:
            functions_root = functions.resolve(strict=True)
            function_root = func_path.resolve(strict=True)
            function_root.relative_to(functions_root)
        except (FileNotFoundError, ValueError):
            return None
        if not function_root.is_dir():
            return None
        function_config_path = func_path / '.vc-config.json'
        if kind(function_config_path) != 'file' or not contained(function_config_path):
            return None

        descriptor = read(descriptor_path)
        function_config = read(function_config_path)
        if not isinstance(descriptor, dict) or descriptor.get('type') != 'Prerender':
            return None
        fallback = descriptor.get('fallback')
        headers = descriptor.get('initialHeaders')
        if (not isinstance(fallback, dict) or fallback.get('type') != 'FileFsRef' or
                fallback.get('fsPath') != 'build-config.json.prerender-fallback.body' or
                fallback.get('contentType') != 'application/json' or
                not isinstance(headers, dict) or headers.get('content-type') != 'application/json' or
                not isinstance(function_config, dict)):
            return None

        handler = function_config.get('handler')
        if (not isinstance(handler, str) or not handler or '\\' in handler or '\x00' in handler or
                handler.startswith('/') or re.match(r'^[A-Za-z]:', handler) or
                any(part in ('', '.', '..') for part in handler.split('/'))):
            return None
        handler_path = func_path.joinpath(*PurePosixPath(handler).parts)
        try:
            handler_path.resolve(strict=True).relative_to(func_path.resolve(strict=True))
        except (FileNotFoundError, ValueError):
            return None
        if kind(handler_path) != 'file':
            return None
        return read(fallback_path)

    def project(self, stage=None, frontend_diagnostic=None):
        identity = os.environ.get('VERCEL_PROJECT_ID', '')
        require(re.fullmatch(r'prj_[A-Za-z0-9]+', identity), 'invalid-vercel-project')
        diagnostic_stage = stage if stage in {
            'frontend-project-readback', 'frontend-npm-ci',
            'frontend-vercel-pull', 'frontend-vercel-build',
        } else 'unknown'
        try:
            raw = self.api('/v9/projects/'+identity, stage=stage)
            if not isinstance(raw, dict):
                raise InputShapeError('project response must be a JSON object')
            cfg = self.p['frontend']
            link = raw.get('link', {})
            team = raw.get('team', {})
            if not isinstance(link, dict) or not isinstance(team, dict):
                raise InputShapeError('project response link and team fields must be objects')
            if frontend_diagnostic is not None:
                frontend_diagnostic['linked_root'] = (
                    self._root_label(raw['rootDirectory'], cfg['root_directory'])
                    if 'rootDirectory' in raw else 'missing')
            repository = link.get('repo')
            if repository is not None and not isinstance(repository, str):
                raise InputShapeError('project response repository field must be a string')
            if repository and '/' not in repository:
                organization = link.get('org', '')
                if not isinstance(organization, str):
                    raise InputShapeError('project response organization field must be a string')
                repository = organization+'/'+repository
            require(raw['id'] == identity and raw['name'] == cfg['project_name'] and
                    raw.get('accountId', team.get('id')) == os.environ['VERCEL_TEAM_ID'] and
                    raw.get('rootDirectory') == cfg['root_directory'] and repository == cfg['repository'], 'vercel-project-config-incompatible')
        except Breakpoint:
            raise
        except (InputShapeError, AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            raise Breakpoint('invalid-or-unreadable-input', stage=diagnostic_stage,
                             cause=structured_cause(exc, diagnostic_stage)) from None

    def _run_frontend_command(self, stage, args, **kwargs):
        try:
            output = run(args, stage=stage, **kwargs)
        except Breakpoint as exc:
            if self._frontend_prepare_commands is not None:
                self._frontend_prepare_commands[stage] = {
                    'status': 'timeout' if exc.reason == 'provider-timeout' else 'typed-fail',
                    'exit_code': exc.exit_code, 'timeout_class': exc.timeout_class}
            raise
        except Exception:
            if self._frontend_prepare_commands is not None:
                self._frontend_prepare_commands[stage] = {
                    'status': 'typed-fail', 'exit_code': None, 'timeout_class': None}
            raise
        if self._frontend_prepare_commands is not None:
            self._frontend_prepare_commands[stage] = {
                'status': 'exit0', 'exit_code': 0, 'timeout_class': None}
        return output

    def _frontend_prepare_evidence(self, cfg, child_env, readback, commands, build_output=None):
        metadata_read_failed = False
        settings_root = None
        project_root = ROOT / cfg['root_directory']
        try:
            link = read(project_root / '.vercel/project.json')
        except FileNotFoundError:
            settings_root = 'missing'
        except Exception:
            settings_root = 'other'
            metadata_read_failed = True
        else:
            settings = link.get('settings') if isinstance(link, dict) else None
            if not isinstance(link, dict) or not isinstance(settings, dict):
                settings_root = 'other'
            elif 'rootDirectory' not in settings:
                settings_root = 'missing'
            else:
                settings_root = self._root_label(settings['rootDirectory'], cfg['root_directory'])

        expected = {'schema_version': cfg['config_schema_version'], 'config_url': cfg['config_url']}

        def candidate(output):
            nonlocal metadata_read_failed
            try:
                exists = output.exists()
                is_dir = output.is_dir() if exists else False
            except Exception:
                metadata_read_failed = True
                return {'exists': False, 'static_config_valid': False, 'target_equal': False}
            if not exists:
                return {'exists': False, 'static_config_valid': False, 'target_equal': False}
            if not is_dir:
                return {'exists': True, 'static_config_valid': False, 'target_equal': False}
            try:
                document = self._frontend_build_config(output)
            except FileNotFoundError:
                return {'exists': True, 'static_config_valid': False, 'target_equal': False}
            except Exception:
                metadata_read_failed = True
                return {'exists': True, 'static_config_valid': False, 'target_equal': False}
            valid = self._frontend_config_matches(document, expected)
            return {'exists': True, 'static_config_valid': valid,
                    'target_equal': bool(valid and document == expected)}

        try:
            outputs = {
                'repo_root': candidate(ROOT / '.vercel/output'),
                'configured_root': candidate(ROOT / cfg['root_directory'] / '.vercel/output'),
            }
        except Exception:
            metadata_read_failed = True
            outputs = {
                name: {'exists': False, 'static_config_valid': False, 'target_equal': False}
                for name in ('repo_root', 'configured_root')
            }
        context_keys = ('VERCEL_ORG_ID', 'VERCEL_PROJECT_ID', 'VERCEL_TEAM_ID',
                        'NOW_ORG_ID', 'NOW_PROJECT_ID')
        context_presence = {
            key: (bool(child_env.get(key)) if child_env is not None else None)
            for key in context_keys
        }
        evidence = {
            'linked_root': readback.get('linked_root'),
            'settings_root': settings_root,
            'context_presence': context_presence,
            'commands': dict(commands),
            'outputs': outputs,
            'metadata_read_failed': metadata_read_failed,
        }
        if build_output is not None:
            token = child_env.get('VERCEL_TOKEN') if child_env is not None else None
            sensitive_values = (token,) if isinstance(token, str) and token else ()
            evidence['build_output'] = {}
            for stream in ('stdout', 'stderr'):
                text, truncated = safe_error_message(
                    build_output.get(stream, ''), sensitive_values=sensitive_values,
                    max_bytes=FRONTEND_BUILD_STREAM_MAX_BYTES)
                evidence['build_output'][stream] = {
                    'text': text or '', 'truncated': truncated,
                }
        return evidence

    def deployment(self, identity):
        require(re.fullmatch(r'(dpl_[A-Za-z0-9]+|[A-Za-z0-9.-]+\.vercel\.app)', identity), 'invalid-deployment')
        result = self.api('/v13/deployments/' + identity)
        require(result['projectId'] == os.environ['VERCEL_PROJECT_ID'], 'wrong-vercel-project')
        require(result.get('teamId', result.get('ownerId')) == os.environ['VERCEL_TEAM_ID'], 'wrong-vercel-team')
        return result

    def alias(self, alias):
        require(re.fullmatch(r'[a-zA-Z0-9.-]+', alias), 'invalid-alias')
        result = self.api('/v4/aliases/' + alias)
        require(result['projectId'] == os.environ['VERCEL_PROJECT_ID'], 'wrong-alias-project')
        return result.get('deploymentId', result.get('deployment_id'))

    def valid_image(self, c, image):
        prefix = self.p['gcp']['artifact_registry'] + '/' + self.profiles[c]['image']
        prefixes = [prefix]
        if c == 'auth' and release_source_mode(self.plan) == 'independent':
            prefixes = [gat4_ci_artifact.IMAGE_PREFIX, gat4_ci_artifact.RETAINED_IMAGE_PREFIX]
        require(any(re.fullmatch(re.escape(candidate) + r'@sha256:[0-9a-f]{64}', image)
                    for candidate in prefixes), 'artifact-config-incompatible')
        actual = run(['gcloud', 'artifacts', 'docker', 'images', 'describe', image,
                      '--project', self.p['gcp']['project_id'], '--format=value(image_summary.digest)', '--quiet'],
                     stage='digest-validate')
        if actual != image.split('@')[1]:
            raise Breakpoint('artifact-unusable', stage='digest-validate', exit_code=0)

    def _build_record(self, c, raw=None, *, status='SUBMITTED', poll_outcome='accepted',
                      expected_id=None, require_name=True):
        project = self.p['gcp']['project_id']
        record = {'project_id': project, 'location': CLOUD_BUILD_LOCATION,
                  'build_id': None, 'identity_verified': False, 'status': status,
                  'last_observed_status': None, 'poll_outcome': poll_outcome}
        if not isinstance(raw, dict):
            return record, 'build-identity-invalid'

        build_id = raw.get('id')
        safe_id = build_id.lower() if isinstance(build_id, str) and BUILD_ID_RE.fullmatch(build_id) else None
        record['build_id'] = safe_id
        response_project = raw.get('projectId')
        if isinstance(response_project, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,99}', response_project):
            if response_project != project:
                record['reported_project_id'] = response_project

        resource_name = raw.get('name')
        name_parts = BUILD_NAME_RE.fullmatch(resource_name) if isinstance(resource_name, str) else None
        name_project, name_location, name_id = name_parts.groups() if name_parts else (None, None, None)
        name_project_matches = False
        if name_project == project:
            name_project_matches = True
        elif name_project and GCP_PROJECT_NUMBER_RE.fullmatch(name_project):
            name_project_matches = name_project == self.gcp_project_number()
        if (name_project and not name_project_matches and
                re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,99}', name_project)):
            record['reported_project_id'] = name_project
        location = raw.get('location')
        observed_location = location if isinstance(location, str) else name_location
        if observed_location and re.fullmatch(r'[a-z][a-z0-9-]{0,62}', observed_location) and observed_location != CLOUD_BUILD_LOCATION:
            record['reported_location'] = observed_location
        if safe_id is None and name_id and BUILD_ID_RE.fullmatch(name_id):
            record['build_id'] = name_id.lower()

        observed_status = raw.get('status')
        if isinstance(observed_status, str) and observed_status in BUILD_STATUSES:
            record['last_observed_status'] = observed_status

        valid = (safe_id is not None and response_project == project and
                 (not require_name or name_parts is not None) and
                 (name_parts is None or (name_project_matches and name_location == CLOUD_BUILD_LOCATION and
                                         BUILD_ID_RE.fullmatch(name_id) and name_id.lower() == safe_id)) and
                 (location is None or location == CLOUD_BUILD_LOCATION) and
                 (expected_id is None or safe_id == expected_id))
        if valid:
            record['identity_verified'] = True
            return record, None
        if safe_id is None and record['build_id'] is None:
            reason = 'build-identity-invalid'
            record['status'] = 'IDENTITY_INVALID'
            record['poll_outcome'] = 'identity_invalid'
        else:
            reason = 'build-identity-mismatch'
            record['status'] = 'IDENTITY_MISMATCH'
            record['poll_outcome'] = 'identity_mismatch'
        return record, reason

    def _auth_source_context(self):
        source = self.plan.get('auth_source')
        require(isinstance(source, dict) and
                set(source) == {'repository_id', 'revision', 'tree_sha256',
                                'artifact_id', 'run_id', 'run_attempt'},
                'independent-auth-source-required')
        root = os.environ.get('AUTH_SOURCE_ROOT', '').strip()
        require(root != '', 'independent-auth-source-checkout-required')
        source_root = Path(root).resolve()
        require(source_root.is_dir(), 'independent-auth-source-checkout-invalid')
        tree_digest = run(['python3', ROOT / 'scripts/gat4-local/artifact.py',
                           'tree-digest', '--root', str(source_root)], timeout=120).strip()
        require(tree_digest == source['tree_sha256'], 'independent-auth-source-tree-mismatch')
        try:
            module = (source_root / 'go.mod').read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeError):
            raise Breakpoint('independent-auth-source-module-invalid') from None
        require('module github.com/rayer/gateauth' in module and
                (source_root / 'Dockerfile').is_file() and
                (source_root / 'cloudbuild.json').is_file() and
                (source_root / 'VERSION').is_file(),
                'independent-auth-source-module-invalid')
        return source, source_root

    def prepare_independent_auth(self):
        source = self.plan.get('auth_source')
        require(isinstance(source, dict) and
                set(source) == {'repository_id', 'revision', 'tree_sha256',
                                'artifact_id', 'run_id', 'run_attempt'},
                'independent-auth-source-required')
        try:
            repository_id = int(source['repository_id'].removeprefix('github:'))
            manifest = gat4_ci_artifact.load_package(
                os.environ.get('GATEAUTH_CI_PACKAGE_PATH', ''),
                os.environ.get('GATEAUTH_CI_ENVELOPE_PATH', ''),
                {
                    'repository_id': repository_id,
                    'revision': source['revision'],
                    'tree_sha256': source['tree_sha256'],
                    'artifact_id': str(source['artifact_id']),
                    'run_id': source['run_id'],
                    'run_attempt': source['run_attempt'],
                },
                self.p['gcp']['project_id'],
                gat4_ci_artifact.IMAGE_PREFIX,
            )
        except (gat4_ci_artifact.ArtifactError, AttributeError, OSError, TypeError, ValueError):
            raise Breakpoint('independent-auth-artifact-incompatible', stage='auth-artifact-verify') from None

        supported_schemas = manifest['contracts']['auth_config_schema_versions']
        selected_schema = self.p['auth']['runtime_inputs']['schema_version']
        require(type(selected_schema) is int and selected_schema in supported_schemas,
                'independent-auth-artifact-config-schema-unsupported')

        build = manifest['build']
        require(build['project_id'] == self.p['gcp']['project_id'] and
                build['location'] == CLOUD_BUILD_LOCATION and
                build['project_number'] == self.gcp_project_number(),
                'independent-auth-build-project-mismatch')
        build_id = build['build_id']
        try:
            raw = json.loads(run([
                'gcloud', 'builds', 'describe', build_id,
                '--project', build['project_id'], '--region', build['location'],
                '--format=json', '--quiet',
            ], timeout=BUILD_READ_TIMEOUT_SECONDS, stage='auth-build-readback'))
        except (Breakpoint, TypeError, ValueError) as exc:
            if isinstance(exc, Breakpoint):
                raise
            raise Breakpoint('independent-auth-build-readback-invalid', stage='auth-build-readback') from None

        record, reason = self._build_record('auth', raw, status='SUCCESS',
                                             poll_outcome='succeeded', expected_id=build_id)
        require(reason is None and raw.get('status') == 'SUCCESS',
                'independent-auth-build-identity-mismatch')
        try:
            gat4_ci_artifact.validate_cloud_build(raw, manifest)
        except gat4_ci_artifact.ArtifactError:
            raise Breakpoint('independent-auth-build-input-mismatch', stage='auth-build-readback') from None
        record.update(status='SUCCESS', last_observed_status='SUCCESS', poll_outcome='succeeded')
        return {'image': manifest['artifact']['image']}, record, supported_schemas

    def _build_source_environment(self, c):
        if c != 'auth':
            return self.plan['source'], self.plan['branch'], {}
        mode = release_source_mode(self.plan)
        if mode == 'legacy_monorepo':
            return self.plan['source'], self.plan['branch'], {}
        require(mode == 'independent', 'release-source-mode-required')
        source, root = self._auth_source_context()
        return source['revision'], '', {
            'AUTH_SOURCE_ROOT': str(root),
            'AUTH_SOURCE_REVISION': source['revision'],
            'AUTH_SOURCE_TREE_SHA256': source['tree_sha256'],
            'LWC_SOURCE_SHA': self.plan['source'],
        }

    def submit_build(self, c):
        source_sha, source_ref, source_env = self._build_source_environment(c)
        # Resolve project ID -> number before creating a build. Cloud Build's
        # resource name may use either identifier; the numeric alias is accepted
        # only after this explicit, read-only identity check.
        self.gcp_project_number()
        env = dict(os.environ, PLAN_PATH=str(self.directory / 'plan.json'), ROOT=str(ROOT),
                   SOURCE_SHA=source_sha, SOURCE_REF=source_ref, **source_env,
                   GAT4_RELEASE_SOURCE_MODE=release_source_mode(self.plan) or '',
                   GITHUB_RUN_ID=os.environ.get('GITHUB_RUN_ID', '1'),
                   GITHUB_RUN_ATTEMPT=os.environ.get('GITHUB_RUN_ATTEMPT', '1'))
        stage = 'document-import-build' if c == 'documentimport' else 'auth-build'
        output = run(['bash', ROOT / 'deploy/components' / (c + '.sh'), 'submit'], env=env,
                     timeout=630, mutation=True, unknown_on_error=True, stage=stage)
        try:
            raw = json.loads(output)
        except (TypeError, ValueError):
            record, _ = self._build_record(c)
            record.update(status='SUBMIT_UNKNOWN', poll_outcome='submit_unknown')
            raise Breakpoint('build-response-invalid', 'unknown', False, 'reconcile-before-replay',
                             stage='build-submit', build=record) from None
        record, reason = self._build_record(c, raw, status='SUBMITTED', poll_outcome='accepted')
        if reason:
            raise Breakpoint(reason, 'unknown', False, 'reconcile-before-replay',
                             stage='build-submit', build=record)
        return record

    def poll_build(self, c, build):
        require(build.get('identity_verified') is True and
                isinstance(build.get('build_id'), str) and BUILD_ID_RE.fullmatch(build['build_id']) and
                build.get('project_id') == self.p['gcp']['project_id'] and
                build.get('location') == CLOUD_BUILD_LOCATION, 'build-identity-unverified')
        try:
            self.gcp_project_number()
        except Breakpoint as exc:
            build.update(status='STATUS_UNKNOWN', poll_outcome='project_identity_unavailable')
            action = ('restore-existing-principal-permission' if exc.reason == 'permission-denied'
                      else 'reconcile-before-replay')
            raise Breakpoint(exc.reason, 'unknown', False, action,
                             stage='build-project-identity', exit_code=exc.exit_code,
                             timeout_class=exc.timeout_class, build=build) from None
        deadline = time.monotonic() + BUILD_POLL_TIMEOUT_SECONDS
        for _ in range(BUILD_POLL_MAX_READS):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                output = run(['gcloud', 'builds', 'describe', build['build_id'],
                              '--project', build['project_id'], '--region', build['location'],
                              '--format=json', '--quiet'], timeout=min(BUILD_READ_TIMEOUT_SECONDS, remaining),
                             stage='build-status', unknown_on_error=True)
            except Breakpoint as exc:
                build.update(status='STATUS_UNKNOWN', poll_outcome='status_unavailable')
                raise Breakpoint(exc.reason, 'unknown', False, 'reconcile-before-replay',
                                 stage='build-status', exit_code=exc.exit_code,
                                 timeout_class=exc.timeout_class, build=build) from None
            try:
                raw = json.loads(output)
            except (TypeError, ValueError):
                build.update(status='STATUS_UNKNOWN', poll_outcome='malformed_status')
                raise Breakpoint('build-status-unreadable', 'unknown', False,
                                 'reconcile-before-replay', stage='build-status', build=build) from None
            observed, reason = self._build_record(c, raw, expected_id=build['build_id'], require_name=True)
            if reason:
                for key in ('reported_project_id', 'reported_location'):
                    if key in observed:
                        build[key] = observed[key]
                build.update(identity_verified=False, status='STATUS_UNKNOWN', poll_outcome='identity_mismatch')
                raise Breakpoint(reason, 'unknown', False, 'reconcile-before-replay',
                                 stage='build-status', build=build)
            status = raw.get('status')
            if status not in BUILD_STATUSES:
                status = 'STATUS_UNKNOWN'
            build['status'] = status
            build['last_observed_status'] = status
            if status == 'SUCCESS':
                build['poll_outcome'] = 'succeeded'
                return status
            if status in BUILD_TERMINAL_FAILURES:
                build['poll_outcome'] = 'terminal_failure'
                raise Breakpoint('build-failed', 'failed', False, 'inspect-build-logs-by-id',
                                 stage='build-status', build=build)
            if status == 'STATUS_UNKNOWN':
                build['poll_outcome'] = 'status_unknown'
                raise Breakpoint('build-status-unknown', 'unknown', False,
                                 'reconcile-before-replay', stage='build-status', build=build)
            build['poll_outcome'] = 'pending'
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(BUILD_POLL_INTERVAL_SECONDS, remaining))
        build.update(status='STATUS_UNKNOWN', poll_outcome='deadline')
        raise Breakpoint('build-poll-deadline', 'unknown', False, 'reconcile-before-replay',
                         stage='build-status', timeout_class='build-poll-deadline', build=build)

    def resolve_build_image(self, c):
        source_sha, source_ref, source_env = self._build_source_environment(c)
        env = dict(os.environ, PLAN_PATH=str(self.directory / 'plan.json'), ROOT=str(ROOT),
                   SOURCE_SHA=source_sha, SOURCE_REF=source_ref, **source_env,
                   GAT4_RELEASE_SOURCE_MODE=release_source_mode(self.plan) or '',
                   GITHUB_RUN_ID=os.environ.get('GITHUB_RUN_ID', '1'),
                   GITHUB_RUN_ATTEMPT=os.environ.get('GITHUB_RUN_ATTEMPT', '1'))
        stage = 'document-import-build' if c == 'documentimport' else 'auth-build'
        image = run(['bash', ROOT / 'deploy/components' / (c + '.sh'), 'resolve'], env=env,
                    timeout=60, stage=stage)
        self.valid_image(c, image)
        return {'image': image}

    def prepare(self, c):
        if c in ('worker', 'exportjob'):
            env = dict(os.environ, PLAN_PATH=str(self.directory / 'plan.json'), ROOT=str(ROOT),
                       SOURCE_SHA=self.plan['source'], SOURCE_REF=self.plan['branch'],
                       GITHUB_RUN_ID=os.environ.get('GITHUB_RUN_ID', '1'),
                       GITHUB_RUN_ATTEMPT=os.environ.get('GITHUB_RUN_ATTEMPT', '1'))
            image = run(['bash', ROOT / 'deploy/components' / (c + '.sh'), 'build'], env=env,
                        timeout=1800).splitlines()[-1]
            self.valid_image(c, image)
            artifact = {'image': image}
            if c == 'worker':
                artifact['pipeline_config'] = self.prepare_pipeline_config()
            return artifact
        require(c == 'frontend', 'container-prepare-requires-build-checkpoint')
        cfg = self.p.get('frontend')
        diagnostic_enabled = self.p.get('environment') == 'development'
        commands = {stage: {'status': 'not-run', 'exit_code': None, 'timeout_class': None}
                    for stage in ('frontend-project-readback', 'frontend-npm-ci',
                                  'frontend-i18n-prepare', 'frontend-vercel-pull', 'frontend-vercel-build')}
        readback = {'linked_root': 'missing'}
        build_output = None
        if diagnostic_enabled:
            self._frontend_prepare_commands = commands

        def command(stage, args, **kwargs):
            if diagnostic_enabled:
                return self._run_frontend_command(stage, args, **kwargs)
            return run(args, stage=stage, **kwargs)

        try:
            self.project(stage='frontend-project-readback',
                         frontend_diagnostic=readback if diagnostic_enabled else None)
            project_root = ROOT / cfg['root_directory']
            cli_release_metadata_url = ''
            if self.p.get('environment') == 'development':
                config_base, separator, suffix = cfg['config_url'].partition('/frontend-config.json')
                if separator and not suffix:
                    cli_release_metadata_url = config_base + '/cli/stable/latest.json'
            env = dict(os.environ, NEXT_PUBLIC_CONFIG_URL=cfg['config_url'],
                       NEXT_PUBLIC_CLI_RELEASE_METADATA_URL=cli_release_metadata_url,
                       VERCEL_ORG_ID=os.environ['VERCEL_TEAM_ID'],
                       VERCEL_PROJECT_ID=os.environ['VERCEL_PROJECT_ID'])
            env.pop('NOW_ORG_ID', None)
            env.pop('NOW_PROJECT_ID', None)
            target = 'production' if self.p['environment'] == 'production' else 'preview'
            command('frontend-npm-ci', ['npm', 'ci', '--ignore-scripts'], cwd=project_root, timeout=600)
            i18n_env = dict(os.environ)
            for name in ('VERCEL_TOKEN', 'VERCEL_PROJECT_ID', 'VERCEL_ORG_ID', 'VERCEL_TEAM_ID',
                         'NOW_ORG_ID', 'NOW_PROJECT_ID'):
                i18n_env.pop(name, None)
            i18n_env.update({
                'GOMAXPROCS': '2',
                'GOFLAGS': '-p=2',
            })
            i18n_script = Path(__file__).resolve().with_name('frontend_i18n.py')
            i18n_root = i18n_script.parents[2]
            i18n_args = [
                'python3', i18n_script,
                '--root', i18n_root, '--environment', self.p['environment'],
                '--source-sha', self.plan['source'], '--output', self.directory / 'frontend-i18n',
                '--frontend-root', project_root, '--mode', 'auto',
            ]
            i18n_output = command('frontend-i18n-prepare', i18n_args,
                                  env=i18n_env, cwd=i18n_root, timeout=1100)
            try:
                i18n_summary = json.loads([line for line in i18n_output.splitlines() if line.strip()][-1])
                bundle_revision = i18n_summary['bundle_revision']
                require(i18n_summary.get('source_revision') == self.plan['source'] and
                        re.fullmatch(r'[a-f0-9]{64}', bundle_revision) is not None,
                        'frontend-i18n-catalog-identity-invalid')
            except (IndexError, KeyError, TypeError, ValueError):
                raise Breakpoint('frontend-i18n-catalog-identity-invalid', 'failed', False,
                                 'inspect-frontend-i18n-artifact') from None
            env['LWC_I18N_PREPARED_BUNDLE_REVISION'] = bundle_revision
            pull_args = ['vercel', 'pull', '--yes', '--environment='+target, '--scope', cfg['team_slug'],
                         '--token', os.environ['VERCEL_TOKEN']]
            command('frontend-vercel-pull', pull_args, env=env, cwd=project_root, timeout=30)
            build_args = ['vercel', 'build', '--scope', cfg['team_slug'], '--token', os.environ['VERCEL_TOKEN'],
                          *(['--prod'] if target == 'production' else [])]
            project_link = project_root / '.vercel/project.json'
            original_project_link = project_link.read_bytes()
            project_link_mode = project_link.stat().st_mode & 0o7777
            try:
                local_project = json.loads(original_project_link)
                settings = local_project.get('settings') if isinstance(local_project, dict) else None
                require(isinstance(settings, dict) and
                        settings.get('rootDirectory') == cfg['root_directory'],
                        'frontend-project-config-incompatible')
                settings.pop('rootDirectory')
                write(project_link, local_project)
                build_result = command('frontend-vercel-build', build_args, env=env,
                                       cwd=project_root, timeout=900,
                                       return_process=diagnostic_enabled)
                if diagnostic_enabled:
                    build_output = {'stdout': build_result.stdout, 'stderr': build_result.stderr}
            finally:
                project_link.write_bytes(original_project_link)
                os.chmod(project_link, project_link_mode)
            output = project_root / '.vercel/output'
            require(output.is_dir(), 'frontend-output-missing')
            expected = {'schema_version': cfg['config_schema_version'], 'config_url': cfg['config_url']}
            document = self._frontend_build_config(output)
            require(self._frontend_config_matches(document, expected) and document == expected,
                    'frontend-build-config-mismatch')
            archive = self.directory / 'frontend.tgz'
            # Restore the exact pulled link before archiving; runtime receives the original provider context.
            with tarfile.open(archive, 'w:gz') as tar:
                tar.add(output, arcname='.vercel/output')
                for ref in self._frontend_file_path_map_refs(project_root, output):
                    archive_path = ref.relative_to(project_root).as_posix()
                    if archive_path in ('.vercel/project.json', '.vercel/output') or archive_path.startswith('.vercel/output/'):
                        continue
                    tar.add(ref, arcname=archive_path)
                tar.add(project_link, arcname='.vercel/project.json')
            import hashlib
            return {'archive': 'frontend.tgz', 'sha256': hashlib.sha256(archive.read_bytes()).hexdigest(),
                    'config': expected, 'target': target, 'project': os.environ['VERCEL_PROJECT_ID'],
                    'team': os.environ['VERCEL_TEAM_ID']}
        except Exception as exc:
            if diagnostic_enabled:
                try:
                    exc.frontend_prepare_diagnostic = self._frontend_prepare_evidence(
                        locals().get('cfg'), locals().get('env'), readback, commands,
                        build_output=build_output)
                except Exception:
                    # Diagnostic collection is best-effort and cannot replace the prepare failure.
                    pass
            raise
        finally:
            self._frontend_prepare_commands = None

    @staticmethod
    def _frontend_file_path_map_refs(project_root, output):
        """Retain exactly the source files the prebuilt collector will add from filePathMap."""
        project_root = Path(os.path.abspath(project_root))
        refs = set()
        for config_path in output.rglob('.vc-config.json'):
            config = json.loads(config_path.read_text())
            file_path_map = config.get('filePathMap')
            if file_path_map is None:
                continue
            require(isinstance(file_path_map, dict), 'frontend-file-path-map-invalid')
            for value in file_path_map.values():
                require(isinstance(value, str), 'frontend-file-path-map-invalid')
                ref = Path(os.path.abspath(project_root / value))
                try:
                    ref.relative_to(project_root)
                except ValueError:
                    # The pinned collector ignores filePathMap entries outside its deployment root.
                    continue
                require(os.path.lexists(ref), 'frontend-file-path-map-reference-missing')
                refs.add(ref)
        return sorted(refs)

    def usable(self, c, artifact):
        if c != 'frontend':
            self.valid_image(c, artifact['image'])
            if c == 'documentimport':
                require(self.document_import_target_matches_environment(),
                        'artifact-config-incompatible')
            if c == 'worker':
                if artifact.get('pipeline_config') is None:
                    # Receipts created before Pipeline config delivery remain
                    # usable for explicit image-only recovery operations.
                    return
                target = {'development': 'dev', 'production': 'prod'}.get(self.p.get('environment'))
                pipeline_config = artifact.get('pipeline_config')
                require(isinstance(pipeline_config, dict) and
                        pipeline_config.get('environment') == target and
                        type(pipeline_config.get('timeout_seconds')) is int and
                        pipeline_config['timeout_seconds'] > 0 and
                        isinstance(pipeline_config.get('toml'), str) and
                        hashlib.sha256(pipeline_config['toml'].encode()).hexdigest() == pipeline_config.get('sha256'),
                        'artifact-config-incompatible')
                try:
                    expected_binding = pipeline_config_contract.SECRET_RESOURCE_RE.fullmatch(
                        pipeline_config['secret']['resource']) is not None
                    parsed = pipeline_config_contract.parse_synto_toml(pipeline_config['toml'])
                    expected_timeout = parsed['pipeline']['run_timeout_seconds']
                    expected_bucket = pipeline_config_contract.pipeline_config_uri(pipeline_config['bucket'])
                except (KeyError, TypeError, ValueError, tomllib.TOMLDecodeError):
                    expected_binding, expected_timeout, expected_bucket = False, None, None
                require(expected_binding and expected_timeout == pipeline_config['timeout_seconds'] and
                        pipeline_config['bucket'] == self.p['worker']['bucket'] and
                        expected_bucket is not None,
                        'artifact-config-incompatible')
        else:
            require(artifact['archive'] == 'frontend.tgz', 'invalid-archive-path')
            require(hashlib.sha256((self.directory / 'frontend.tgz').read_bytes()).hexdigest() == artifact['sha256'], 'artifact-unusable')
            expected = {'schema_version': self.p['frontend']['config_schema_version'],
                        'config_url': self.p['frontend']['config_url']}
            require(artifact['config'] == expected and artifact['target'] == ('production' if self.p['environment'] == 'production' else 'preview'), 'artifact-config-incompatible')
            require(artifact['project'] == os.environ['VERCEL_PROJECT_ID'] and artifact['team'] == os.environ['VERCEL_TEAM_ID'], 'artifact-config-incompatible')

    @staticmethod
    def job_template(raw):
        return raw['spec']['template']['spec']['template']['spec']

    @staticmethod
    def service_template(raw):
        return raw['spec']['template']['spec']

    @staticmethod
    def revision_config(revision):
        # Preserve all effective annotations, including secret aliases and future
        # config keys. Exclude only controller/audit output, never a whole prefix.
        controller = {'run.googleapis.com/operation-id', 'run.googleapis.com/ingress-status',
                      'run.googleapis.com/urls', 'serving.knative.dev/creator',
                      'serving.knative.dev/lastModifier', 'serving.knative.dev/routes',
                      'client.knative.dev/user-image', 'run.googleapis.com/client-name',
                      'run.googleapis.com/client-version'}
        return {'spec': revision['spec'], 'annotations': {
            k: v for k, v in revision.get('metadata', {}).get('annotations', {}).items()
            if k not in controller}}

    @staticmethod
    def retained_service_image_matches(revision, name, image):
        containers = revision.get('spec', {}).get('containers', [])
        return (revision.get('metadata', {}).get('name') == name and
                isinstance(image, str) and '@sha256:' in image and len(containers) == 1 and
                containers[0].get('image') == image and
                revision.get('status', {}).get('imageDigest') == image and
                any(x.get('type') == 'Ready' and x.get('status') == 'True'
                    for x in revision.get('status', {}).get('conditions', [])))

    def service_template_matches(self, c, raw, revision, image, bff_config_version=None,
                                 auth_config_version=None):
        template = raw['spec']['template']
        metadata = dict(template.get('metadata', {}))
        metadata.setdefault('namespace', revision.get('metadata', {}).get('namespace'))
        effective_template = {'metadata': metadata, 'spec': self.service_template(raw), 'status': revision['status']}
        return (metadata.get('name') == revision['metadata']['name'] and
                self.service_matches(c, effective_template, image, bff_config_version,
                                     auth_config_version))

    def snapshot(self, c):
        if c == 'frontend':
            self.project()
            aliases = {a: self.alias(a) for a in self.p['frontend']['stable_aliases']}
            for d in aliases.values():
                require(self.deployment(d)['readyState'] == 'READY', 'unusable-prior-deployment')
            return {'aliases': aliases}
        if c == 'documentimport':
            raw = self.document_import_job_if_exists()
            if raw is None:
                return {'absent': True}
        else:
            raw = self.describe(c)
        if c in ('auth', 'bff'):
            traffic = raw['status']['traffic']
            require(len(traffic) == 1 and traffic[0]['percent'] == 100 and not traffic[0].get('tag'), 'unrepresentable-prior-traffic')
            revision = self.revision(c, traffic[0]['revisionName'])
            require(any(x['type'] == 'Ready' and x['status'] == 'True' for x in revision['status']['conditions']), 'prior-not-ready')
            image = revision['status']['imageDigest']
            require('@sha256:' in image, 'mutable-prior-image')
            template = self.service_template(raw)
            require(self.retained_service_image_matches(revision, traffic[0]['revisionName'], image) and
                    len(template.get('containers', [])) == 1 and template['containers'][0].get('image') == image,
                    'unrepresentable-prior-service-template')
            return {'revision': revision['metadata']['name'], 'image': image,
                    'traffic': [{'revisionName': revision['metadata']['name'], 'percent': 100}]}
        template = self.job_template(raw)
        require(len(template['containers']) == 1, 'unrepresentable-job')
        container = template['containers'][0]
        require(re.fullmatch(r'.+@sha256:[0-9a-f]{64}', container['image']), 'mutable-prior-image')
        # Only fields this profile changes are retained. No plaintext credentials.
        prior = {'image': container['image']}
        if c == 'documentimport':
            expected = self.document_import_job_config()
            require(self.document_import_job_matches(raw, container['image'], expected),
                    'document-import-job-config-incompatible')
            member = 'serviceAccount:' + self.p['bff']['runtime_service_account']
            require(self.document_import_policy_has(self.document_import_policy(), member),
                    'document-import-job-invoker-binding-missing')
            prior.update(expected)
        elif c == 'worker':
            prior['env'] = [x for x in container.get('env', []) if x['name'] in (
                'GCP_PROJECT', 'FIRESTORE_DATABASE_ID', auth_config.OTLP_ENDPOINT_ENV,
                auth_config.DEV_FULL_TRACE_SAMPLING_ENV)]
            require(all(set(x) == {'name', 'value'} and isinstance(x['value'], str) for x in prior['env']), 'unrepresentable-job-env')
            require(len({x['name'] for x in prior['env']}) == len(prior['env']), 'unrepresentable-job-env')
            prior_otlp = next((x['value'] for x in prior['env']
                               if x['name'] == auth_config.OTLP_ENDPOINT_ENV), None)
            require(prior_otlp in (None, auth_config.OTLP_ENDPOINT), 'incompatible-prior-worker-otlp-endpoint')
            prior_sampling = next((x['value'] for x in prior['env']
                                   if x['name'] == auth_config.DEV_FULL_TRACE_SAMPLING_ENV), None)
            require(prior_sampling in (None, '1') if self.p['environment'] == 'development'
                    else prior_sampling is None, 'incompatible-prior-worker-sampling-policy')
            try:
                prior['api_key_binding'] = pipeline_config_contract.job_secret_binding(
                    container, self.p['gcp']['project_id'])
                prior_timeout = template.get('timeoutSeconds')
                if isinstance(prior_timeout, str):
                    prior_timeout = int(prior_timeout)
                require(type(prior_timeout) is int and prior_timeout > 0,
                        'unrepresentable-worker-timeout')
                prior['timeout_seconds'] = prior_timeout
                config_target = {'bucket': self.p['worker']['bucket']}
                config_data = self.read_pipeline_config_object(config_target, allow_absent=True)
                if config_data is None:
                    prior['pipeline_config_absent'] = True
                else:
                    parsed_config = pipeline_config_contract.parse_synto_toml(config_data)
                    config_timeout = parsed_config.get('pipeline', {}).get('run_timeout_seconds')
                    require(type(config_timeout) is int and config_timeout > 0,
                            'unrepresentable-prior-pipeline-config')
                    prior['pipeline_config'] = {
                        'bucket': self.p['worker']['bucket'],
                        'toml': config_data,
                        'sha256': hashlib.sha256(config_data.encode()).hexdigest(),
                    }
            except (KeyError, TypeError, ValueError, tomllib.TOMLDecodeError):
                raise Breakpoint('unrepresentable-prior-pipeline-config') from None
        else:
            require(self.export_matches(raw, allow_unconfigured_dev=True), 'prior-export-config-incompatible')
            env = self.job_template(raw)['containers'][0].get('env', [])
            prior['otlp_endpoint'] = next((x['value'] for x in env
                                           if x.get('name') == auth_config.OTLP_ENDPOINT_ENV), None)
            prior['dev_full_trace_sampling'] = next((x['value'] for x in env
                                                     if x.get('name') == auth_config.DEV_FULL_TRACE_SAMPLING_ENV), None)
        return prior

    def export_matches(self, raw, allow_unconfigured_dev=False, expected_endpoint=...,
                       expected_sampling=...):
        t = self.job_template(raw)
        cfg = self.p['export_job']
        entries = t['containers'][0].get('env', [])
        names = [x.get('name') for x in entries]
        if len(names) != len(set(names)):
            return False
        env = {x['name']: x.get('value') for x in entries}
        endpoint = env.get(auth_config.OTLP_ENDPOINT_ENV)
        sampling = env.get(auth_config.DEV_FULL_TRACE_SAMPLING_ENV)
        if expected_endpoint is ...:
            if self.p['environment'] == 'development':
                valid_endpoint = endpoint == auth_config.OTLP_ENDPOINT
                if allow_unconfigured_dev:
                    valid_endpoint = valid_endpoint or endpoint is None
            else:
                valid_endpoint = endpoint == auth_config.OTLP_ENDPOINT
                if allow_unconfigured_dev:
                    valid_endpoint = valid_endpoint or endpoint is None
        else:
            valid_endpoint = endpoint == expected_endpoint
        if expected_sampling is ...:
            if self.p['environment'] == 'development':
                valid_sampling = sampling == '1'
                if allow_unconfigured_dev:
                    valid_sampling = valid_sampling or sampling is None
            else:
                valid_sampling = sampling is None
        else:
            valid_sampling = sampling == expected_sampling
        execution = raw['spec']['template']['spec']
        return (t.get('serviceAccountName') == cfg['runtime_service_account'] and
                all(env.get(k) == v for k, v in {'GCP_PROJECT': self.p['gcp']['project_id'], 'BUCKET': cfg['bucket'],
                    'FIRESTORE_DATABASE_ID': cfg['firestore_database_id'], 'EXPORT_SIGNING_SERVICE_ACCOUNT': cfg['signing_service_account']}.items()) and
                valid_endpoint and valid_sampling and
                str(t.get('timeoutSeconds')) == '82800' and t.get('maxRetries') == cfg['max_retries'] and
                execution.get('parallelism') == cfg['parallelism'] and execution.get('taskCount') == cfg['tasks'])

    def document_import_target_matches_environment(self):
        targets = {
            'development': ('document-import-job-dev',
                            'lwc-document-import-dev@llm-wiki-cloud.iam.gserviceaccount.com',
                            'llm-wiki-data-dev', 'llm-wiki-cloud-dev'),
            'production': ('document-import-job',
                           'lwc-document-import-prod@llm-wiki-cloud.iam.gserviceaccount.com',
                           'llm-wiki-data', 'llm-wiki-cloud-prod'),
        }
        target = targets.get(self.p.get('environment'))
        cfg = self.p.get('document_import_job')
        if target is None or not isinstance(cfg, dict):
            return False
        job, account, bucket, database = target
        return (cfg.get('enabled') is True and cfg.get('job_name') == job and
                cfg.get('runtime_service_account') == account and cfg.get('bucket') == bucket and
                cfg.get('firestore_database_id') == database and
                cfg.get('location') == self.p.get('gcp', {}).get('region') and
                self.p.get('worker', {}).get('bucket') == bucket and
                self.p.get('auth', {}).get('firestore_database_id') == database and
                self.p.get('bff', {}).get('firestore_database_id') == database)

    def document_import_job_config(self):
        require(self.document_import_target_matches_environment(),
                'document-import-job-config-incompatible')
        cfg = self.p['document_import_job']
        timeout = cfg['job_timeout']
        require(isinstance(timeout, str) and re.fullmatch(r'[1-9][0-9]*s', timeout),
                'document-import-job-config-incompatible')
        return {
            'service_account': cfg['runtime_service_account'],
            'env': [
                {'name': 'GCP_PROJECT', 'value': self.p['gcp']['project_id']},
                {'name': 'FIRESTORE_DATABASE_ID', 'value': cfg['firestore_database_id']},
                {'name': 'BUCKET', 'value': cfg['bucket']},
            ],
            'timeout_seconds': int(timeout[:-1]),
            'max_retries': cfg['max_retries'],
            'parallelism': cfg['parallelism'],
            'tasks': cfg['tasks'],
            'cpu': str(cfg['cpu']),
            'memory': cfg['memory'],
        }

    def document_import_job_matches(self, raw, image, expected):
        try:
            template = self.job_template(raw)
            execution = raw['spec']['template']['spec']
            if len(template['containers']) != 1:
                return False
            container = template['containers'][0]
            env = container.get('env', [])
            limits = container.get('resources', {}).get('limits', {})
            return (
                container.get('image') == image and
                template.get('serviceAccountName') == expected['service_account'] and
                sorted(env, key=lambda item: item.get('name', '')) ==
                sorted(expected['env'], key=lambda item: item['name']) and
                str(template.get('timeoutSeconds')) == str(expected['timeout_seconds']) and
                template.get('maxRetries') == expected['max_retries'] and
                execution.get('parallelism') == expected['parallelism'] and
                execution.get('taskCount') == expected['tasks'] and
                limits.get('cpu') == expected['cpu'] and
                limits.get('memory') == expected['memory'] and
                not template.get('volumes')
            )
        except (KeyError, TypeError, ValueError):
            return False

    def document_import_job_if_exists(self):
        try:
            cfg = self.p['document_import_job']
            raw = run(['gcloud', 'run', 'jobs', 'describe', cfg['job_name'],
                       '--project', self.p['gcp']['project_id'], '--region', cfg['location'],
                       '--format=json', '--quiet'], stage='document-import-job-describe')
            return json.loads(raw)
        except Breakpoint as exc:
            message = ((exc.cause or {}).get('message') or '').lower()
            if (exc.reason == 'command-failed' and exc.status == 'failed' and
                    any(marker in message for marker in
                        ('not_found', 'not found', 'does not exist', 'cannot find job ['))):
                return None
            raise

    def document_import_owner(self):
        return {'lwc-created-by-sha': self.plan['source'],
                'lwc-created-by-run': self.plan['id'][:32]}

    @staticmethod
    def document_import_owner_matches(raw, owner):
        labels = raw.get('metadata', {}).get('labels', {})
        return isinstance(labels, dict) and all(labels.get(key) == value for key, value in owner.items())

    def document_import_policy(self):
        _, name = self.resource('documentimport')
        try:
            policy = json.loads(self.cloud('documentimport', 'jobs', 'get-iam-policy', name,
                                           stage='document-import-job-policy'))
        except (TypeError, ValueError):
            raise Breakpoint('document-import-job-policy-unreadable') from None
        if isinstance(policy, dict) and 'bindings' not in policy:
            policy['bindings'] = []
        require(isinstance(policy, dict) and isinstance(policy.get('etag'), str) and policy['etag'] and
                isinstance(policy.get('bindings'), list) and
                all(isinstance(binding, dict) and isinstance(binding.get('role'), str) and
                    isinstance(binding.get('members'), list) and
                    all(isinstance(member, str) for member in binding['members'])
                    for binding in policy['bindings']), 'document-import-job-policy-unreadable')
        return policy

    @staticmethod
    def document_import_policy_has(policy, member):
        matches = [binding for binding in policy['bindings']
                   if binding.get('role') == 'roles/run.jobsExecutorWithOverrides' and
                   member in binding['members']]
        return len(matches) == 1 and matches[0].get('condition') is None

    @staticmethod
    def document_import_policy_preserves(before, after):
        def members(policy):
            grouped = {}
            for binding in policy['bindings']:
                key = (binding.get('role'), json.dumps(binding.get('condition'), sort_keys=True))
                grouped.setdefault(key, set()).update(binding.get('members', []))
            return grouped
        old, new = members(before), members(after)
        return all(values <= new.get(key, set()) for key, values in old.items())

    def ensure_document_import_invoker(self):
        _, name = self.resource('documentimport')
        member = 'serviceAccount:' + self.p['bff']['runtime_service_account']
        before = self.document_import_policy()
        if self.document_import_policy_has(before, member):
            return
        require(not any(binding.get('role') == 'roles/run.jobsExecutorWithOverrides' and
                        member in binding['members'] for binding in before['bindings']),
                'document-import-job-invoker-binding-condition-mismatch')
        after = copy.deepcopy(before)
        exact = next((binding for binding in after['bindings']
                      if binding.get('role') == 'roles/run.jobsExecutorWithOverrides' and
                      binding.get('condition') is None), None)
        if exact:
            exact.setdefault('members', []).append(member)
        else:
            after['bindings'].append({'role': 'roles/run.jobsExecutorWithOverrides', 'members': [member]})
        with tempfile.TemporaryDirectory(prefix='lwc-document-import-iam-') as temporary:
            path = Path(temporary) / 'policy.json'
            path.write_text(json.dumps(after))
            self.cloud('documentimport', 'jobs', 'set-iam-policy', name, path, mutation=True,
                       stage='document-import-job-policy')
        observed = self.document_import_policy()
        require(observed['etag'] != before['etag'] and
                self.document_import_policy_has(observed, member) and
                self.document_import_policy_preserves(before, observed),
                'document-import-job-policy-readback-mismatch')

    def document_import_create(self, artifact, candidate, save):
        _, name = self.resource('documentimport')
        require(self.document_import_job_if_exists() is None,
                'document-import-job-appeared-after-absent-snapshot')
        owner = self.document_import_owner()
        config = self.document_import_job_config()
        env = '^|^' + '|'.join(entry['name'] + '=' + entry['value'] for entry in config['env'])
        args = ['jobs', 'create', name, '--image', artifact['image'],
                '--service-account', config['service_account'],
                '--task-timeout', str(config['timeout_seconds']) + 's',
                '--max-retries', str(config['max_retries']),
                '--parallelism', str(config['parallelism']), '--tasks', str(config['tasks']),
                '--cpu', config['cpu'], '--memory', config['memory'], '--set-env-vars', env,
                '--labels', ','.join(key + '=' + value for key, value in owner.items())]
        candidate.update(create_state='creating', create_owner=owner, image=artifact['image'])
        save()
        self.cloud('documentimport', *args, mutation=True)
        raw = self.document_import_job_if_exists()
        require(raw is not None and self.document_import_owner_matches(raw, owner) and
                self.document_import_job_matches(raw, artifact['image'], config),
                'document-import-created-job-readback-mismatch')
        candidate['create_state'] = 'created'
        save()
        self.ensure_document_import_invoker()

    def service_matches(self, c, revision, image, bff_config_version=None, auth_config_version=None):
        if c == 'bff' and (not isinstance(bff_config_version, str) or
                           not re.fullmatch(r'[1-9][0-9]*', bff_config_version)):
            return False
        auth_file_configured = c == 'auth' and isinstance(self.p['auth'].get('runtime_inputs'), dict)
        if auth_file_configured and (not isinstance(auth_config_version, str) or
                                     not re.fullmatch(r'[1-9][0-9]*', auth_config_version)):
            return False
        expected = auth_config.desired(self.p, c, bff_config_version, auth_config_version)
        expected_file_resource = expected.get('file_secret', {}).get('resource')
        project_number = (self.gcp_project_number()
                          if self._revision_uses_numeric_secret_project(revision) else None)
        try:
            actual = auth_config.effective(revision, self.p['gcp']['project_id'], c,
                set(expected['env']) == {auth_config.QUERY_PATH},
                c == 'bff' and (self.p['environment'] == 'development' or self.p['auth'].get('google') is None),
                c == 'bff', c == 'bff' and auth_config.PIPELINE_DEMO_USER_IDS in expected['env'],
                c == 'bff' and (self.p['environment'] == 'development' or self.p['export_job']['enabled']),
                c == 'bff' and auth_config.PIPELINE_COOLDOWN_SECONDS in expected['env'],
                auth_file_configured, expected_file_resource, project_number)
        except (KeyError, TypeError, ValueError):
            return False
        return (actual == expected and revision['status']['imageDigest'] == image and
                revision['spec']['containers'][0]['image'] == image and
                any(x['type'] == 'Ready' and x['status'] == 'True' for x in revision['status']['conditions']))

    def _revision_uses_numeric_secret_project(self, revision):
        project_id = self.p['gcp']['project_id']
        annotations = revision.get('metadata', {}).get('annotations', {})
        if not isinstance(annotations, dict):
            annotations = {}
        bindings = annotations.get('run.googleapis.com/secrets', '')
        for binding in bindings.split(',') if isinstance(bindings, str) else ():
            _, separator, resource = binding.partition(':')
            match = re.fullmatch(r'projects/([A-Za-z0-9.-]+)/secrets/[A-Za-z0-9_-]+', resource)
            if (separator and match and match.group(1) != project_id and
                    re.fullmatch(r'[1-9][0-9]{5,19}', match.group(1))):
                return True
        volumes = revision.get('spec', {}).get('volumes', [])
        for volume in volumes if isinstance(volumes, list) else ():
            secret = volume.get('secret') if isinstance(volume, dict) else None
            resource = secret.get('secretName') if isinstance(secret, dict) else None
            match = re.fullmatch(r'projects/([A-Za-z0-9.-]+)/secrets/[A-Za-z0-9_-]+', resource) \
                if isinstance(resource, str) else None
            if (match and match.group(1) != project_id and
                    re.fullmatch(r'[1-9][0-9]{5,19}', match.group(1))):
                return True
        return False

    def auth_runtime_config_matches(self, inputs):
        expected_schema = inputs.get('schema_version') if isinstance(inputs, dict) else None
        expected_config_id = inputs.get('config_id') if isinstance(inputs, dict) else None
        if (type(expected_schema) is not int or expected_schema not in (1, 2, 3, 4) or
                not isinstance(expected_config_id, str) or
                re.fullmatch(r'sha256:[0-9a-f]{64}', expected_config_id) is None):
            raise Breakpoint('auth-runtime-config-identity-invalid', 'failed', False,
                             'inspect-auth-runtime-inputs')
        url = inputs.get('auth_service_url')
        allowed = inputs.get('allowed_hosts')
        if not isinstance(url, str) or not isinstance(allowed, list):
            raise Breakpoint('auth-runtime-config-identity-invalid', 'failed', False,
                             'inspect-auth-runtime-inputs')
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname not in allowed or parsed.username or parsed.password or
                parsed.port not in (None, 443) or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise Breakpoint('auth-runtime-config-identity-invalid', 'failed', False,
                             'inspect-auth-runtime-inputs')
        endpoint = url.rstrip('/') + '/api/v1/public/version'
        request = urllib.request.Request(endpoint, headers={'Accept': 'application/json', 'Cache-Control': 'no-cache'})
        try:
            opener = urllib.request.build_opener(_AuthConfigNoRedirectHandler())
            with opener.open(request, timeout=15) as response:
                final = urllib.parse.urlsplit(response.geturl())
                if (response.status != 200 or final.scheme != 'https' or final.hostname not in allowed or
                        final.port not in (None, 443) or final.username or final.password or
                        final.query or final.fragment):
                    return False
                body = response.read(16 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308, 404, 429, 502, 503, 504):
                return False
            raise Breakpoint('auth-runtime-config-identity-unreadable', 'unknown', True,
                             'reconcile-before-replay') from None
        except (OSError, TimeoutError, urllib.error.URLError):
            raise Breakpoint('auth-runtime-config-identity-unreadable', 'unknown', True,
                             'reconcile-before-replay') from None
        if len(body) > 16 * 1024:
            return False
        try:
            result = json.loads(body)
        except (TypeError, ValueError):
            return False
        return (isinstance(result, dict) and type(result.get('config_schema_version')) is int and
                result.get('config_schema_version') == expected_schema and
                result.get('config_id') == expected_config_id)

    def observe(self, c, artifact, candidate, prior=False):
        if c == 'frontend':
            aliases = artifact['aliases'] if prior else {a: candidate.get('deployment') for a in self.p['frontend']['stable_aliases']}
            if not all(aliases.values()):
                raise Breakpoint('deployment-identity-unknown', 'unknown', True, 'reconcile-before-replay')
            for alias, deployment in aliases.items():
                d = self.deployment(deployment)
                if d['readyState'] != 'READY' or self.alias(alias) != deployment:
                    return False
                if not prior:
                    if d.get('meta', {}).get('lwcArtifact') != artifact['sha256'] or (d.get('target') or 'preview') != artifact['target']:
                        return False
                    output = self.api('/v6/deployments/'+deployment+'/files/outputs?file=build-config.json', output=True)
                    if output != artifact['config']:
                        return False
            return True
        if c == 'documentimport':
            raw = self.document_import_job_if_exists()
            if raw is None:
                return prior and artifact.get('absent') is True
            if prior and artifact.get('absent') is True:
                return False
        else:
            raw = self.describe(c)
        if c in ('auth', 'bff'):
            traffic = raw['status']['traffic']
            if len(traffic) != 1 or traffic[0]['percent'] != 100 or traffic[0].get('tag'):
                return False
            revision = self.revision(c, traffic[0]['revisionName'])
            if prior:
                template = self.service_template(raw)
                return (self.retained_service_image_matches(revision, artifact['revision'], artifact.get('image')) and
                        len(template.get('containers', [])) == 1 and
                        template['containers'][0].get('image') == artifact.get('image'))
            bff_config_version = None
            auth_config_version = None
            if c == 'bff':
                record = candidate.get('bff_config') or {}
                resource = self.p['bff'].get('config_secret_resource')
                version_resource = record.get('version_resource')
                if (record.get('status') != 'published' or not isinstance(resource, str) or
                        not isinstance(version_resource, str) or
                        not re.fullmatch(re.escape(resource) + r'/versions/[1-9][0-9]*', version_resource)):
                    return False
                bff_config_version = version_resource.rsplit('/', 1)[1]
            auth_inputs = self.p['auth'].get('runtime_inputs') if c == 'auth' else None
            if isinstance(auth_inputs, dict):
                record = candidate.get('auth_config') or {}
                resource = auth_inputs.get('config_secret_resource')
                version_resource = record.get('version_resource')
                if (record.get('status') != 'published' or record.get('publication_status') != 'known' or
                        record.get('config_id') != auth_inputs.get('config_id') or
                        record.get('secret_resource') != resource or
                        record.get('mount_path') != auth_config.AUTH_CONFIG_PATH or
                        record.get('materialization_schema') != 1 or
                        not isinstance(version_resource, str) or
                        not re.fullmatch(re.escape(resource) + r'/versions/[1-9][0-9]*', version_resource)):
                    return False
                try:
                    project_number = self._auth_config_project_number(record, auth_inputs, allow_legacy=True)
                except (Breakpoint, KeyError, TypeError, ValueError):
                    return False
                if record.get('project_id') is None and record.get('project_number') is None:
                    record['project_id'] = self.p['gcp']['project_id']
                    record['project_number'] = project_number
                auth_config_version = version_resource.rsplit('/', 1)[1]
            matches = (self.service_matches(c, revision, artifact['image'], bff_config_version,
                                            auth_config_version) and
                       self.service_template_matches(c, raw, revision, artifact['image'],
                                                    bff_config_version, auth_config_version) and
                       (not candidate.get('revision') or candidate['revision'] == revision['metadata']['name']))
            if not matches:
                return False
            if isinstance(auth_inputs, dict):
                return self.auth_runtime_config_matches(auth_inputs)
            return True
        t = self.job_template(raw)
        if len(t['containers']) != 1 or t['containers'][0]['image'] != artifact['image']:
            return False
        if c == 'exportjob':
            return (self.export_matches(raw, expected_endpoint=artifact.get('otlp_endpoint'),
                                        expected_sampling=artifact.get('dev_full_trace_sampling'))
                    if prior else self.export_matches(raw))
        if c == 'documentimport':
            expected = artifact if prior else self.document_import_job_config()
            member = 'serviceAccount:' + self.p['bff']['runtime_service_account']
            return (self.document_import_job_matches(raw, artifact['image'], expected) and
                    self.document_import_policy_has(self.document_import_policy(), member))
        env = [x for x in t['containers'][0].get('env', []) if x['name'] in (
            'GCP_PROJECT', 'FIRESTORE_DATABASE_ID', auth_config.OTLP_ENDPOINT_ENV,
            auth_config.DEV_FULL_TRACE_SAMPLING_ENV)]
        expected = artifact['env'] if prior else [
            {'name': 'GCP_PROJECT', 'value': self.p['gcp']['project_id']},
            {'name': 'FIRESTORE_DATABASE_ID', 'value': self.p['bff']['firestore_database_id']},
            {'name': auth_config.OTLP_ENDPOINT_ENV, 'value': auth_config.OTLP_ENDPOINT},
            *([{'name': auth_config.DEV_FULL_TRACE_SAMPLING_ENV, 'value': '1'}]
              if self.p['environment'] == 'development' else [])]
        if sorted(env, key=lambda x:x['name']) != sorted(expected, key=lambda x:x['name']):
            return False
        if c != 'worker':
            return True
        config = artifact.get('pipeline_config')
        config_absent = prior and artifact.get('pipeline_config_absent') is True
        if config is None and not config_absent:
            return True
        expected_timeout = config.get('timeout_seconds') if not prior else artifact.get('timeout_seconds')
        expected_secret = (config['secret']['resource'] if not prior else
                           artifact.get('api_key_binding'))
        try:
            actual_timeout = t.get('timeoutSeconds')
            if isinstance(actual_timeout, str):
                actual_timeout = int(actual_timeout)
            if actual_timeout != expected_timeout:
                return False
            actual_secret = pipeline_config_contract.job_secret_binding(
                t['containers'][0], self.p['gcp']['project_id'])
            if actual_secret != expected_secret:
                return False
            if config_absent:
                return self.read_pipeline_config_object(
                    {'bucket': self.p['worker']['bucket']}, allow_absent=True) is None
            actual_config = self.read_pipeline_config_object(config)
        except (Breakpoint, KeyError, TypeError, ValueError):
            raise
        except Exception:
            return False
        return hashlib.sha256(actual_config.encode()).hexdigest() == config.get('sha256')

    def poll(self, c, artifact, candidate, prior=False):
        for n in range(12):
            try:
                if self.observe(c, artifact, candidate, prior):
                    return
            except Breakpoint as exc:
                raise Breakpoint(exc.reason, 'unknown', True, 'reconcile-before-replay') from None
            if n < 11:
                time.sleep(5)
        raise Breakpoint('basic-sanity-mismatch', 'failed', True, 'rollback')

    def deploy(self, c, artifact, candidate, save):
        if c == 'frontend':
            if not candidate.get('deployment'):
                with tempfile.TemporaryDirectory() as temp:
                    with tarfile.open(self.directory / artifact['archive']) as tar:
                        tar.extractall(temp, filter='data')
                    # The env-linked Vercel CLI validates the selected project's
                    # remote rootDirectory even for --prebuilt, but reads output
                    # from cwd when the link has no repository root. Recreate the
                    # configured root locally; keep the immutable archive/output
                    # and remote project settings unchanged.
                    (Path(temp) / self.p['frontend']['root_directory']).mkdir(parents=True, exist_ok=True)
                    args = ['vercel', 'deploy', '--prebuilt', '--yes', '--scope', self.p['frontend']['team_slug'],
                            '--token', os.environ['VERCEL_TOKEN'], '--meta', 'lwcArtifact='+artifact['sha256'],
                            '--meta', 'lwcAttempt='+self.plan['id']]
                    if artifact['target'] == 'production':
                        args += ['--prod', '--skip-domain']
                    else:
                        args += ['--target=preview']
                    # Detached archive deployment: no branch-domain auto-assignment.
                    env = {k:v for k,v in os.environ.items() if not k.startswith(('GITHUB_', 'VERCEL_GIT_'))}
                    env.update(VERCEL_ORG_ID=artifact['team'], VERCEL_PROJECT_ID=artifact['project'])
                    env.pop('NOW_ORG_ID', None)
                    env.pop('NOW_PROJECT_ID', None)
                    url = run(args, cwd=temp, env=env, mutation=True,
                              stage='frontend-vercel-deploy').splitlines()[-1].removeprefix('https://')
                    d = self.deployment(url)
                    candidate['deployment'] = d['id']
                    save()
            for alias in self.p['frontend']['stable_aliases']:
                if self.alias(alias) != candidate['deployment']:
                    self.api('/v2/deployments/'+candidate['deployment']+'/aliases', {'alias': alias})
            return
        kind, name = self.resource(c)
        if c == 'documentimport' and candidate.get('create_if_absent') and candidate.get('create_state') != 'created':
            self.document_import_create(artifact, candidate, save)
            return
        args = [kind, 'update', name, '--image', artifact['image']]
        if c in ('auth', 'bff'):
            bff_config_version = None
            auth_config_version = None
            if c == 'bff':
                bff_config_version = self.prepare_bff_config_version(candidate, save)
            else:
                auth_config_version = self.prepare_auth_config_version(candidate, save)
            if not candidate.get('revision'):
                config_args = ['python3', ROOT / 'deploy/components/auth_config.py', 'args', self.directory / 'plan.json', c]
                if c == 'bff':
                    config_args.append(bff_config_version)
                else:
                    config_args.append(auth_config_version)
                flags = run(config_args).splitlines()
                result = json.loads(self.cloud(c, *args, '--no-traffic', *flags, mutation=True))
                candidate['revision'] = result['status']['latestCreatedRevisionName']
                save()
            revision = candidate['revision']
            retained = self.revision(c, revision)
            require(self.service_matches(c, retained, artifact['image'], bff_config_version,
                                         auth_config_version), 'candidate-config-not-ready')
            raw = self.describe(c)
            if not self.service_template_matches(c, raw, retained, artifact['image'], bff_config_version,
                                                 auth_config_version):
                self.restore_service(c, retained, [{'revisionName': revision, 'percent': 100}])
            else:
                self.cloud(c, 'services', 'update-traffic', name, '--to-revisions', revision+'=100', mutation=True)
        else:
            if c == 'worker':
                pipeline_config = artifact.get('pipeline_config')
                endpoint_args = '|'+auth_config.OTLP_ENDPOINT_ENV+'='+auth_config.OTLP_ENDPOINT
                if self.p['environment'] == 'development':
                    endpoint_args += '|'+auth_config.DEV_FULL_TRACE_SAMPLING_ENV+'=1'
                args += ['--update-env-vars', '^|^GCP_PROJECT='+self.p['gcp']['project_id']+
                         '|FIRESTORE_DATABASE_ID='+self.p['bff']['firestore_database_id']+endpoint_args]
                if self.p['environment'] == 'production':
                    args += ['--remove-env-vars', auth_config.DEV_FULL_TRACE_SAMPLING_ENV]
                if pipeline_config is not None:
                    self.upload_pipeline_config(pipeline_config)
                    key, value = pipeline_config_contract.secret_cli_binding(pipeline_config['secret'])
                    args += ['--update-secrets', key+'='+value,
                             '--task-timeout', str(pipeline_config['timeout_seconds'])+'s']
            elif c == 'exportjob':
                endpoint_args = auth_config.OTLP_ENDPOINT_ENV+'='+auth_config.OTLP_ENDPOINT
                if self.p['environment'] == 'development':
                    endpoint_args += '|'+auth_config.DEV_FULL_TRACE_SAMPLING_ENV+'=1'
                    args += ['--update-env-vars', '^|^'+endpoint_args]
                else:
                    args += ['--update-env-vars', '^|^'+endpoint_args,
                             '--remove-env-vars', auth_config.DEV_FULL_TRACE_SAMPLING_ENV]
            self.cloud(c, *args, mutation=True)

    def _frontend_deployment_matches(self, artifact):
        project = os.environ.get('VERCEL_PROJECT_ID')
        require(isinstance(project, str) and project, 'frontend-project-identity-unavailable')
        cursor = None
        seen_cursors = set()
        seen_ids = set()
        matches = []
        pages_read = 0
        for _ in range(FRONTEND_DEPLOYMENT_MAX_PAGES):
            query = {'projectId': project, 'limit': str(FRONTEND_DEPLOYMENT_PAGE_SIZE)}
            if cursor is not None:
                query['until'] = cursor
            result = self.api('/v6/deployments?' + urllib.parse.urlencode(query),
                              stage='frontend-deployment-reconcile')
            pages_read += 1
            require(isinstance(result, dict) and isinstance(result.get('deployments'), list) and
                    isinstance(result.get('pagination'), dict),
                    'frontend-deployment-list-invalid')
            deployments, pagination = result['deployments'], result['pagination']
            raw_count = pagination.get('count')
            count = (raw_count if type(raw_count) is int else
                     int(raw_count) if isinstance(raw_count, str) and re.fullmatch(r'[0-9]+', raw_count)
                     else None)
            require(count is not None and 0 <= count <= FRONTEND_DEPLOYMENT_PAGE_SIZE and
                    len(deployments) == count and 'next' in pagination,
                    'frontend-deployment-page-incomplete')
            for deployment in deployments:
                require(isinstance(deployment, dict), 'frontend-deployment-list-invalid')
                identity = deployment.get('uid', deployment.get('id'))
                require(isinstance(identity, str) and identity and identity not in seen_ids,
                        'frontend-deployment-list-ambiguous')
                seen_ids.add(identity)
                metadata = deployment.get('meta')
                if (isinstance(metadata, dict) and
                        metadata.get('lwcAttempt') == self.plan['id'] and
                        metadata.get('lwcArtifact') == artifact['sha256']):
                    require(deployment.get('projectId') == project,
                            'frontend-deployment-project-mismatch')
                    matches.append(deployment)
            next_value = pagination['next']
            if next_value is None:
                return matches, pages_read
            next_cursor = (str(next_value) if type(next_value) is int else
                           next_value if isinstance(next_value, str) and
                           re.fullmatch(r'[0-9]+', next_value) else None)
            require(next_cursor is not None and next_cursor not in seen_cursors and count > 0,
                    'frontend-deployment-pagination-invalid')
            if cursor is not None:
                require(int(next_cursor) < int(cursor), 'frontend-deployment-pagination-invalid')
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        require(False, 'frontend-deployment-pagination-incomplete')

    def reconcile_candidate(self, c, artifact, candidate, save, rejection_evidence=None):
        """Discover accepted creation before allowing continuation; never replay creation."""
        if c == 'documentimport' and candidate.get('create_if_absent'):
            raw = self.document_import_job_if_exists()
            if raw is None:
                return
            owner = candidate.get('create_owner')
            require(isinstance(owner, dict) and owner == self.document_import_owner() and
                    self.document_import_owner_matches(raw, owner) and
                    self.document_import_job_matches(raw, artifact['image'],
                                                     self.document_import_job_config()),
                    'pending-job-mismatch')
            candidate.update(create_state='created', image=artifact['image'])
            save()
            self.ensure_document_import_invoker()
            return
        if c in ('auth', 'bff') and not candidate.get('revision'):
            bff_config_version = None
            auth_config_version = None
            if c == 'bff':
                record = candidate.get('bff_config') or {}
                if record.get('status') in ('publishing', 'unconfirmed'):
                    raise Breakpoint('bff-config-publication-unconfirmed', 'unknown', True,
                                     'inspect-retained-checkpoint', stage='bff-config-publish')
                resource = self.p['bff'].get('config_secret_resource')
                version_resource = record.get('version_resource')
                if record.get('status') != 'published':
                    return
                require(isinstance(resource, str) and isinstance(version_resource, str) and
                        re.fullmatch(re.escape(resource) + r'/versions/[1-9][0-9]*', version_resource),
                        'bff-config-version-checkpoint-invalid')
                bff_config_version = version_resource.rsplit('/', 1)[1]
            else:
                record = candidate.get('auth_config') or {}
                if record.get('status') in ('publishing', 'unconfirmed') or record.get('publication_status') in ('publishing', 'unknown'):
                    raise Breakpoint('auth-config-publication-unconfirmed', 'unknown', True,
                                     'inspect-retained-checkpoint', stage='auth-config-publish')
                inputs = self.p['auth'].get('runtime_inputs')
                if not isinstance(inputs, dict):
                    return
                resource = inputs.get('config_secret_resource')
                version_resource = record.get('version_resource')
                if record.get('status') != 'published' or record.get('publication_status') != 'known':
                    return
                require(record.get('config_id') == inputs.get('config_id') and
                        record.get('secret_resource') == resource and
                        record.get('mount_path') == auth_config.AUTH_CONFIG_PATH and
                        record.get('materialization_schema') == 1 and
                        isinstance(resource, str) and isinstance(version_resource, str) and
                        re.fullmatch(re.escape(resource) + r'/versions/[1-9][0-9]*', version_resource),
                        'auth-config-version-checkpoint-invalid')
                project_number = self._auth_config_project_number(record, inputs, allow_legacy=True)
                if record.get('project_id') is None and record.get('project_number') is None:
                    record['project_id'] = self.p['gcp']['project_id']
                    record['project_number'] = project_number
                    save()
                auth_config_version = version_resource.rsplit('/', 1)[1]
            raw = self.describe(c)
            name = raw['status']['latestCreatedRevisionName']
            if self.service_matches(c, self.revision(c, name), artifact['image'], bff_config_version,
                                    auth_config_version):
                candidate['revision'] = name
                save()
        if c == 'frontend' and not candidate.get('deployment'):
            matches, pages_read = self._frontend_deployment_matches(artifact)
            reconciliation = {'provider': 'vercel', 'project_id': os.environ['VERCEL_PROJECT_ID'],
                              'complete': True, 'pages_read': pages_read,
                              'matches': len(matches)}
            if not matches and is_frontend_quota_rejection(rejection_evidence):
                return reconciliation
            require(len(matches) == 1, 'deployment-identity-unknown')
            candidate['deployment'] = matches[0].get('uid', matches[0].get('id'))
            require(isinstance(candidate['deployment'], str) and candidate['deployment'],
                    'deployment-identity-unknown')
            save()
            return reconciliation

    def restore_service(self, c, revision, traffic):
        # Use the retained revision name and exact spec: never mint a substitute
        # revision or rebuild an artifact if the provider rejects this restore.
        _, name = self.resource(c)
        raw = self.describe(c)
        template = {'metadata': {'name': revision['metadata']['name'],
                    'annotations': self.revision_config(revision)['annotations']},
                    'spec': revision['spec']}
        body = {'apiVersion': 'serving.knative.dev/v1', 'kind': 'Service',
                'metadata': {'name': name, 'annotations': raw['metadata'].get('annotations', {})},
                'spec': {'template': template, 'traffic': traffic}}
        # Raw configuration is private and ephemeral, not uploaded evidence.
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'restore.json'
            write(path, body)
            self.cloud(c, 'services', 'replace', path, mutation=True)

    def rollback(self, c, prior, candidate=None):
        if c == 'frontend':
            for alias, deployment in prior['aliases'].items():
                require(self.deployment(deployment)['readyState'] == 'READY', 'prior-deployment-unusable')
                if self.alias(alias) != deployment:
                    self.api('/v2/deployments/'+deployment+'/aliases', {'alias': alias})
            return
        kind, name = self.resource(c)
        if c == 'documentimport' and prior.get('absent') is True:
            raw = self.document_import_job_if_exists()
            if raw is None:
                return
            candidate = candidate or {}
            owner = self.document_import_owner()
            require(candidate.get('create_state') == 'created' and
                    candidate.get('create_owner') == owner and
                    self.document_import_owner_matches(raw, owner) and
                    self.document_import_job_matches(raw, candidate.get('image'),
                                                     self.document_import_job_config()),
                    'document-import-created-job-identity-changed')
            self.cloud(c, 'jobs', 'delete', name, mutation=True)
            require(self.document_import_job_if_exists() is None,
                    'document-import-created-job-remains-after-delete')
            return
        if c in ('auth', 'bff'):
            revision = self.revision(c, prior['revision'])
            require(self.retained_service_image_matches(revision, prior['revision'], prior.get('image')),
                    'prior-revision-changed')
            self.restore_service(c, revision, prior['traffic'])
        else:
            args = [kind, 'update', name, '--image', prior['image']]
            if c == 'worker':
                env = {x['name']: x['value'] for x in prior['env']}
                require(all('|' not in v and '\n' not in v for v in env.values()), 'unrepresentable-prior-env')
                if env:
                    args += ['--update-env-vars', '^|^'+'|'.join(k+'='+v for k,v in env.items())]
                missing = set(('GCP_PROJECT', 'FIRESTORE_DATABASE_ID', auth_config.OTLP_ENDPOINT_ENV,
                               auth_config.DEV_FULL_TRACE_SAMPLING_ENV)) - env.keys()
                if missing:
                    args += ['--remove-env-vars', ','.join(sorted(missing))]
                if prior.get('pipeline_config_absent') is True:
                    self.delete_pipeline_config_object({'bucket': self.p['worker']['bucket']})
                elif prior.get('pipeline_config') is not None:
                    self.upload_pipeline_config(prior['pipeline_config'])
                if prior.get('api_key_binding'):
                    binding = {'target': 'DEEPSEEK_API_KEY', 'resource': prior['api_key_binding']}
                    key, value = pipeline_config_contract.secret_cli_binding(binding)
                    args += ['--update-secrets', key+'='+value]
                else:
                    args += ['--remove-secrets', 'DEEPSEEK_API_KEY']
                args += ['--task-timeout', str(prior['timeout_seconds'])+'s']
            elif c == 'exportjob':
                prior_endpoint = prior.get('otlp_endpoint')
                prior_sampling = prior.get('dev_full_trace_sampling')
                updates = []
                missing = []
                if prior_endpoint is None:
                    missing.append(auth_config.OTLP_ENDPOINT_ENV)
                else:
                    updates.append(auth_config.OTLP_ENDPOINT_ENV+'='+prior_endpoint)
                if prior_sampling is None:
                    missing.append(auth_config.DEV_FULL_TRACE_SAMPLING_ENV)
                else:
                    updates.append(auth_config.DEV_FULL_TRACE_SAMPLING_ENV+'='+prior_sampling)
                if updates:
                    args += ['--update-env-vars', '^|^'+'|'.join(updates)]
                if missing:
                    args += ['--remove-env-vars', ','.join(missing)]
            self.cloud(c, *args, mutation=True)

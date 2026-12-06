"""Archive the HTTP request received on an admitted AIP connection."""
from base64 import b64encode

from avatar.core.runtime_logs import RuntimeLogs


class AipRequestLog:
    def __init__(self, settings, receiver):
        self.archive = RuntimeLogs(settings.data_dir, settings.log_retention_days)
        self.receiver = receiver

    def __call__(self, scope, local_aic, peer_aic, body):
        try:
            payload = {'request_json': body.decode('utf-8')}
        except UnicodeDecodeError:
            payload = {'body_base64': b64encode(body).decode('ascii')}
        try:
            self.archive.append('aip-inbound', {
                'receiver': self.receiver, 'local_aic': local_aic, 'peer_aic': peer_aic,
                'method': scope['method'], 'http_version': scope['http_version'],
                'path': scope['path'], 'raw_path': scope['raw_path'].decode('latin-1'),
                'query_string': scope['query_string'].decode('latin-1'),
                'headers': [[name.decode('latin-1'), value.decode('latin-1')]
                            for name, value in scope['headers']],
                **payload,
            })
        except (OSError, ValueError) as error:
            self.archive.warn(error)

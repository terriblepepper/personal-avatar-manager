"""Archive the exact body received on an admitted AIP connection."""
from base64 import b64encode

from avatar.core.runtime_logs import RuntimeLogs


class AipRequestLog:
    def __init__(self, settings, receiver):
        self.archive = RuntimeLogs(settings.data_dir, settings.log_retention_days)
        self.receiver = receiver

    def __call__(self, path, local_aic, peer_aic, body):
        try:
            payload = {'request_json': body.decode('utf-8')}
        except UnicodeDecodeError:
            payload = {'body_base64': b64encode(body).decode('ascii')}
        try:
            self.archive.append('aip-inbound', {
                'receiver': self.receiver, 'local_aic': local_aic, 'peer_aic': peer_aic,
                'path': path, **payload,
            })
        except (OSError, ValueError) as error:
            self.archive.warn(error)

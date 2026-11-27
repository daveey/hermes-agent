"""Strict native accounting-policy configuration, never a silent v2 downgrade."""
from hermes_state_runtime import RuntimeStoreError


def load_config():
    from gateway.run import _gateway_config_home
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli.config_backend import read_config_doc
    try:
        path = _gateway_config_home() / 'config.yaml'
        if read_config_doc(path) is None:
            raise OSError('native policy configuration missing')
        return load_user_config_effective(path, fail_closed=True)
    except Exception as exc:
        raise RuntimeStoreError('usage_protocol_configuration_unavailable') from exc

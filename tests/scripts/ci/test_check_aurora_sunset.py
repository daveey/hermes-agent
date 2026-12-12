"""The sunset guard rejects split route fragments as well as full paths."""
from scripts.ci.check_aurora_sunset import check


def test_retired_routes(tmp_path):
    target = tmp_path / 'persistence' / 'aurora' / 'nested'
    target.mkdir(parents=True)
    path = target / 'caller.py'
    for route in ('/v1/coordination/runtime/sessions/original-cells/read',
                  'runtime/sessions/original-cells/',
                  'runtime/sessions/listing/v1/', 'runtime/sessions/listing/v2/'):
        path.write_text(f'PATH = {route!r}\n', encoding='utf-8')
        assert check(tmp_path) == ['persistence/aurora/nested/caller.py:1: retired Aurora cell route']
    for route in ('listing/v1', 'listing/v2'):
        path.write_text(f'# retired route: {route}\n', encoding='utf-8-sig')
        assert check(tmp_path) == ['persistence/aurora/nested/caller.py:1: retired Aurora cell route']
    for route in ('/v1/sessions', 'listing/v12', 'listing/v20'):
        path.write_text(f'PATH = {route!r}\n', encoding='utf-8')
        assert check(tmp_path) == []

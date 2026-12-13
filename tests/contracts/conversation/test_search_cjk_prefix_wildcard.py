"""CJK search must survive the prefix wildcard callers append (#90636).

The web/desktop search endpoint turns every unquoted token into ``token*`` so partial English words match.
The CJK routes cannot honour that star, so it must be dropped per token rather than matched literally.
Runs against every registered backend on the two CJK routes (2 characters: LIKE; 4 characters: substring index).
"""

from tests.contracts.conversation.test_search_contract import seed_rows

TWO_CHAR = "秃发"
FOUR_CHAR = "秃发应对"
ROWS = [("user", "关于秃发应对的讨论内容，请总结"), ("assistant", "hello nimby world")]


def hits(backend, scope, query):
    return backend.open(scope).search.search_messages(query, limit=10)


def test_trailing_star_matches_the_bare_query(backend, scope_a):
    seed_rows(backend, scope_a, "cjk-star", ROWS)
    for term in (TWO_CHAR, FOUR_CHAR):
        bare = hits(backend, scope_a, term)
        assert bare, f"{term!r} should match the seeded message"
        assert len(hits(backend, scope_a, term + "*")) == len(bare)


def test_star_is_stripped_per_token_in_boolean_queries(backend, scope_a):
    seed_rows(backend, scope_a, "cjk-star", ROWS)
    assert hits(backend, scope_a, "秃发* OR 桂林*")


def test_ascii_prefix_wildcard_still_works(backend, scope_a):
    seed_rows(backend, scope_a, "cjk-star", ROWS)
    assert hits(backend, scope_a, "nimb*")


def test_a_lone_star_is_not_turned_into_a_match_all(backend, scope_a):
    seed_rows(backend, scope_a, "cjk-star", ROWS)
    assert list(hits(backend, scope_a, "*")) == []


def test_quoted_cjk_phrase_survives_the_star(backend, scope_a):
    seed_rows(backend, scope_a, "cjk-star", ROWS)
    assert hits(backend, scope_a, '"秃发"*')
    assert hits(backend, scope_a, '"秃发"')


def test_mixed_cjk_and_ascii_query_survives_the_star(backend, scope_a):
    seed_rows(backend, scope_a, "cjk-star", ROWS)
    assert hits(backend, scope_a, "秃发* nimby*")

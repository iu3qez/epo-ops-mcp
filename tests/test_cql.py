from datetime import date

import pytest

from epo_ops_mcp.cql import (
    QueryError,
    date_window,
    fulltext_specs,
    ipc_specs,
    name_specs,
    normalize_ipc,
    quote,
    split_spec,
    term,
)

W = (date(2026, 10, 1), date(2026, 11, 30))


def test_prd_example_ipc_query():
    (spec,) = ipc_specs(["C14C", "C14B"], country="CN", max_terms=20)
    assert spec.cql(*W) == '(ic=C14C or ic=C14B) and pd within "20261001 20261130" and pn=CN'


def test_single_value_has_no_parentheses():
    (spec,) = ipc_specs(["c14c"], country=None, max_terms=20)
    assert spec.cql(*W) == 'ic=C14C and pd within "20261001 20261130"'


def test_ipc_subgroup_is_quoted_and_compacted():
    assert normalize_ipc(" d06n 3/14 ") == "D06N3/14"
    (spec,) = ipc_specs(["D06N3/14"], country="CN", max_terms=20)
    assert 'ic="D06N3/14"' in spec.cql(*W)


def test_ipc_main_group_00_becomes_hierarchical():
    # Live OPS: ic=C14C3/00 is literal (404), ic=C14C3 covers 3/00 and every 3/xx.
    assert normalize_ipc(" d06n 3/00 ") == "D06N3"
    assert normalize_ipc("C14C3") == "C14C3"
    assert normalize_ipc("C14C3/001") == "C14C3/001"
    (spec,) = ipc_specs(["C14C3/00", "C14C3"], country="CN", max_terms=20)
    assert spec.cql(*W).startswith("ic=C14C3 and ")


@pytest.mark.parametrize("bad", ["C14", "Z14C", "C14C/00", "leather", ""])
def test_invalid_ipc(bad):
    with pytest.raises(QueryError):
        ipc_specs([bad], country="CN", max_terms=20)


def test_cjk_names_are_quoted():
    (spec,) = name_specs(
        "pa", ["陕西科技大学", "兴业皮革科技股份有限公司"], country="CN", max_terms=20
    )
    assert spec.cql(*W) == (
        '(pa="陕西科技大学" or pa="兴业皮革科技股份有限公司") '
        'and pd within "20261001 20261130" and pn=CN'
    )


def test_inventor_field():
    (spec,) = name_specs("in", ["辜海彬"], country="CN", max_terms=20)
    assert spec.cql(*W).startswith('in="辜海彬" and ')


def test_quote_escapes():
    assert quote('a"b\\c') == '"a\\"b\\\\c"'
    assert term("leather") == "leather"
    assert term("and") == '"and"'
    assert term("tanning agent") == '"tanning agent"'


def test_names_are_cleaned_and_deduplicated():
    (spec,) = name_specs(
        "pa", ["  陕西科技大学 ", "陕西科技大学", "", "A  B"], country="CN", max_terms=20
    )
    assert spec.values == ("陕西科技大学", "A B")


def test_empty_names_rejected():
    with pytest.raises(QueryError):
        name_specs("pa", ["", "  "], country="CN", max_terms=20)


def test_chunks_respect_term_limit():
    names = [f"公司{i}" for i in range(45)]
    specs = name_specs("pa", names, country="CN", max_terms=20)
    # 20 - pd within - pn=CN = 18 names per chunk
    assert [len(s.values) for s in specs] == [18, 18, 9]
    assert [s.chunk for s in specs] == [0, 1, 2]
    assert sum((s.values for s in specs), ()) == tuple(names)
    for s in specs:
        assert s.cql(*W).count(" or ") + 1 + 2 <= 20


def test_chunk_budget_without_country():
    specs = ipc_specs([f"C14C{i}/00" for i in range(1, 21)], country=None, max_terms=20)
    assert [len(s.values) for s in specs] == [19, 1]


def test_fulltext_with_ipc_restriction():
    (spec,) = fulltext_specs("leather", ["C09D", "D06N"], country="CN", max_terms=20)
    assert spec.cql(*W) == (
        'txt=leather and (ic=C09D or ic=D06N) and pd within "20261001 20261130" and pn=CN'
    )


def test_fulltext_without_ipc():
    (spec,) = fulltext_specs("皮革", None, country="CN", max_terms=20)
    assert spec.cql(*W) == 'txt="皮革" and pd within "20261001 20261130" and pn=CN'


def test_fulltext_ipc_chunks_count_the_text_term():
    specs = fulltext_specs(
        "leather",
        [f"C0{i % 10}D" for i in range(10)] + [f"D0{i % 10}N" for i in range(10)],
        country="CN",
        max_terms=20,
    )
    assert [len(s.values) for s in specs] == [17, 3]


def test_fulltext_requires_text():
    with pytest.raises(QueryError):
        fulltext_specs("  ", None, country="CN", max_terms=20)


def test_country_validation():
    with pytest.raises(QueryError):
        ipc_specs(["C14C"], country="CHN", max_terms=20)
    (spec,) = ipc_specs(["C14C"], country="cn", max_terms=20)
    assert spec.country == "CN"


def test_date_window():
    assert date_window("2026-10-01", "2026-11-30") == W
    with pytest.raises(QueryError):
        date_window("2026-12-01", "2026-11-30")
    with pytest.raises(QueryError):
        date_window("01/10/2026", "2026-11-30")


def test_window_is_independent_of_spec():
    (spec,) = ipc_specs(["C14C"], country="CN", max_terms=20)
    assert 'pd within "20261015 20261015"' in spec.cql(date(2026, 10, 15), date(2026, 10, 15))


def test_split_spec_halves_or_list():
    (spec,) = name_specs("pa", ["a1", "b2", "c3"], country="CN", max_terms=20)
    left, right = split_spec(spec)
    assert (left.values, right.values) == (("a1",), ("b2", "c3"))
    with pytest.raises(QueryError):
        split_spec(left)

import json
from pathlib import Path

import pytest

from epo_ops_mcp.normalize import (
    as_list,
    ipc_matches,
    iso_date,
    kind_from_number,
    kind_matches,
    match_names,
    normalize_document,
    parse_ipc_text,
    parse_search,
    text,
)

FIXTURE = Path(__file__).parent / "fixtures" / "synthetic_cn_search.json"


@pytest.fixture(scope="module")
def result():
    return parse_search(json.loads(FIXTURE.read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def full(result):
    return result.records[0]


@pytest.fixture(scope="module")
def sparse(result):
    return result.records[1]


def test_as_list():
    assert as_list(None) == []
    assert as_list({"a": 1}) == [{"a": 1}]
    assert as_list([1, 2]) == [1, 2]


def test_text_variants():
    assert text({"$": " x "}) == "x"
    assert text({"@lang": "en", "p": [{"$": "a"}, {"$": "b"}]}) == "a\nb"
    assert text({"$": ""}) is None
    assert text({"@lang": "en"}) is None
    assert text({"$": "Agent for <b>leather</b>"}) == "Agent for leather"
    assert text({"$": "particles <100 nm and >5 nm"}) == "particles <100 nm and >5 nm"


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("D06N   3/   00            A I                    ", "D06N3/00"),
        ("H01M  10/  0525            A I", "H01M10/0525"),
        ("C14C   1/   08", "C14C1/08"),
        ("C14C 001/ 08", "C14C1/08"),
        ("garbage", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_ipc_text(raw, code):
    assert parse_ipc_text(raw) == code


def test_ipc_matches():
    assert ipc_matches("C14C3/00", "C14C")
    assert ipc_matches("C14C3/00", "C14C3/00")
    assert not ipc_matches("C14C3/02", "C14C3/00")
    assert not ipc_matches("C14B1/00", "C14C")
    # main group: its own subgroups only, not 13/xx or 31/xx
    assert ipc_matches("C14C3/16", "C14C3")
    assert ipc_matches("C14C3/00", "C14C3")
    assert not ipc_matches("C14C13/00", "C14C3")
    assert not ipc_matches("C14C31/00", "C14C3")


def test_iso_date():
    assert iso_date("20261023") == "2026-10-23"
    assert iso_date("2026102") is None
    assert iso_date(None) is None


def test_total_and_count(result):
    assert result.total == 154
    assert len(result.records) == 3


def test_publication_fields(full):
    assert full.publication_number == "CN122900001A"
    assert full.country == "CN"
    assert full.kind == "A"
    assert full.publication_date == "2026-10-23"
    assert full.application_number == "202610980713"  # docdb, not the original with check digit
    assert full.application_date == "2026-07-02"
    assert full.family_id == "90000001"


def test_title_and_abstract_original_plus_english(full):
    assert full.title == "一种皮革用水性涂饰剂"
    assert full.title_lang == "zh"
    assert full.title_en == "Water-based finishing agent for leather"
    assert full.abstract == "本发明公开了一种水性涂饰剂。\n粒径小于100纳米。"
    assert full.abstract_lang == "zh"
    assert full.abstract_en == "A water-based finishing agent with particles <100 nm."


def test_parties_prefer_original_in_sequence_order(full):
    assert full.applicants == ["陕西科技大学", "示例皮革科技股份有限公司"]
    assert full.inventors == ["张三", "王　五"]
    assert "UNIV SHAANXI SCIENCE & TECH [CN]" in full.applicant_names_all
    assert "陕西科技大学" in full.applicant_names_all


def test_ipc_compact_deduplicated_and_main(full):
    assert full.ipc == ["D06N3/00", "D06N3/14", "C14C13/0525"]
    assert full.ipc_main == "D06N3/00"


def test_single_elements_are_objects_not_lists(sparse):
    # OPS sends one applicant / one IPC / one title as a bare object.
    assert sparse.applicants == ["EXAMPLE MACHINERY CO LTD [CN]"]  # only epodoc available
    assert sparse.ipc == ["C14B1/00"]
    assert sparse.title == "一种皮革削匀机"
    assert sparse.title_en is None


def test_missing_fields_are_null_never_empty_or_omitted(sparse, result):
    bare = result.records[2]
    data = bare.to_dict(include_abstract=True)
    for key in ("title", "abstract", "application_number", "application_date", "ipc_main"):
        assert data[key] is None
    assert data["applicants"] == [] and data["ipc"] == []
    assert set(data) == set(sparse.to_dict(include_abstract=True))
    assert "" not in data.values()


def test_to_dict_without_abstract_keeps_keys_as_null(full):
    data = full.to_dict(include_abstract=False)
    assert data["abstract"] is None and data["abstract_lang"] is None
    assert data["abstract_en"] is None
    assert data["title"] == full.title
    assert "applicant_names_all" not in data


def test_english_only_title_has_no_duplicate():
    rec = normalize_document(
        {
            "@country": "EP",
            "@doc-number": "4400001",
            "@kind": "A1",
            "bibliographic-data": {"invention-title": {"@lang": "en", "$": "Tanning"}},
        }
    )
    assert (rec.title, rec.title_lang, rec.title_en) == ("Tanning", "en", None)
    assert rec.kind_from_number is None


def test_no_invented_zero_padding():
    rec = normalize_document({"@country": "CN", "@doc-number": "1234567", "@kind": "A"})
    assert rec.publication_number == "CN1234567A"


def test_kind_digit_conflict_is_kept_with_warning(result):
    bare = result.records[2]
    assert bare.kind == "A"
    assert bare.kind_from_number == "U"
    assert bare.kind_conflict is True
    assert len(result.warnings) == 1
    assert "CN223900003A" in result.warnings[0]


def test_consistent_kinds_have_no_conflict(full, sparse):
    assert not full.kind_conflict and not sparse.kind_conflict


@pytest.mark.parametrize(
    ("country", "number", "expected"),
    [
        ("CN", "122900001", "A"),
        ("CN", "223900002", "U"),
        ("CN", "308765432", "S"),
        ("CN", "12345", None),
        ("EP", "122900001", None),
    ],
)
def test_kind_from_number(country, number, expected):
    assert kind_from_number(country, number) == expected


def test_kind_matches():
    assert kind_matches("A", ["A"])
    assert kind_matches("A1", ["A"])
    assert not kind_matches("A1", ["A2"])
    assert not kind_matches("U", ["A"])
    assert kind_matches("U", ["A", "U"])
    assert not kind_matches(None, ["A"])


def test_no_results_page():
    empty = parse_search(None)
    assert (empty.total, empty.records, empty.warnings) == (0, [], [])


def test_single_exchange_document_object():
    data = {
        "ops:world-patent-data": {
            "ops:biblio-search": {
                "@total-result-count": "1",
                "ops:search-result": {
                    "exchange-documents": {
                        "exchange-document": {"@country": "CN", "@doc-number": "1", "@kind": "A"}
                    }
                },
            }
        }
    }
    assert [r.publication_number for r in parse_search(data).records] == ["CN1A"]


def test_match_names_exact_and_contains(full):
    names = full.applicant_names_all
    assert match_names(names, ["陕西科技大学", "示例皮革", "辜海彬"]) == {
        "陕西科技大学": "exact",
        "示例皮革": "contains",
    }


def test_match_names_ignores_fullwidth_space_and_case():
    assert match_names(["王　五"], ["王 五"]) == {"王 五": "exact"}
    assert match_names(["ZHANG SAN [CN]"], ["zhang san"]) == {"zhang san": "contains"}


# --- a real OPS response (live probe, 2026-12-09): ic=C14C, CN, October 2026 ----------

REAL = Path(__file__).parent / "fixtures" / "ops_cn_c14c_202610.json"


@pytest.fixture(scope="module")
def real():
    return parse_search(json.loads(REAL.read_text(encoding="utf-8")))


def test_real_response_parses_cleanly(real):
    assert real.total == 34
    assert len(real.records) == 34
    assert real.warnings == []
    kinds = sorted({r.kind for r in real.records})
    assert kinds == ["A", "U"]
    assert not any(r.kind_conflict for r in real.records)


def test_real_record_fields(real):
    rec = next(r for r in real.records if r.publication_number == "CN123005007A")
    d = rec.to_dict(include_abstract=True)
    assert d["publication_date"] == "2026-10-30"
    assert d["application_date"] == "2026-08-17"
    assert d["title"] == "一种低游离双酚酚醛型合成鞣剂及其制备工艺"
    assert d["title_lang"] == "zh"
    assert d["title_en"] is None  # too recent for an English title
    assert d["applicants"] == ["史密特（南京）皮革化学品有限公司"]  # noqa: RUF001 (real full-width parens)
    assert d["ipc"] == ["C14C3/16"]
    # CN abstracts start with "[0001]": the paragraph number is dropped
    assert d["abstract"].startswith("本发明涉及皮革化学品技术领域")


def test_real_secondary_ipc_hit(real):
    # Found by ic=C14C although its first-listed (main) class is elsewhere.
    rec = next(r for r in real.records if r.publication_number == "CN123004737A")
    assert rec.ipc_main == "A23L29/00"
    assert "C14C1/06" in rec.ipc
    assert any(ipc_matches(code, "C14C") for code in rec.ipc)


def test_real_english_only_on_older_documents(real):
    with_en = [r for r in real.records if r.title_en]
    assert 0 < len(with_en) < 5
    assert all(r.publication_date <= "2026-10-02" for r in with_en)

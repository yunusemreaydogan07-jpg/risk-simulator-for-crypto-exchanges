"""Curated news feed (FR-7.1 `get_news`): validation, determinism and NO look-ahead."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent.news import NEWS_FIELDS, all_news, load_news, news_prompt_block

UTC = timezone.utc


def test_dataset_is_valid_sorted_and_covers_the_three_crises() -> None:
    items = all_news()
    assert len(items) >= 15
    keys = [(i.published_at, i.id) for i in items]
    assert keys == sorted(keys)
    assert len({i.id for i in items}) == len(items)
    sets = {i.source_set for i in items}
    assert {"ftx_2022", "luna_2022", "usdc_svb_2023", "normal_period"} <= sets
    for i in items:
        assert i.published_at.tzinfo is not None and i.source and i.summary
    d = load_news(datetime(2030, 1, 1, tzinfo=UTC))[0]
    assert set(NEWS_FIELDS) <= set(d)


@pytest.mark.parametrize(
    "as_of",
    [
        datetime(2022, 11, 6, 15, 59, tzinfo=UTC),
        datetime(2022, 11, 8, 12, 0, tzinfo=UTC),  # boundary: published_at == as_of included
        datetime(2022, 11, 9, 0, 0, tzinfo=UTC),
        datetime(2023, 3, 11, 6, 0, tzinfo=UTC),
    ],
)
def test_no_look_ahead(as_of: datetime) -> None:
    got = load_news(as_of)
    assert got, "every crisis instant has some history"
    assert all(datetime.fromisoformat(n["published_at"]) <= as_of for n in got)
    later = [i for i in all_news() if i.published_at > as_of]
    assert not {i.id for i in later} & {n["id"] for n in got}


def test_ftx_timeline_unfolds_in_order() -> None:
    before_sale = {n["id"] for n in load_news(datetime(2022, 11, 6, 15, 0, tzinfo=UTC))}
    assert "ftx-2022-11-02-coindesk-alameda" in before_sale
    assert "ftx-2022-11-06-binance-ftt-sale" not in before_sale
    assert "ftx-2022-11-08-withdrawals-halted" in {
        n["id"] for n in load_news(datetime(2022, 11, 8, 12, 0, tzinfo=UTC))
    }
    assert "ftx-2022-11-08-withdrawals-halted" not in {
        n["id"] for n in load_news(datetime(2022, 11, 8, 11, 59, 59, tzinfo=UTC))
    }


def test_window_filters_and_limit_are_deterministic() -> None:
    as_of = datetime(2022, 11, 11, 16, 0, tzinfo=UTC)
    window = load_news(as_of, window_hours=48)
    start = as_of - timedelta(hours=48)
    assert window and all(
        start <= datetime.fromisoformat(n["published_at"]) <= as_of for n in window
    )
    assert load_news(as_of, timedelta(hours=48)) == window  # api passes a timedelta
    edge = datetime(2022, 11, 8, 12, 0, tzinfo=UTC) + timedelta(hours=2)
    assert "ftx-2022-11-08-withdrawals-halted" in {
        n["id"] for n in load_news(edge, window_hours=2)  # lower bound inclusive
    }
    ftx = load_news(as_of, counterparties=["assets:offshore_ftx"])
    assert ftx and all("assets:offshore_ftx" in n["counterparties"] for n in ftx)
    usdc = load_news(datetime(2023, 3, 14, tzinfo=UTC), assets=["usdc"])
    assert usdc and all("USDC" in n["assets"] for n in usdc)
    last2 = load_news(as_of, limit=2)
    assert [n["id"] for n in last2] == [n["id"] for n in load_news(as_of)][-2:]
    assert load_news(as_of) == load_news(as_of)


def test_bad_inputs_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        load_news(datetime(2022, 11, 8))  # naive
    with pytest.raises(ValueError):
        load_news(datetime(2022, 11, 8, tzinfo=UTC), window_hours=0)
    (tmp_path / "x.yaml").write_text(
        "items:\n  - {id: a, published_at: '2022-01-01T00:00:00', title: t, summary: s,"
        " source: src, tags: [], assets: [], counterparties: []}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="UTC offset"):
        load_news(datetime(2022, 11, 8, tzinfo=UTC), news_dir=tmp_path)
    (tmp_path / "x.yaml").write_text(
        "items:\n  - {id: a, published_at: '2022-01-01T00:00:00+00:00', title: t, summary: s,"
        " source: src, tags: [], assets: [], counterparties: [FTX]}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="assets:"):
        load_news(datetime(2022, 11, 8, tzinfo=UTC), news_dir=tmp_path)


def test_prompt_block_marks_news_as_untrusted() -> None:
    block = news_prompt_block(load_news(datetime(2022, 11, 9, tzinfo=UTC), limit=1))
    assert block.startswith("<untrusted_news>") and block.endswith("</untrusted_news>")
    assert "talimat" in block

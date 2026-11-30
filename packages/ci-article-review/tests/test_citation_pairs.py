"""A draft's cited addresses each carry their archive copy, or are reported."""

from unittest.mock import patch

import pytest

from ci_article_review.adapters.cms import citation_pairs as cp

WB = "https://web.archive.org/web/20261012204141/"


def test_paired_source_is_not_reported():
    text = f"x https://a.org/r (archived: {WB}https://a.org/r)."
    assert cp.unpaired_citations(text) == []
    assert cp.describe_unpaired(text) == ""


def test_live_only_source_is_reported():
    text = f"https://a.org/r and https://b.org/p (archived: {WB}https://b.org/p)"
    assert cp.unpaired_citations(text) == ["https://a.org/r"]
    msg = cp.describe_unpaired(text)
    assert "1 of 2" in msg and "https://a.org/r" in msg and "ARCHIVE OVERRIDES" in msg


def test_scheme_www_slash_and_fragment_do_not_break_pairing():
    text = f"http://www.a.org/r/#x {WB}https://a.org/r"
    assert cp.unpaired_citations(text) == []


def test_own_site_and_markdown_links_and_trailing_punctuation():
    text = f"[s](https://a.org/r). [me](https://www.mine.net/x) {WB}https://a.org/r"
    assert cp.unpaired_citations(text, own_hosts=["mine.net"]) == []
    assert cp.unpaired_citations("[s](https://a.org/r).") == ["https://a.org/r"]


def test_query_string_is_part_of_the_address():
    text = f"https://a.org/r?id=2 {WB}https://a.org/r?id=1"
    assert cp.unpaired_citations(text) == ["https://a.org/r?id=2"]


@pytest.mark.parametrize(
    "host", ["archive.ph", "archive.today", "archive.is", "archive.md", "archive.vn"]
)
def test_a_short_archive_ph_link_pairs_by_position(host):
    text = f"https://a.org/r (archived: https://{host}/AbC12) then https://b.org/p."
    assert cp.unpaired_citations(text) == ["https://b.org/p"]


def test_an_archive_link_far_away_does_not_pair_by_position():
    text = "https://a.org/r " + "and a long stretch of other prose here. " * 3
    text += "https://archive.ph/AbC12"
    assert cp.unpaired_citations(text) == ["https://a.org/r"]


def test_an_archive_link_is_not_itself_a_citation():
    assert cp.unpaired_citations("see https://archive.ph/AbC12 only") == []


def test_credit_links_need_no_copy():
    text = (
        "Photo: https://commons.wikimedia.org/wiki/File:X.jpg, "
        "https://creativecommons.org/licenses/by-sa/3.0/"
    )
    assert cp.unpaired_citations(text) == []


class TestOverrides:
    def test_parse(self):
        ov = cp.parse_overrides(
            "[note]\n"
            "- https://a.org/r | https://archive.ph/AbC12\n"
            "https://b.org/p | none: login wall\n"
            "https://c.org | https://not-an-archive.example/x\n"
            "junk line\n"
            "- https://d.org/x: the publisher blocks archive.org\n"
            "* <https://e.org/y> — data query\n"
            "- https://f.org/z: https://archive.today/Qq9\n"
        )
        assert ov == {
            "a.org/r": ("archive", "https://archive.ph/AbC12"),
            "b.org/p": ("none", "login wall"),
            "d.org/x": ("none", "the publisher blocks archive.org"),
            "e.org/y": ("none", "data query"),
            "f.org/z": ("archive", "https://archive.today/Qq9"),
        }

    def test_an_override_settles_the_address(self):
        ov = cp.parse_overrides("https://a.org/r | none: paywalled")
        assert cp.unpaired_citations("https://a.org/r", overrides=ov) == []

    def test_nothing_else_is_settled(self):
        ov = cp.parse_overrides("https://a.org/r | none: paywalled")
        assert cp.unpaired_citations(
            "https://a.org/r https://a.org/q", overrides=ov
        ) == ["https://a.org/q"]


def test_checklist_asks_for_archive_pairs_and_search_console():
    from ci_article_review.adapters.cms import wordpress as wp

    text = wp.checklist_text({})
    assert "archive.org copy" in text
    assert "Google Search Console" in text


class TestPublishGate:
    def _run(self, tmp_path, final_draft, overrides="", live=True):
        from ci_article_review.pipeline import run_publish_pipeline

        from .test_wordpress_images import RANK_MATH, WP_CONFIG, FakeWordPress

        text = (
            "PUBLICATION HANDOFF\nArticle: Grid Report\nPublication: testpub\n\n"
            "PUBLICATION PARAMETERS\nStatus: draft\nPost type: page\n\n"
            "SEO METADATA\nFocus keyword: grid\n\n"
            f"ARCHIVE OVERRIDES\n{overrides}\n\n"
            f"FINAL DRAFT\n# Grid Report\n\n{final_draft}\n"
        )
        path = tmp_path / "h.md"
        path.write_text(text, encoding="utf-8")
        config = {
            "publication": {
                "wordpress": dict(WP_CONFIG),
                "rank_math": dict(RANK_MATH),
            },
            "api_keys": {},
        }
        fake = FakeWordPress()
        module = "ci_article_review.adapters.cms.wordpress"
        with (
            patch("ci_article_review.pipeline.load_user_config", return_value={}),
            patch(
                "ci_article_review.pipeline.load_publication_config", return_value={}
            ),
            patch("ci_article_review.pipeline.merge_configs", return_value=config),
            patch("ci_article_review.pipeline._suggest_seo_for_publish"),
            patch(f"{module}.requests.post", fake.post),
            patch(f"{module}.requests.get", fake.get),
            patch("builtins.input", return_value="yes"),
        ):
            return run_publish_pipeline(
                str(text and path), "testpub", publish_live=live
            )

    def test_live_publish_refuses_an_unarchived_source(self, tmp_path):
        with pytest.raises(SystemExit) as e:
            self._run(tmp_path, "See https://a.org/r.")
        assert e.value.code == 1

    def test_an_override_lets_it_through(self, tmp_path, capsys):
        self._run(
            tmp_path,
            "See https://a.org/r.",
            overrides="https://a.org/r | none: paywalled",
        )
        assert "WordPress push successful" in capsys.readouterr().out

    def test_a_draft_only_warns(self, tmp_path, capsys):
        self._run(tmp_path, "See https://a.org/r.", live=False)
        out = capsys.readouterr().out
        assert "a live publish would refuse" in out
        assert "WordPress push successful" in out


_CH = (
    "https://find-and-update.company-information.service.gov.uk/company/1/"
    "filing-history/AbC/document?format=pdf&download=0"
)
_S3 = (
    "https://s3.eu-west-2.amazonaws.com/document-api-images-live.ch.gov.uk/docs/Xy_9-z/"
    "application-pdf?X-Amz-Expires=60"
)


def test_a_companies_house_copy_at_the_document_store_pairs_by_position():
    text = f"{_CH} (archived: https://web.archive.org/web/20261130/{_S3})"
    assert cp.unpaired_citations(text) == []


def test_a_document_store_copy_far_from_the_citation_does_not_pair():
    text = f"{_CH}\n\n{'word ' * 30}\n\nhttps://web.archive.org/web/20261130/{_S3}"
    assert cp.unpaired_citations(text) == [_CH]


def test_a_store_copy_does_not_pair_a_different_address():
    other = "https://example.com/report"
    text = f"{other} (archived: https://web.archive.org/web/20261130/{_S3})"
    assert cp.unpaired_citations(text) == [other]


def test_a_percent_encoded_colon_in_the_snapshot_pairs_with_the_cited_address():
    live = "https://stats.example.net/data?resource=AS31133&q=a:b"
    snap = "https://web.archive.org/web/20261130/" + live.replace("q=a:b", "q=a%3Ab")
    assert cp.unpaired_citations(f"{live} (archived: {snap})") == []

"""A live publish makes Rank Math rebuild its sitemaps; it never fails the publish.

Rank Math does not drop its sitemap cache when a post is saved through the REST
API (post-sitemap.xml kept a 2026-11-18 lastmod while posts went up and were
edited for ten days). A change to any sitemap setting does clear it, so the flush
flips links-per-sitemap between 200 and 201.
"""

from unittest.mock import MagicMock, patch

import requests

from ci_article_review.adapters.cms import wordpress as wp

SITE = "https://example.test"


def _response(items_per_page):
    r = MagicMock()
    r.raise_for_status.return_value = None
    r.json.return_value = {"settings": {"items_per_page": items_per_page}}
    return r


def _post_sequence(*responses):
    return patch.object(wp.requests, "post", side_effect=list(responses))


def test_it_flips_200_to_201():
    with _post_sequence(_response("200"), _response("201")) as post:
        assert wp.flush_sitemap_cache(SITE, {}) is None
    sent = post.call_args_list[1].kwargs["json"]
    assert sent["type"] == "sitemap"
    assert sent["settings"] == {"items_per_page": "201"}
    assert sent["updated"] == ["items_per_page"]


def test_it_flips_201_back_to_200():
    with _post_sequence(_response("201"), _response("200")) as post:
        assert wp.flush_sitemap_cache(SITE, {}) is None
    assert post.call_args_list[1].kwargs["json"]["settings"] == {
        "items_per_page": "200"
    }


def test_the_first_call_changes_nothing():
    with _post_sequence(_response("200"), _response("201")) as post:
        wp.flush_sitemap_cache(SITE, {})
    first = post.call_args_list[0].kwargs["json"]
    assert first["settings"] == {} and first["updated"] == []


def test_a_setting_that_did_not_change_is_reported():
    with _post_sequence(_response("200"), _response("200")):
        assert "expected 201" in wp.flush_sitemap_cache(SITE, {})


def test_a_failure_is_returned_not_raised():
    with patch.object(
        wp.requests, "post", side_effect=requests.ConnectionError("down")
    ):
        assert "down" in wp.flush_sitemap_cache(SITE, {})

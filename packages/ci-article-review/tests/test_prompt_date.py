"""Every review call tells the model today's date (prompt_date.py)."""

import ast
import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

import ci_article_review
from ci_article_review.pipeline import _DOMAIN_PROMPTS, _run_domain
from ci_article_review.prompt_date import date_block, dated

SRC = Path(ci_article_review.__file__).parent

#: Sends a fixed "reply with JSON" probe to test a key. It reviews nothing.
NOT_A_REVIEW = {"probe.py", "check.py"}


def _sent_system(domain, prompt_str=None, pipeline_cfg=None):
    sent = {}

    def _fake_call(name, system, user, api_key, **kwargs):
        sent.update(system=system, user=user)
        return {"raw": "{}"}

    with patch("ci_article_review.pipeline.llm.call_provider", side_effect=_fake_call):
        _run_domain(
            "openai",
            domain,
            "draft",
            {"title": "T"},
            {},
            {"openai": {"api_key": "k"}},
            pipeline_cfg or {},
            {"openai": {}},
            prompt_str=prompt_str,
        )
    return sent


def test_the_block_names_the_date_in_words_and_iso():
    block = date_block(datetime.date(2026, 12, 9))
    assert "December 9, 2026 (2026-12-09)" in block


def test_the_prompt_itself_is_kept_whole():
    assert dated("DO THE TASK").endswith("DO THE TASK")


@pytest.mark.parametrize("domain", sorted(_DOMAIN_PROMPTS))
def test_every_domain_is_told_today(domain):
    assert _sent_system(domain)["system"].startswith(date_block())


def test_a_custom_domain_is_told_today():
    sent = _sent_system("mine", prompt_str="CUSTOM")
    assert sent["system"] == date_block() + "CUSTOM"


def test_the_cache_layout_keeps_the_date():
    sent = _sent_system("red_team", pipeline_cfg={"prompt_cache_layout": True})
    assert date_block() in sent["user"]


def test_no_model_call_in_the_package_skips_the_date():
    """A new call site that forgets ``dated`` fails here.

    pipeline.py builds its prompt in steps, so there the argument is a name;
    the domain tests above cover what that name holds.
    """
    undated, seen = [], 0
    for path in sorted(SRC.rglob("*.py")):
        if path.name in NOT_A_REVIEW:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            called = getattr(node.func, "attr", getattr(node.func, "id", None))
            if called not in ("call_provider", "call_text"):
                continue
            seen += 1
            system = node.args[1]
            is_dated = (
                isinstance(system, ast.Call)
                and getattr(system.func, "id", None) == "dated"
            )
            if not is_dated and path.name != "pipeline.py":
                undated.append(f"{path.name}:{node.lineno}")
    assert seen >= 5
    assert undated == []

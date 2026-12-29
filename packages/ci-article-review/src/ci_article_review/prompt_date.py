"""Tell a model today's date.

A model answers from training data that stops at some past day and is not told
that time has moved on. A draft about something that happened after that day then
reads to it as invented, and the review reports a true event as a factual error.
Search does not fix this alone: most passes run without it, and a pass that has
it still has to think a search is worth making.

Every review call goes through ``dated`` rather than the prompt files carrying a
placeholder, so a custom domain's prompt gets the date too.
"""

import datetime


def date_block(today: datetime.date | None = None) -> str:
    today = today or datetime.date.today()
    # Built by hand: %-d is not portable to Windows, and %B follows the locale.
    month = (
        "January February March April May June July August September "
        "October November December"
    ).split()[today.month - 1]
    return (
        f"TODAY'S DATE: {month} {today.day}, {today.year} ({today.isoformat()}).\n"
        "Your training data ends before this date, so events the text describes may "
        "be newer than anything you know. Not recognising an event, or finding it "
        "surprising, is not evidence that it is false, invented or in the future. "
        "Compare dates with today's date above, not with your training data. Say "
        "that a recent event did not happen only if a source you opened says so; "
        "otherwise treat it as something you could not verify.\n\n"
    )


def dated(system_prompt: str) -> str:
    """``system_prompt`` with today's date ahead of it."""
    return date_block() + system_prompt

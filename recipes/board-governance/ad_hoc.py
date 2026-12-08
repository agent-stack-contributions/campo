"""Handle meetings opened in Zulip without the weekly agenda."""

from typing import Any

from control import load, output, require, store, text

HEADERS = {"Convene board", "Call board vote", "Board minutes", "Close board"}


def header_of(content: str) -> str:
    """Return the first line, tolerating Markdown emphasis on `Board minutes`."""
    first = content.strip().partition("\n")[0].strip()
    # Secretaries often format the minutes heading as `**Board minutes**`,
    # `# Board minutes`, or `Board minutes:`. Normalize only that header so
    # meeting-authority commands stay exact.
    if (
        first.lstrip("#").strip().strip("*_").strip().rstrip(":").strip()
        == "Board minutes"
    ):
        return "Board minutes"
    return first


# Short prompts and follow-ups keep the request focused. Minutes get twice the
# space to record several views. Before raising these budgets, check Zulip's
# message limit with headers and verify that Paperclip keeps the minutes link.
BRIEF_LIMIT = 4000
MINUTES_LIMIT = 8000
FOLLOWUP_PREFIX = "commitment-meeting-"


def meeting(db: Any, board: Any, actor: str, message: Any, now: Any) -> Any:
    from board_governance import fields, read

    layout = board.layout
    require("meeting_secretary_id" in layout, "ad hoc board meetings are disabled")
    require(message.get("stream_id") == layout["channel"], "use the board channel")
    header = header_of(message["content"])
    _, _, body = message["content"].strip().partition("\n")
    topic = message["subject"]
    key = read(db, "board-meeting-topic", topic)
    conveners = {"chair", layout["meeting_lead"]}
    if header == "Convene board":
        require(actor in conveners, "only the chair or lead can convene a meeting")
        require(key is None, "start a new topic for each meeting")
        title, _, brief = body.partition("\n\n")
        require(title.startswith("Title: "), "give the meeting a title and brief")
        session = {
            "id": f"meeting-{message['id']}",
            "ad_hoc": True,
            "topic": topic,
            "root": int(message["id"]),
            "title": text(title.removeprefix("Title: "), 100),
            "brief": text(brief, BRIEF_LIMIT),
            "agenda": [],
            "state": "open",
        }
        store(db, "board-meeting-topic", topic, session["id"])
        store(db, "board-session", session["id"], session)
        return session

    require(key is not None, "there is no ad hoc meeting in this topic")
    session = load(db, "board-session", key)
    require(session["state"] == "open", "the meeting is closed")
    if header == "Call board vote":
        require(
            actor in conveners | board.heads,
            "only a board member can call a vote",
        )
        return board.open_motion(db, vote_item(db, session, actor, message), now, 1)
    if header == "Board minutes":
        require(
            message["sender_id"] == layout["meeting_secretary_id"],
            "minutes must come from the secretary",
        )
        session["minutes"] = text(body, MINUTES_LIMIT)
        session["minutes_message"] = int(message["id"])
    else:
        require(actor in conveners, "only the chair or lead can close a meeting")
        values = fields(
            message["content"],
            header,
            {"Follow-up", "Assign to", "Description"},
            set(),
        )
        close(db, board, session, values)
    store(db, "board-session", key, session)
    return session


def vote_item(db: Any, session: Any, actor: str, message: Any) -> dict[str, Any]:
    from board_governance import ALTERNATIVE_LIMIT, MOTION_LIMIT, fields

    values = fields(
        message["content"], "Call board vote", {"Motion", "Alternative"}, {"Motion"}
    )
    item = {
        "id": f"item-{message['id']}",
        "message": int(message["id"]),
        "week": session["id"],
        "title": session["title"],
        "topic": session["topic"],
        "owner": actor,
        "question": session["brief"],
        "ad_hoc": True,
        "motion": text(values["Motion"], MOTION_LIMIT),
        "alternatives": text(values["Alternative"], ALTERNATIVE_LIMIT)
        if values.get("Alternative")
        else "",
        "route": "none",
        "affected": [],
        "arguments": {},
        "review": "",
        "success": "",
        "state": "scheduled",
    }
    session["agenda"].append({"id": item["id"], "topic": session["topic"]})
    store(db, "board-session", session["id"], session)
    return item


def close(db: Any, board: Any, session: Any, fields: dict[str, str]) -> None:
    from board_governance import topic_link

    require("minutes" in session, "ask the secretary for minutes before closing")
    require(
        all(
            load(db, "board-item", entry["id"])["state"] != "scheduled"
            for entry in session["agenda"]
        ),
        "a vote is still open",
    )
    if fields:
        require(
            set(fields) == {"Follow-up", "Assign to", "Description"},
            "supply a follow-up title, assignee and description together",
        )
        assignee = board.policy["actors"].get(fields["Assign to"], {})
        require(
            assignee.get("paperclip_agent_id") is not None,
            "assign the follow-up to a board member with a Paperclip identity",
        )
        title = text(fields["Follow-up"], 100)
        notes = text(fields["Description"], BRIEF_LIMIT)
        url = topic_link(
            board.layout["web_url"],
            board.layout["channel"],
            session["topic"],
            session["minutes_message"],
        )
        output(
            db,
            FOLLOWUP_PREFIX + session["id"],
            title,
            f"{notes}\n\nPrivate board minutes: {url}",
        )
        session["assignee"] = assignee["paperclip_agent_id"]
    session["state"] = "closed"

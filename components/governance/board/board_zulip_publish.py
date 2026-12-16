"""Zulip publication helpers for board meetings, motions, and minutes."""

from __future__ import annotations

from contextlib import closing
from typing import TYPE_CHECKING, Any

from ad_hoc import FOLLOWUP_PREFIX
from board_spec import topic_link

if TYPE_CHECKING:
    from board_zulip import ZulipAuthority


def publish(authority: ZulipAuthority) -> Any:
    channel = authority.layout["channel"]
    items = {item["id"]: item for item in authority.project("board-item")}
    motions = authority.project("board-motion")
    publish_motions(authority, channel, motions)
    publish_meetings(authority, channel)
    publish_minutes(authority, channel, items, motions)


def publish_meetings(authority: ZulipAuthority, channel: int) -> None:
    for session in authority.project("board-session"):
        if not session.get("ad_hoc"):
            continue
        key = session["id"]
        if session["state"] == "open" and not authority.saved(
            "board-publication", f"{key}:open"
        ):
            lead = authority.layout["meeting_lead"]
            roster = authority.control.policy["actors"]
            heads = ", ".join(
                f"{roster[seat]['name']} (Zulip ID {authority.users[seat]})"
                for seat in sorted(authority.governance.heads)
            )
            secretary = authority.layout["meeting_secretary_id"]
            seat = authority.layout["accounts"][str(secretary)]
            name = roster[seat]["name"]
            message = authority.post(
                channel,
                session["topic"],
                f"{mention(authority, lead)} Please lead this discussion. Invite the "
                f"heads to respond here: {heads}. Use a Zulip mention when asking "
                "someone to take a turn. Ask the secretary for minutes when ready "
                f"to close: {name} (Zulip ID {secretary}).",
            )
            authority.write("board-publication", f"{key}:open", message)
        if session["state"] == "closed" and not authority.saved(
            "board-publication", f"{key}:minutes"
        ):
            publish_meeting_close(authority, channel, session)


def mention(authority: ZulipAuthority, seat: str) -> str:
    name = authority.control.policy["actors"][seat]["name"]
    return f"@**{name}|{authority.users[seat]}**"


def publish_meeting_close(
    authority: ZulipAuthority, channel: int, session: dict[str, Any]
) -> None:
    key = session["id"]
    url = topic_link(
        authority.layout["web_url"],
        channel,
        session["topic"],
        session["minutes_message"],
    )
    body = f"**Meeting closed** · [Secretary's minutes]({url})"
    if "assignee" in session:
        with closing(authority.control.connect()) as db:
            delivered = db.execute(
                "SELECT delivered FROM outbox WHERE id=?",
                (FOLLOWUP_PREFIX + key,),
            ).fetchone()
        if not delivered or not delivered[0]:
            return
        issue = delivered[0]
        body += f" · [Paperclip {issue}]({authority.paperclip}/issues/{issue})"
    message = authority.post(channel, session["topic"], body)
    authority.write("board-publication", f"{key}:minutes", message)


def publish_motions(
    authority: ZulipAuthority, channel: int, motions: list[dict[str, Any]]
) -> None:
    for motion in motions:
        state = motion["state"]
        marker = f"{motion['id']}:{state}"
        if authority.saved("board-publication", marker):
            continue
        if state == "voting":
            body = (
                f"**Motion**\n\n{motion['motion']}\n\n**Alternative**\n\n{motion['alternatives']}\n\n"
                "Standing heads can post `Vote approve`, `Vote decline` or `Vote abstain` on its own line "
                f"in a separate message. The board needs {authority.governance.approvals_required} approvals. "
                f"Voting closes when all {len(authority.governance.heads)} heads vote or at {motion['deadline']}."
            )
            if motion["week"].startswith("meeting-"):
                discussion = topic_link(
                    authority.layout["web_url"], channel, motion["topic"]
                )
                head_mentions = " ".join(
                    mention(authority, seat)
                    for seat in sorted(authority.governance.heads)
                )
                body += f"\n\n{head_mentions}\n[Meeting discussion]({discussion})"
        elif state == "superseded":
            body = f"**Superseded.** {motion['amendment_reason']} Please vote in the new revision."
        else:
            roster = authority.control.policy["actors"]
            votes = {row["seat"]: row["vote"] for row in motion["ballots"]}
            ballots = "\n".join(
                f"- {roster[seat]['name']} · {votes.get(seat, 'no ballot')}"
                for seat in sorted(roster)
                if seat in authority.layout["standing_heads"]
            )
            body = (
                f"**Decision · {state.capitalize()}**\n\n"
                f"{motion['motion']}\n\n{ballots}"
            )
            if state == "owner decision":
                body += "\n\nThe board recommends this proposal. It still requires the owner's decision."
            if motion.get("owner_reason"):
                body += f"\n\n**Owner's reason**\n\n{motion['owner_reason']}"
        message = authority.post(channel, motion["vote_topic"], body)
        authority.write("board-publication", marker, message)


def publish_minutes(
    authority: ZulipAuthority,
    channel: int,
    items: dict[str, Any],
    motions: list[dict[str, Any]],
) -> None:
    for session in authority.project("board-session"):
        marker = f"{session['id']}:minutes"
        if (
            session.get("ad_hoc")
            or session["state"] != "closed"
            or authority.saved("board-publication", marker)
        ):
            continue
        decisions = []
        pending = False
        for entry in session["agenda"]:
            item = items[entry["id"]]
            latest = next(
                (
                    motion
                    for motion in reversed(motions)
                    if motion["item"] == item["id"] and motion["week"] == session["id"]
                ),
                None,
            )
            if latest:
                url = topic_link(
                    authority.layout["web_url"], channel, latest["vote_topic"]
                )
                line = f"- [{item['title']}]({url}) · {latest['state']}"
                action = authority.saved("board-action", latest["id"])
                if action:
                    with closing(authority.control.connect()) as db:
                        delivered = db.execute(
                            "SELECT delivered FROM outbox WHERE id=?",
                            (f"commitment-board-{latest['id']}",),
                        ).fetchone()
                    if (
                        action["state"] == "approved"
                        or not delivered
                        or not delivered[0]
                    ):
                        pending = True
                    else:
                        issue = f"[{delivered[0]}]({authority.paperclip}/issues/{delivered[0]})"
                        line += f" · {issue} · {action['state']}: {action['result']}"
                decisions.append(line)
            else:
                decisions.append(
                    f"- {item['title']} · {item.get('discussion_outcome', 'discussion complete')}"
                )
        if pending:
            continue
        body = "**Final decisions and follow-ups**\n\n" + (
            "\n".join(decisions) or "No items were ready for the board."
        )
        post = authority.post(channel, session["topic"], body)
        if session["agenda"]:
            page = topic_link(
                authority.layout["web_url"], channel, session["topic"], post
            )
            authority.dm(
                authority.users["chair"],
                f"[Board decisions and follow-ups]({page})\n\n" + "\n".join(decisions),
            )
        authority.write("board-publication", marker, post)

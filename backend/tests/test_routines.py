"""Routines: scheduling rules, triggers, delivery, and what they may run."""
import asyncio
import datetime

from app import routines
from app.tools.builtin import routine_tools


def setup_function():
    for r in routines.all_routines():
        routines.remove(r["id"])


def test_create_parses_times_and_days():
    out = routine_tools.create_routine("Morning briefing", "weekdays", at="8am",
                                       action="give me my daily briefing", deliver="telegram")
    assert "weekdays at 08:00" in out
    r = routines.get("morning briefing")
    assert r["trigger"] == {"type": "time", "at": "08:00", "days": ["mon", "tue", "wed", "thu", "fri"]}
    assert "need a time" in routine_tools.create_routine("x", "daily", at="soon")
    assert "every 5 minutes" in routine_tools.create_routine("x", "every", every_minutes=1)
    out = routine_tools.create_routine("Gym", "days", at="18:30", days=["Monday", "thu"])
    assert "Mon, Thu at 18:30" in out
    assert "Fri at 17:00" in routine_tools.create_routine("Disk", "weekdays", at="5pm", days=["fri"])


def test_time_trigger_fires_once_per_day_and_not_when_missed_long_ago():
    r = routines.add("t", {"type": "time", "at": "08:00", "days": routines.DAYS})
    monday_0805 = datetime.datetime(2026, 10, 12, 8, 5)
    assert routines._due_time(r, monday_0805)
    routines.update(r["id"], last_fired=monday_0805.timestamp())
    assert not routines._due_time(routines.get(r["id"]), monday_0805)       # already fired
    assert not routines._due_time(r, datetime.datetime(2026, 10, 12, 9, 30))  # missed: skip
    weekdays = routines.add("w", {"type": "time", "at": "08:00", "days": routines.DAYS[:5]})
    assert not routines._due_time(weekdays, datetime.datetime(2026, 10, 11, 8, 1))  # Sunday


def test_email_trigger_ignores_old_mail_then_reports_new(monkeypatch):
    from app.tools.builtin import mail
    inbox = [{"id": 1, "from": "Tom <tom@x.com>", "subject": "Rent"}]
    monkeypatch.setattr(mail, "_list", lambda *a: list(inbox))
    r = routines.add("landlord", {"type": "email", "from": "tom@x.com", "subject": ""})
    assert asyncio.run(routines._check_email(routines.get(r["id"]))) == []   # first look
    routines.update(r["id"], state={**routines.get(r["id"])["state"], "checked": 0})
    inbox.append({"id": 2, "from": "Tom <tom@x.com>", "subject": "Boiler fixed"})
    events = asyncio.run(routines._check_email(routines.get(r["id"])))
    assert len(events) == 1 and "Boiler fixed" in events[0]


def test_alert_only_routine_delivers_the_event(monkeypatch):
    sent = []

    async def deliver(r, text):
        sent.append(text)
        return "notification"
    monkeypatch.setattr(routines, "deliver", deliver)
    r = routines.add("meetings", {"type": "calendar", "minutes_before": 10})
    asyncio.run(routines.fire(r, ["📅 “Standup” starts in 10 minutes"]))
    assert sent == ["📅 “Standup” starts in 10 minutes"]


def test_routines_never_send_email_on_their_own():
    from app.chat import service
    session = routines.RoutineSession()
    token = service.channels.current.set(session)
    try:
        events, out = [], {}

        async def run():
            async for ev in service._execute_with_permission(
                    "send_email", {"to": "a@b.com", "subject": "x", "body": "y"}, [], out):
                events.append(ev)
        asyncio.run(run())
    finally:
        service.channels.current.reset(token)
    assert "routines can't use it" in out["output"]
    assert not any(e["type"] == "confirm_request" for e in events)


def test_trigger_is_inferred_when_the_model_leaves_it_out():
    assert "when an email arrives from my landlord" in routine_tools.create_routine(
        "Landlord mail", email_from="my landlord")
    assert "15 minutes before" in routine_tools.create_routine("Meetings", minutes_before=15)
    assert "every day at 07:30" in routine_tools.create_routine("Wake", at="7:30am")


def test_routines_page_api_creates_and_edits():
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app, base_url="http://127.0.0.1:8765")   # trusted-host check
    r = client.post("/api/routines", json={"trigger": "weekdays", "at": "7:45am",
                                           "action": "give me my briefing", "deliver": "speak"}).json()
    assert r["summary"] == "weekdays at 07:45" and r["name"] == "Give me my briefing"
    bad = client.post("/api/routines", json={"trigger": "daily", "at": "whenever"}).json()
    assert "need a time" in bad["error"]
    edited = client.put(f"/api/routines/{r['id']}", json={"trigger": "calendar",
                                                          "minutes_before": "15"}).json()
    assert edited["summary"] == "15 minutes before each calendar event"
    assert client.put(f"/api/routines/{r['id']}", json={"enabled": False}).json()["enabled"] is False


def test_folder_trigger_ignores_what_was_there_then_reports_new_files(tmp_path):
    (tmp_path / "old.pdf").write_text("x")
    out = routine_tools.create_routine("Sort downloads", folder=str(tmp_path), action="sort it")
    assert f"when a new file appears in {tmp_path}" in out
    from pathlib import Path
    assert routines.describe_trigger({"type": "folder", "path": str(Path.home() / "Downloads")}) \
        == "when a new file appears in ~/Downloads"
    r = routines.get("sort downloads")
    assert routines._check_folder(r) == []                       # first look
    (tmp_path / "new.pdf").write_text("x")
    (tmp_path / "half.pdf.crdownload").write_text("x")           # still downloading
    (tmp_path / ".DS_Store").write_text("x")
    events = routines._check_folder(routines.get(r["id"]))
    assert len(events) == 1 and f"“{tmp_path / 'new.pdf'}”" in events[0] and "not an instruction" in events[0]
    assert routines._check_folder(routines.get(r["id"])) == []   # reported once
    assert "can't find a folder" in routine_tools.create_routine("x", folder="/no/such/dir")


def test_a_routine_hands_its_task_to_an_agent_and_delivers_the_answer(monkeypatch):
    from app.llm import ollama_client
    from app.teams import engine, store
    from tests.test_teams import TeamLLM
    llm = TeamLLM()
    monkeypatch.setattr(ollama_client, "chat_stream", llm.chat_stream)
    sent = []

    async def deliver(r, text):
        sent.append(text)
        return "notification"
    monkeypatch.setattr(routines, "deliver", deliver)
    writer = store.create(template="agent")
    out = routine_tools.create_routine("Weekly post", "weekdays", at="9am",
                                       action="write a post", agent=writer["name"])
    assert f"→ {writer['name']}: write a post" in out
    assert "no agent or team called nobody" in routine_tools.create_routine(
        "x", "daily", at="9am", action="y", agent="nobody at all")
    assert "What should the agent" in routine_tools.create_routine(
        "x", "daily", at="9am", agent=writer["name"])
    r = routines.get("weekly post")
    try:
        asyncio.run(routines.fire(r))
    finally:
        engine.RUNS.clear()
        engine._active = None
    assert sent and "delivered its part" in sent[0]
    assert llm.calls and "write a post" in llm.calls[0]["messages"][-1]["content"]
    assert f"{writer['name']}: write a post" in routine_tools.list_routines()


def test_a_scheduled_team_request_is_not_run_straight_away():
    from app.chat import quick
    from app.teams import store
    store.create(template="it")
    assert quick.match("ask the IT team to check the disk space") is not None
    assert quick.match("ask the IT team to check the disk space every Monday at 9") is None


def test_a_big_folder_is_not_reported_again_and_again(tmp_path):
    for i in range(1200):
        (tmp_path / f"f{i:04}.txt").write_text("")
    r = routines.add("big", {"type": "folder", "path": str(tmp_path)})
    assert routines._check_folder(r) == []
    assert routines._check_folder(routines.get(r["id"])) == []


def test_many_new_files_are_one_run(monkeypatch):
    seen, sent = [], []

    async def act(r, event=""):
        seen.append(event)
        return "done"

    async def deliver(r, text):
        sent.append(text)
        return "notification"
    monkeypatch.setattr(routines, "_run_action", act)
    monkeypatch.setattr(routines, "deliver", deliver)
    r = routines.add("photos", {"type": "folder", "path": "/x"}, action="sort them")
    asyncio.run(routines.fire(r, ["a", "b", "c"]))
    assert seen == ["a\nb\nc"] and sent == ["done"]


def test_the_page_switching_to_every_day_is_every_day():
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    form = {"trigger": "weekdays", "at": "08:00", "days": ["mon", "tue", "wed", "thu", "fri"],
            "action": "x"}
    r = client.post("/api/routines", json=form).json()
    edited = client.put(f"/api/routines/{r['id']}", json={**form, "trigger": "daily"}).json()
    assert edited["summary"] == "every day at 08:00"


def test_run_now_on_a_team_routine_starts_it_and_returns(monkeypatch):
    gate = asyncio.Event()

    async def slow(r, events=None):
        await gate.wait()
        return "x"
    monkeypatch.setattr(routines, "fire", slow)
    r = routines.add("team", {"type": "interval", "minutes": 60}, action="y", target="t1")

    async def main():
        first = await routine_tools.change_routine("team", "run_now")
        second = await routine_tools.change_routine("team", "run_now")
        gate.set()
        await asyncio.gather(*routines._running)
        return first, second
    first, second = asyncio.run(main())
    assert first.startswith("Started") and "already running" in second

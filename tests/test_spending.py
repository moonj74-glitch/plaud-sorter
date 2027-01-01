"""Paying once, staying inside the caps, and never losing a paid answer. Made-up recordings, stand-in client."""
import csv
import json
import threading
from types import SimpleNamespace as NS

import pytest

from plaud_sorter import ai, budget, sorter, util
from plaud_sorter.cli import main
from plaud_sorter.util import RunLock
from tests.fakes import FakeClient, usage

WORDS = "Today I want to talk about the excluded middle, chapter three. "


def ans(code="TEM", conf=0.95):
    return {"book_code": code, "confidence": conf, "second_choice": "NONE", "reason": "r", "evidence": "e", "short_title": "t"}


@pytest.fixture
def box(tmp_path, monkeypatch):
    class Box:
        inbox, review, book = tmp_path / "inbox", tmp_path / "review", tmp_path / "Books" / "The Excluded Middle"
        queue = review / "review_queue.csv"

        def config(self, claude="", limits=""):
            (tmp_path / "config.toml").write_text(
                f"inbox = {json.dumps(str(self.inbox))}\nreview_folder = {json.dumps(str(self.review))}\n"
                f"book_roots = [{json.dumps(str(self.book.parent))}]\n[claude]\n{claude}\n[limits]\n{limits}\n")

        def run(self, client=None, *args):
            return main(["--config", str(tmp_path / "config.toml"), *args], client=client)

        def add(self, name="a.txt", text=WORDS):
            (self.inbox / name).write_text(text)

        def spent(self):
            p = self.review / "_state" / "usage.jsonl"
            return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

        def rows(self):
            with open(self.queue, encoding="utf-8", newline="") as fh:
                return list(csv.DictReader(fh))

    b = Box()
    b.inbox.mkdir()
    b.book.mkdir(parents=True)
    (tmp_path / "books.toml").write_text('[[books]]\ncode = "TEM"\ntitle = "The Excluded Middle"\n')
    b.config()
    monkeypatch.setattr(util.time, "sleep", lambda s: None)
    return b


def error(status):
    e = RuntimeError("no")
    e.status_code = status
    return e


def open_in_excel(monkeypatch, name):
    real = util.os.replace

    def replace(a, b):
        if str(b).endswith(name):
            raise PermissionError(13, "open in another program", str(b))
        real(a, b)
    monkeypatch.setattr(util.os, "replace", replace)


# ---- paying

def test_an_answer_that_cannot_be_used_is_paid_for_three_times_at_most(box):
    box.add()
    client = FakeClient("not json")
    for _ in range(6):
        box.run(client)
    assert len(client.calls) == 3
    box.run(client, "--retry-failed")
    box.run(client)
    assert len(client.calls) == 4


def test_the_most_a_call_can_cost_covers_the_fallback_and_the_longest_answer(box):
    assert budget.estimate_cost("claude-opus-5-5", "") == pytest.approx((8000 * (20 + 25) + 2000 * (4 + 5) * 1.25) / 1e6)
    box.add(text="é" * 200_000)
    client = FakeClient(ans())
    box.config(limits="per_run_cap_usd = 4.0")
    box.run(client)
    assert client.calls == []  # 400,000 bytes could be 400,000 tokens on each of two models
    box.config(limits="per_run_cap_usd = 10.0")
    box.run(client)
    [call] = client.calls
    assert call["max_tokens"] == budget.MAX_TOKENS and call["fallbacks"] == [{"model": "claude-opus-5", "max_tokens": budget.MAX_TOKENS}]


def test_a_declined_first_try_is_counted(box):
    box.add()
    client = FakeClient(ans())
    real = client.messages.create
    tries = [NS(model="claude-opus-5-5", input_tokens=500, output_tokens=7000), NS(model="claude-opus-5", input_tokens=400, output_tokens=200)]
    client.messages.create = lambda **k: NS(**{**vars(real(**k)), "model": "claude-opus-5", "usage": NS(input_tokens=400, output_tokens=200, iterations=tries)})
    box.run(client)
    assert box.spent()[0]["cost_usd"] == pytest.approx((500 * 4 + 7000 * 20 + 400 * 5 + 200 * 25) / 1e6)


def test_a_call_that_broke_off_is_counted_at_its_most(box):
    box.add()
    box.run(FakeClient(RuntimeError("cut")))
    [row] = box.spent()
    assert row["cost_usd"] > 0.38 and "cost unknown (RuntimeError)" in row["note"]


@pytest.mark.parametrize("status", [400, 429, 503, 529])
def test_a_call_that_was_turned_away_costs_nothing(box, status):
    box.add()
    box.run(FakeClient(error(status)))
    assert box.spent() == [] and not list((box.review / "_state").glob("*.pending.json"))


def test_a_run_that_died_during_a_call_is_counted_by_the_next(box):
    box.add()

    class PowerCut(BaseException):
        pass

    client = FakeClient(ans())
    client.messages.create = lambda **k: (_ for _ in ()).throw(PowerCut())
    with pytest.raises(PowerCut):
        box.run(client)
    box.run(None, "--dry-run")
    assert box.spent() == []  # a dry run changes nothing
    waiting = FakeClient(ans())
    box.run(waiting)
    assert not waiting.calls  # it may have been paid for: nobody asks again by themselves
    box.run(FakeClient(ans()), "--retry-failed")
    first, second = box.spent()
    assert "earlier run stopped" in first["note"] and first["cost_usd"] > 0.38 > second["cost_usd"]


def test_the_month_is_counted_across_runs(box):
    box.config(limits="monthly_cap_usd = 0.5")
    for i in range(20):
        box.add(f"{i}.txt", WORDS + str(i))
    client = FakeClient(ans())
    for _ in range(20):
        box.run(client)
    assert 0 < len(client.calls) < 20 and sum(r["cost_usd"] for r in box.spent()) <= 0.5


@pytest.mark.parametrize("claude,limits", [("", "monthly_cap_usd = nan"), ("", "per_run_cap_usd = inf"), ("", "per_run_cap_usd = -1"),
                                           ("", 'monthly_cap_usd = "x"'), ("", "max_files_per_run = -1"), ("max_chars_per_file = 0", ""),
                                           ('model = "claude-next-9"', "")])
def test_settings_that_would_lift_a_limit_are_refused(box, claude, limits):
    box.add()
    box.config(claude, limits)
    client = FakeClient(ans())
    assert box.run(client) == 2 and client.calls == []


def test_an_answer_from_an_unpriced_model_is_kept_and_stops_the_run(box):
    for n in "ab":
        box.add(f"{n}.txt", WORDS + n)
    client = FakeClient(ans())
    real = client.messages.create
    client.messages.create = lambda **k: NS(**{**vars(real(**k)), "model": "claude-surprise-1"})
    box.run(client)
    assert len(client.calls) == 1 and box.spent()[0]["cost_usd"] > 0.38
    assert (box.book / "Plaud Recordings" / "a.txt").exists()


def test_damaged_lines_in_the_usage_log(tmp_path):
    log = tmp_path / "usage.jsonl"
    budget.Budget(log, 100, 20).record(program="p", item="i", model="m", usage=usage(), cost=1.5)
    log.write_text(log.read_text() + '[1]\n{"cost_usd": NaN}\n{}\n{"cut sho')
    budget.Budget(log, 100, 20).record(program="p", item="i", model="m", usage=usage(), cost=2.0)
    b = budget.Budget(log, 100, 20)
    assert b.month_spent() == 3.5 and b.unreadable == 4


def test_the_real_client_does_not_retry_by_itself(monkeypatch):
    pytest.importorskip("anthropic")
    monkeypatch.setenv(ai.KEY_ENV, "test-key")
    assert ai.make_client().max_retries == 0


def test_no_other_key_is_ever_used(tmp_path, monkeypatch, capsys):
    """Without BACKGROUND_ANTHROPIC_API_KEY the run stops and says so; the SDK is not left to find another key."""
    anthropic = pytest.importorskip("anthropic")
    from plaud_sorter import cli
    made = []
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: made.append(kw) or object())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "another-key")
    monkeypatch.delenv(ai.KEY_ENV, raising=False)
    cfg = tmp_path / "config.toml"
    (tmp_path / "in").mkdir()
    (tmp_path / "books.toml").write_text("")
    cfg.write_text('roots = ["in"]\ninbox = "in"\noutput_folder = "out"\nreview_folder = "out"\n')
    assert cli.main(["--config", str(cfg)]) == 3
    assert made == []
    monkeypatch.setenv(ai.KEY_ENV, "the-approved-key")
    ai.make_client()
    assert [kw["api_key"] for kw in made] == ["the-approved-key"]


def test_two_runs_never_overlap(tmp_path):
    lock = tmp_path / "run.lock"
    with RunLock(lock):
        util.os.utime(lock, (0, 0))  # however long the first has been going
        got = []

        def second():
            try:
                with RunLock(lock):
                    got.append("in")
            except RuntimeError:
                got.append("refused")
        t = threading.Thread(target=second)
        t.start()
        t.join()
        assert got == ["refused"]
    with RunLock(lock):
        pass


# ---- keeping what was paid for

def test_a_recording_that_cannot_be_copied_waits_for_approval(box, monkeypatch):
    box.add()
    real = sorter.shutil.copyfile

    def half(src, dest):
        dest.write_bytes(b"half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(sorter.shutil, "copyfile", half)
    client = FakeClient(ans())
    for _ in range(3):
        assert box.run(client) == 0
    assert len(client.calls) == 1 and list((box.book / "Plaud Recordings").iterdir()) == []
    [row] = box.rows()
    assert row["suggested_code"] == "TEM" and "could not be copied" in row["why_in_review"]
    monkeypatch.setattr(sorter.shutil, "copyfile", real)
    rows = box.rows()  # v: approved by column name (the list now ends with sha256)
    rows[0]["approved_code"] = "TEM"
    with open(box.queue, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=sorter.REVIEW_COLS)
        w.writeheader()
        w.writerows(rows)
    box.run(None, "--apply-review")
    assert (box.book / "Plaud Recordings" / "a.txt").read_text() == WORDS


@pytest.mark.parametrize("name", ["review_queue.csv", "filing_log.csv"])
def test_a_list_open_in_excel_loses_nothing(box, monkeypatch, name):
    box.add()
    client = FakeClient(ans(conf=0.3))
    with monkeypatch.context() as m:
        open_in_excel(m, name)
        assert box.run(client) == 0
        assert not (box.review / name).exists()
    assert box.run(client) == 0
    assert len(client.calls) == 1 and [r["source"] for r in box.rows()] == [str(box.inbox / "a.txt")]
    assert (box.review / "filing_log.csv").exists()


def test_codes_typed_into_the_list_during_a_run_are_kept(box):
    box.add("a.txt", WORDS + "a")
    box.run(FakeClient(ans(conf=0.3)))
    box.add("b.txt", WORDS + "b")
    client = FakeClient(ans(conf=0.3))
    real = client.messages.create

    def create(**k):  # he saves the list while the call is going
        rows = box.rows()
        rows[0]["approved_code"] = "TEM"
        with open(box.queue, "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=sorter.REVIEW_COLS)
            w.writeheader()
            w.writerows(rows)
        return real(**k)

    client.messages.create = create
    box.run(client)
    assert [(r["source"][-5:], r["approved_code"]) for r in box.rows()] == [("a.txt", "TEM"), ("b.txt", "")]


def test_a_row_he_deleted_stays_deleted(box):
    box.add()
    box.run(FakeClient(ans(conf=0.3)))
    box.queue.write_text(box.queue.read_text().splitlines()[0] + "\n")
    box.run(FakeClient(ans()))
    assert box.rows() == []


def test_one_locked_recording_does_not_stop_the_rest(box, monkeypatch):
    box.add("a.txt", WORDS + "a")
    box.add("b.txt", WORDS + "b")
    real = sorter.sha256_file
    monkeypatch.setattr(sorter, "sha256_file", lambda p: (_ for _ in ()).throw(PermissionError("open")) if p.name == "a.txt" else real(p))
    client = FakeClient(ans())
    assert box.run(client) == 0 and len(client.calls) == 1


def test_an_empty_balance_partway_still_lists_what_was_sorted(box):
    box.add("a.txt", WORDS + "a")
    box.add("b.txt", WORDS + "b")

    class BadRequestError(Exception):
        status_code = 400

    assert box.run(FakeClient(ans(conf=0.3), BadRequestError("Your credit balance is too low"))) == 3
    assert len(box.rows()) == 1 and len(box.spent()) == 1


def _processed_locked_once(monkeypatch):
    """processed.json stays locked longer than the few seconds the program waits (a long sync)."""
    real = util.os.replace

    def replace(a, b):
        if str(b).endswith("processed.json"):
            raise PermissionError(13, "open in another program", str(b))
        real(a, b)
    monkeypatch.setattr(util.os, "replace", replace)


@pytest.mark.parametrize("answer", [ans(), ans(conf=0.3), "REFUSE"], ids=["filed", "review", "declined"])
def test_a_paid_answer_is_not_paid_again_when_the_record_could_not_be_saved(box, monkeypatch, answer):
    box.add()
    with monkeypatch.context() as m:
        _processed_locked_once(m)
        first = FakeClient(answer)
        assert box.run(first) != 0, "the run stops when processed.json cannot be saved"
        assert len(first.calls) == 1 and len(box.spent()) == 1
    assert list((box.review / "_state" / "answers").glob("*.json")), "the paid answer is kept"
    again = FakeClient(ans())
    assert box.run(again) == 0
    assert again.calls == [], "the kept answer is used, not paid for again"
    assert len(box.spent()) == 1
    assert not list((box.review / "_state" / "answers").glob("*.json"))
    assert box.run(FakeClient(ans())) == 0 and len(box.spent()) == 1
    if answer == ans():
        assert (box.book / "Plaud Recordings" / "a.txt").read_text() == WORDS


def test_a_dry_run_leaves_a_kept_answer_alone(box, monkeypatch):
    box.add()
    with monkeypatch.context() as m:
        _processed_locked_once(m)
        box.run(FakeClient(ans()))
    dry = FakeClient(ans())
    assert box.run(dry, "--dry-run") == 0
    assert dry.calls == [] and list((box.review / "_state" / "answers").glob("*.json"))


# ---- PS-2, left over (Round 5 recheck by the Claude Code PC seat): new contents under the name of a row still waiting

def test_new_contents_under_a_waiting_name_get_their_own_row(box):
    box.add("a.txt", WORDS + "first take")
    box.run(FakeClient(ans(conf=0.3)))
    assert len(box.rows()) == 1
    box.add("a.txt", WORDS + "exported again with other words")  # same name, the first row still waiting
    box.run(FakeClient(ans(conf=0.3)))
    rows = box.rows()
    assert len(rows) == 2, "the new recording was counted as to review but got no row"
    assert rows[0]["sha256"] != rows[1]["sha256"] and all(r["sha256"] for r in rows)


def test_an_approval_never_files_contents_it_was_not_about(box, capsys):
    box.add("a.txt", WORDS + "first take")
    box.run(FakeClient(ans(conf=0.3)))
    box.add("a.txt", WORDS + "exported again with other words")
    box.run(FakeClient(ans(conf=0.3)))
    rows = box.rows()
    rows[0]["approved_code"] = "TEM"  # he approves the FIRST recording's row
    with open(box.queue, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=sorter.REVIEW_COLS)
        w.writeheader()
        w.writerows(rows)
    capsys.readouterr()
    box.run(None, "--apply-review")
    out = json.loads(capsys.readouterr().out)
    assert out["filed"] == 0 and any("newer recording" in p for p in out["problems"])
    assert not (box.book / "Plaud Recordings").exists() or not list((box.book / "Plaud Recordings").iterdir())
    assert box.rows()[1]["done"] == "", "the newer recording's own row stays open"


def test_a_list_from_before_the_sha256_column_is_still_matched_by_name(box):
    box.add("a.txt", WORDS + "first take")
    box.run(FakeClient(ans(conf=0.3)))
    old_cols = [c for c in sorter.REVIEW_COLS if c != "sha256"]
    rows = [{k: v for k, v in r.items() if k in old_cols} for r in box.rows()]
    with open(box.queue, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=old_cols)
        w.writeheader()
        w.writerows(rows)
    box.run(FakeClient(ans(conf=0.3)))  # nothing new: no second row for the same contents
    assert len(box.rows()) == 1


def test_ps3_an_approval_is_remembered_in_the_record(box, capsys):
    box.add("a.txt", WORDS + "approve me")
    box.run(FakeClient(ans(conf=0.3)))
    rows = box.rows()
    rows[0]["approved_code"] = "TEM"
    with open(box.queue, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=sorter.REVIEW_COLS)
        w.writeheader()
        w.writerows(rows)
    box.run(None, "--apply-review")
    rec = json.loads((box.review / "_state" / "processed.json").read_text())["files"]
    assert [e.get("approved_code") for e in rec.values()] == ["TEM"]


def test_long_prompts_to_haiku_are_priced_five_times_higher():
    use = lambda n: {"input_tokens": n, "output_tokens": 1_000_000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}  # noqa: E731
    cost = lambda m, n: budget.cost_of_usage(m, NS(**use(n)))  # noqa: E731
    assert cost("claude-haiku-5-5", 100_000) == pytest.approx(0.01 + 0.50)
    assert cost("claude-haiku-5-5-20261001", 200_000) == pytest.approx(0.10 + 2.50)
    assert cost("claude-opus-5-5", 200_000) == pytest.approx(0.80 + 20.0)
    assert budget.estimate_cost("claude-haiku-5-5", "x" * 200_000) > 5 * 200_000 * 0.125 / 1_000_000


@pytest.mark.parametrize("odd", ["high", None, float("nan"), float("inf"), [1], "1e999", 85, -1])
def test_a_strange_sureness_is_no_sureness(odd):
    assert sorter._sureness(odd) == 0.0 and sorter._sureness("0.9") == 0.9

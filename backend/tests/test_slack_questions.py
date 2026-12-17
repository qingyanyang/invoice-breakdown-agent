"""Slack asks one pending question at a time and explains closed answer buttons."""

import pytest

from app.channels.slack.service import Conversation, notice_for
from app.channels.slack.worker import core_failure
from app.outcomes import FailureKind


class RecordingSlack:
    def __init__(self):
        self.messages = []

    async def send_message(self, binding, text, blocks=None):
        self.messages.append({"text": text, "blocks": blocks or []})


class RecordingStore:
    def __init__(self):
        self.controls = []

    async def create_control(self, payload):
        self.controls.append(payload)
        return f"{len(self.controls):064x}"


def conversation():
    talk = Conversation.__new__(Conversation)
    talk.slack, talk.store = RecordingSlack(), RecordingStore()
    talk.binding, talk.thread = {"channel": "D1", "user": "U1"}, {"revision": 3}
    return talk


def question(key, options):
    return {"id": f"id-{key}", "key": key, "prompt": f"Question {key}?", "options": options,
            "evidence": [{"sheet": "Trade Summary", "cell": "L1"}]}


def buttons(message):
    return [element["text"]["text"] for block in message["blocks"] if block["type"] == "actions"
            for element in block["elements"]]


@pytest.mark.anyio
async def test_only_the_first_pending_question_is_posted():
    talk = conversation()
    await talk.ask("reconciliation", [
        question("gst", ["excluding_gst", "including_gst"]),
        question("feature", ["excluded", "authorized_addition"]),
        question("adjustment", ["Partition", "Other"]),
    ])

    message, = talk.slack.messages
    assert message["text"].startswith("Question gst?")
    assert "当前还有 2 个问题待回答" in message["text"] and "Question feature?" not in message["text"]
    assert buttons(message) == ["excluding_gst", "including_gst"]
    assert [control["question_id"] for control in talk.store.controls] == ["id-gst", "id-gst"]
    assert all(control["revision"] == 3 and control["stage"] == "reconciliation" for control in talk.store.controls)


@pytest.mark.anyio
async def test_a_single_question_has_no_remaining_note():
    talk = conversation()
    await talk.ask("classification", [question("adjustment", ["Partition", "Other"])])

    message, = talk.slack.messages
    assert "待回答" not in message["text"] and buttons(message) == ["Partition", "Other"]


@pytest.mark.anyio
async def test_no_questions_posts_nothing():
    talk = conversation()
    await talk.ask("reconciliation", [])
    assert talk.slack.messages == [] and talk.store.controls == []


@pytest.mark.parametrize("kind", [FailureKind.CONFLICT, FailureKind.NOT_FOUND])
def test_closed_answer_buttons_explain_that_answers_are_final(kind):
    code, retryable, notice = core_failure("answers", kind, None)
    assert code == "answer_closed" and not retryable
    assert notice == notice_for("answer_closed")
    assert "已记录的答案不能修改" in notice and "重新上传工作簿" in notice

    # Other stages keep the generic stale-control notice.
    assert core_failure("qa", kind, None)[0] == "stale_control"

from sentry.telemetry_classifiers.processors import all_events, user_and_assistant_messages

SYSTEM = {"role": "system", "content": "You are a support agent."}
USER = {"role": "user", "content": "Refund order 123"}
TOOL = {"role": "tool", "content": "ERROR 500: payment gateway timeout"}
ASSISTANT = {"role": "assistant", "content": "Your refund is done."}
EVENTS = [SYSTEM, USER, TOOL, ASSISTANT]


def test_all_events_keeps_every_event() -> None:
    assert all_events(EVENTS) == EVENTS


def test_user_and_assistant_messages_drops_other_roles() -> None:
    assert user_and_assistant_messages(EVENTS) == [USER, ASSISTANT]

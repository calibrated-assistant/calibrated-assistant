import pytest

from calibrated_assistant.models import Answer


class ScriptedModel:
    """A fake model for tests: returns canned answers, records what it was asked."""
    is_stub = False
    name = "scripted"

    def __init__(self, first=("yes", 0.9), critic=None, rationale="because"):
        self.first, self.critic, self.rationale = first, critic, rationale
        self.asked, self.critiqued = [], []

    def answer(self, statement, context=""):
        self.asked.append((statement, context))
        return Answer(self.first[0], self.first[1], rationale=self.rationale)

    def critique(self, statement, first, flags):
        self.critiqued.append((statement, tuple(flags)))
        if self.critic is None:
            return first
        return Answer(self.critic[0], self.critic[1], rationale="doubt")


@pytest.fixture
def scripted():
    return ScriptedModel

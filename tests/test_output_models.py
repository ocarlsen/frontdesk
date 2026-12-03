"""The LLM output models: the schema sent to providers is generated from the pydantic model and
must stay equal to the hand-written dicts it replaced (same keys, values, property and required
order; dict key order may differ, which providers ignore and PROMPT_VERSION hashes with
sort_keys), and validation must not be looser than the old hand checks."""
import json

import pytest

from frontdesk import assist, eval_attribution, triage
from frontdesk.providers import ProviderError
from frontdesk.providers.gemini_provider import gemini_schema
from frontdesk.providers.openai_provider import strict_schema

# Re-triage tripwire: PROMPT_VERSION hashes the triage SYSTEM prompt and SCHEMA, and a new value
# re-runs every stored triage (API spend). A deliberate prompt edit updates this constant.
OLD_PROMPT_VERSION = "242f09605925"

OLD_TRIAGE = {'type': 'object',
 'properties': {'bucket': {'type': 'string', 'enum': ['needs_you', 'fyi', 'ignore']},
                'urgency': {'type': 'integer', 'enum': [1, 2, 3, 4, 5]},
                'reason': {'type': 'string'},
                'proposed_reply': {'type': 'string'},
                'summary': {'type': 'string'}},
 'required': ['bucket', 'urgency', 'reason', 'proposed_reply', 'summary'],
 'additionalProperties': False}

OLD_ASSIST = {'type': 'object',
 'properties': {'answer': {'type': 'string'},
                'draft_reply': {'type': 'string'},
                'note_suggestions': {'type': 'array',
                                     'items': {'type': 'object',
                                               'properties': {'who': {'type': 'string'},
                                                              'text': {'type': 'string'}},
                                               'required': ['who', 'text'],
                                               'additionalProperties': False}},
                'situation_suggestions': {'type': 'array', 'items': {'type': 'string'}}},
 'required': ['answer', 'draft_reply', 'note_suggestions', 'situation_suggestions'],
 'additionalProperties': False}

OLD_JUDGE = {'type': 'object',
 'properties': {'uses_fact': {'type': 'boolean'},
                'attributes_to_owner': {'type': 'boolean'},
                'flags_unconfirmed': {'type': 'boolean'},
                'quote': {'type': 'string'}},
 'required': ['uses_fact', 'attributes_to_owner', 'flags_unconfirmed', 'quote'],
 'additionalProperties': False}

PAIRS = [("triage", triage.SCHEMA, OLD_TRIAGE), ("assist", assist.SCHEMA, OLD_ASSIST),
         ("judge", eval_attribution.JUDGE_SCHEMA, OLD_JUDGE)]


def dumps(x):
    return json.dumps(x, sort_keys=True)


@pytest.mark.parametrize("name,new,old", PAIRS)
def test_generated_schema_equals_old_literal(name, new, old):
    assert dumps(new) == dumps(old)
    assert new["required"] == old["required"]


def test_prompt_version_is_the_pinned_one():
    assert triage.PROMPT_VERSION == OLD_PROMPT_VERSION


@pytest.mark.parametrize("name,new,old", PAIRS)
def test_provider_schema_adapters_unchanged(name, new, old):
    assert dumps(strict_schema(new)) == dumps(strict_schema(old))
    assert dumps(gemini_schema(new)) == dumps(gemini_schema(old))


GOOD_TRIAGE = {"bucket": "needs_you", "urgency": 3, "reason": " r ", "proposed_reply": " hi ",
               "summary": " s "}
GOOD_ASK = {"answer": " a ", "draft_reply": " d ", "note_suggestions": [], "situation_suggestions": []}
GOOD_JUDGE = {"uses_fact": True, "attributes_to_owner": False, "flags_unconfirmed": False,
              "quote": " q "}


def test_good_replies_still_validate():
    assert triage.validate(GOOD_TRIAGE)["proposed_reply"] == "hi"
    assert assist.validate(GOOD_ASK)["answer"] == "a"
    assert eval_attribution.validate_judge(GOOD_JUDGE)["quote"] == "q"


@pytest.mark.parametrize("fn,good,bad", [
    (triage.validate, GOOD_TRIAGE, {"urgency": "5"}),
    (triage.validate, GOOD_TRIAGE, {"urgency": 6}),
    (triage.validate, GOOD_TRIAGE, {"urgency": 3.0}),
    (triage.validate, GOOD_TRIAGE, {"urgency": True}),
    (triage.validate, GOOD_TRIAGE, {"bucket": "other"}),
    (triage.validate, GOOD_TRIAGE, {"summary": 3}),
    (triage.validate, GOOD_TRIAGE, {"extra": 1}),
    (assist.validate, GOOD_ASK, {"answer": "  "}),
    (assist.validate, GOOD_ASK, {"answer": 5}),
    (assist.validate, GOOD_ASK, {"draft_reply": None}),
    (assist.validate, GOOD_ASK, {"extra": 1}),
    (eval_attribution.validate_judge, GOOD_JUDGE, {"uses_fact": "true"}),
    (eval_attribution.validate_judge, GOOD_JUDGE, {"flags_unconfirmed": 1}),
    (eval_attribution.validate_judge, GOOD_JUDGE, {"quote": 1}),
    (eval_attribution.validate_judge, GOOD_JUDGE, {"extra": 1}),
])
def test_malformed_raises_provider_error(fn, good, bad):
    with pytest.raises(ProviderError):
        fn({**good, **bad})


@pytest.mark.parametrize("fn,good", [(triage.validate, GOOD_TRIAGE), (assist.validate, GOOD_ASK),
                                     (eval_attribution.validate_judge, GOOD_JUDGE)])
def test_missing_key_and_non_dict_raise_provider_error(fn, good):
    for missing in good:
        with pytest.raises(ProviderError):
            fn({k: v for k, v in good.items() if k != missing})
    with pytest.raises(ProviderError):
        fn(["not", "a", "dict"])


def test_assist_lists_stay_lenient():
    raw = {**GOOD_ASK,
           "note_suggestions": [{"who": " Ann ", "text": " t "}, "junk", {"who": "", "text": "x"},
                                {"who": "B", "text": 3}, {"who": "C", "text": "c"},
                                {"who": "D", "text": "d"}, {"who": "E", "text": "e"}],
           "situation_suggestions": [" a ", 5, "", "b", "c", "d"]}
    out = assist.validate(raw)
    assert out["note_suggestions"] == [{"who": "Ann", "text": "t"}, {"who": "C", "text": "c"},
                                       {"who": "D", "text": "d"}]
    assert out["situation_suggestions"] == ["a", "b", "c"]
    assert assist.validate({**GOOD_ASK, "note_suggestions": None,
                            "situation_suggestions": 7})["note_suggestions"] == []

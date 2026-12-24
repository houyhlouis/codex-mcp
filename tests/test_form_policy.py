"""Scalar, non-credential elicitation is narrower than ordinary tool arguments."""

import math
import unittest

from codex_local_mcp import forms
from codex_local_mcp.mcp_presentation import review_form, review_schema
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import pending_review


def form(field=None, *, key="choice", **extra):
    schema = {"type": "object", "properties": {key: {"type": "string"} if field is None else field}, "required": [key]}
    return {"kind": "elicitation", "params": {"mode": "form", "requestedSchema": schema, **extra}}


class FormPolicyTest(unittest.TestCase):
    def refused(self, request):
        issue, convert, reason = review_form(request)
        self.assertEqual((issue, convert), (None, None))
        self.assertIn("native Codex", reason)
        self.assertEqual(pending_review(request)["next_step"], reason)
        with self.assertRaises(BridgeError) as schema:
            review_schema(request)
        self.assertEqual(schema.exception.code, "invalid_response")
        with self.assertRaises(BridgeError) as response:
            forms.validate_response(request, request["params"], {"action": "accept", "content": {}})
        self.assertEqual(response.exception.code, "invalid_response")
        self.assertNotIn("fixture-answer", str(response.exception.as_dict()))

    def test_sensitive_markers_including_optional_fields_and_question_options(self):
        for marker in ("Password", "pass_phrase", "Passcode", "clientSecret", "AccessToken",
                       "api.key", "API-Key", "apiKey", "ＡＰＩ　ＫＥＹ", "bearer token", "private key",
                       "refresh_token", "sessionCookie", "credit card", "cardNumber", "CVV", "payment PIN",
                       "cardCvv", "bankPin", "loginOtp", "cardCVC", "accountPwd", "verifyOTPCode"):
            with self.subTest(marker=marker):
                self.refused(form(key=marker))
                self.refused(form({"type": "string", "title": marker}))
                self.refused(form({"type": "string", "description": "Please enter your " + marker}))
        self.refused(form(message="Enter your access token"))
        self.refused(form({"type": "string", "format": "password"}))
        self.refused(form({"type": "string", "default": "password=fixture-answer"}))
        self.refused(form({"type": "string", "enum": ["blue", "api key"]}))
        request = form()
        request["params"]["requestedSchema"]["properties"]["optional"] = {"type": "string", "title": "API key"}
        self.refused(request)
        for extra in ({"isSecret": True}, {"isSecret": None}, {"header": "Your credential"},
                      {"options": [{"label": "Other", "description": "Paste your token"}]}):
            self.refused({"kind": "user_input", "params": {"questions": [
                {"id": "q", "question": "Which?"}, {"id": "q2", "question": "Why?", **extra}]}})

    def test_unknown_modes_nested_and_malformed_schemas_never_reach_the_ui(self):
        for mode in ("url", "openai/url", "future", "", None):
            self.refused(form(mode=mode))
        request = form()
        del request["params"]["mode"]
        self.refused(request)
        self.refused(form(url="https://provider.invalid"))
        for field in (True, False, ["string"], {"type": ["string", "null"]}, {"type": "null"},
                      {"type": "array", "items": {"type": "string"}}, {"type": "object", "properties": {}},
                      {"anyOf": [{"type": "string"}]}, {"type": "string", "title": []}, {"type": "string", "pattern": ".*"},
                      {"type": "string", "format": None}, {"type": "string", "enum": [None]},
                      {"type": "string", "enum": []}, {"type": "string", "enum": ["a", "a"]},
                      {"type": "string", "enum": ["a"], "default": "b"}, {"type": "boolean", "default": 1},
                      {"type": "integer", "default": True}, {"type": "number", "maximum": math.inf},
                      {"type": "number", "maximum": False}, {"type": "integer", "minimum": 2, "maximum": 1},
                      {"type": "integer", "default": 1.5}, {"type": "integer", "minimum": 1, "default": 0},
                      {"type": "string", "minLength": -1}, {"type": "string", "maxLength": "3"},
                      {"type": "string", "minLength": 3, "maxLength": 2}, {"type": "string", "default": None}):
            with self.subTest(field=field):
                self.refused(form(field))
        for extra in ({"type": "array"}, {"properties": {}}, {"properties": []}, {"properties": {"": {"type": "string"}}},
                      {"properties": {"choice": {}}}, {"required": None}, {"required": "choice"}, {"required": ["unknown"]},
                      {"required": ["choice", "choice"]}, {"required": [[]]}, {"additionalProperties": None},
                      {"additionalProperties": True}, {"additionalProperties": {"type": "string"}}, {"oneOf": []},
                      {"$ref": "#"}, {"$schema": None}, {"title": "Your private key"}):
            with self.subTest(extra=extra):
                request = form()
                request["params"]["requestedSchema"].update(extra)
                self.refused(request)

    def test_bounds_apply_to_requests_and_answers_even_with_unicode(self):
        request = form()
        self.refused(form(message="界" * (forms.MAX_BYTES // 3 + 1)))
        self.refused(form({"type": "string", "enum": [str(i) for i in range(forms.MAX_CHOICES + 1)]}))
        self.refused(form(requestedSchema={"type": "object", "properties": {
            str(i): {"type": "string"} for i in range(forms.MAX_FIELDS + 1)}}))
        for questions in ([], [None], [{"id": "", "question": "Which?"}],
                          [{"id": "q", "question": "Which?"}] * 2,
                          [{"id": "q", "question": "Which?", "options": [None]}]):
            self.refused({"kind": "user_input", "params": {"questions": questions}})
        with self.assertRaises(BridgeError):
            forms.validate_content({"choice": "界" * forms.MAX_BYTES}, request["params"]["requestedSchema"])

    def test_optional_native_metadata_cannot_select_another_environment_or_change_the_schema(self):
        for environment in (None, "local"):
            self.assertIsNone(forms.limitation(form(environmentId=environment)))
        for environment in ("remote", "", False, 1, {"environmentId": "local"}):
            self.refused(form(environmentId=environment))
        for item in ("apiKey=fixture-answer", [], {"label": "fixture-answer"}, 99, None):
            request = form(itemId=item)
            self.refused(request)
            self.assertNotIn("itemId", forms.public(request)["params"])
        params = {"questions": [{"id": "q", "question": "Colour?"}]}
        for delay in (None, 0, 60_000, 2**64 - 1):
            request = {"kind": "user_input", "params": {**params, "autoResolutionMs": delay}}
            self.assertEqual(review_schema(request)[0]["required"], ["q"])
        for delay in (-1, 2**64, 0.5, True, "1000"):
            self.refused({"kind": "user_input", "params": {**params, "autoResolutionMs": delay}})

    def test_ordinary_scalar_choices_bounds_and_token_budget_stay_usable(self):
        schema = {"type": "object", "additionalProperties": False,
            "properties": {"tokenBudget": {"type": "integer", "title": "Token budget", "minimum": 1, "maximum": 30},
                "amount": {"type": "number", "minimum": 1.1, "default": 1.5},
                "enabled": {"type": "boolean", "default": False},
                "value": {"type": "string", "minLength": 1, "maxLength": 10, "enum": ["red", "blue"]},
                "max_tokens": {"type": "number", "description": "Count of tokens"}},
            "required": ["tokenBudget", "amount", "enabled", "value"]}
        content = {"tokenBudget": 3, "amount": 2.5, "enabled": False, "value": "blue"}
        for mode in ("form", "openai/form"):
            request = form(mode=mode, requestedSchema=schema)
            displayed, convert, reason = review_form(request)
            self.assertIsNone(reason)
            self.assertEqual(displayed["requestedSchema"], schema)
            result = convert(content)
            self.assertEqual(forms.validate_response(request, request["params"], result), result)
        for change in ({"value": {}}, {"value": "unknown"}, {"extra": 1}, {"tokenBudget": True}, {"tokenBudget": 31},
                       {"tokenBudget": 1.2}, {"enabled": 1}, {"amount": 0.9}, {"amount": math.nan}, {"amount": math.inf}):
            with self.subTest(change=change), self.assertRaises(BridgeError):
                forms.validate_content({**content, **change}, schema)
        # Even if the native schema omits additionalProperties, never relay
        # an extra field that was absent from the form shown to the user.
        for bad in (None, {}, {"choice": "ok", "fixture-answer": "extra"}, {"choice": "password=fixture-answer"},
                    {"choice": "https://user:fixture-answer@provider.invalid"}):
            with self.assertRaises(BridgeError) as failure:
                forms.validate_content(bad, form()["params"]["requestedSchema"])
            self.assertNotIn("fixture-answer", str(failure.exception.as_dict()))

    def test_credential_assignments_and_query_parameters_in_otherwise_ordinary_text(self):
        for text in ("apiKey=fixture-answer", "API-key: fixture-answer", "cardCvv = fixture-answer",
                     "loginOtp=fixture-answer", 'embedded {"bankPin": "fixture-answer"}',
                     "https://provider.invalid/path?ok=true&accessToken=fixture-answer",
                     "https://provider.invalid/path?%61pi%4bey=fixture-answer",
                     "https://provider.invalid/path#code=fixture-answer"):
            with self.subTest(text=text):
                self.refused(form({"type": "string", "default": text}))
                with self.assertRaises(BridgeError) as exc:
                    forms.validate_content({"choice": text}, form()["params"]["requestedSchema"])
                self.assertNotIn("fixture-answer", str(exc.exception.as_dict()))
        for key in ("shipping", "spelling", "spinning", "tokenBudget", "maxTokens", "token_count"):
            ordinary = form(key=key, message="How many tokens are in this token budget?")
            self.assertIsNone(forms.limitation(ordinary))
            forms.validate_content({key: "https://example.invalid/shipping?tokenBudget=50&colour=green"},
                                   ordinary["params"]["requestedSchema"])

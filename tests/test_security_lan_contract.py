import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError


ROOT = Path(__file__).resolve().parents[1]


class LanSecurityContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads(
            (ROOT / "spiderman" / "security" / "lan"
             / "lan-security-v1.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(cls.schema)

    def validator(self, definition):
        return Draft202012Validator({
            "$schema": self.schema["$schema"],
            "$defs": self.schema["$defs"],
            "$ref": f"#/$defs/{definition}",
        })

    def sample(self, name):
        return json.loads(
            (ROOT / "examples" / "security" / name).read_text(encoding="utf-8"))

    def test_published_samples_validate(self):
        samples = {
            "enroll_request": "lan-enroll-request.json",
            "command_request": "lan-command-request.json",
            "heartbeat_response": "lan-heartbeat-response.json",
        }
        for definition, filename in samples.items():
            with self.subTest(definition=definition):
                self.validator(definition).validate(self.sample(filename))

    def test_unknown_actions_and_fields_are_rejected(self):
        command = self.sample("lan-command-request.json")
        for bad in (
            {**command, "action": "run_shell"},
            {**command, "unexpected": True},
            {**command, "version": "lan-security-v0"},
        ):
            with self.subTest(value=bad), self.assertRaises(ValidationError):
                self.validator("command_request").validate(bad)


if __name__ == "__main__":
    unittest.main()

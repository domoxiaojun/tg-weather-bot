"""Runtime context data types must be safe for PTB persistence isinstance checks."""
import os
import unittest

_ = os.environ.setdefault("BOT_TOKEN", "test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-qweather-key")

from core.contexts import context_types


class ContextTypesRuntimeTests(unittest.TestCase):
    def test_bot_user_and_chat_data_types_are_safe_for_isinstance(self) -> None:
        types = context_types()
        sample: dict[str, object] = {"key": "value"}
        for typ in (types.bot_data, types.user_data, types.chat_data):
            with self.subTest(typ=typ):
                self.assertTrue(isinstance(sample, typ))


if __name__ == "__main__":
    _ = unittest.main()

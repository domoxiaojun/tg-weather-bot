"""PTB context types: application-owned dictionaries never expose Any."""

from telegram.ext import Application, CallbackContext, ContextTypes, ExtBot, JobQueue
from typing import final, override, cast, Self

Data = dict[str, object]


@final
class BotContext(CallbackContext[ExtBot[int], Data, Data, Data]):
    def __init__(self, application: "BotApplication", chat_id: int | None = None, user_id: int | None = None) -> None:
        # PTB types this constructor with invariant Self, which cannot describe
        # a configured subclass. Keep that upstream gap at this one boundary.
        super().__init__(cast(Application[ExtBot[int], Self, Data, Data, Data, JobQueue[Self]], application), chat_id, user_id)
        self._typed_application: BotApplication = application

    @property
    @override
    def application(self) -> "BotApplication":
        return self._typed_application


BotApplication = Application[ExtBot[int], BotContext, Data, Data, Data, JobQueue[BotContext]]


def context_types() -> ContextTypes[BotContext, Data, Data, Data]:
    # PTB uses these classes in isinstance() while restoring persistence.
    # Keep parameterized dictionaries in type annotations, not runtime arguments.
    return ContextTypes[BotContext, Data, Data, Data](
        context=BotContext, user_data=dict, chat_data=dict, bot_data=dict,
    )

from telegram import BotCommand

ENGINE_MENU_COMMANDS: tuple[tuple[str, str], ...] = (
    ("session", "List, open and switch conversations in this chat"),
    ("clear", "Clear history and start fresh"),
    ("dir", "Switch working directory"),
    ("stop", "Stop all ongoing work, keep the session"),
    ("screen", "Snapshot of the live claude terminal"),
    ("effort", "Show or set the reasoning effort for this conversation"),
    ("resume", "Pick an earlier conversation to continue"),
    ("task", "Autonomous task: implement, verify, review"),
    ("git", "Git: status, branch, diff, log, commit, push, pull"),
)

NATIVE_MENU_COMMANDS: tuple[tuple[str, str], ...] = (
    ("model", "Pick the Claude model"),
)


def menu_commands() -> list[BotCommand]:
    return [
        BotCommand(name, description)
        for name, description in ENGINE_MENU_COMMANDS + NATIVE_MENU_COMMANDS
    ]

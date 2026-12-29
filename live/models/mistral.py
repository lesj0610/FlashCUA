"""Mistral-5-Nano and OpenAI Chat Completions multimodal profile."""

from .common import COLLAPSED

SHOTS = 0
SMALL = (512, 288)
SAMPLING = {"temperature": 0.2}
EFFORT = "low"
THINK_SEP = "\x1e"


def start(c, system, role):
    c.system = system
    c.user = "<user>"
    c.end = "<end>"
    c.pad = "<image>"
    c.nl = ["\n"]
    c.mark = THINK_SEP
    c.head = c.enc(system)
    c.open = {True: c.enc("<image>"), False: c.enc("<image>")}
    c.gone = {True: c.enc(COLLAPSED), False: c.enc(COLLAPSED)}
    c.close = []
    c.tail = []


def words(c, first, picture, say, stamp):
    return "\n".join(part for part in (stamp, say) if part)


def reply(c, command, thought, answer, tokens):
    text = command.strip() if command and command.strip() else answer.strip()
    return thought, [text] if text else []

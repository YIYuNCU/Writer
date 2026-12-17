"""Small shared text helpers for prompt budgeting."""


def estimate_tokens(text):
    """Conservative tokenizer-agnostic estimate (CJK ~1 token, ASCII ~0.3)."""
    cjk = ascii_chars = other = 0
    for ch in text:
        code = ord(ch)
        if code >= 0x2E80:
            cjk += 1
        elif code < 128:
            ascii_chars += 1
        else:
            other += 1
    return int(cjk + ascii_chars * 0.3 + other * 0.8) + 8

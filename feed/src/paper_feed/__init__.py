"""paper-feed: a daily paper feed (Zotero + Obsidian)."""


def main() -> int:
    from .cli import main as _main
    return _main()

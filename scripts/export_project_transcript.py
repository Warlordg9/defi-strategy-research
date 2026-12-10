"""Extract only selected, visible project conversations from a local ChatGPT export."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile


def conversations(source):
    if source.suffix.lower() == ".zip":
        with ZipFile(source) as archive:
            files = [name for name in archive.namelist()
                     if Path(name).name.startswith("conversations") and name.endswith(".json")]
            if not files:
                raise ValueError("The archive contains no conversations JSON")
            for name in sorted(files):
                yield from json.loads(archive.read(name))
    else:
        yield from json.loads(source.read_text())


def visible_messages(conversation):
    mapping = conversation["mapping"]
    current = conversation["current_node"]
    active_branch = []
    visited = set()
    while current:
        if current in visited or current not in mapping:
            raise ValueError("Invalid conversation branch")
        visited.add(current)
        node = mapping[current]
        active_branch.append(node.get("message"))
        current = node.get("parent")
    for msg in reversed(active_branch):
        if not msg or msg.get("metadata", {}).get("is_visually_hidden_from_conversation"):
            continue
        role = msg.get("author", {}).get("role")
        content = msg.get("content", {})
        if (role not in ("user", "assistant") or msg.get("recipient", "all") != "all"
                or content.get("content_type") not in ("text", "multimodal_text")):
            continue
        parts = [part if isinstance(part, str) else "[Вложение в оригинале]"
                 for part in content.get("parts", [])]
        if parts:
            stamp = msg.get("create_time")
            when = datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else ""
            yield role, when, "\n".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--list", metavar="TITLE_FRAGMENT", help="Print matching titles and identifiers only")
    parser.add_argument("--id", action="append", default=[])
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.list is None and (not args.id or not args.out):
        parser.error("Select specific conversations with --id and provide --out")
    selected = {}
    for item in conversations(args.archive):
        identity = item.get("id") or item.get("conversation_id")
        title = item.get("title") or "Untitled"
        if args.list is not None and args.list.casefold() in title.casefold():
            print(f"{identity}\t{title}")
        if identity in args.id:
            selected[identity] = item
    if args.list is not None:
        return
    missing = set(args.id) - selected.keys()
    if missing:
        parser.error("At least one requested conversation is absent from the export")
    with args.out.open("x", encoding="utf-8") as out:
        out.write("# Проект DeFi Strategy Factory — проектные разговоры\n\n")
        for identity in dict.fromkeys(args.id):
            item = selected[identity]
            out.write(f"## {item.get('title') or 'Untitled'}\n\n")
            for role, when, text in visible_messages(item):
                label = "Пользователь" if role == "user" else "Ассистент"
                out.write(f"### {label} {when}\n\n{text}\n\n")


if __name__ == "__main__":
    main()

"""
Notion Content Processor — powered by Claude

Fetches content from a Notion page and processes it with Claude:
  - summarize
  - extract key points
  - rewrite / improve
  - custom task

Usage:
    python notion_processor.py <page_id_or_url> [--task summarize|extract|rewrite|custom]

Environment variables:
    ANTHROPIC_API_KEY   — your Anthropic API key
    NOTION_API_KEY      — your Notion integration token
"""

import os
import re
import sys
import argparse
import anthropic
from notion_client import Client as NotionClient


# ---------------------------------------------------------------------------
# Notion helpers
# ---------------------------------------------------------------------------

def extract_page_id(page_id_or_url: str) -> str:
    """Accept a raw page ID or a full Notion URL and return the bare page ID."""
    # Notion URLs look like: https://www.notion.so/Title-abc123def456...
    # The ID is the last 32-hex-char segment (with or without hyphens).
    url_match = re.search(r"([0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12})", page_id_or_url, re.I)
    if url_match:
        return url_match.group(1)
    return page_id_or_url.strip()


def block_to_text(block: dict) -> str:
    """Convert a single Notion block to plain text."""
    btype = block.get("type", "")
    data = block.get(btype, {})

    # Blocks that carry rich_text
    rich_text_types = {
        "paragraph", "heading_1", "heading_2", "heading_3",
        "bulleted_list_item", "numbered_list_item", "quote",
        "callout", "toggle", "to_do",
    }
    if btype in rich_text_types:
        texts = data.get("rich_text", [])
        line = "".join(t.get("plain_text", "") for t in texts)
        if btype == "heading_1":
            return f"# {line}"
        if btype == "heading_2":
            return f"## {line}"
        if btype == "heading_3":
            return f"### {line}"
        if btype == "bulleted_list_item":
            return f"- {line}"
        if btype == "numbered_list_item":
            return f"1. {line}"
        if btype == "quote":
            return f"> {line}"
        return line

    if btype == "code":
        texts = data.get("rich_text", [])
        code = "".join(t.get("plain_text", "") for t in texts)
        lang = data.get("language", "")
        return f"```{lang}\n{code}\n```"

    if btype == "divider":
        return "---"

    if btype == "image":
        url = (data.get("external") or data.get("file") or {}).get("url", "")
        return f"[image: {url}]"

    if btype == "table_row":
        cells = data.get("cells", [])
        row = " | ".join(
            "".join(t.get("plain_text", "") for t in cell)
            for cell in cells
        )
        return f"| {row} |"

    return ""  # unsupported block type — skip


def fetch_page_content(notion: NotionClient, page_id: str) -> tuple[str, str]:
    """
    Fetch a Notion page and return (title, content_as_markdown).
    Handles pagination automatically.
    """
    # Get page title
    page = notion.pages.retrieve(page_id=page_id)
    title = ""
    props = page.get("properties", {})
    for prop in props.values():
        if prop.get("type") == "title":
            rich = prop.get("title", [])
            title = "".join(t.get("plain_text", "") for t in rich)
            break

    # Fetch all blocks (paginated)
    lines: list[str] = []
    cursor = None
    while True:
        kwargs = {"block_id": page_id, "page_size": 100}
        if cursor:
            kwargs["start_cursor"] = cursor
        result = notion.blocks.children.list(**kwargs)
        for block in result.get("results", []):
            text = block_to_text(block)
            if text:
                lines.append(text)
        if not result.get("has_more"):
            break
        cursor = result.get("next_cursor")

    return title, "\n\n".join(lines)


# ---------------------------------------------------------------------------
# Claude processing
# ---------------------------------------------------------------------------

TASK_PROMPTS = {
    "summarize": (
        "Summarize the following Notion page content concisely. "
        "Capture the key ideas, decisions, and action items. "
        "Use bullet points for clarity."
    ),
    "extract": (
        "Extract the key points, action items, decisions, and any important "
        "data from the following Notion page content. "
        "Format as a structured list grouped by category."
    ),
    "rewrite": (
        "Rewrite the following Notion page content to be clearer, more concise, "
        "and better structured. Preserve all information but improve readability."
    ),
}


def process_with_claude(
    client: anthropic.Anthropic,
    title: str,
    content: str,
    task: str,
    custom_prompt: str | None = None,
) -> str:
    """Send Notion content to Claude and stream the response."""
    if task == "custom" and custom_prompt:
        system_instruction = custom_prompt
    else:
        system_instruction = TASK_PROMPTS.get(task, TASK_PROMPTS["summarize"])

    user_message = f"# {title}\n\n{content}" if title else content

    print(f"\n{'=' * 60}")
    print(f"Page: {title or '(untitled)'}")
    print(f"Task: {task}")
    print(f"{'=' * 60}\n")

    result_parts: list[str] = []

    with client.messages.stream(
        model="claude-opus-4-6",
        max_tokens=4096,
        system=system_instruction,
        messages=[{"role": "user", "content": user_message}],
    ) as stream:
        for text in stream.text_stream:
            print(text, end="", flush=True)
            result_parts.append(text)

    print("\n")
    return "".join(result_parts)


# ---------------------------------------------------------------------------
# Optional: write result back to Notion
# ---------------------------------------------------------------------------

def create_notion_page(
    notion: NotionClient,
    parent_page_id: str,
    title: str,
    content: str,
) -> str:
    """Create a new Notion page under the given parent with the processed content."""
    # Split content into paragraphs and build blocks
    paragraphs = [p.strip() for p in content.split("\n\n") if p.strip()]

    blocks = []
    for para in paragraphs[:100]:  # Notion API max 100 blocks per request
        if para.startswith("# "):
            blocks.append({
                "object": "block",
                "type": "heading_1",
                "heading_1": {"rich_text": [{"type": "text", "text": {"content": para[2:]}}]},
            })
        elif para.startswith("## "):
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": [{"type": "text", "text": {"content": para[3:]}}]},
            })
        elif para.startswith("- "):
            blocks.append({
                "object": "block",
                "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": [{"type": "text", "text": {"content": para[2:]}}]},
            })
        else:
            # Chunk long paragraphs (Notion limit: 2000 chars per rich_text entry)
            for chunk in [para[i:i+2000] for i in range(0, len(para), 2000)]:
                blocks.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": chunk}}]},
                })

    new_page = notion.pages.create(
        parent={"page_id": parent_page_id},
        properties={
            "title": {"title": [{"type": "text", "text": {"content": title}}]}
        },
        children=blocks,
    )
    return new_page["url"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Fetch a Notion page and process it with Claude."
    )
    parser.add_argument("page", help="Notion page ID or URL")
    parser.add_argument(
        "--task",
        choices=["summarize", "extract", "rewrite", "custom"],
        default="summarize",
        help="Processing task (default: summarize)",
    )
    parser.add_argument(
        "--prompt",
        default=None,
        help="Custom prompt (required when --task=custom)",
    )
    parser.add_argument(
        "--write-back",
        action="store_true",
        help="Create a new Notion page with the result under the same parent",
    )
    args = parser.parse_args()

    if args.task == "custom" and not args.prompt:
        parser.error("--prompt is required when --task=custom")

    # Clients
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    notion_key = os.environ.get("NOTION_API_KEY")

    if not anthropic_key:
        sys.exit("Error: ANTHROPIC_API_KEY environment variable not set.")
    if not notion_key:
        sys.exit("Error: NOTION_API_KEY environment variable not set.")

    claude = anthropic.Anthropic(api_key=anthropic_key)
    notion = NotionClient(auth=notion_key)

    page_id = extract_page_id(args.page)

    # Fetch
    print(f"Fetching Notion page {page_id}...")
    try:
        title, content = fetch_page_content(notion, page_id)
    except Exception as e:
        sys.exit(f"Error fetching Notion page: {e}")

    if not content.strip():
        sys.exit("Page has no readable content.")

    print(f"Fetched {len(content)} characters.")

    # Process with Claude
    result = process_with_claude(claude, title, content, args.task, args.prompt)

    # Optionally write back
    if args.write_back:
        result_title = f"{title} — {args.task.title()}" if title else f"Claude {args.task.title()}"
        print(f"Writing result back to Notion...")
        try:
            url = create_notion_page(notion, page_id, result_title, result)
            print(f"Created: {url}")
        except Exception as e:
            print(f"Warning: could not write to Notion: {e}")


if __name__ == "__main__":
    main()

---
name: lark-cli-guide
description: >
  Guide for using lark-cli to interact with Feishu/Lark platform APIs,
  documents, wikis, and messaging. Teaches agents how to create docs,
  move content to wikis, send messages (text and post format), and
  avoid common pitfalls like permission errors and table rendering
  issues. Use when working with Feishu documents, wikis, drive, or
  sending Feishu messages.
compatibility: Requires lark-cli >= 1.0.60 (npm install -g @larksuite/cli)
shepherd_category: capability
capability_contract: {}
---

# Lark CLI Guide

`lark-cli` is the Feishu open platform command-line tool.
This skill teaches agents **how to use it effectively**.

## Prerequisites

The agent must have lark-cli bound:
```bash
lark-cli config bind --identity bot-only
```

## Core Workflows

### Create a Feishu Document
```bash
lark-cli docs +create --api-version v2 --doc-format markdown --content "$(cat file.md)"
```

### Move Document to Wiki
```bash
lark-cli wiki +move --obj-token <doc_token> --obj-type docx \
  --target-space-id <space_id> --target-parent-token <node_token>
```

### Send a Feishu Message

Plain text:
```python
subprocess.run(["lark-cli", "api", "POST", "/open-apis/im/v1/messages",
    "--params", json.dumps({"receive_id_type": "chat_id"}),
    "--data", json.dumps({"receive_id": target, "msg_type": "text",
                          "content": json.dumps({"text": content})})])
```

Post rich text (for tables, formatting):
```python
subprocess.run(["lark-cli", "api", "POST", "/open-apis/im/v1/messages",
    "--params", json.dumps({"receive_id_type": "chat_id"}),
    "--data", json.dumps({"receive_id": target, "msg_type": "post",
                          "content": json.dumps({"zh_cn": {"content": [[{"tag": "md", "text": md_content}]]}}))]))
```

## Common Pitfalls

- **Permissions**: bot-created docs are not auto-authorized for the current user. Output the URL and prompt the user to manually authorize
- **Strict mode**: when in bot mode, `lark-cli auth login` is unavailable. Switching requires user confirmation
- **Tables in messages**: `send_message(msg_type="text")` degrades tables to plain text. Use `msg_type="post"` + `md` tag instead
- **Wiki nodes**: `wiki +node-create` creates a docx + wiki node. Use `wiki +node-get` to inspect

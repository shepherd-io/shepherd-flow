---
name: lark-markdown-format
description: >
  Feishu/Lark message Markdown rendering compatibility rules. All agents
  must follow these output format constraints when replying in Feishu.
  Covers the table prohibition, correct format alternatives, supported
  and unsupported elements, and message length limits. Use before sending
  any message to Feishu.
shepherd_category: knowledge
knowledge_contract: {}
---

# Feishu Markdown Rendering Compatibility

## Core Prohibition

🚫 **Never use Markdown tables (`|` pipe-delimited format) in Feishu messages.**

The Feishu gateway degrades pipe-delimited tables to plain text, losing all formatting.

## Self-Check Before Sending

Before every Feishu reply:

1. Scan the message body for `|` pipe characters
2. If `---|---` separator row is found, rewrite immediately
3. If a table is truly needed, send it via API using `msg_type="post"` + `md` tag

## Correct Format Alternatives

**Structured data with lists and bold**:
- **Module**: Agent Loop
- **Status**: ✅ Complete
- **Tests**: 25/25 pass

**Code in code blocks**:
```python
def hello():
    print("world")
```

**API-based table (emergency only)**:
```python
subprocess.run(["lark-cli", "api", "POST", "/open-apis/im/v1/messages",
    "--data", json.dumps({"msg_type": "post", "content": ...})])
```

## Supported Elements

- `**bold**` ✅
- `*italic*` ✅
- `` `code` `` ✅
- ` ```code block``` ` ✅
- `- list` / `1. ordered` ✅
- `## heading` ✅
- `> blockquote` ✅
- `--- divider` ✅

## Unsupported Elements

- `| table |` ❌ degraded to plain text
- `<html>` ❌ filtered

## Message Length

Single Feishu message limit is ~15,000 characters. Split longer messages
with `(1/3)` `(2/3)` `(3/3)` markers.

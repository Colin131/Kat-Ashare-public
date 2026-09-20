import io
import json
import sys


try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
except Exception:
    pass

# UserPromptSubmit runs every turn, so the language rule survives long sessions
# and compaction without depending on conversational memory.
try:
    payload = json.loads(sys.stdin.read() or "{}")
except json.JSONDecodeError:
    payload = {}

message = "[语言纪律] 用中文回复 Colin。技术代码与文档可保留英文,但与 Colin 的对话一律中文。"
print(json.dumps({
    "hookSpecificOutput": {
        "hookEventName": payload.get("hook_event_name", "UserPromptSubmit"),
        "additionalContext": message,
    }
}, ensure_ascii=False))

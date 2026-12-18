import re

DEFAULT_GLOBAL_CONCURRENCY = 10
DEFAULT_PER_AGENT_CONCURRENCY = 5
DEFAULT_WORKSPACE_ISOLATION = 'worktree'
WORKSPACE_ISOLATIONS = frozenset({'worktree', 'container'})

TERMINAL = frozenset({'succeeded', 'failed', 'timed_out', 'cancelled',
                      'interrupted', 'delivery_unknown'})


class HubError(Exception):
    def __init__(self, code, message, details=None):
        self.code = code
        self.details = details or {}
        super().__init__(message)

    def payload(self):
        from .store import Store
        return {"code": self.code, "message": redact(str(self)),
                "retryable": False, "details": Store.safe(self.details)}


# A value that is a type or literal keyword is code (`apiKey: string | null`), not a secret.
_NOT_A_SECRET = (r'(?!(?:string|number|boolean|bigint|symbol|object|any|unknown|never|void'
                 r'|null|undefined|true|false)\b)')
# Provider keys are long and stand alone: `task-`, `disk-` or `Flask-` must stay intact.
_KEY_TOKEN = re.compile(r'(?<![A-Za-z0-9])(?:sk-|ccr-profile-)[A-Za-z0-9_-]{16,}')


def redact(text):
    text = str(text)
    text = _KEY_TOKEN.sub('[REDACTED]', text)
    text = re.sub(r'(?im)((?:authorization|cookie)\s*:\s*)(?=\S)' + _NOT_A_SECRET + r'[^\r\n]+', r'\1[REDACTED]', text)
    text = re.sub(r'(?i)("(?:api[_-]?key|access_token|auth_token|token|password|cookie|authorization)"\s*:\s*)"(?:\\.|[^"\\])*"',
                  r'\1"[REDACTED]"', text)
    text = re.sub(r'(?i)((?:api[_-]?key|token|password)\s*[=:]\s*)' + _NOT_A_SECRET + r'[^\s&,;"}]+',
                  r'\1[REDACTED]', text)
    # CLI / quoted secret flags before any display slicing.
    text = re.sub(
        r'''(?i)(--?(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?token|authorization))(\s+|=)([^\s"']+|"[^"\n]*"|'[^'\n]*')''',
        r'\1\2[REDACTED]', text)
    text = re.sub(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+', 'Bearer [REDACTED]', text)
    text = re.sub(r'''(?i)(?:https?|wss?|ftp)://[^\s<>"']+@[^\s<>"']+''', '[URL]', text)
    return text

"""Edit DCS-ATC's config.jsonc in place: change one value and keep every comment, blank line and the layout."""
import json
import re

_ws = re.compile(r'(\s+|//[^\n]*|/\*.*?\*/)+', re.S)


class _P:
    def __init__(self, text: str):
        self.s, self.i = text, 0
        self.spans: dict[tuple, tuple[int, int]] = {}   # path -> (start, end) of the value text

    def skip(self):
        m = _ws.match(self.s, self.i)
        if m:
            self.i = m.end()

    def string(self) -> str:
        start = self.i
        self.i += 1
        while self.s[self.i] != '"':
            self.i += 2 if self.s[self.i] == '\\' else 1
        self.i += 1
        return json.loads(self.s[start:self.i])

    def value(self, path: tuple):
        self.skip()
        start = self.i
        c = self.s[self.i]
        if c == '{':
            self.i += 1
            while True:
                self.skip()
                if self.s[self.i] == '}':
                    self.i += 1
                    break
                key = self.string()
                self.skip()
                assert self.s[self.i] == ':', f"':' expected at {self.i}"
                self.i += 1
                self.value(path + (key,))
                self.skip()
                if self.s[self.i] == ',':
                    self.i += 1
        elif c == '[':
            self.i += 1
            n = 0
            while True:
                self.skip()
                if self.s[self.i] == ']':
                    self.i += 1
                    break
                self.value(path + (n,))
                n += 1
                self.skip()
                if self.s[self.i] == ',':
                    self.i += 1
        elif c == '"':
            self.string()
        else:
            m = re.compile(r'-?[0-9.eE+-]+|true|false|null').match(self.s, self.i)
            assert m, f"value expected at {self.i}"
            self.i = m.end()
        self.spans[path] = (start, self.i)


def parse(text: str) -> tuple[dict, dict]:
    """(data, spans): the config as Python data, and where each value sits in the text."""
    p = _P(text)
    p.value(())
    return loads(text), p.spans


def loads(text: str):
    """JSONC -> Python: comments and trailing commas removed (strings left alone)."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while text[j] != '"':
                j += 2 if text[j] == '\\' else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith('//', i):
            i = text.find('\n', i) if text.find('\n', i) != -1 else n
        elif text.startswith('/*', i):
            i = text.find('*/', i) + 2
        else:
            out.append(c)
            i += 1
    return json.loads(re.sub(r',(\s*[}\]])', r'\1', ''.join(out)))


def set_value(text: str, path: tuple, value) -> str:
    """Replace one existing value (top-level key or object member, e.g. ("Frequencies", "Tower"))."""
    _, spans = parse(text)
    if path not in spans:
        raise KeyError(".".join(map(str, path)))
    start, end = spans[path]
    new = json.dumps(value, ensure_ascii=False)
    result = text[:start] + new + text[end:]
    loads(result)   # still valid
    return result


def add_value(text: str, key: str, value) -> str:
    """Add a new top-level key after the last one (keeps everything else as it is)."""
    _, spans = parse(text)
    tops = [(spans[k][1], k) for k in spans if len(k) == 1]
    if not tops:
        raise ValueError("config has no settings")
    end = max(tops)[0]
    eol = text.find('\n', end)
    eol = len(text) if eol == -1 else eol
    line_rest = text[end:eol]
    if line_rest.strip() and not line_rest.strip().startswith('//'):
        eol = end   # something else on the line (e.g. the closing brace): insert right after the value
    new = (text[:end] + "," + text[end:eol] + "\n  " + json.dumps(key) + ": " +
           json.dumps(value, ensure_ascii=False) + text[eol:])
    loads(new)
    return new

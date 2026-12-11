"""Mistakes agents have made here more than once. Each failure says what to use instead.

To break a rule on purpose, put this on the offending line:
    rule-ok(<rule>) <reason>; until YYYY-MM-DD; approved by <person>
"""
import re
import subprocess
from datetime import date
from pathlib import Path
from typing import NamedTuple

import pytest

ROOT = Path(__file__).parent.parent
EXCEPTION = re.compile(r"rule-ok\((?P<rule>[\w-]+)\) (?P<reason>.{10,}); until (?P<until>\d{4}-\d\d-\d\d); approved by \w+")


class Rule(NamedTuple):
    name: str
    files: str        # regex over repo paths
    allowed: tuple[str, ...]
    pattern: str      # what a line may not contain
    instead: str


RULES = [
    Rule("footage-files", r"^(wash_dishes|scripts)/.*\.py$", ("wash_dishes/recordings.py",),
         r"""glob\(\s*f?['"][^'"]*\.ts['"]""",
         "Use recordings(), finished() or retained_segments() from wash_dishes/recordings.py. "
         "Retention deletes footage between a glob and a stat, which has crashed footage searches."),
]


def excused(rule, line, today):
    note = EXCEPTION.search(line)
    return bool(note) and note["rule"] == rule.name and today <= date.fromisoformat(note["until"])


def offences(rule, sources, *, today=None):
    return [f"{path}:{number}: {line.strip()}"
            for path, text in sources if re.search(rule.files, path) and path not in rule.allowed
            for number, line in enumerate(text.splitlines(), 1)
            if re.search(rule.pattern, line) and not excused(rule, line, today or date.today())]


def repo_sources():
    tracked = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                             cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    for name in tracked:
        path = ROOT / name
        if path.suffix in (".py", ".js", ".mjs", ".sh") and path.is_file():
            yield name, path.read_text()


@pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule.name)
def test_rule_holds(rule):
    found = offences(rule, repo_sources())
    assert not found, f"{rule.instead}\n" + "\n".join(found)


@pytest.mark.parametrize("name,path,line", [
    # Each line below really shipped.
    ("footage-files", "wash_dishes/tracing.py",
     "complete = sorted((p for p in self.media.buffer.glob('*.ts') if not p.is_symlink()), key=lambda p: p.stat().st_mtime)[:-1]"),
    ("footage-files", "wash_dishes/media.py", 'for path in self.buffer.glob("*.ts"):'),
])
def test_rule_catches_the_mistake_that_shipped(name, path, line):
    [rule] = [r for r in RULES if r.name == name]
    assert offences(rule, [(path, line)])


def test_an_exception_needs_a_reason_an_unexpired_date_and_a_person():
    rule = RULES[0]
    line = 'buffer.glob("*.ts")  # rule-ok(footage-files) one-off repair script; until 2026-12-31; approved by Ezzy'
    assert not offences(rule, [("scripts/x.py", line)], today=date(2026, 12, 31))
    assert offences(rule, [("scripts/x.py", line)], today=date(2027, 1, 1))
    assert offences(rule, [("scripts/x.py", line.replace("; approved by Ezzy", ""))], today=date(2026, 12, 1))

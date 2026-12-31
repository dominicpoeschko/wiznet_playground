#!/usr/bin/env python3
"""Network names and passphrases out of a log before it is written.

    ./scripts/redact.py         # against made-up credentials

soak.py and soak_all.py keep every line a suite prints for hours, and on the radio those lines name networks: ours
(the credentials file) and the neighbours' (the portal suite scans, and prints what it heard). A log is handed on;
the names are nobody else's business. So nothing is written raw and cleaned later: a `Redactor` stands between the
child's output and the file. Without one there is no file - never a fallback that copies.

    Redactor.of_file(path)  the values of a credentials file (wifi_settings.py; its checks, its CredentialsError)
    redactor.learn(names)   more names, as soon as they are known (the device's own list of what it heard)
    redactor(line)          the line without them, and without what the portal suite prints of a scan
"""
import html
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse

import wifi_settings

NETWORK = '<network>'
SECRET = '<secret>'
# A name this short is taken out only where it stands alone: `lab` must not eat into `t1s_lab.sh`.
ANYWHERE_FROM = 8
# net_portal.py: the names in a scan's summary, and the two cases named after a network (its first letters).
PORTAL = [(re.compile(r'(scan-finds-networks\s+\d+ networks: ).*'), rf'\g<1>{NETWORK}'),
          (re.compile(r'(page-(?:lists|escapes)-).*'), rf'\g<1>{NETWORK}')]


def _spellings(value):
    """How a value can appear: as it is, in a page, in a form, in a string literal."""
    return {value, html.escape(value), html.escape(value, quote=False), urllib.parse.quote(value),
            urllib.parse.quote_plus(value), repr(value)[1:-1], json.dumps(value)[1:-1]}


class Redactor:
    def __init__(self):
        self._words = {}
        self._pattern = None
        self._lock = threading.Lock()

    @classmethod
    def of_file(cls, path):
        """The values of a credentials file. Raises wifi_settings.CredentialsError, which names no value."""
        out = cls()
        for network in wifi_settings.read_credentials(path).values():
            if network is not None:
                name, passphrase = (part.decode('utf-8') for part in network)
                out.learn([passphrase], SECRET)
                out.learn([name])
        return out

    def learn(self, values, shown=NETWORK):
        with self._lock:
            for value in values:
                for spelling in _spellings(value) if value else ():
                    self._words.setdefault(spelling, shown)
            parts = [re.escape(word) if len(word) >= ANYWHERE_FROM else rf'(?<!\w){re.escape(word)}(?!\w)'
                     for word in sorted(self._words, key=len, reverse=True)]
            self._pattern = re.compile('|'.join(parts)) if parts else None

    def __call__(self, text):
        with self._lock:
            pattern = self._pattern
        if pattern is not None:
            text = pattern.sub(lambda found: self._words[found.group(0)], text)
        for portal, instead in PORTAL:
            text = portal.sub(instead, text)
        return text


def copy(stream, out, redactor, also=None):
    """Every line of a byte stream to the text file `out` (and to `also(line)`), redacted. Returns at its end."""
    for raw in iter(stream.readline, b''):
        line = redactor(raw.decode('utf-8', 'replace'))
        out.write(line)
        out.flush()
        if also is not None:
            also(line)


def self_test():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got!r}, expected {wanted!r}')

    with tempfile.TemporaryDirectory() as tmp:
        conf = pathlib.Path(tmp) / 'networks.conf'
        conf.write_text('WIZNET_WIFI_SSID=Corner & Shop\nWIZNET_WIFI_PASSPHRASE=made up "phrase"\n'
                        'WIZNET_AP_SSID=lab\nWIZNET_AP_PASSPHRASE=another-one\n')
        conf.chmod(0o600)
        clean = Redactor.of_file(conf)
        expect('a name and a passphrase', clean('joining "Corner & Shop" with made up "phrase"\n'),
               f'joining "{NETWORK}" with {SECRET}\n')
        expect('in a page, a form and a literal', [clean(text) for text in (
            '<b>Corner &amp; Shop</b>', 'ssid=Corner+%26+Shop&pass=made+up+%22phrase%22', r'made up \"phrase\"')],
            [f'<b>{NETWORK}</b>', f'ssid={NETWORK}&pass={SECRET}', SECRET])
        expect('a short name where it stands alone', clean('ap lab, t1s_lab.sh labels'),
               f'ap {NETWORK}, t1s_lab.sh labels')
        out = pathlib.Path(tmp) / 'out.log'
        child = subprocess.Popen([sys.executable, '-c', 'print("one"); print("two: another-one")'],
                                 stdout=subprocess.PIPE)
        with out.open('w') as f:
            copy(child.stdout, f, clean)
        child.wait()
        expect('a child\'s output', out.read_text(), f'one\ntwo: {SECRET}\n')
        conf.chmod(0o644)
        try:
            Redactor.of_file(conf)
            failures.append('a file others can read was taken')
        except wifi_settings.CredentialsError as error:
            expect('the refusal names no value', 'Corner' in str(error), False)
    nobody = Redactor()
    expect('a scan of the portal suite', nobody('  [PASS] scan-finds-networks      3 networks: Mill, Hill, Vale'),
           f'  [PASS] scan-finds-networks      3 networks: {NETWORK}')
    expect('its cases named after a network',
           [nobody(f'  [PASS] page-{what}-Old Mill Lan  found')
            for what in ('lists', 'escapes')],
           [f'  [PASS] page-{what}-{NETWORK}' for what in ('lists', 'escapes')])
    expect('and nothing else of it', nobody(
        '  [PASS] page-has-form  '), '  [PASS] page-has-form  ')
    nobody.learn(['Old Mill Lane'])
    expect('a name learnt later', nobody(
        'heard Old Mill Lane'), f'heard {NETWORK}')
    for line in failures:
        print(f'redact: {line}')
    print(f'redact: {"FAILED" if failures else "ok"} (self-test)')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(self_test())

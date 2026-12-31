#!/usr/bin/env python3
"""Whose is a ping that goes unanswered?

The device counts echo requests (`net.icmp_received`), the replies it handed to its link
(`net.icmp_echo_replies`) and its reasons for not answering (`net.icmp_echo_rate_limited`,
`net.icmp_echo_replies_unsent`, `net.packet_pool_exhausted`). Read before and after a ping run (the admin port's
`metrics`), they say where a lost echo went: never reached the stack, left unanswered by it, or handed over and
lost behind it - the driver, the wire, or the machine that pinged. "20 sent, 19 received" alone cannot.

    python3 echo_blame.py        # the self-test: exit 0, or 1 with a line a failure
"""
import sys


def counters_from_metrics(text, v6=False):
    """The five counters out of a `metrics` reply, or None when it has none of them (no admin port, or an image built without them)."""
    values = {}
    for line in (text or '').splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith('net.'):
            try:
                values[parts[0][4:]] = int(parts[1])
            except ValueError:
                pass
    family = 'icmpv6' if v6 else 'icmp'
    names = {'requests': f'{family}_received', 'replies': f'{family}_echo_replies',
             'unsent': f'{family}_echo_replies_unsent', 'limited': f'{family}_echo_rate_limited',
             'pool': 'packet_pool_exhausted'}
    if names['replies'] not in values:
        return None
    return {key: values.get(name, 0) for key, name in names.items()}


def who_lost_it(before, after, sent, answered):
    """Of `sent` echo requests `answered` came back: where the others went, by the device's counters."""
    if before is None or after is None:
        return "the device's echo counters were not read (no admin port, or an image without them)"
    moved = {key: after[key] - before[key] for key in before}
    if moved['requests'] < sent:
        return (f"{sent - moved['requests']} request(s) never reached the device's stack "
                f"(it counted {moved['requests']} of {sent})")
    if moved['replies'] < sent:
        return (f"the device left {moved['requests'] - moved['replies']} unanswered (reply budget "
                f"{moved['limited']}, link refused {moved['unsent']}, no packet {moved['pool']})")
    return (f"the device handed {moved['replies']} replies to its link and {sent - answered} did not arrive: lost "
            'behind its stack (driver, wire or this machine)')


def self_test():
    failures = []

    def expect(what, got, wanted):
        if wanted not in str(got):
            failures.append(f'{what}: {got!r}, expected it to say {wanted!r}')

    text = ('net.frames_received 900\nnet.icmp_received 100\nnet.icmp_echo_replies 90\n'
            'net.icmp_echo_replies_unsent 2\nnet.icmp_echo_rate_limited 3\nnet.packet_pool_exhausted 4\n'
            'net.icmpv6_received 7\nnet.icmpv6_echo_replies 6\ndrv.stage_drops 1\nend\n')
    v4 = counters_from_metrics(text)
    expect('the IPv4 counters', v4,
           "'requests': 100, 'replies': 90, 'unsent': 2, 'limited': 3, 'pool': 4")
    expect('the IPv6 counters', counters_from_metrics(
        text, v6=True), "'requests': 7, 'replies': 6, 'unsent': 0")
    expect('an image without the counters', counters_from_metrics(
        'net.icmp_received 5\nend\n'), 'None')
    expect('no reply from the admin port', counters_from_metrics(None), 'None')

    def after(requests, replies, unsent=0, limited=0, pool=0):
        return {'requests': 100 + requests, 'replies': 90 + replies, 'unsent': 2 + unsent, 'limited': 3 + limited,
                'pool': 4 + pool}

    expect('a request that did not arrive', who_lost_it(
        v4, after(19, 19), 20, 19), '1 request(s) never reached')
    expect('a request the stack did not answer', who_lost_it(v4, after(20, 19, limited=1), 20, 19),
           'left 1 unanswered (reply budget 1, link refused 0, no packet 0)')
    expect('a reply the link refused', who_lost_it(
        v4, after(20, 18, unsent=2), 20, 18), 'link refused 2')
    expect('a reply lost behind the stack', who_lost_it(v4, after(20, 20), 20, 19),
           'handed 20 replies to its link and 1 did not arrive')
    expect('other echoes at the same time do not hide it', who_lost_it(v4, after(25, 25), 20, 18),
           'and 2 did not arrive')
    expect('no counters', who_lost_it(None, v4, 20, 19), 'were not read')

    for line in failures:
        print(f'echo_blame: {line}')
    print(f'echo_blame: {"FAILED" if failures else "ok"} (self-test)')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(self_test())

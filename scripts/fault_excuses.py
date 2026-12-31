#!/usr/bin/env python3
"""What an injected fault explains: the counters one case of net_faults.py may move, and how far.

    ./scripts/fault_excuses.py        # the table, against measured cases

A soak runs the fault suite every cycle, and that suite moves malfunction counters on purpose. Taken as "whatever
moves here is the injection" it was the one suite in which a real malfunction could not be seen: a checksum drop, a
second stall behind the injected one, a re-initialisation nobody asked for. So the injection excuses what it causes
and nothing else. net_faults.py writes each case's counter differences (`--deltas`), and `explained()` says what of
them the case accounts for:

    its own counter     as many as events were armed (`tx_drop 15`: fifteen)
    a chip restart      frames that were staged, one of the driver's restarts, and what TCP does over the outage
    lost frames         TCP's repair of them, bounded by the number lost
    a refused buffer    the refusals passed up to whoever asked for it
    a lost address      the connections that had it

What is left over is judged by the weather list (weather.py judge_faults): known/weather.txt under the suite
`faults`, or under `faults/<case>` for one case alone. The bounds come from the drivers and the cases, and hold for
every case measured so far (the self-test has the largest value of each: four runs on the CH390 board) and for the
sums of 290 fault runs of earlier soaks on all five images. What is one link's own - a full ring refusing while its
chip withholds transmit, bad bus headers while the radio's restarts - is no property of the fault and has its entry in
the weather list.
"""
import sys

# The case that ends the suite: the board restarts in the middle of a transfer, and its counters begin again.
REBOOT = 'reboot-under-load'

# A staging ring's frames, the largest of the firmware's traits (txStagingFrames): a restart drops at most a full one.
STAGED_FRAMES = 24
# What TCP does over an outage of at most the cases' settle times: a retransmission timer doubles from 200 ms, six
# times in 13 s, and a case has two connections (its echo stream and an admin session); either end may be the sender.
OUTAGE_REPEATS = 12
# Frames that follow a lost one before the loss is known: the echo stream has a few 1 KiB blocks under way.
FRAMES_BEHIND_A_LOSS = 4
# A DHCP exchange beside another host's: its broadcast answers are not for this board.
DHCP_BYSTANDERS = 20
# Connections a case can have open when the address goes or the board restarts: echo or bulk, and admin sessions.
CONNECTIONS = 6
# The admin sessions of one case (net_faults.py run_case): the counters before it, the arming, `fault none`, the
# counters after it, the count that fired.
SESSIONS_OF_A_CASE = 5
# What net.tcp_address_lost counts when `dhcp_expire` takes the address: every connection that is not `closed`
# (kvasir_devices Tcp::followAddress), in TIME-WAIT too, which lasts 10 s (NetTraits::tcpTimeWait) and is the board's
# where it closed first or both did at once. Of the admin sessions that is a matter of who is faster: captured on the
# W5500, a release image in 27 of 27, a sanitize image in 1 of 14. Hence 3 or 4 in 14 runs of the suite and 8 in two.
# At most it is the sessions of the case before (its end is 5 s ago, PAUSE_SECONDS; the end of the one before that 12 s,
# for a case has 2 s of traffic), the counters before this case and its arming, its stream, and the traffic when that
# was quicker than the expiry.
# That is a mistake of the COUNTER, to be corrected there: a closed connection has lost nothing. What is left then is
# the arming, the stream and the traffic: OWN_CONNECTIONS + 1.
HOLD_THE_ADDRESS = SESSIONS_OF_A_CASE + 2 + 2
# What of the checked stream was under way when the chip restarted: repaired after the timeout, one block at a time.
STREAM_REPAIRS = 6
# The connections a case itself keeps open, its stream and an admin session: silent for longer than its timer, each
# starts again from its first window (RFC 5681 4.1).
OWN_CONNECTIONS = 2
# Frames the W5500's driver reads before it writes the read pointer back (W5500_raw.hpp rxBatchMaxFrames): a wedged bus
# inside a batch makes it read again what it had passed on.
READ_AGAIN = 8

# The faults (the arm's first word: two cases can ask two questions about one fault) whose recovery is a restart of the
# chip, whatever the driver calls it. A wedged bus is one on the LAN8651 (txn_stalls: re-initialised); on the W5500 and
# the CH390 the bus is resynced and the chip runs on. A SEND_OK that never comes is none on the W5500 (send_timeouts):
# its driver gives up the frame, and the one written behind it.
RESTARTS = {'send_ok_lost', 'rx_stall', 'cmd_q_stall'}
RESTART_COUNTERS = {'drv.txn_stalls'}
NO_RESTART = {'drv.send_timeouts'}
FRAMES_OF_A_LOST_SEND = 2
# The radio counts both ends of the same thing, whichever of them the case is proved by.
RADIO_RESTART = ('drv.tx_credit_stalls', 'drv.chip_restarts')


def _handshakes():
    """What a lost frame or an outage does to a connection that is being opened, or was replaced meanwhile: the SYN
    again, its answer to nobody, and segments of before the outage that fail the timestamp check (RFC 7323 5.3) and are
    answered by an ACK."""
    return {name: CONNECTIONS for name in ('net.tcp_duplicate_syns', 'net.tcp_syn_ack_dropped',
                                           'net.tcp_paws_dropped', 'net.tcp_challenge_acks')}


def _lost_frames(count):
    """TCP's repair of `count` frames that never arrived, whichever end had sent them."""
    each = ('net.tcp_retransmit_timeouts', 'net.tcp_fast_retransmits', 'net.tcp_sack_retransmits',
            'net.tcp_rack_retransmits_lost', 'net.tcp_timeout_repairs')
    behind = ('net.tcp_dup_acks', 'net.tcp_rx_duplicate_segments', 'net.tcp_out_of_order_parked',
              'net.tcp_out_of_order_dropped')
    return {**_handshakes(), **{name: count for name in each},
            **{name: count * FRAMES_BEHIND_A_LOSS for name in behind}}


def _chip_restart():
    return {**_handshakes(), 'drv.stage_lost': STAGED_FRAMES, 'net.frames_dropped_not_for_us': DHCP_BYSTANDERS,
            'net.tcp_retransmit_timeouts': OUTAGE_REPEATS, 'net.tcp_rx_duplicate_segments': OUTAGE_REPEATS,
            'net.tcp_timeout_repairs': STREAM_REPAIRS, 'net.tcp_dup_acks': STREAM_REPAIRS,
            'net.tcp_out_of_order_parked': STREAM_REPAIRS,
            'net.tcp_cwnd_restarts': OWN_CONNECTIONS,
            # The PHY negotiates anew, and a link that goes once more closes the connections (seen in 1 of 9 runs).
            'net.tcp_dropped_no_connection': CONNECTIONS, 'net.tcp_resets_sent': CONNECTIONS}


def _address_lost():
    return {'net.frames_dropped_not_for_us': DHCP_BYSTANDERS, 'net.tcp_address_lost': HOLD_THE_ADDRESS,
            'net.tcp_dropped_no_connection': CONNECTIONS, 'net.tcp_resets_sent': CONNECTIONS,
            'net.udp_send_refused': CONNECTIONS}


def armed_events(arm):
    """The count of `tx_drop 15`."""
    words = str(arm).split()
    return int(words[-1]) if len(words) > 1 and words[-1].isdigit() else 1


def explained(case, counter='', arm=''):
    """{counter: how far it may move} for one case: its name, the counter that proves its recovery, what was armed."""
    if case == REBOOT:
        # Counted from the boot on: the peer goes on sending into a connection the board no longer knows, and
        # frames wait for the first neighbour answers.
        return {**_address_lost(), 'net.tcp_address_lost': 0, 'net.neighbor_parked_dropped': CONNECTIONS,
                'net.tcp_segments_refused': CONNECTIONS}
    events = armed_events(arm)
    fault = (arm.split() or [case])[0]
    if counter in NO_RESTART:
        out = _lost_frames(FRAMES_OF_A_LOST_SEND * events)
    elif fault in RESTARTS or counter in RESTART_COUNTERS:
        out = _chip_restart()
        if counter in RADIO_RESTART:
            out.update(dict.fromkeys(RADIO_RESTART, events))
    elif fault in ('tx_drop', 'rx_drop'):
        out = {**_lost_frames(events), 'drv.injected_drops': events,
               'net.tcp_cwnd_restarts': OWN_CONNECTIONS}
    elif fault == 'spi_wedge':
        # ... a segment that came again behind a newer one fails the timestamp check.
        out = dict.fromkeys(('net.tcp_rx_duplicate_segments',
                            'net.tcp_paws_dropped'), READ_AGAIN)
    elif fault == 'rx_corrupt_len':
        # The receive ring is thrown away with what was in it: the blocks under way.
        out = _lost_frames(FRAMES_BEHIND_A_LOSS)
    elif fault == 'pool_exhaust':
        # A refused packet is a refused segment or datagram going out, and a lost frame coming in (the radio), or
        # one that took the copy path (the LAN8651).
        out = {**_lost_frames(events), 'net.tcp_segments_refused': events, 'net.udp_send_refused': events,
               'drv.rx_drops': events, 'drv.pool_exhausted': events}
    elif fault == 'stage_overflow':
        out = {'drv.stage_drops': events,
               'net.tcp_segments_refused': events, 'net.udp_send_refused': events}
    elif fault == 'dhcp_expire':
        out = _address_lost()
    else:
        out = {}
    if counter:
        out[counter] = events
    return out


# The largest movement of every watched counter, case by case: four runs on the CH390 board, then, since the checked
# stream stays open through an outage, three on each of the five images.
MEASURED = [
    ('spi_wedge', 'spi_wedge 1', 'drv.spi_wedges', {'drv.spi_wedges': 1}),
    ('send_ok_lost', 'send_ok_lost 1', 'drv.tx_timeouts',
     {'drv.stage_lost': 5, 'drv.tx_timeouts': 1, 'net.frames_dropped_not_for_us': 2,
      'net.tcp_retransmit_timeouts': 3, 'net.tcp_rx_duplicate_segments': 2}),
    ('rx_corrupt_len', 'rx_corrupt_len 1', 'drv.rx_pointer_resets',
     {'drv.rx_pointer_resets': 1, 'net.tcp_retransmit_timeouts': 1}),
    ('rx_stall', 'rx_stall 1', 'drv.chain_stalls',
     {'drv.chain_stalls': 1, 'drv.stage_lost': 4, 'net.frames_dropped_not_for_us': 2,
      'net.tcp_retransmit_timeouts': 3, 'net.tcp_rx_duplicate_segments': 3}),
    ('cmd_q_stall', 'cmd_q_stall 1', 'drv.cmd_q_stalls',
     {'drv.cmd_q_stalls': 1, 'drv.stage_lost': 5, 'net.frames_dropped_not_for_us': 2,
      'net.tcp_retransmit_timeouts': 3, 'net.tcp_rx_duplicate_segments': 3}),
    ('tx_drop', 'tx_drop 15', 'drv.injected_drops',
     {'drv.injected_drops': 15, 'net.tcp_dup_acks': 1, 'net.tcp_retransmit_timeouts': 6}),
    ('rx_drop', 'rx_drop 15', 'net.tcp_retransmit_timeouts',
     {'net.tcp_retransmit_timeouts': 3}),
    ('pool_exhaust', 'pool_exhaust 5', 'net.packet_pool_exhausted',
     {'net.packet_pool_exhausted': 5, 'net.tcp_segments_refused': 5}),
    ('stage_overflow', 'stage_overflow 40', 'drv.stage_drops',
     {'drv.stage_drops': 40, 'net.tcp_segments_refused': 40}),
    ('dhcp_expire', 'dhcp_expire 1', 'net.dhcp_leases_acquired',
     {'net.frames_dropped_not_for_us': 8, 'net.tcp_address_lost': 3, 'net.tcp_dropped_no_connection': 1,
      'net.tcp_resets_sent': 1, 'net.udp_send_refused': 2}),
    ('spi_wedge', 'spi_wedge 1', 'drv.spi_wedges',
     {'drv.spi_wedges': 1, 'net.tcp_rx_duplicate_segments': 2, 'net.tcp_paws_dropped': 1}),
    ('spi_wedge', 'spi_wedge 1', 'drv.txn_stalls',
     {'drv.txn_stalls': 1, 'drv.stage_lost': 6, 'net.tcp_retransmit_timeouts': 3}),
    ('send_ok_lost', 'send_ok_lost 1', 'drv.tx_stalls',
     {'drv.tx_stalls': 1, 'drv.stage_lost': 12, 'net.tcp_retransmit_timeouts': 8, 'net.tcp_rx_duplicate_segments': 5,
      'net.tcp_timeout_repairs': 5}),
    ('send_ok_lost', 'send_ok_lost 1', 'drv.tx_credit_stalls',
     {'drv.tx_credit_stalls': 1, 'drv.chip_restarts': 1, 'drv.stage_lost': 16, 'net.frames_dropped_not_for_us': 5,
      'net.tcp_retransmit_timeouts': 8, 'net.tcp_rx_duplicate_segments': 7, 'net.tcp_timeout_repairs': 5,
      'net.tcp_dup_acks': 1}),
    ('broadcast_restart', 'send_ok_lost 1', 'drv.chip_restarts',
     {'drv.tx_credit_stalls': 1, 'drv.chip_restarts': 1, 'drv.stage_lost': 16, 'net.frames_dropped_not_for_us': 12,
      'net.tcp_retransmit_timeouts': 4, 'net.tcp_rx_duplicate_segments': 4, 'net.tcp_timeout_repairs': 1,
      'net.tcp_dropped_no_connection': 4, 'net.tcp_resets_sent': 1}),
    ('cmd_q_stall', 'cmd_q_stall 1', 'drv.cmd_q_stalls',
     {'drv.cmd_q_stalls': 1, 'drv.stage_lost': 8, 'net.frames_dropped_not_for_us': 3, 'net.tcp_paws_dropped': 1,
      'net.tcp_retransmit_timeouts': 5, 'net.tcp_rx_duplicate_segments': 5, 'net.tcp_cwnd_restarts': 1,
      'net.tcp_dup_acks': 1, 'net.tcp_dropped_no_connection': 2, 'net.tcp_resets_sent': 2}),
    ('rx_stall', 'rx_stall 1', 'drv.rx_stalls', {
     'drv.rx_stalls': 1, 'net.tcp_out_of_order_parked': 1}),
    ('rx_drop', 'rx_drop 15', 'net.tcp_retransmit_timeouts',
     {'net.tcp_retransmit_timeouts': 4, 'net.tcp_cwnd_restarts': 1}),
    ('dhcp_expire', 'dhcp_expire 1', 'net.dhcp_leases_acquired',
     {'net.frames_dropped_not_for_us': 20, 'net.tcp_address_lost': 4, 'net.tcp_dropped_no_connection': 3,
      'net.tcp_resets_sent': 3}),
    # The LAN8651, both cycles of the first soak with a pause behind each case: seven sessions in TIME-WAIT.
    ('dhcp_expire', 'dhcp_expire 1', 'net.dhcp_leases_acquired',
     {'net.frames_dropped_not_for_us': 11, 'net.tcp_address_lost': 8, 'net.tcp_dropped_no_connection': 2,
      'net.tcp_resets_sent': 2}),
]


def left_over(case, counter, arm, delta):
    """What of `delta` the case does not explain: {counter: how much more than explained}."""
    known = explained(case, counter, arm)
    return {name: moved - known.get(name, 0) for name, moved in delta.items() if moved > known.get(name, 0)}


def self_test():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got!r}, expected {wanted!r}')

    for case, arm, counter, delta in MEASURED:
        expect(f'{case}: what was measured is explained',
               left_over(case, counter, arm, delta), {})
    expect('a second stall behind the injected one is not',
           left_over('rx_stall', 'drv.rx_stalls', 'rx_stall 1', {'drv.rx_stalls': 2}), {'drv.rx_stalls': 1})
    expect('nor a fault of another kind', left_over('spi_wedge', 'drv.spi_wedges', 'spi_wedge 1', {
        'drv.spi_wedges': 1, 'drv.rx_stalls': 1}), {'drv.rx_stalls': 1})
    expect('nor a checksum that was wrong, in any case', [case for case, arm, counter, _ in MEASURED if not left_over(
        case, counter, arm, {'net.frames_dropped_checksum': 1})], [])
    expect('nor frames lost at a restart where nothing restarts the chip',
           left_over('spi_wedge', 'drv.spi_wedges', 'spi_wedge 1', {'drv.stage_lost': 1}), {'drv.stage_lost': 1})
    expect('a wedged bus is a chip restart on the LAN8651',
           left_over('spi_wedge', 'drv.txn_stalls', 'spi_wedge 1', {'drv.txn_stalls': 1, 'drv.stage_lost': 3}), {})
    expect('withheld credit is one on the radio', left_over('send_ok_lost', 'drv.tx_credit_stalls', 'send_ok_lost 1', {
        'drv.tx_credit_stalls': 1, 'drv.chip_restarts': 2}), {'drv.chip_restarts': 1})
    for proof in RADIO_RESTART:
        expect(f'the same under another name, proved by {proof}', left_over(
            'broadcast_restart', proof, 'send_ok_lost 1',
            {'drv.tx_credit_stalls': 1, 'drv.chip_restarts': 2, 'drv.stage_lost': 9}), {'drv.chip_restarts': 1})
    expect('a lost SEND_OK is none on the W5500', left_over('send_ok_lost', 'drv.send_timeouts', 'send_ok_lost 1', {
        'drv.send_timeouts': 1, 'net.tcp_retransmit_timeouts': 2, 'drv.stage_lost': 1}), {'drv.stage_lost': 1})
    expect('a handshake that lost its frames', left_over('rx_drop', 'net.tcp_retransmit_timeouts', 'rx_drop 15', {
        'net.tcp_duplicate_syns': 4, 'net.tcp_syn_ack_dropped': 3, 'net.tcp_paws_dropped': 6}), {})
    expect('segments refused by a ring that is full while the chip restarts are the link\'s own', left_over(
        'send_ok_lost', 'drv.tx_stalls', 'send_ok_lost 1', {'drv.tx_stalls': 1, 'net.tcp_segments_refused': 1776}),
        {'net.tcp_segments_refused': 1776})
    expect('a wedged bus explains one batch read again', left_over('spi_wedge', 'drv.spi_wedges', 'spi_wedge 1', {
        'net.tcp_rx_duplicate_segments': READ_AGAIN + 1}), {'net.tcp_rx_duplicate_segments': 1})
    for held, over in ((9, {}), (10, {'net.tcp_address_lost': 1})):
        expect(f'an address that went from under {held} connections', left_over(
            'dhcp_expire', 'net.dhcp_leases_acquired', 'dhcp_expire 1', {'net.tcp_address_lost': held}), over)
    expect('... in any other case, from under one', [case for case, arm, counter, _ in MEASURED if case != 'dhcp_expire'
           and not left_over(case, counter, arm, {'net.tcp_address_lost': 1})], [])
    expect('the reboot explains the peer\'s segments', left_over(REBOOT, '', '', {
        'net.tcp_dropped_no_connection': 2, 'net.neighbor_parked_dropped': 1}), {})
    expect('... and no driver counter', left_over(REBOOT, '', '',
           {'drv.link_timeouts': 1}), {'drv.link_timeouts': 1})
    expect('a case nobody described explains its own counter only',
           explained('new_fault', 'drv.x', 'new_fault 2'), {'drv.x': 2})
    expect('nor does a fault explain what moves in the pause behind its case',
           [explained(f'behind {case}') for case in sorted({case for case, *_ in MEASURED} | {REBOOT})
            if explained(f'behind {case}')], [])
    expect('the count of an arm', [armed_events(arm)
           for arm in ('tx_drop 15', 'tx_drop', '')], [15, 1, 1])
    for line in failures:
        print(f'fault_excuses: {line}')
    print(f'fault_excuses: {"FAILED" if failures else "ok"} (self-test)')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(self_test())

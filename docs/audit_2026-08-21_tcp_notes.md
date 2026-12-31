TCP report key findings (file:line in Tcp.hpp unless noted)
A1 high  SYN|RST / SYN|FIN to listener opens conn + SYN-ACK reflected (326-331); RST check only in process()
A2 high  retransmitted bare FIN never ACKed in CLOSE_WAIT/LAST_ACK/CLOSING (1869-1871, 1955-1960)
A3 high  abort() never sends RST (2629-2632) - keepalive give-up, FW2 timeout, retry exhaustion all silent
A4 high  no MSS floor (1474, 1592) - MSS=1 pins the bus
A5 high  advertised window shrinks via shared arena free_space (2400-2406, 679-684, ArenaRing 150-160)
A6 med/h delayed ACK + window update never fire in FIN_WAIT_1/2 (378-428 vs can_receive 447-450)
A7 med/h zero-window peer holds slot forever; last_heard reset by any segment (1497); no user timeout
A8 med   keepalive probes draw dup-acks -> spurious fast retransmit (832-835, 1760-1765)
A9 med   persist backoff leaves rto at 8s after window reopens (2309-2312, 2140)
A10 med  TIME_WAIT rejects new SYN same tuple (1535-1540)
A11 low  ACK outside window: no challenge ACK (1776-1781); RFC5961 §5 missing despite header claim
A12 low  usable_window uses seq_gt on magnitudes (2041)
A13/14/15 low: sim-open drops snd_wnd; SYN_RECEIVED bad ACK no RST; data on SYN discarded
A16 low  build_options no bounds (2462-2537); parse sack_n unbounded (1420-1433)
A17 low  failed emit loses immediate ACK (2447)
B missing: RST on abort, backlog/SYN cookies, user timeout, D-SACK/F-RTO, RFC6675 IsLost, RFC2861 cwnd validation, ABC cap, ECN, PAWS 24d, sender SWS, IPv6-aware MSS (NetTraits 618-619: ip_mtu-20-20 used for v6!), MSS floor, NODELAY, SHUT_RD, stateless RST rate limit
C untested: zero TCP fuzz target; no client-side handshake test (SYN_SENT->EST, SYN_SENT+RST, sim-open); FIN_WAIT_1->CLOSING, CLOSING->TIME_WAIT, sim close, TIME_WAIT FIN retransmit, half-close rx path, RTO backoff sequence, RTO restart, persist decay, delayed ack 2*MSS release (test admits unreachable), receiver window-update rule, try_keep_segment, send_rst builder, seq wraparound anywhere. Circular: transfer:241, wscale:219, options:1096/426/432, handles:170, pool:190, transfer:673 (10x slack), security:353.
D API: TcpStream no aborted()/reason; no connect timeout/cancel (release in SYN_SENT doesn't abort); no abort/RST; no SHUT_RD; no peek; no NODELAY; accept marks slot accepted before pool check (TcpConnectionPool 88-96) -> silent close; release != close now; keepalive idle 0 => leaked slots; ReadView/WriteView opposite commit defaults; send()==0 ambiguous; close_all after link loss = 31s FIN_WAIT_1 retransmit; raw Conn* connect alongside RAII; reservation state invisible.
Verified correct: modular seq arithmetic, option parse bounds, Karn, OOO drain, URG, FIN+data, linger on close.

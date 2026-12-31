/* Open a raw socket, hand it to an unprivileged program, and get out of the way.
 *
 * Raw sockets need CAP_NET_RAW. The usual answers are to run the whole test
 * under sudo (which makes a user-writable Python script root-equivalent) or to
 * put capabilities on the interpreter (which grants raw sockets to every
 * script that interpreter ever runs). Both give away far more than the job
 * needs.
 *
 * This helper is the smallest thing that does the job: it holds
 * CAP_NET_RAW as a file capability, opens the two sockets the tests need,
 * drops the capability, and execs the target program with them on fds 3 and
 * 4:
 *
 *   fd 3  AF_INET/SOCK_RAW with IP_HDRINCL - inject IPv4 packets. The kernel
 *         still sanity-checks the header, so this cannot express a malformed
 *         IHL or total length.
 *   fd 4  AF_PACKET/SOCK_RAW - inject complete Ethernet frames. Nothing
 *         validates these, which is the only way to test what the device's
 *         own parser does with an impossible header.
 *
 * The
 * program that receives the socket runs as the invoking user with no
 * privileges at all - it just happens to hold a file descriptor it could not
 * have opened itself.
 *
 * Install with scripts/enable_raw_tests.sh.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/if_ether.h>
#include <netinet/in.h>
#include <netpacket/packet.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/capability.h>
#include <sys/socket.h>
#include <unistd.h>

#define IP_SOCKET_FD     3
#define PACKET_SOCKET_FD 4

/* Move fd to slot, and make sure it survives exec. */
static int place_fd(int fd,
                    int slot) {
    if(fd != slot) {
        if(dup2(fd, slot) < 0) {
            fprintf(stderr, "dup2 to fd %d: %s\n", slot, strerror(errno));
            return -1;
        }
        close(fd);
    }
    if(fcntl(slot, F_SETFD, 0) < 0) {
        fprintf(stderr, "clear FD_CLOEXEC on fd %d: %s\n", slot, strerror(errno));
        return -1;
    }
    return 0;
}

int main(int    argc,
         char** argv) {
    if(argc < 2) {
        fprintf(stderr, "usage: %s <program> [args...]\n", argv[0]);
        fprintf(stderr, "  execs <program> with a raw IPv4 socket on fd %d\n", IP_SOCKET_FD);
        fprintf(stderr, "  and an AF_PACKET socket on fd %d\n", PACKET_SOCKET_FD);
        return 2;
    }

    int const ip_sock = socket(AF_INET, SOCK_RAW, IPPROTO_RAW);
    if(ip_sock < 0) {
        fprintf(stderr, "raw IP socket: %s\n", strerror(errno));
        fprintf(stderr, "(is cap_net_raw set on this helper? see scripts/enable_raw_tests.sh)\n");
        return 1;
    }

    int const one = 1;
    if(setsockopt(ip_sock, IPPROTO_IP, IP_HDRINCL, &one, sizeof(one)) < 0) {
        fprintf(stderr, "IP_HDRINCL: %s\n", strerror(errno));
        return 1;
    }

    int const packet_sock = socket(AF_PACKET, SOCK_RAW, htons(ETH_P_ALL));
    if(packet_sock < 0) {
        fprintf(stderr, "AF_PACKET socket: %s\n", strerror(errno));
        return 1;
    }

    if(place_fd(ip_sock, IP_SOCKET_FD) < 0) { return 1; }
    if(place_fd(packet_sock, PACKET_SOCKET_FD) < 0) { return 1; }

    /* Drop every capability before handing control to the target: from here
     * on the test runs with exactly the privileges of the calling user. */
    cap_t empty = cap_init();
    if(empty == NULL || cap_set_proc(empty) != 0) {
        fprintf(stderr, "failed to drop capabilities: %s\n", strerror(errno));
        return 1;
    }
    cap_free(empty);

    execvp(argv[1], &argv[1]);
    fprintf(stderr, "exec %s: %s\n", argv[1], strerror(errno));
    return 127;
}

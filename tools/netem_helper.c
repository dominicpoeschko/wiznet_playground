/* Impair what this machine sends to ONE address, for exactly as long as a test
 * needs it, and take that away again no matter how the test ends.
 *
 * `tc qdisc add ... netem` needs CAP_NET_ADMIN. The obvious answers are to run
 * the suite under sudo (which makes a user-writable Python script
 * root-equivalent) or to put a sudoers rule on `tc` (which is root-equivalent
 * outright - `tc` can reconfigure every interface on the machine). Both give
 * away far more than one test needs.
 *
 * WHY THIS IS SHAPED LIKE A LEASE, NOT A COMMAND
 *
 * The sibling helper for raw sockets opens a socket, drops its capability, and
 * execs the test: the privilege never reaches the test at all. A qdisc cannot
 * be handed over as a file descriptor, so that trick does not transfer. What
 * matters just as much here is the OTHER half - that the qdisc always goes
 * away.
 *
 * A netem qdisc left behind does not announce itself. It silently adds 20 ms
 * and 5 % loss to every measurement afterwards, on a board whose throughput
 * numbers already vary run to run, and the next person spends an afternoon
 * looking for the regression. So this program does not "add" or "delete": it
 * HOLDS the qdisc for the lifetime of a pipe.
 *
 *   1. validate, install the qdisc
 *   2. print "ready" and wait on stdin
 *   3. on EOF, a signal, or the parent dying - remove the qdisc and exit
 *
 * The caller keeps the write end of that pipe open for as long as it wants the
 * lossy link and closes it when done. If the caller crashes, is killed, or
 * simply forgets, the pipe closes and the qdisc goes with it. PR_SET_PDEATHSIG
 * covers the case where the caller dies so abruptly it never closes anything.
 * A second process, the guard, does the removing once the first one is gone,
 * whatever ended it: it ignores what asks a process to stop, and a session of its
 * own keeps it out of a kill of the caller's process group. The first does it
 * when the guard was killed. Only a SIGKILL of each at once leaves the qdisc; the
 * next start takes it away.
 *
 * ONE ADDRESS, NOT THE INTERFACE
 *
 * The board may hang on the port that carries this machine's other traffic (a
 * radio board in the home network). netem on the root would impair all of it.
 *
 *   root 4b56: prio, two bands
 *     4b56:1  fq     everything (the whole priomap); fq because BBR's sockets
 *                    leave their pacing to it
 *     4b56:2  netem  only what the one filter sends here: IPv4 to the address
 *
 * ARP and IPv6 to the board are not impaired, nor is anything it sends. The
 * others are touched twice: when the root goes in and when it comes out, the
 * kernel drops what the root before it holds queued at that moment.
 *
 * Only a default root (handle 0) is replaced: `tc qdisc add` fails on any other
 * one, and the removal names our handle, so somebody else's qdisc stays.
 *
 * WHAT IT DOES NOT DO
 *
 * It does not pass arguments through to `tc`. The command lines are built here,
 * from three validated values - an interface that must already exist, a loss
 * percentage up to MAX_LOSS_PERCENT and one host's IPv4 address. Everything else
 * is fixed in this file. A caller cannot express any other tc operation through
 * it, and cannot cut an address off with it: anybody on this machine may run it.
 *
 * It does execute /sbin/tc with CAP_NET_ADMIN raised, which is the one place
 * privilege leaves this program. That is a deliberate trade: the alternative is
 * to build RTM_NEWQDISC netlink messages here, and getting netem's PSCHED tick
 * conversion subtly wrong would mean a test that runs happily against a delay
 * that is not the delay it reports. `tc` is the reference implementation of
 * that arithmetic.
 *
 * Install with scripts/enable_netem_tests.sh.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/capability.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

/* The most a caller may ask for; the tests use 5. */
#define MAX_LOSS_PERCENT 20.0

/* Fixed impairment. Of it only the loss percentage is caller-supplied; the delay,
 * jitter and reordering are what the scenario is written around - see
 * test_lossy_link in scripts/net_scenarios.py. Reordering needs a delay to
 * reorder within, which is why the two are not independent knobs here. */
#define NETEM_DELAY        "20ms"
#define NETEM_JITTER       "10ms"
#define NETEM_REORDER      "25%"
#define NETEM_REORDER_CORR "50%"

/* Our root's handle ("KV"): what tells it from the default one and from anybody else's. */
#define ROOT "4b56:"

/* Absolute paths, tried in order. Never execvp: PATH belongs to the caller,
 * and this process holds a capability. */
static char const* const TC_PATHS[] = {"/usr/sbin/tc", "/sbin/tc", "/usr/bin/tc"};

static char const* tc_binary(void) {
    for(size_t i = 0; i < sizeof(TC_PATHS) / sizeof(TC_PATHS[0]); ++i) {
        if(access(TC_PATHS[i], X_OK) == 0) { return TC_PATHS[i]; }
    }
    return NULL;
}

/* An interface name that the kernel would accept AND that already exists.
 *
 * The existence check is not politeness - it is what stops a caller naming an
 * interface into being. Refusing anything outside this character set keeps the
 * name from being read as an option by tc regardless. */
static bool interface_is_valid(char const* name) {
    size_t const length = strlen(name);
    if(length == 0 || length >= IFNAMSIZ) { return false; }

    for(size_t i = 0; i < length; ++i) {
        char const c          = name[i];
        bool const acceptable = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
                             || (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '-';
        if(!acceptable) { return false; }
    }
    /* Leading '-' would be an option to tc even though the charset allows it
     * elsewhere in the name. */
    if(name[0] == '-') { return false; }

    return if_nametoindex(name) != 0;
}

/* Strict: the whole string has to be the number, and it has to be in range.
 * strtod alone accepts "5%extra" and "nan". */
static bool parse_loss_percent(char const* text,
                               double*     out) {
    errno              = 0;
    char*        end   = NULL;
    double const value = strtod(text, &end);

    if(errno != 0 || end == text || *end != '\0') { return false; }
    if(!(value >= 0.0 && value <= MAX_LOSS_PERCENT)) { return false; } /* also rejects NaN */

    *out = value;
    return true;
}

/* One host's IPv4 address: not this machine's (0/8, loopback), nobody's or everybody's (multicast and up, a
 * broadcast address of the interface). */
static bool address_is_valid(char const* interface,
                             char const* text) {
    struct in_addr address;
    if(inet_pton(AF_INET, text, &address) != 1) { return false; }

    uint32_t const network = ntohl(address.s_addr) >> 24;
    if(network == 0 || network == 127 || network >= 224) { return false; }

    struct ifaddrs* all = NULL;
    if(getifaddrs(&all) != 0) { return false; }
    bool broadcast = false;
    for(struct ifaddrs const* one = all; one != NULL; one = one->ifa_next) {
        if(one->ifa_addr != NULL && one->ifa_addr->sa_family == AF_INET
           && (one->ifa_flags & IFF_BROADCAST) != 0 && one->ifa_broadaddr != NULL
           && strcmp(one->ifa_name, interface) == 0)
        {
            struct sockaddr_in const* const its = (struct sockaddr_in const*)one->ifa_broadaddr;
            broadcast = broadcast || its->sin_addr.s_addr == address.s_addr;
        }
    }
    freeifaddrs(all);
    return !broadcast;
}

/* One lease an interface, by its number: a second name (altname) is the same one, and a name can go to another. A name
 * in the abstract socket namespace, which the kernel gives back when the last process
 * holding it is gone. Without it a second helper would take the first one's qdisc for a leftover. */
static bool lock_interface(unsigned interface) {
    struct sockaddr_un name = {.sun_family = AF_UNIX};
    int const          length
      = snprintf(name.sun_path + 1, sizeof(name.sun_path) - 1, "kvasir-netem %u", interface);
    int const held = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    return held >= 0
        && bind(held,
                (struct sockaddr const*)&name,
                (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + (size_t)length))
             == 0;
}

/* Run tc with CAP_NET_ADMIN raised for that child only.
 *
 * tc carries no file capabilities of its own, so on exec it would get nothing
 * from our permitted set. The capability has to be in the INHERITABLE set and
 * raised in the AMBIENT set, which is the only way to hand a capability to a
 * program that was not given one by the filesystem. Both are set in the child,
 * after fork, so this process never has an inheritable capability sitting
 * around while it waits on a pipe. */
static int run_tc(char const* const argv[],
                  bool              quiet) {
    char const* const tc = tc_binary();
    if(tc == NULL) {
        fprintf(stderr, "netem-helper: no tc binary found\n");
        return -1;
    }

    pid_t const child = fork();
    if(child < 0) {
        fprintf(stderr, "netem-helper: fork: %s\n", strerror(errno));
        return -1;
    }

    if(child == 0) {
        if(quiet) {
            int const null_fd = open("/dev/null", O_WRONLY);
            if(null_fd >= 0) {
                dup2(null_fd, STDOUT_FILENO);
                dup2(null_fd, STDERR_FILENO);
                if(null_fd > STDERR_FILENO) { close(null_fd); }
            }
        }

        cap_t       caps      = cap_get_proc();
        cap_value_t wanted[1] = {CAP_NET_ADMIN};

        if(caps == NULL || cap_set_flag(caps, CAP_INHERITABLE, 1, wanted, CAP_SET) != 0
           || cap_set_proc(caps) != 0)
        {
            fprintf(stderr,
                    "netem-helper: cannot make CAP_NET_ADMIN inheritable: %s\n",
                    strerror(errno));
            _exit(126);
        }
        cap_free(caps);

        if(prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_RAISE, CAP_NET_ADMIN, 0, 0) != 0) {
            fprintf(stderr,
                    "netem-helper: cannot raise ambient CAP_NET_ADMIN: %s\n",
                    strerror(errno));
            fprintf(stderr,
                    "(is cap_net_admin set on this helper? see scripts/enable_netem_tests.sh)\n");
            _exit(126);
        }

        /* Empty environment: tc reads none of ours, and a capability-holding
         * exec should not carry the caller's LD_* or locale settings. */
        char* const empty_environment[] = {NULL};
        execve(tc, (char* const*)argv, empty_environment);
        fprintf(stderr, "netem-helper: exec %s: %s\n", tc, strerror(errno));
        _exit(127);
    }

    int status = 0;
    if(waitpid(child, &status, 0) < 0) {
        fprintf(stderr, "netem-helper: waitpid: %s\n", strerror(errno));
        return -1;
    }
    if(!WIFEXITED(status) || WEXITSTATUS(status) != 0) { return -1; }
    return 0;
}

/* Takes away our root and what hangs on it, never another one: the kernel compares the handle. Under the name the
 * interface has now: it may have got another since. One that is gone took its qdisc with it. */
static int remove_root(unsigned interface,
                       bool     quiet) {
    char              name[IF_NAMESIZE];
    char const* const argv[] = {"tc", "qdisc", "del", "dev", name, "root", "handle", ROOT, NULL};
    return if_indextoname(interface, name) == NULL ? 0 : run_tc(argv, quiet);
}

static bool install(char const* interface,
                    char const* loss,
                    char const* address) {
    /* clang-format off */
    char const* const root[] = {"tc", "qdisc", "add", "dev", interface, "root", "handle", ROOT, "prio", "bands", "2",
                                "priomap", "0", "0", "0", "0", "0", "0", "0", "0",
                                           "0", "0", "0", "0", "0", "0", "0", "0", NULL};
    char const* const others[] = {"tc", "qdisc", "add", "dev", interface, "parent", ROOT "1", "fq", NULL};
    char const* const board[] = {"tc", "qdisc", "add", "dev", interface, "parent", ROOT "2", "netem", "loss", loss,
                                 "delay", NETEM_DELAY, NETEM_JITTER, "reorder", NETEM_REORDER, NETEM_REORDER_CORR,
                                 NULL};
    char const* const filter[] = {"tc", "filter", "add", "dev", interface, "parent", ROOT, "protocol", "ip",
                                  "u32", "match", "ip", "dst", address, "flowid", ROOT "2", NULL};
    /* clang-format on */
    return run_tc(root, false) == 0 && run_tc(others, false) == 0 && run_tc(board, false) == 0
        && run_tc(filter, false) == 0;
}

int main(int    argc,
         char** argv) {
    if(argc != 4) {
        fprintf(stderr, "usage: %s <interface> <loss-percent> <IPv4 address>\n", argv[0]);
        fprintf(stderr,
                "  impairs what <interface> sends to that address, and nothing else, with\n"
                "  'netem loss <p>%% delay %s %s reorder %s %s',\n",
                NETEM_DELAY,
                NETEM_JITTER,
                NETEM_REORDER,
                NETEM_REORDER_CORR);
        fprintf(stderr, "  prints 'ready', then removes it when stdin reaches EOF.\n");
        return 2;
    }

    char const* const interface = argv[1];
    if(!interface_is_valid(interface)) {
        fprintf(stderr, "netem-helper: not an existing interface name: %s\n", interface);
        return 2;
    }

    double loss = 0.0;
    if(!parse_loss_percent(argv[2], &loss)) {
        fprintf(stderr,
                "netem-helper: loss must be a number in 0..%g, got: %s\n",
                MAX_LOSS_PERCENT,
                argv[2]);
        return 2;
    }

    if(!address_is_valid(interface, argv[3])) {
        fprintf(stderr, "netem-helper: not one host's IPv4 address: %s\n", argv[3]);
        return 2;
    }

    unsigned const number = if_nametoindex(interface);
    char           loss_argument[32];
    snprintf(loss_argument, sizeof(loss_argument), "%.4g%%", loss);
    char address_argument[INET_ADDRSTRLEN + sizeof("/32")];
    snprintf(address_argument, sizeof(address_argument), "%s/32", argv[3]);

    if(!lock_interface(number)) {
        fprintf(stderr, "netem-helper: another lease holds %s\n", interface);
        return 1;
    }

    /* The guard reads the lease's end from this pipe: EOF, once this process and any tc it started are gone. That is
     * why its write end is not closed on exec. */
    int alive[2];
    if(pipe(alive) != 0) {
        fprintf(stderr, "netem-helper: %s\n", strerror(errno));
        return 1;
    }
    pid_t const guard = fork();
    if(guard < 0) {
        fprintf(stderr, "netem-helper: fork: %s\n", strerror(errno));
        return 1;
    }
    if(guard == 0) {
        char nothing;
        setsid();
        signal(SIGINT, SIG_IGN);
        signal(SIGTERM, SIG_IGN);
        signal(SIGHUP, SIG_IGN);
        close(alive[1]);
        (void)!read(alive[0], &nothing, 1);
        _exit(remove_root(number, true) == 0 ? 0 : 1);
    }
    close(alive[0]);

    /* A caller that dies without closing anything (SIGKILL, a crash) becomes a SIGTERM here. */
    prctl(PR_SET_PDEATHSIG, SIGTERM);

    /* What a lease left whose two processes were killed at once. */
    (void)remove_root(number, true);

    bool const installed = install(interface, loss_argument, address_argument);
    if(installed) {
        printf("ready\n");
        fflush(stdout);

        char discard[256];
        while(read(STDIN_FILENO, discard, sizeof(discard)) > 0) {
        } /* until the caller closes the pipe */
    } else {
        fprintf(stderr,
                "netem-helper: could not impair %s on %s (a root qdisc that is not the default "
                "stays as it is)\n",
                address_argument,
                interface);
    }

    close(alive[1]);
    int        status = 0;
    bool const guarded
      = waitpid(guard, &status, 0) == guard && WIFEXITED(status) && WEXITSTATUS(status) == 0;
    if(!guarded && remove_root(number, !installed) != 0 && installed) {
        fprintf(stderr,
                "netem-helper: FAILED to remove the qdisc from %s - "
                "run 'sudo tc qdisc del dev %s root handle " ROOT "'\n",
                interface,
                interface);
        return 1;
    }
    if(installed && if_nametoindex(interface) != number) {
        fprintf(stderr, "netem-helper: %s went away under the lease\n", interface);
        return 1;
    }
    return installed ? 0 : 1;
}

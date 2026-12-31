/* Hold a PLCA configuration on one 10BASE-T1S stick for exactly as long as a
 * test needs it, and put the old one back no matter how that test ends.
 *
 * `ethtool --set-plca-cfg` needs CAP_NET_ADMIN. The alternatives are a sudoers
 * rule on ethtool (root-equivalent outright - ethtool can reconfigure, and with
 * `-f` reflash, every interface on the machine) or running the suite under sudo
 * (which makes a user-writable Python script root-equivalent). Both give away
 * far more than one test needs. This is the sibling of tools/netem_helper.c and
 * is shaped the same way, for the same two reasons.
 *
 * WHY IT IS A LEASE, NOT A COMMAND
 *
 * A PLCA configuration left behind does not announce itself, and it fails in
 * the direction that looks like broken hardware rather than like a stale
 * setting. A node whose Local ID is not below the coordinator's node count is
 * never granted a transmit opportunity (DS60001734F 7.2): it comes up, reports
 * PLCA fine, and never speaks. A follower left enabled on a segment whose
 * coordinator has gone waits for a BEACON that never arrives. Either way the
 * next person measures a dead board and goes looking for it in the firmware.
 *
 * So this program does not "set": it HOLDS.
 *
 *   1. validate, snapshot the current configuration, apply the new one
 *   2. print "ready" and block reading stdin
 *   3. on EOF, signal, or the caller dying - put the snapshot back and exit
 *
 * The caller keeps the write end of a pipe open for as long as it wants the
 * configuration. If it crashes, is killed, or simply forgets, the pipe closes
 * and the configuration goes with it. PR_SET_PDEATHSIG covers the case where
 * the caller dies too abruptly to close anything.
 *
 * WHAT IT DOES NOT DO
 *
 * It does not pass arguments through to ethtool. The command line is built
 * here from validated values, and only three of them are ever written:
 * `enable`, `node-id` and `node-cnt`.
 *
 * It will not touch an interface that is not an EVB-LAN8670-USB (USB
 * 184f:0051). That is the restriction worth having: the capability this
 * program holds could otherwise reconfigure the wired test network, the radio,
 * or the machine's own NIC. Here the blast radius is the T1S sticks and
 * nothing else, so a bug in a caller cannot reach anything that matters.
 *
 * A caller cannot choose `to-tmr` or the burst parameters. The
 * transmit-opportunity timer has to be IDENTICAL on every node on the segment
 * (DS60001734F 7.2), so it is a property of the bench rather than of a test,
 * and a helper that can be asked to change it on one node is a way to
 * desynchronise the segment by accident.
 *
 * They are nevertheless read back and written through unchanged on every
 * operation. Whether ethtool preserves unspecified attributes across a set is
 * exactly the kind of assumption that is true until a version bump, and the
 * failure it would produce - one node quietly on a different TO timer - is a
 * segment that half works, which is the worst thing to debug from the software
 * side. Passing them explicitly makes the question moot.
 *
 * Install with scripts/enable_t1s_tests.sh.
 */
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <net/if.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/capability.h>
#include <sys/prctl.h>
#include <sys/wait.h>
#include <unistd.h>

/* The EVB-LAN8670-USB, by USB identity rather than by name: the interface name
 * encodes the USB port path, so the same stick in another socket has another
 * name. Matches USB_VENDOR/USB_PRODUCT in scripts/net_t1s.py. */
#define STICK_VENDOR  "184f"
#define STICK_PRODUCT "0051"

/* 255 is "unconfigured" in the OPEN Alliance mapping and is what the driver
 * reports on a stick that has never been configured, so it is a legal value to
 * restore but never a legal one to enable with. */
#define NODE_ID_UNCONFIGURED 255u
#define NODE_COUNT_MAX       255u

static char const* const ETHTOOL_PATHS[]
  = {"/usr/sbin/ethtool", "/sbin/ethtool", "/usr/bin/ethtool"};

static char const* ethtool_binary(void) {
    for(size_t i = 0; i < sizeof(ETHTOOL_PATHS) / sizeof(ETHTOOL_PATHS[0]); ++i) {
        if(access(ETHTOOL_PATHS[i], X_OK) == 0) { return ETHTOOL_PATHS[i]; }
    }
    return NULL;
}

static sig_atomic_t volatile stop_requested = 0;

static void request_stop(int signal_number) {
    (void)signal_number;
    stop_requested = 1;
}

/* A PLCA configuration, as read back or as asked for. */
struct plca_config {
    bool         enabled;
    unsigned int node_id;
    unsigned int node_count;
    /* Read back and written through unchanged; never caller-supplied. */
    unsigned int to_timer;
    unsigned int burst_count;
    unsigned int burst_timer;
};

/* Read one small sysfs file into `out`, NUL-terminated and trimmed. */
static bool read_sysfs(char const* path,
                       char*       out,
                       size_t      size) {
    int const fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if(fd < 0) { return false; }

    ssize_t const n = read(fd, out, size - 1);
    close(fd);
    if(n <= 0) { return false; }

    out[n] = '\0';
    while(*out != '\0' && isspace((unsigned char)out[strlen(out) - 1])) {
        out[strlen(out) - 1] = '\0';
    }
    return true;
}

/* An interface name the kernel would accept, that exists, and that belongs to
 * an EVB-LAN8670-USB.
 *
 * The character set check comes first so the name can never be read as an
 * option by ethtool, and so it cannot walk out of /sys/class/net with a '/'.
 * `device` is a symlink to the USB *interface*; its parent is the USB *device*,
 * which is where idVendor lives. The kernel resolves the symlink before
 * applying "..", so this reaches the device rather than /sys/class/net. */
static bool interface_is_a_t1s_stick(char const* name) {
    size_t const length = strlen(name);
    if(length == 0 || length >= IFNAMSIZ) { return false; }

    for(size_t i = 0; i < length; ++i) {
        char const c          = name[i];
        bool const acceptable = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
                             || (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '-';
        if(!acceptable) { return false; }
    }
    if(name[0] == '-') { return false; }
    if(if_nametoindex(name) == 0) { return false; }

    char path[PATH_MAX];
    char value[64];

    snprintf(path, sizeof(path), "/sys/class/net/%s/device/../idVendor", name);
    if(!read_sysfs(path, value, sizeof(value)) || strcmp(value, STICK_VENDOR) != 0) {
        return false;
    }

    snprintf(path, sizeof(path), "/sys/class/net/%s/device/../idProduct", name);
    if(!read_sysfs(path, value, sizeof(value)) || strcmp(value, STICK_PRODUCT) != 0) {
        return false;
    }

    return true;
}

/* Strict: the whole string has to be the number. strtoul alone accepts "2junk"
 * and silently wraps a negative into something enormous. */
static bool parse_index(char const*   text,
                        unsigned int  limit,
                        unsigned int* out) {
    if(text[0] == '\0' || text[0] == '-' || text[0] == '+') { return false; }

    errno                     = 0;
    char*               end   = NULL;
    unsigned long const value = strtoul(text, &end, 10);

    if(errno != 0 || end == text || *end != '\0') { return false; }
    if(value > limit) { return false; }

    *out = (unsigned int)value;
    return true;
}

/* Fork ethtool, optionally with CAP_NET_ADMIN raised, optionally capturing its
 * stdout into `capture`.
 *
 * ethtool carries no file capabilities of its own, so on exec it would get
 * nothing from our permitted set. The capability has to be in the INHERITABLE
 * set and raised in the AMBIENT set, which is the only way to hand a capability
 * to a program the filesystem did not give one to. Both are set in the child,
 * after fork, so this process never has an inheritable capability sitting
 * around while it waits on a pipe.
 *
 * Reading the configuration needs no privilege at all, which is why
 * `privileged` is a parameter rather than always true: the snapshot is taken
 * with the capability still unraised. */
static int run_ethtool(char const* const argv[],
                       bool              privileged,
                       char*             capture,
                       size_t            capture_size) {
    char const* const ethtool = ethtool_binary();
    if(ethtool == NULL) {
        fprintf(stderr, "t1s-plca-helper: no ethtool binary found\n");
        return -1;
    }

    int pipe_fds[2] = {-1, -1};
    if(capture != NULL && pipe(pipe_fds) != 0) {
        fprintf(stderr, "t1s-plca-helper: pipe: %s\n", strerror(errno));
        return -1;
    }

    pid_t const child = fork();
    if(child < 0) {
        fprintf(stderr, "t1s-plca-helper: fork: %s\n", strerror(errno));
        if(capture != NULL) {
            close(pipe_fds[0]);
            close(pipe_fds[1]);
        }
        return -1;
    }

    if(child == 0) {
        if(capture != NULL) {
            close(pipe_fds[0]);
            dup2(pipe_fds[1], STDOUT_FILENO);
            if(pipe_fds[1] > STDERR_FILENO) { close(pipe_fds[1]); }
        }

        if(privileged) {
            cap_t       caps      = cap_get_proc();
            cap_value_t wanted[1] = {CAP_NET_ADMIN};

            if(caps == NULL || cap_set_flag(caps, CAP_INHERITABLE, 1, wanted, CAP_SET) != 0
               || cap_set_proc(caps) != 0)
            {
                fprintf(stderr,
                        "t1s-plca-helper: cannot make CAP_NET_ADMIN inheritable: %s\n",
                        strerror(errno));
                fprintf(stderr,
                        "(is cap_net_admin set on this helper? "
                        "see scripts/enable_t1s_tests.sh)\n");
                _exit(126);
            }
            cap_free(caps);

            if(prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_RAISE, CAP_NET_ADMIN, 0, 0) != 0) {
                fprintf(stderr,
                        "t1s-plca-helper: cannot raise ambient CAP_NET_ADMIN: %s\n",
                        strerror(errno));
                fprintf(stderr,
                        "(is cap_net_admin set on this helper? "
                        "see scripts/enable_t1s_tests.sh)\n");
                _exit(126);
            }
        }

        /* Empty environment: ethtool reads none of ours, and a
         * capability-holding exec should not carry the caller's LD_* settings. */
        char* const empty_environment[] = {NULL};
        execve(ethtool, (char* const*)argv, empty_environment);
        fprintf(stderr, "t1s-plca-helper: exec %s: %s\n", ethtool, strerror(errno));
        _exit(127);
    }

    if(capture != NULL) {
        close(pipe_fds[1]);
        size_t used = 0;
        for(;;) {
            ssize_t const n = read(pipe_fds[0], capture + used, capture_size - 1 - used);
            if(n <= 0) { break; }
            used += (size_t)n;
            if(used >= capture_size - 1) { break; }
        }
        capture[used] = '\0';
        close(pipe_fds[0]);
    }

    int status = 0;
    if(waitpid(child, &status, 0) < 0) {
        fprintf(stderr, "t1s-plca-helper: waitpid: %s\n", strerror(errno));
        return -1;
    }
    if(!WIFEXITED(status) || WEXITSTATUS(status) != 0) { return -1; }
    return 0;
}

/* Pull one unsigned value out of `--get-plca-cfg` output, by label.
 *
 * Substring rather than field index on purpose: the driver decorates these
 * lines ("255 (unconfigured)", "8 (ignored)") and the decoration has moved
 * between ethtool versions. The label and the first number after it have not. */
static bool field_after(char const*   text,
                        char const*   label,
                        unsigned int* out) {
    char const* at = strstr(text, label);
    if(at == NULL) { return false; }

    at += strlen(label);
    while(*at == ' ' || *at == '\t') { ++at; }
    if(!isdigit((unsigned char)*at)) { return false; }

    *out = (unsigned int)strtoul(at, NULL, 10);
    return true;
}

static bool read_plca_config(char const*         interface,
                             struct plca_config* out) {
    char const* const argv[] = {"ethtool", "--get-plca-cfg", interface, NULL};
    char              text[4096];

    if(run_ethtool(argv, false, text, sizeof(text)) != 0) { return false; }

    char const* enabled_at = strstr(text, "Enabled:");
    if(enabled_at == NULL) { return false; }
    enabled_at += strlen("Enabled:");
    while(*enabled_at == ' ' || *enabled_at == '\t') { ++enabled_at; }
    out->enabled = (*enabled_at == 'y' || *enabled_at == 'Y');

    return field_after(text, "local node ID:", &out->node_id)
        && field_after(text, "Node count:", &out->node_count)
        && field_after(text, "TO timer:", &out->to_timer)
        && field_after(text, "Burst count:", &out->burst_count)
        && field_after(text, "Burst timer:", &out->burst_timer);
}

static int apply_plca_config(char const*               interface,
                             struct plca_config const* config) {
    char node_id[16];
    char node_count[16];
    char to_timer[16];
    char burst_count[16];
    char burst_timer[16];
    snprintf(node_id, sizeof(node_id), "%u", config->node_id);
    snprintf(node_count, sizeof(node_count), "%u", config->node_count);
    snprintf(to_timer, sizeof(to_timer), "%u", config->to_timer);
    snprintf(burst_count, sizeof(burst_count), "%u", config->burst_count);
    snprintf(burst_timer, sizeof(burst_timer), "%u", config->burst_timer);

    /* One invocation: every field lands in the same operation as `enable`, so
     * the stick is never briefly enabled with another node's identifier or on a
     * TO timer nobody else is using. */
    char const* const argv[] = {"ethtool",
                                "--set-plca-cfg",
                                interface,
                                "enable",
                                config->enabled ? "on" : "off",
                                "node-id",
                                node_id,
                                "node-cnt",
                                node_count,
                                "to-tmr",
                                to_timer,
                                "burst-cnt",
                                burst_count,
                                "burst-tmr",
                                burst_timer,
                                NULL};
    return run_ethtool(argv, true, NULL, 0);
}

static void usage(char const* program) {
    fprintf(stderr, "usage: %s <interface> off\n", program);
    fprintf(stderr, "       %s <interface> on <node-id> <node-count>\n", program);
    fprintf(stderr,
            "\n"
            "  <interface> must be an EVB-LAN8670-USB (USB %s:%s).\n"
            "  <node-id> must be below <node-count>: an identifier outside the\n"
            "  bus cycle is never granted a transmit opportunity.\n"
            "  Node 0 is the coordinator and sends the BEACON.\n"
            "\n"
            "  Applies the configuration, prints 'ready', and restores whatever\n"
            "  was there before when stdin reaches EOF.\n",
            STICK_VENDOR,
            STICK_PRODUCT);
}

int main(int    argc,
         char** argv) {
    if(argc < 3) {
        usage(argv[0]);
        return 2;
    }

    char const* const interface = argv[1];
    if(!interface_is_a_t1s_stick(interface)) {
        fprintf(stderr,
                "t1s-plca-helper: %s is not an EVB-LAN8670-USB (USB %s:%s)\n",
                interface,
                STICK_VENDOR,
                STICK_PRODUCT);
        return 2;
    }

    /* The snapshot is taken before anything is parsed, because it is also what
     * the timers of the new configuration are inherited from. Reading needs no
     * privilege. */
    struct plca_config saved = {false, NODE_ID_UNCONFIGURED, 8, 32, 0, 128};
    if(!read_plca_config(interface, &saved)) {
        fprintf(stderr,
                "t1s-plca-helper: cannot read the PLCA config of %s - refusing to "
                "change what cannot be put back\n",
                interface);
        return 1;
    }

    struct plca_config wanted = saved;

    if(strcmp(argv[2], "off") == 0) {
        if(argc != 3) {
            usage(argv[0]);
            return 2;
        }
        /* Disabling leaves the identifier alone deliberately: `off` should not
         * be a way to quietly renumber a node. */
        wanted.enabled = false;
    } else if(strcmp(argv[2], "on") == 0) {
        if(argc != 5) {
            usage(argv[0]);
            return 2;
        }
        if(!parse_index(argv[3], NODE_ID_UNCONFIGURED - 1u, &wanted.node_id)) {
            fprintf(stderr,
                    "t1s-plca-helper: node-id must be 0..%u, got: %s\n",
                    NODE_ID_UNCONFIGURED - 1u,
                    argv[3]);
            return 2;
        }
        if(!parse_index(argv[4], NODE_COUNT_MAX, &wanted.node_count) || wanted.node_count == 0) {
            fprintf(stderr,
                    "t1s-plca-helper: node-count must be 1..%u, got: %s\n",
                    NODE_COUNT_MAX,
                    argv[4]);
            return 2;
        }
        /* "the Local ID must be less than the number of transmit opportunities
         * in each bus cycle in order to be granted a transmit opportunity"
         * (DS60001734F 7.2). Refused here as well as in scripts/t1s_lab.sh
         * because this is the last gate before the hardware, and the failure it
         * prevents is a node that looks dead rather than misconfigured. */
        if(wanted.node_id >= wanted.node_count) {
            fprintf(stderr,
                    "t1s-plca-helper: node-id %u is not below node-count %u - "
                    "that node would never transmit\n",
                    wanted.node_id,
                    wanted.node_count);
            return 2;
        }
        wanted.enabled = true;
    } else {
        usage(argv[0]);
        return 2;
    }

    if(apply_plca_config(interface, &wanted) != 0) {
        fprintf(stderr, "t1s-plca-helper: could not configure PLCA on %s\n", interface);
        return 1;
    }

    /* From here the configuration is CHANGED and every exit path must put the
     * snapshot back. */

    /* No SA_RESTART: the read() below has to return EINTR so the restore happens
     * on the signal rather than after the handler returns. */
    struct sigaction action;
    memset(&action, 0, sizeof(action));
    action.sa_handler = request_stop;
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    sigaction(SIGHUP, &action, NULL);

    /* If the caller dies without closing anything - SIGKILL, a crash - the
     * kernel signals us. Racy by construction: if the parent is already gone,
     * check once rather than block for ever. */
    prctl(PR_SET_PDEATHSIG, SIGTERM);
    if(getppid() == 1) { stop_requested = 1; }

    printf("ready\n");
    fflush(stdout);

    while(!stop_requested) {
        char          discard[256];
        ssize_t const n = read(STDIN_FILENO, discard, sizeof(discard));
        if(n == 0) { break; }
        if(n < 0 && errno != EINTR) { break; }
    }

    if(apply_plca_config(interface, &saved) != 0) {
        fprintf(stderr,
                "t1s-plca-helper: FAILED to restore PLCA on %s - it is left "
                "enable=%s node-id=%u node-cnt=%u\n",
                interface,
                wanted.enabled ? "on" : "off",
                wanted.node_id,
                wanted.node_count);
        return 1;
    }

    return 0;
}

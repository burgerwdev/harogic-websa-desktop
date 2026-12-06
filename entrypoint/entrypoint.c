#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* Dual-mode container entrypoint (no /bin/sh required):
 * - When HAROGIC_USB_BRIDGE is set (MicroVM mode), prepends /usr/lib/harogic/bridge
 *   to LD_LIBRARY_PATH so libhtraapi.so.0 and libwebsa_san90_sdk_session.so
 *   resolve libusb-1.0.so.0 to the async RPC bridge shim.
 * - Otherwise (native Docker/Podman/OrbStack/WSL2 with /dev/bus/usb), uses
 *   the original libusb-1.0.so.0 unmodified.
 */
int main(int argc, char **argv) {
    const char *bridge = getenv("HAROGIC_USB_BRIDGE");
    const char *orig_ld = getenv("LD_LIBRARY_PATH");
    char ld_buf[2048];
    if (bridge && bridge[0] != '\0') {
        if (orig_ld && orig_ld[0] != '\0') {
            snprintf(ld_buf, sizeof(ld_buf), "/usr/lib/harogic/bridge:%s", orig_ld);
        } else {
            snprintf(ld_buf, sizeof(ld_buf), "/usr/lib/harogic/bridge");
        }
        setenv("LD_LIBRARY_PATH", ld_buf, 1);
    }

    if (argc > 1 && argv[1][0] == '/') {
        execv(argv[1], &argv[1]);
        perror("execv");
        return 127;
    }

    char *default_argv[] = { "/app/websad", NULL };
    execv("/app/websad", default_argv);
    perror("execv /app/websad");
    return 127;
}

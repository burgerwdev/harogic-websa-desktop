// Binary websa-vm is the Harogic-enabled pure-Go gvx (gVisor) runner, bundling
// the harogic-usb-shm zero-copy shared-memory USB bridge extension.
package main

import (
	"os"

	"harogic-websa-desktop/vm-ext/usbshm"
	"z.gfire.dev/gvx/pkg/rungvx"
)

func main() {
	os.Exit(rungvx.MainWithPlugins(os.Args[1:], usbshm.NewPlugin()))
}

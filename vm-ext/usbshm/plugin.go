package usbshm

import (
	"flag"
	"fmt"
	"strconv"
	"strings"

	"z.gfire.dev/gvx/pkg/gvx"
	"z.gfire.dev/gvx/pkg/rungvx"
)

const (
	// DefaultSHMSize is 32 MiB (64 slots x 512 KiB), aligned to both 4 KiB and 16 KiB pages.
	DefaultSHMSize uint64 = 32 * 1024 * 1024
	// MinSHMSize is 1 MiB.
	MinSHMSize uint64 = 1 * 1024 * 1024
	// MaxSHMSize is 256 MiB.
	MaxSHMSize uint64 = 256 * 1024 * 1024
)

// Plugin integrates the harogic-usb-shm zero-copy extension into websa-vm.
type Plugin struct {
	helperPath string
	shmSizeStr string
	verbose    bool
}

var _ rungvx.CLIPlugin = (*Plugin)(nil)

// NewPlugin creates a new harogic-usb-shm CLIPlugin.
func NewPlugin() *Plugin {
	return &Plugin{}
}

func (*Plugin) Name() string {
	return "harogic-usb-shm"
}

func (*Plugin) BuildSummary() string {
	return "device=/dev/harogic-usb-shm,default=32m"
}

func (p *Plugin) RegisterFlags(fs *flag.FlagSet) {
	fs.StringVar(&p.helperPath, "usb-shm-helper", "", "Host path to harogic-usb-proxy for zero-copy /dev/harogic-usb-shm")
	fs.StringVar(&p.shmSizeStr, "usb-shm-size", "32m", "Shared memory pool size for /dev/harogic-usb-shm (e.g. 32m, 64m)")
	fs.BoolVar(&p.verbose, "usb-shm-verbose", false, "Enable verbose logging in harogic-usb-proxy helper")
}

func (p *Plugin) ApplyConfig(cfg *gvx.Config) error {
	if strings.TrimSpace(p.helperPath) == "" {
		return nil
	}
	sz, err := parseByteSize(p.shmSizeStr)
	if err != nil {
		return fmt.Errorf("invalid -usb-shm-size %q: %w", p.shmSizeStr, err)
	}
	if sz < MinSHMSize || sz > MaxSHMSize {
		return fmt.Errorf("-usb-shm-size must be between %d and %d bytes, got %d", MinSHMSize, MaxSHMSize, sz)
	}
	cfg.Extensions = append(cfg.Extensions, &Extension{
		HelperPath: p.helperPath,
		SHMSize:    sz,
		Verbose:    p.verbose,
	})
	return nil
}

func parseByteSize(s string) (uint64, error) {
	s = strings.TrimSpace(strings.ToLower(s))
	if s == "" {
		return DefaultSHMSize, nil
	}
	var mult uint64 = 1
	switch {
	case strings.HasSuffix(s, "g"):
		mult = 1024 * 1024 * 1024
		s = strings.TrimSuffix(s, "g")
	case strings.HasSuffix(s, "m"):
		mult = 1024 * 1024
		s = strings.TrimSuffix(s, "m")
	case strings.HasSuffix(s, "k"):
		mult = 1024
		s = strings.TrimSuffix(s, "k")
	}
	n, err := strconv.ParseUint(s, 10, 64)
	if err != nil {
		return 0, err
	}
	return n * mult, nil
}

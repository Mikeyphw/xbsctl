package fsutil

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"syscall"
	"unsafe"
)

// RenameNoReplace publishes an already synced file without replacing an
// existing name. Unsupported kernels/filesystems fail closed.
func RenameNoReplace(src, dst string) error {
	if filepath.Dir(src) != filepath.Dir(dst) {
		return errors.New("atomic no-replace publication requires one directory")
	}
	if runtime.GOOS != "linux" && runtime.GOOS != "android" {
		return fmt.Errorf("atomic no-replace publication unsupported on %s", runtime.GOOS)
	}
	// Linux syscall numbers: asm-generic on arm64/riscv64; x86 ABI on amd64/386;
	// ARM EABI on arm. Android uses these same Linux syscall tables.
	var nr uintptr
	switch runtime.GOARCH {
	case "amd64":
		nr = 316
	case "arm64", "riscv64":
		nr = 276
	case "386":
		nr = 353
	case "arm":
		nr = 382
	default:
		return fmt.Errorf("atomic no-replace publication unsupported on %s/%s", runtime.GOOS, runtime.GOARCH)
	}
	from, err := syscall.BytePtrFromString(src)
	if err != nil {
		return err
	}
	to, err := syscall.BytePtrFromString(dst)
	if err != nil {
		return err
	}
	const renameNoReplaceFlag uintptr = 1
	atFDCWD := -100
	_, _, errno := syscall.Syscall6(nr, uintptr(atFDCWD), uintptr(unsafe.Pointer(from)),
		uintptr(atFDCWD), uintptr(unsafe.Pointer(to)), renameNoReplaceFlag, 0)
	runtime.KeepAlive(from)
	runtime.KeepAlive(to)
	if errno != 0 {
		return &os.LinkError{Op: "renameat2-noreplace", Old: src, New: dst, Err: errno}
	}
	return nil
}

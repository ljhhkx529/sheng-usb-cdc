/* SPDX-License-Identifier: MIT */
/* Owner switch for the sheng USB CDC debug console.
 *
 * The transport lives in drivers/QcomXnuUsbDebug and is force-loaded into the
 * kernel only when CONFIG_XNU_NATIVE_USB_DEBUG=1; its entry points are kernel
 * symbols this addon cannot link against. Both sides therefore read the same
 * boot argument: the transport starts only for qcom-usb-debug=1, and the native
 * USB, DisplayPort and charge-auth paths stand down for it. QcomDwc3 holds the
 * authoritative check for a boot that passes qcom-usb-debug=1 and usb=1.
 *
 * A boot without the transport, or a normal boot, keeps every native path.
 */
#ifndef SHENG_USB_DEBUG_H
#define SHENG_USB_DEBUG_H
#include <pexpert/pexpert.h>

static inline int
sheng_cdc_usb_taken(void)
{
	int debug_console = 0;

	return PE_parse_boot_argn("qcom-usb-debug", &debug_console, sizeof(debug_console)) &&
	       debug_console == 1;
}
#endif /* SHENG_USB_DEBUG_H */

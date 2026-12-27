/* SPDX-License-Identifier: MIT */
/* sheng (Xiaomi Pad 6S Pro, SM8550/Kalama) profile of the QcomXnuUsbDebug
 * transport. The Qualcomm register values are the module's own Sm8550.h; this
 * profile only changes the identity and the two board decisions sheng makes.
 *
 * The transport inherits PHY, power, clocks and DEVICE routing from the
 * firmware handoff. It never enables a global SMMU bypass and refuses a SID
 * 0x40 stream it cannot own exactly, so a failed start leaves the controller
 * to the next normal boot instead of racing QcomDwc3. */
#ifndef QUD_SHENG_SM8550_H
#define QUD_SHENG_SM8550_H
#include "Sm8550.h"

#undef QUD_SOC_NAME
#define QUD_SOC_NAME "sheng-sm8550-inherited"

#undef QUD_USB_SERIAL
#define QUD_USB_SERIAL "ShengXnuUsbDebug"
#undef QUD_USB_PRODUCT
#define QUD_USB_PRODUCT "Sheng XNU Debug"

/* sheng's package/BootReset.c and StoreSource own the final restart through
 * PE_halt_restart; no SMC SYSTEM_RESET is qualified here, so the transport
 * must not link one. */
#undef QUD_PSCI_SMC_RESET
#define QUD_PSCI_SMC_RESET 0

/* No global SMMU bypass. The private translated domain refuses to install when
 * the firmware already owns a matching SID 0x40 stream: QcomUsbDomainInstall
 * returns QusbDomainStreamExists, the transport reports dom=<code> and stops
 * before any DMA, and the normal boot keeps its mapping. The identity-DMA
 * fallback in soc/QcomUsbQualify.c is not linked into this backend. */
#endif /* QUD_SHENG_SM8550_H */

/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "ui.h"
#include "process.h"

#define API __attribute__((visibility("default")))

static struct ui_context display;
#ifdef GT_COMBO_C20
static const char *const sections[] = {
	"Back up eMMC", "Restore backup", "Install Enigma2", "SD boot order",
	"Prepare SD storage", "Multiboot", "System information", "Power"
};
static const char *const icons[] = {
	UI_ICON_BACKUP, UI_ICON_RESET, UI_ICON_FLASH, UI_ICON_SLOT,
	UI_ICON_BACKUP, UI_ICON_SLOT, UI_ICON_REPORT, UI_ICON_RESTART
};
#define RECEIVER_NAME "GTMedia GT Combo C20"
#else
static const char *const sections[] = {
	"Back up eMMC", "Restore backup", "Install Enigma2", "USB boot",
	"Prepare USB drive", "System information", "Multiboot", "Power"
};
static const char *const icons[] = {
	UI_ICON_BACKUP, UI_ICON_RESET, UI_ICON_FLASH, UI_ICON_SLOT,
	UI_ICON_BACKUP, UI_ICON_REPORT, UI_ICON_SLOT, UI_ICON_RESTART
};
#define RECEIVER_NAME "GTMedia GTX Combo"
#endif
static const char keys[] = "UP-DOWN: Navigate   OK: Select   BACK: Return";

API int gtxOpen(void)
{
	if (!ui_open(&display))
		return 0;
	ui_sidebar(&display, sections, icons, sizeof(sections) / sizeof(*sections), NULL);
	return 1;
}

API void gtxTick(void)
{
	process_idle();
	ui_clock(&display);
}

API void gtxHomeTitle(int section, const char *title, const char *description)
{
	ui_sidebar_select(&display, section, 1);
	ui_preview(&display, &(struct ui_card_page){
		.title = title, .body = description, .info = RECEIVER_NAME,
		.footer = keys
	});
}

API void gtxHome(int section, const char *description)
{
	gtxHomeTitle(section, sections[section], description);
}

API void gtxSections(const char *const *labels, int count)
{
	if (count == (int)(sizeof(icons) / sizeof(*icons)))
		ui_sidebar(&display, labels, icons, count, NULL);
}

API void gtxMenu(int section, const char *title, const char *body,
		const char *const *items, int count, int selected)
{
	ui_sidebar_select(&display, section, 0);
	ui_menu(&display, title, body, items, count, selected, keys);
}

API void gtxProgress(int section, const char *message, int percent)
{
	ui_sidebar_select(&display, section, 0);
	if (percent >= 0)
		ui_progress(&display, sections[section], message, percent, NULL, "Please wait");
	else
		ui_screen(&display, sections[section], message, "Please wait");
}

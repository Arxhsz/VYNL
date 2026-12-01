"""Navigation launcher menu (spinning record logo and page shortcuts)."""
import math

from .drawing import rounded_rect_points
from .icons import NAV_ICON_SIZE, create_canvas_icon, place_canvas_icon


# The launcher is deliberately brief: one complete record revolution should
# read as a responsive hover acknowledgement rather than a long animation.
NAV_LOGO_FRAME_COUNT = 18
NAV_LOGO_FRAME_MS = 8

# Launcher card geometry (canvas units). The card radius minus its padding
# gives the row radius, so row corners stay concentric with the card -- the
# same nesting the rounded window uses for its own content.
NAV_CARD_WIDTH = 196
NAV_CARD_RIGHT_INSET = 16
NAV_CARD_TOP = 50
NAV_CARD_PADDING = 6
NAV_CARD_RADIUS = 16
NAV_ROW_HEIGHT = 34
NAV_ROW_GAP = 2
NAV_ICON_COLUMN = 18  # icon centre from the row's left edge
NAV_LABEL_OFFSET = 36  # label start from the row's left edge
NAV_CARD_FILL = "#1a1b20"
NAV_CARD_OUTLINE = "#2b2c33"
NAV_ROW_HOVER = "#2e3038"
NAV_ICON_COLOR = "#e4e2e8"
NAV_LABEL_COLOR = "#e7e5eb"


def nav_card_height(rows):
    return NAV_CARD_PADDING * 2 + rows * NAV_ROW_HEIGHT + (rows - 1) * NAV_ROW_GAP


class NavigationMixin:
    def _build_nav_menu(self):
        """Compact launcher card using VYNL's own icon family (vynl/ui/icons.py)."""
        self.nav_hovered = False
        self.nav_logo_hit = self.hero.create_oval(
            0, 0, 0, 0, fill="", outline="", tags=("nav-logo",))
        # The established record/tonearm mark is rendered from supersampled
        # frames so its circles and diagonal arm remain clean at this size.
        self.nav_logo_frame_index = 0
        self.nav_logo_image = self.hero.create_image(
            0, 0, image=self.nav_logo_photos[0], anchor="center",
            tags=("nav-logo",))
        # Keep vector canvas strokes over the raster frames. Tk 8.6 on macOS
        # occasionally omits tiny transparent image items after a native-glass
        # redraw; these slightly larger strokes guarantee a crisp launcher in
        # that path while retaining the antialiased frame underneath.
        self.nav_logo_disc = self.hero.create_oval(
            0, 0, 0, 0, fill="#121318", outline="#f6f6f8", width=2,
            tags=("nav-logo",))
        self.nav_logo_groove_outer = self.hero.create_oval(
            0, 0, 0, 0, fill="", outline="#777982", width=1,
            tags=("nav-logo",))
        self.nav_logo_groove_inner = self.hero.create_oval(
            0, 0, 0, 0, fill="", outline="#50525a", width=1,
            tags=("nav-logo",))
        self.nav_logo_label = self.hero.create_oval(
            0, 0, 0, 0, fill="#f5f5f7", outline="", tags=("nav-logo",))
        self.nav_logo_spindle = self.hero.create_oval(
            0, 0, 0, 0, fill="#17181d", outline="", tags=("nav-logo",))
        self.nav_logo_mark = self.hero.create_oval(
            0, 0, 0, 0, fill="#f5f5f7", outline="", tags=("nav-logo",))
        self.nav_logo_tonearm = self.hero.create_line(
            0, 0, 0, 0, 0, 0, fill="#f5f5f7", width=2,
            capstyle="round", joinstyle="round", tags=("nav-logo",))
        self.nav_logo_text = self.hero.create_text(
            0, 0, text="VYNL", anchor="e", fill="#ffffff",
            font=("Helvetica", 10, "bold"), tags=("nav-logo",))
        self.nav_menu_panel = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=24,
            fill=NAV_CARD_FILL, outline=NAV_CARD_OUTLINE, width=1,
            state="hidden", tags=("nav-menu",))
        actions = (
            ("now-playing", "NOW PLAYING", self.close_all_pages),
            ("speakers", "SPEAKERS", self.open_speakers),
            ("identify", "IDENTIFY", lambda: self.command("identify")),
            ("lyrics", "LYRICS", self.toggle_lyrics_page),
            ("settings", "SETTINGS", self.open_settings),
        )
        vector = getattr(self, "vector_icons", False)
        self.nav_menu_items = []
        for index, (icon_name, label, command) in enumerate(actions):
            tag = f"nav-action-{index}"
            # Rows are filled with the card colour (invisible) so the whole row
            # is a hover/click target; hover only lightens the fill.
            row = self.hero.create_polygon(
                rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=16,
                fill=NAV_CARD_FILL, outline="", width=0,
                state="hidden", tags=("nav-menu", tag))
            if vector:
                icons = create_canvas_icon(self.hero, icon_name, NAV_ICON_SIZE,
                                           NAV_ICON_COLOR, tags=("nav-menu", tag),
                                           state="hidden")
            else:
                icons = [self.hero.create_image(
                    0, 0, image=self.ui_icon_photos[icon_name], anchor="center",
                    state="hidden", tags=("nav-menu", tag))]
            item = self.hero.create_text(
                0, 0, text=label, anchor="w",
                fill=NAV_LABEL_COLOR, font=("Helvetica", 10, "bold"),
                state="hidden", tags=("nav-menu", tag))
            self.hero.tag_bind(tag, "<Button-1>", lambda _event, fn=command: self._run_nav(fn))
            self.hero.tag_bind(tag, "<Enter>", lambda _event: self._show_nav_menu())
            self.hero.tag_bind(tag, "<Leave>", lambda _event: self._schedule_nav_hide())
            self.hero.tag_bind(tag, "<Enter>",
                               lambda _event, i=index: self._nav_action_hover(i, True), add="+")
            self.hero.tag_bind(tag, "<Leave>",
                               lambda _event, i=index: self._nav_action_hover(i, False), add="+")
            self.nav_menu_items.append((row, icon_name, icons, item))
        self.hero.tag_bind("nav-logo", "<Button-1>", lambda _event: self._toggle_nav_menu())

    def _layout_nav_icon(self, kind, items, x, y):
        """Centre one icon (vector items or a single raster image) on x, y."""
        if getattr(self, "vector_icons", False):
            place_canvas_icon(self.hero, items, kind, x, y, NAV_ICON_SIZE)
        else:
            self.hero.coords(items[0], x, y)

    def _nav_hover(self, hovering):
        if hovering == self.nav_hovered:
            # A menu opened from the keyboard or a click can receive its first
            # pointer event outside the launcher. It still needs the same
            # delayed close behavior as a menu opened by hover.
            if not hovering and self.nav_menu_open and self.nav_hide_job is None:
                self._schedule_nav_hide()
            return
        self.nav_hovered = hovering
        frames = self.nav_logo_hover_photos if hovering else self.nav_logo_photos
        self.hero.itemconfigure(self.nav_logo_image,
                                image=frames[self.nav_logo_frame_index])
        if hovering:
            self._spin_nav_logo()
            self._show_nav_menu()
        else:
            self._schedule_nav_hide()
        self._layout_nav()

    def _nav_action_hover(self, index, hovering):
        row, _, _, label = self.nav_menu_items[index]
        self.hero.itemconfigure(row, fill=NAV_ROW_HOVER if hovering else NAV_CARD_FILL)
        self.hero.itemconfigure(label, fill="#ffffff" if hovering else NAV_LABEL_COLOR)
        self.hero.configure(cursor="hand2" if hovering else "arrow")

    def _spin_nav_logo(self):
        """Spin the record marker and give the tonearm a subtle mechanical dip."""
        if self.nav_spin_job is not None:
            return
        self.nav_spin_index = 0

        def advance():
            if self.nav_spin_index >= NAV_LOGO_FRAME_COUNT:
                self._layout_nav_logo_motion(0.0)
                self.nav_spin_job = None
                return
            self._layout_nav_logo_motion(
                self.nav_spin_index / NAV_LOGO_FRAME_COUNT)
            self.nav_spin_index += 1
            self.nav_spin_job = self.root.after(NAV_LOGO_FRAME_MS, advance)

        advance()

    def _layout_nav_logo_motion(self, progress):
        index = round(progress * NAV_LOGO_FRAME_COUNT) % NAV_LOGO_FRAME_COUNT
        self.nav_logo_frame_index = index
        frames = self.nav_logo_hover_photos if self.nav_hovered else self.nav_logo_photos
        self.hero.itemconfigure(self.nav_logo_image, image=frames[index])
        center_x, center_y = self.nav_logo_center
        angle = progress * math.tau - math.pi / 2
        mark_x = center_x + math.cos(angle) * 11
        mark_y = center_y + math.sin(angle) * 11
        self.hero.coords(self.nav_logo_mark, mark_x - 1.5, mark_y - 1.5,
                         mark_x + 1.5, mark_y + 1.5)
        dip = math.sin(progress * math.pi) * 2.5
        self.hero.coords(self.nav_logo_tonearm, center_x + 13, center_y - 13,
                         center_x + 11 - dip, center_y - 2,
                         center_x + 8 - dip, center_y + 10)

    def _track_nav_pointer(self, event):
        """Treat the launcher and its menu as one stable hover region."""
        width = max(320, self.hero.winfo_width())
        over_logo = event.x >= width - 122 and event.y <= 44
        right = width - NAV_CARD_RIGHT_INSET
        bottom = NAV_CARD_TOP + nav_card_height(len(self.nav_menu_items))
        over_menu = (self.nav_menu_progress > 0
                     and right - NAV_CARD_WIDTH - 8 <= event.x <= right + 8
                     and NAV_CARD_TOP - 8 <= event.y <= bottom + 8)
        self._nav_hover(over_logo or over_menu)

    def _layout_nav(self):
        width = max(320, self.hero.winfo_width())
        center_x, center_y = width - 30, 24
        self.nav_logo_center = (center_x, center_y)
        self.hero.coords(self.nav_logo_hit, center_x - 18, center_y - 18,
                         center_x + 18, center_y + 18)
        self.hero.coords(self.nav_logo_image, center_x, center_y)
        self.hero.coords(self.nav_logo_disc, center_x - 16, center_y - 16,
                         center_x + 16, center_y + 16)
        self.hero.coords(self.nav_logo_groove_outer, center_x - 12, center_y - 12,
                         center_x + 12, center_y + 12)
        self.hero.coords(self.nav_logo_groove_inner, center_x - 9, center_y - 9,
                         center_x + 9, center_y + 9)
        self.hero.coords(self.nav_logo_label, center_x - 5.5, center_y - 5.5,
                         center_x + 5.5, center_y + 5.5)
        self.hero.coords(self.nav_logo_spindle, center_x - 1.5, center_y - 1.5,
                         center_x + 1.5, center_y + 1.5)
        if self.nav_spin_job is None:
            self._layout_nav_logo_motion(0.0)
        # Keep the label fixed while the hover halo animates around the record.
        self.hero.coords(self.nav_logo_text, center_x - 28, center_y)
        right = width - NAV_CARD_RIGHT_INSET
        left, top = right - NAV_CARD_WIDTH, NAV_CARD_TOP
        progress = self.nav_menu_progress
        panel_progress = min(1.0, progress / .58)
        content_progress = max(0.0, min(1.0, (progress - .58) / .42))
        panel_bottom = top + nav_card_height(len(self.nav_menu_items)) * panel_progress
        self.hero.coords(self.nav_menu_panel, *rounded_rect_points(
            left, top, right, panel_bottom, min(NAV_CARD_RADIUS, (panel_bottom - top) / 2)))
        row_left, row_right = left + NAV_CARD_PADDING, right - NAV_CARD_PADDING
        for index, (row, kind, icons, item) in enumerate(self.nav_menu_items):
            y1 = top + NAV_CARD_PADDING + index * (NAV_ROW_HEIGHT + NAV_ROW_GAP)
            y = y1 + NAV_ROW_HEIGHT / 2
            slide = (1.0 - content_progress) * 18
            self.hero.coords(row, *rounded_rect_points(
                row_left + slide, y1, row_right + slide, y1 + NAV_ROW_HEIGHT,
                NAV_CARD_RADIUS - NAV_CARD_PADDING))
            self._layout_nav_icon(kind, icons, row_left + NAV_ICON_COLUMN + slide, y)
            self.hero.coords(item, row_left + NAV_LABEL_OFFSET + slide, y)
            visible = content_progress >= .10 + index * .12
            state = "normal" if visible else "hidden"
            self.hero.itemconfigure(row, state=state)
            for icon in icons:
                self.hero.itemconfigure(icon, state=state)
            self.hero.itemconfigure(item, state=state)
        # Keep the label above the expanded menu; the complete launcher tag is
        # raised above album and overlay layers by the main layout pass.
        self.hero.tag_raise(self.nav_logo_text)

    def _toggle_nav_menu(self):
        """Toggle from the keyboard/click without disabling hover dismissal."""
        if self.nav_menu_open:
            self._hide_nav_menu()
            return
        self._show_nav_menu()

    def _show_nav_menu(self):
        if self.nav_hide_job is not None:
            self.root.after_cancel(self.nav_hide_job)
            self.nav_hide_job = None
        self.nav_menu_open = True
        # Reveal the panel by itself. The staged animation reveals each icon
        # and label only after the panel has grown beneath it.
        self.hero.itemconfigure(self.nav_menu_panel, state="normal")
        if self.nav_menu_progress <= .01:
            for row, _kind, icons, item in self.nav_menu_items:
                self.hero.itemconfigure(row, state="hidden")
                for icon in icons:
                    self.hero.itemconfigure(icon, state="hidden")
                self.hero.itemconfigure(item, state="hidden")
        self.hero.tag_raise("nav-menu")
        self.hero.tag_raise("window-control")
        self._animate_nav_menu(1.0)

    def _animate_nav_menu(self, target):
        if self.nav_animation_job is not None:
            self.root.after_cancel(self.nav_animation_job)
            self.nav_animation_job = None
        if abs(self.nav_menu_progress - target) <= .01:
            if target <= 0:
                self.nav_menu_open = False
                self.hero.itemconfigure("nav-menu", state="hidden")
            else:
                self._layout_nav()
            return
        step = .12 if target > self.nav_menu_progress else -.16
        self.nav_menu_progress = max(0.0, min(1.0, self.nav_menu_progress + step))
        self._layout_nav()
        if abs(self.nav_menu_progress - target) > .01:
            self.nav_animation_job = self.root.after(16, lambda: self._animate_nav_menu(target))
        elif target <= 0:
            self.nav_menu_open = False
            self.hero.itemconfigure("nav-menu", state="hidden")

    def _schedule_nav_hide(self):
        if self.nav_hide_job is not None:
            self.root.after_cancel(self.nav_hide_job)
        self.nav_hide_job = self.root.after(220, self._hide_nav_menu)

    def _hide_nav_menu(self):
        self.nav_hide_job = None
        self._animate_nav_menu(0.0)

    def _run_nav(self, command):
        self._hide_nav_menu()
        command()

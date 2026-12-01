"""Speakers overlay: system output (AirPlay/Windows Sound) and Google Cast."""
import subprocess
import sys

from ..outputs.chromecast import (CAST_CONNECTED, CAST_CONNECTING, CAST_DISCOVERING,
                                  CastController)
from ..outputs.registry import SYSTEM_ID, OutputRegistry, query_system_output_name
from .drawing import rounded_rect_points

# Speakers page styling: one primary action per card, the rest secondary,
# every button the same size so the two cards read as one system.
SPEAKER_CARD_FILL = "#25262b"
SPEAKER_CARD_OUTLINE = "#3d3e45"
SPEAKER_LIST_FILL = "#1f2025"
SPEAKER_ROW_SELECTED = "#30323a"
SPEAKER_BUTTON_WIDTH = 168
SPEAKER_BUTTON_HEIGHT = 34
SPEAKER_BUTTON_GAP = 10
SPEAKER_CARD_PAD = 20
SPEAKER_ROW_HEIGHT = 32
SPEAKER_MAX_ROWS = 4
BUTTON_STYLES = {
    "primary": {"fill": "#ecebf0", "outline": "#ecebf0", "text": "#17181d"},
    "secondary": {"fill": "#2e2f36", "outline": "#4a4b53", "text": "#f5f3f7"},
    "danger": {"fill": "#2e2f36", "outline": "#4a4b53", "text": "#f2c3c8"},
}
EMPTY_TITLE = "No Google Cast speakers found on this network"
EMPTY_HINT = "Make sure the speaker is on the same Wi-Fi as this computer, then press Refresh."
SEARCHING_TITLE = "Looking for Google Cast speakers…"
SEARCHING_HINT = "Speakers on this Wi-Fi network appear here in a few seconds."


class SpeakersPageMixin:
    def _build_speaker_page(self):
        """Build an in-player speaker page so it shares the same glass surface."""
        self._init_outputs()
        tag = ("speaker-page",)
        hidden = {"state": "hidden", "tags": tag}
        self.speaker_background_item = self.hero.create_image(
            0, 0, anchor="nw", **hidden)
        self.speaker_overlay = self.hero.create_rectangle(
            0, 0, 0, 0, fill="", outline="", width=0, **hidden)
        self.speaker_heading = self.hero.create_text(
            0, 0, text="SPEAKERS", anchor="nw", fill="#ffffff",
            font=("Helvetica", 20, "bold"), **hidden)
        self.speaker_subtitle = self.hero.create_text(
            0, 0, text="Choose where your record plays.", anchor="nw", fill="#aaa6af",
            font=("Helvetica", 11), **hidden)
        self.speaker_airplay_card = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=24,
            fill=SPEAKER_CARD_FILL, outline=SPEAKER_CARD_OUTLINE, width=1, **hidden)
        is_mac = sys.platform == "darwin"
        self.speaker_airplay_title = self.hero.create_text(
            0, 0, text="AIRPLAY" if is_mac else "SYSTEM AUDIO OUTPUT", anchor="nw", fill="#ffffff",
            font=("Helvetica", 10, "bold"), **hidden)
        self.speaker_airplay_help = self.hero.create_text(
            0, 0, text="Select an output in macOS, then apply it to VYNL." if is_mac
            else "Select an output in Windows, then apply it to VYNL.", anchor="nw",
            fill="#aaa6af", font=("Helvetica", 9), **hidden)
        self.speaker_device_card = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=24,
            fill=SPEAKER_CARD_FILL, outline=SPEAKER_CARD_OUTLINE, width=1, **hidden)
        self.speaker_cast_title = self.hero.create_text(
            0, 0, text="GOOGLE CAST  •  THIS WI-FI NETWORK", anchor="nw", fill="#ffffff",
            font=("Helvetica", 10, "bold"), **hidden)
        # Discovery/connection status sits under the Cast title, in context.
        self.speaker_status_item = self.hero.create_text(
            0, 0, text="Looking for Google speakers…", anchor="nw", fill="#aaa6af",
            font=("Helvetica", 9), **hidden)
        self.speaker_list_box = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=20,
            fill=SPEAKER_LIST_FILL, outline="", width=0, **hidden)
        self.speaker_empty_title = self.hero.create_text(
            0, 0, text="", anchor="w", fill="#e7e5eb", font=("Helvetica", 11, "bold"),
            **hidden)
        self.speaker_empty_hint = self.hero.create_text(
            0, 0, text="", anchor="w", fill="#9d99a3", font=("Helvetica", 9), **hidden)
        self.speaker_device_rows = []
        self.speaker_device_items = []
        for index in range(SPEAKER_MAX_ROWS):
            row_tag = f"speaker-device-{index}"
            # Rows stay "normal" but are painted in the list colour until
            # selected, so page transitions never need per-row state.
            row = self.hero.create_polygon(
                rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=16,
                fill=SPEAKER_LIST_FILL, outline="", width=0,
                state="hidden", tags=("speaker-page", row_tag))
            item = self.hero.create_text(
                0, 0, text="", anchor="w", fill="#d7d4dc", font=("Helvetica", 11),
                state="hidden", tags=("speaker-page", row_tag))
            self.hero.tag_bind(row_tag, "<Button-1>",
                               lambda _event, value=index: self.select_cast_device(value))
            self.speaker_device_rows.append(row)
            self.speaker_device_items.append(item)
        self.speaker_buttons = {}
        self._speaker_canvas_button("choose", "CHOOSE OUTPUT", self.open_airplay_settings)
        self._speaker_canvas_button("apply", "USE SELECTED OUTPUT", self.apply_system_output,
                                    accent=True)
        self._speaker_canvas_button("refresh", "REFRESH", self.discover_google_speakers)
        self._speaker_canvas_button("cast", "CAST", self.connect_google_speaker, accent=True)
        self._speaker_canvas_button("stop", "STOP", self.stop_google_speaker, danger=True)
        self.speaker_layout_box = None

    def _speaker_canvas_button(self, name, label, command, accent=False, danger=False):
        style = BUTTON_STYLES["primary" if accent else "danger" if danger else "secondary"]
        button_tag = f"speaker-action-{name}"
        rectangle = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=18,
            fill=style["fill"], outline=style["outline"], width=1, state="hidden",
            tags=("speaker-page", button_tag))
        text_item = self.hero.create_text(
            0, 0, text=label, fill=style["text"], font=("Helvetica", 9, "bold"),
            state="hidden", tags=("speaker-page", button_tag))
        self.hero.tag_bind(button_tag, "<Button-1>", lambda _event: command())
        self.hero.tag_bind(button_tag, "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind(button_tag, "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        self.speaker_buttons[name] = (rectangle, text_item)

    def _place_speaker_button(self, name, left, top, right, bottom):
        rectangle, label = self.speaker_buttons[name]
        self.hero.coords(rectangle, *rounded_rect_points(
            left, top, right, bottom, min(12, (bottom - top) / 2)))
        self.hero.coords(label, (left + right) / 2, (top + bottom) / 2)

    def _place_speaker_button_row(self, names, left, top, width=SPEAKER_BUTTON_WIDTH):
        """Equal-width buttons, left-aligned with the card's text column."""
        for index, name in enumerate(names):
            x = left + index * (width + SPEAKER_BUTTON_GAP)
            self._place_speaker_button(name, x, top, x + width, top + SPEAKER_BUTTON_HEIGHT)

    def _layout_speakers(self, content_left=None, content_right=None, top=None):
        """Lay out the two output cards; the Cast list grows with its content."""
        if content_left is None:
            if getattr(self, "speaker_layout_box", None) is None:
                return
            content_left, content_right, top = self.speaker_layout_box
        self.speaker_layout_box = (content_left, content_right, top)
        pad = SPEAKER_CARD_PAD
        inner_left, inner_right = content_left + pad, content_right - pad
        # One button width for both cards; narrows only if three no longer fit.
        button_width = min(SPEAKER_BUTTON_WIDTH,
                           (inner_right - inner_left - 2 * SPEAKER_BUTTON_GAP) / 3)
        self.hero.coords(self.speaker_heading, content_left, top)
        self.hero.coords(self.speaker_subtitle, content_left, top + 36)

        air_top = top + 70
        self.hero.coords(self.speaker_airplay_title, inner_left, air_top + 18)
        self.hero.coords(self.speaker_airplay_help, inner_left, air_top + 40)
        self.hero.itemconfigure(self.speaker_airplay_help, width=inner_right - inner_left)
        self._place_speaker_button_row(("choose", "apply"), inner_left, air_top + 66,
                                       button_width)
        air_bottom = air_top + 66 + SPEAKER_BUTTON_HEIGHT + pad
        self.hero.coords(self.speaker_airplay_card, *rounded_rect_points(
            content_left, air_top, content_right, air_bottom, 18))

        cast_top = air_bottom + 16
        self.hero.coords(self.speaker_cast_title, inner_left, cast_top + 18)
        self.hero.coords(self.speaker_status_item, inner_left, cast_top + 40)
        self.hero.itemconfigure(self.speaker_status_item, width=inner_right - inner_left)
        # Collapse the status row when it is empty so the list sits under the title.
        has_status = bool(self.hero.itemcget(self.speaker_status_item, "text"))
        list_top = cast_top + (64 if has_status else 44)
        count = min(len(getattr(self, "cast_devices", None) or ()), SPEAKER_MAX_ROWS)
        list_height = count * SPEAKER_ROW_HEIGHT + 8 if count else 60
        list_bottom = list_top + list_height
        self.hero.coords(self.speaker_list_box, *rounded_rect_points(
            inner_left, list_top, inner_right, list_bottom, 12))
        self.hero.coords(self.speaker_empty_title, inner_left + 16, list_top + 21)
        self.hero.coords(self.speaker_empty_hint, inner_left + 16, list_top + 41)
        self.hero.itemconfigure(self.speaker_empty_hint,
                                width=max(160, inner_right - inner_left - 32))
        for index, (row, item) in enumerate(zip(self.speaker_device_rows,
                                                self.speaker_device_items)):
            y1 = list_top + 4 + index * SPEAKER_ROW_HEIGHT
            if index < count:
                self.hero.coords(row, *rounded_rect_points(
                    inner_left + 4, y1, inner_right - 4, y1 + SPEAKER_ROW_HEIGHT, 9))
            else:
                self.hero.coords(row, *rounded_rect_points(0, 0, 1, 1, 0))
            self.hero.coords(item, inner_left + 16, y1 + SPEAKER_ROW_HEIGHT / 2)
        actions_top = list_bottom + 14
        self._place_speaker_button_row(("refresh", "cast", "stop"), inner_left, actions_top,
                                       button_width)
        self.hero.coords(self.speaker_device_card, *rounded_rect_points(
            content_left, cast_top, content_right,
            actions_top + SPEAKER_BUTTON_HEIGHT + pad, 18))

    def open_speakers(self):
        if self.page_animating:
            return
        if self.speaker_page_open:
            self.close_speakers()
            return
        previous = self._active_page_tag()
        self._set_active_page("speaker-page")
        self._apply_speaker_theme()
        self._layout_hero()
        self._slide_overlay("speaker-page", opening=True,
                            done=self.discover_google_speakers,
                            hide_tags=(previous,) if previous else ())

    def close_speakers(self):
        if self.page_animating:
            return
        self._set_active_page()
        self._slide_overlay("speaker-page", opening=False)

    @staticmethod
    def _mix_color(first, second, second_weight):
        first_rgb = tuple(int(first[index:index + 2], 16) for index in (1, 3, 5))
        second_rgb = tuple(int(second[index:index + 2], 16) for index in (1, 3, 5))
        mixed = tuple(round(a * (1 - second_weight) + b * second_weight)
                      for a, b in zip(first_rgb, second_rgb))
        return "#" + "".join(f"{value:02x}" for value in mixed)

    def _apply_speaker_theme(self):
        """Use the blurred Now Playing backdrop with clean glass-like cards."""
        from PIL import Image, ImageEnhance, ImageFilter, ImageOps, ImageTk

        width, height = max(1, self.hero.winfo_width()), max(1, self.hero.winfo_height())
        key = (id(self.artwork_source), width, height)
        if key == self.speaker_background_key:
            return
        if self.artwork_source is not None:
            image = ImageOps.fit(self.artwork_source, (width, height))
            image = image.filter(ImageFilter.GaussianBlur(38))
            image = ImageEnhance.Color(image).enhance(.72).convert("RGBA")
            image = Image.alpha_composite(
                image, Image.new("RGBA", image.size, (12, 12, 16, 142)))
        else:
            image = Image.new("RGBA", (width, height), (26, 27, 31, 238))
        self.speaker_background_photo = ImageTk.PhotoImage(image.convert("RGB"))
        self.hero.itemconfigure(self.speaker_background_item,
                                image=self.speaker_background_photo)
        self.hero.itemconfigure(self.settings_background,
                                image=self.speaker_background_photo)
        self.speaker_background_key = key
        self.hero.itemconfigure(self.speaker_overlay, fill="", outline="")
        for item in (self.speaker_airplay_card, self.speaker_device_card):
            self.hero.itemconfigure(item, fill=SPEAKER_CARD_FILL, outline=SPEAKER_CARD_OUTLINE)

    def _close_overlay(self, _event=None):
        if getattr(self, "pairing_step", None) is not None:
            self.cancel_pairing()
        elif self.speaker_page_open:
            self.close_speakers()
        elif self.lyrics_page_open:
            self.toggle_lyrics_page()
        elif self.settings_page_open:
            self.close_settings()

    def _speaker_connect_key(self, _event=None):
        if self.speaker_page_open:
            self.connect_google_speaker()

    def _return_key(self, _event=None):
        if getattr(self, "pairing_step", None) is not None:
            self._pairing_primary()
        else:
            self._speaker_connect_key()

    def _speaker_refresh_key(self, _event=None):
        if self.speaker_page_open:
            self.discover_google_speakers()

    def _speaker_stop_key(self, _event=None):
        if self.speaker_page_open:
            self.stop_google_speaker()


    # ---- outputs layer wiring -------------------------------------------
    def _init_outputs(self):
        """Create the Cast controller and output registry (once per window)."""
        if getattr(self, "cast_controller", None) is not None:
            return
        import atexit

        def set_local_muted(muted):
            # Plain attribute write read by the audio callback; never blocks.
            self.local_output_muted = bool(muted)

        self.cast_controller = CastController(self.pcm_stream, set_local_muted,
                                              stop_event=getattr(self, "stop", None))
        self.output_registry = OutputRegistry(self.cast_controller,
                                              reopen_system_output=self.reopen_output_stream,
                                              system_output_name=query_system_output_name,
                                              reopen_local_output=self.open_local_output)
        self.cast_controller.add_listener(
            lambda snapshot: self._on_ui_thread(self._on_cast_snapshot, snapshot))
        # The pychromecast objects live in the controller; close() calls
        # ``cast_controller.shutdown(2.0)`` (atexit covers abnormal exits).
        self.cast_devices = []
        atexit.register(self.cast_controller.shutdown, 2.0)

    def _on_ui_thread(self, function, *args):
        """Marshal a worker-thread update onto the Tk thread.

        Called from the Cast dispatcher thread, so it must not touch Tk at all
        (``root.after`` from a non-Tk thread is unsafe): the call is queued on
        ``self.messages`` and run by ``poll()`` on the Tk thread.
        """
        if getattr(self, "closing", False):
            return
        self.messages.put(("ui-call", (function, args)))

    def _on_cast_snapshot(self, snapshot):
        devices = snapshot["devices"]
        if [device.output_id for device in devices] != [
                device.output_id for device in self.cast_devices]:
            self.cast_devices = devices
            self.selected_cast_index = min(self.selected_cast_index, max(0, len(devices) - 1))
        self._render_cast_devices()
        if not devices and snapshot["state"] == "idle":
            # The in-card empty state already says nothing was found.
            self._set_speaker_status("")
        elif snapshot["message"]:
            message = snapshot["message"]
            if snapshot["state"] == "failed" and not message.startswith("Discovery"):
                message = f"Google Cast: {message}"
            self._set_speaker_status(message)

    def _set_speaker_status(self, value):
        """Google Cast status, shown under the Cast card's title."""
        had_status = bool(self.hero.itemcget(self.speaker_status_item, "text"))
        self.hero.itemconfigure(self.speaker_status_item, text=value)
        if had_status != bool(value):
            self._layout_speakers()

    def _set_output_status(self, value):
        """System output (AirPlay / Windows Sound) status, shown in its card."""
        self.hero.itemconfigure(self.speaker_airplay_help, text=value)

    def select_cast_device(self, index):
        if index >= len(self.cast_devices):
            return
        self.selected_cast_index = index
        self._render_cast_devices()

    def _render_cast_devices(self):
        devices = self.cast_devices
        for index, (row, item) in enumerate(zip(self.speaker_device_rows,
                                                self.speaker_device_items)):
            selected = index == self.selected_cast_index
            if index < len(devices):
                prefix = "●  " if selected else "○  "
                self.hero.itemconfigure(item, text=prefix + devices[index].name,
                                        fill="#9ff0b2" if selected else "#d7d4dc")
                self.hero.itemconfigure(
                    row, fill=SPEAKER_ROW_SELECTED if selected else SPEAKER_LIST_FILL)
            else:
                self.hero.itemconfigure(item, text="")
                self.hero.itemconfigure(row, fill=SPEAKER_LIST_FILL)
        if devices:
            title = hint = ""
        elif getattr(getattr(self, "cast_controller", None), "state", None) == CAST_DISCOVERING:
            title, hint = SEARCHING_TITLE, SEARCHING_HINT
        else:
            title, hint = EMPTY_TITLE, EMPTY_HINT
        self.hero.itemconfigure(self.speaker_empty_title, text=title)
        self.hero.itemconfigure(self.speaker_empty_hint, text=hint)
        self._layout_speakers()

    def open_airplay_settings(self):
        """Use the OS's trusted route chooser so credentials stay outside VYNL."""
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", "x-apple.systempreferences:com.apple.Sound-Settings.extension"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._set_output_status("Select AirPlay in Sound, then click Use Selected Output.")
            elif sys.platform == "win32":
                subprocess.Popen(["cmd.exe", "/c", "start", "ms-settings:sound"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._set_output_status("Select output in Windows Sound, then click Use Selected Output.")
            else:
                self._set_output_status("Select audio output in system settings, then click Use Selected Output.")
        except OSError as exc:
            self._set_output_status(f"Could not open Sound settings: {exc}")

    def apply_system_output(self):
        """Reopen PortAudio on the current OS default output after routing changes.

        Runs on the Tk thread as before (a local PortAudio reopen, no network).
        Unlike selecting ``system`` from the OLED, an active Cast session keeps
        playing and the Mac stays muted while it does.
        """
        try:
            name = self.reopen_output_stream()
            controller = getattr(self, "cast_controller", None)
            cast_active = controller is not None and controller.state in (CAST_CONNECTED,)
            self.local_output_muted = cast_active
            registry = getattr(self, "output_registry", None)
            if registry is not None:
                registry.mark_route(SYSTEM_ID, name)
            self._set_output_status(f"VYNL output: {name}")
        except Exception as exc:
            self._set_output_status(f"Could not switch output: {exc}")

    def discover_google_speakers(self):
        if not self.speaker_page_open:
            return
        if self.cast_controller.state in (CAST_DISCOVERING,):
            return
        if self.cast_controller.state not in (CAST_CONNECTED, CAST_CONNECTING):
            self._set_speaker_status("Looking for Google speakers…")
        self.cast_controller.discover()
        self._render_cast_devices()

    @staticmethod
    def _local_ip_for(host):
        from ..outputs.chromecast import _local_ip_for
        return _local_ip_for(host)

    def connect_google_speaker(self):
        if not self.cast_devices:
            self._set_speaker_status("No Google speaker selected.")
            return
        index = min(self.selected_cast_index, len(self.cast_devices) - 1)
        device = self.cast_devices[index]
        self._set_speaker_status(f"Connecting to {device.name}…")
        self.output_registry.select(device.output_id)

    def stop_google_speaker(self):
        if self.cast_controller.state not in (CAST_CONNECTED, CAST_CONNECTING):
            self._set_speaker_status("Google Cast is not active.")
            return
        self.cast_controller.stop()

    def select_output(self, output_id):
        """Entry point for OLED/device-API selections; returns a Future (see registry)."""
        return self.output_registry.select(output_id)

"""Settings overlay page."""
import time

from ..core.jitter_buffer import LATENCY_PROFILES
from ..settings import save_app_settings
from .drawing import rounded_rect_points


class SettingsPageMixin:
    def _build_settings_page(self):
        tag = ("settings-page",)
        hidden = {"state": "hidden", "tags": tag}
        self.settings_background = self.hero.create_image(
            0, 0, anchor="nw", **hidden)
        self.settings_heading = self.hero.create_text(
            0, 0, text="SETTINGS", anchor="nw", fill="#ffffff",
            font=("Helvetica", 20, "bold"), **hidden)
        self.settings_subtitle = self.hero.create_text(
            0, 0, text="Playback and recognition preferences", anchor="nw",
            fill="#aaa6af", font=("Helvetica", 11), **hidden)
        self.settings_rows = {}
        # Two columns of six on the default window: playback, then services.
        definitions = (
            ("gain", "OUTPUT GAIN", self.cycle_output_gain),
            ("latency", "LATENCY", self.cycle_latency_profile),
            ("s24", "24-BIT AUDIO", self.toggle_s24),
            ("audio_tag", "AUTHENTICATE AUDIO", self.toggle_audio_tag),
            ("auto", "AUTO IDENTIFY", self.toggle_auto_identify),
            ("scan", "RECOGNITION RATE", self.cycle_recognition_interval),
            ("spotify", "SPOTIFY SYNC", self.toggle_spotify_sync),
            ("censor", "CENSOR EXPLICIT WORDS", self.toggle_censor_mode),
            ("pair", "PAIR WITH VYNL", self.open_pairing),
            ("forget", "FORGET PAIRING", self.forget_pairing_clicked),
            ("token", "HOME ASSISTANT TOKEN", self.copy_home_assistant_token),
        )
        for index, (name, title, command) in enumerate(definitions):
            row_tag = f"settings-{name}"
            panel = self.hero.create_polygon(
                rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=20,
                fill="#25262b", outline="#3d3e45", width=1,
                state="hidden", tags=("settings-page", "settings-rows", row_tag))
            label = self.hero.create_text(
                0, 0, text=title, anchor="w", fill="#f7f5f8",
                font=("Helvetica", 11, "bold"), state="hidden",
                tags=("settings-page", "settings-rows", row_tag))
            value = self.hero.create_text(
                0, 0, text="", anchor="e", fill="#b9f5c7",
                font=("Helvetica", 10, "bold"), state="hidden",
                tags=("settings-page", "settings-rows", row_tag))
            self.hero.tag_bind(row_tag, "<Button-1>", lambda _event, fn=command: fn())
            self.hero.tag_bind(row_tag, "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
            self.hero.tag_bind(row_tag, "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
            self.settings_rows[name] = (panel, label, value)
        # Compact diagnostics readout (contract §7.2), same type as the footer metrics.
        self.settings_diagnostics = self.hero.create_text(
            0, 0, text="", anchor="nw", fill="#c2bdc7", font=("Menlo", 9),
            state="hidden", tags=("settings-page", "settings-rows"))
        self._build_pairing_panel()
        self._refresh_settings_labels()

    def _layout_settings(self, width, height):
        """Rows in two columns on wide windows, one compressed column when compact."""
        columns = 2 if width >= 760 else 1
        # Same content inset and heading rhythm as the Speakers page, so
        # switching pages does not shift the title or the card edges.
        left, right = 46, width - 46
        top = 46
        self.hero.coords(self.settings_background, 0, 0)
        self.hero.coords(self.settings_heading, left, top)
        self.hero.coords(self.settings_subtitle, left, top + 36)
        rows_top = top + 70
        diagnostics_top = height - 52
        rows_bottom = diagnostics_top - 14
        names = list(self.settings_rows)
        per_column = -(-len(names) // columns)
        pitch = min(66, max(26, (rows_bottom - rows_top) / per_column))
        row_height = max(22, pitch - min(14, pitch * .22))
        gap = 16
        column_width = (right - left - gap * (columns - 1)) / columns
        for index, name in enumerate(names):
            panel, label, value = self.settings_rows[name]
            column, row = divmod(index, per_column)
            x1 = left + column * (column_width + gap)
            x2 = x1 + column_width
            y1 = rows_top + row * pitch
            y2 = y1 + row_height
            self.hero.coords(panel, *rounded_rect_points(x1, y1, x2, y2, min(16, row_height / 2)))
            self.hero.coords(label, x1 + 20, (y1 + y2) / 2)
            self.hero.coords(value, x2 - 20, (y1 + y2) / 2)
        self.hero.coords(self.settings_diagnostics, left, diagnostics_top)
        self._layout_pairing_panel(left, rows_top, right, rows_bottom)

    def _render_diagnostics(self):
        if hasattr(self, "settings_diagnostics"):
            self.hero.itemconfigure(self.settings_diagnostics, text=self.diagnostics_text())

    def _refresh_settings_labels(self):
        if not hasattr(self, "settings_rows"):
            return
        gain_sign = "+" if self.output_gain_db > 0 else ""
        record = getattr(self, "pairing_record", None)
        profile = LATENCY_PROFILES.get(getattr(self, "latency_profile", "balanced"))
        armed = time.monotonic() < getattr(self, "forget_armed_until", 0.0)
        values = {
            "auto": "ON" if self.auto_identify else "OFF",
            "gain": f"{gain_sign}{self.output_gain_db:.0f} dB",
            "latency": (profile.label if profile else "Balanced").upper(),
            "s24": "ON" if getattr(self, "s24_enabled", False) else "OFF",
            "audio_tag": (("ON" if record else "ON • PAIR FIRST")
                          if getattr(self, "audio_tag_enabled", False) else "OFF"),
            "scan": f"EVERY {self.recognition_interval}s",
            "spotify": "ON" if self.spotify_sync else "OFF",
            "censor": "ON" if self.censor_mode else "OFF",
            "pair": (("PAIR AGAIN" if self._pairing_rejected() else
                      f"PAIRED • {record.fingerprint[:8]}") if record else "NOT PAIRED"),
            "forget": ("CLICK AGAIN TO FORGET" if armed else "FORGET") if record else "—",
            "token": "COPY" if record else "PAIR FIRST",
        }
        for name, value in values.items():
            if name not in self.settings_rows:
                continue
            fill = ("#f0bac0" if value in ("CLICK AGAIN TO FORGET", "PAIR AGAIN") else
                    "#aaa6af" if value in ("OFF", "NOT PAIRED", "—", "PAIR FIRST", "ON • PAIR FIRST")
                    else "#b9f5c7")
            self.hero.itemconfigure(self.settings_rows[name][2], text=value, fill=fill)

    def _pairing_rejected(self):
        snap = getattr(self, "link_snapshot", None) or {}
        return snap.get("fatal") in ("not_authorized", "device_unpaired")

    def _save_settings(self):
        self.settings.update(auto_identify=self.auto_identify,
                             output_gain_db=self.output_gain_db,
                             recognition_interval=self.recognition_interval,
                             spotify_sync=self.spotify_sync,
                             censor_mode=self.censor_mode,
                             latency_profile=getattr(self, "latency_profile", "balanced"),
                             s24_enabled=bool(getattr(self, "s24_enabled", False)),
                             audio_tag_enabled=bool(getattr(self, "audio_tag_enabled", False)))
        self.settings_dirty = True
        tasks = getattr(self, "tasks", None)
        if tasks is not None and tasks.submit_latest(
                "settings", save_app_settings, dict(self.settings),
                on_error=self._settings_save_failed):
            # Disk writes (possibly a slow or network home folder) run on a
            # coalescing worker lane; close() flushes the final state.
            return
        try:
            save_app_settings(self.settings)
        except OSError as exc:
            self._settings_save_failed(exc)

    def _settings_save_failed(self, exc):
        self.hero.itemconfigure(self.status, text=f"Could not save settings: {exc}")

    def cycle_recognition_interval(self):
        levels = (6, 8, 10)
        self.recognition_interval = levels[(levels.index(self.recognition_interval) + 1) % len(levels)]
        self._save_settings()
        self._refresh_settings_labels()

    def toggle_censor_mode(self):
        self.censor_mode = not self.censor_mode
        # The rendered-line cache includes censored text. Clear it so toggling
        # the preference updates every visible lyric immediately.
        self.lyric_line_cache.clear()
        self._save_settings()
        self._refresh_settings_labels()
        state = "on" if self.censor_mode else "off"
        self.hero.itemconfigure(self.status, text=f"Censor mode {state}")
        self.update_lyrics_page()

    def open_settings(self):
        if self.page_animating or self.settings_page_open:
            return
        previous = self._active_page_tag()
        self._set_active_page("settings-page")
        self.settings_page_open = True
        self._apply_speaker_theme()
        self._refresh_settings_labels()
        self._render_diagnostics()
        self._slide_overlay("settings-page", opening=True,
                            hide_tags=(previous,) if previous else (),
                            done=self._render_pairing_panel)

    def close_settings(self):
        if self.page_animating or not self.settings_page_open:
            return
        if self.pairing_step is not None:
            self.cancel_pairing()
        self._set_active_page()
        self.hero.itemconfigure("pairing-panel", state="hidden")
        self._slide_overlay("settings-page", opening=False)

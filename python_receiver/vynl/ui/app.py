"""VynlGui: the Now Playing window, composed from feature mixins."""
import collections
import io
import math
import os
import queue
import sys
import threading
import time

from ..assets import bundled_asset
from ..core.audio_engine import AudioEngineMixin
from ..core.connection_state import ConnectionState
from ..core.jitter_buffer import JitterBuffer
from ..core.receiver import NetworkLoopMixin
from ..core.protocol import CHANNELS, RATE
from ..integrations.spotify import SpotifyConnect
from ..outputs.chromecast import LivePcmStream
from ..recognition.enrichment import TRACK_CACHE, album_palette, enrich_track, load_artwork
from ..recognition.lyrics import lookup_lyrics
from ..recognition.metadata import lookup_track_duration, track_identity
from ..recognition.shazam import (MIN_NEW_RECOGNITION_BLOCKS, RECOGNITION_BLOCKS,
                                  RECOGNITION_SECONDS, recognize_pcm)
from ..recognition.tracking import (CORRECT, HOLD_JUMP, HOLD_SWITCH, NEW_TRACK, REPOSITION,
                                    RESTART, RecognitionScheduler, TrackArbiter,
                                    now_playing_publish_due, offsets_strongly_agree)
from ..settings import load_app_settings, next_gain_db
from .background import BackgroundTasks
from .device_link import DeviceLinkMixin
from .drawing import rounded_rect_points
from .icons import (MENU_ICONS, NAV_ICON_SIZE, TRANSPORT_ICON_SIZE, TRANSPORT_ICONS,
                    create_canvas_icon, place_canvas_icon, render_icon, use_vector_icons)
from .lyrics_page import LyricsPageMixin
from .navigation import NAV_LOGO_FRAME_COUNT, NavigationMixin
from .pairing_panel import PairingPanelMixin
from .settings_page import SettingsPageMixin
from .speakers_page import SpeakersPageMixin
from .window import WindowChromeMixin, set_windows_app_user_model_id


class VynlGui(NavigationMixin, SettingsPageMixin, PairingPanelMixin, WindowChromeMixin,
              LyricsPageMixin, SpeakersPageMixin, DeviceLinkMixin, AudioEngineMixin,
              NetworkLoopMixin):
    def __init__(self, root, device=None, broadcast="255.255.255.255", port=5004,
                 launch_demo=False):
        import tkinter as tk

        self.tk = tk
        self.root = root
        self.device = device
        self.broadcast = broadcast
        self.port = port
        self.stop = threading.Event()
        self.identify = threading.Event()
        self.settings = load_app_settings()
        self.latency_profile = self.settings["latency_profile"]
        self.s24_enabled = self.settings["s24_enabled"]
        self.audio_tag_enabled = self.settings["audio_tag_enabled"]
        self.jitter = JitterBuffer(profile=self.latency_profile)
        self.samples = collections.deque(maxlen=RECOGNITION_BLOCKS)
        self.samples_lock = threading.Lock()
        self.sample_blocks = 0
        self.last_recognition_block = 0
        self.messages = queue.Queue()
        self.peer_ip = None
        self.conn_state = ConnectionState.DISCONNECTED
        self._init_recognition_state()
        self.photo = None
        self.backdrop_photo = None
        self.surface_photo = None
        self.hero_backdrop = None
        self.hero_resize_pending = False
        self.ui_streaming = False
        self.spotify = SpotifyConnect()
        self.spotify_sync = False
        self.spotify_syncing = False
        self.lyrics_page_open = False
        self.lyrics_palette = ("#00bfff", "#9400d3", "#0000ff")
        self.lyrics_gradient_key = None
        self.lyrics_gradient_source = None
        self.lyrics_gradient_photo = None
        self.lyrics_cover_photo = None
        self.speaker_background_photo = None
        self.speaker_background_key = None
        self.last_gradient_frame = 0.0
        self.page_animating = False
        self.lyric_font_cache = {}
        self.active_words_visible = False
        self.speaker_page_open = False
        self._set_active_page()
        self.nav_menu_open = False
        self.nav_hide_job = None
        self.nav_animation_job = None
        self.nav_spin_job = None
        self.nav_spin_index = 0
        self.nav_menu_progress = 0.0
        self.lyric_hover_item = None
        self.launch_demo = launch_demo
        self.closing = False
        self.selected_cast_index = 0
        self.capture_has_audio = False
        self.last_audio_signal = 0.0
        self.last_audio_rms = 0
        self.auto_identify = self.settings["auto_identify"]
        self.recognition_interval = self.settings["recognition_interval"]
        self.spotify_sync = self.settings["spotify_sync"] and self.spotify.configured
        self.censor_mode = self.settings["censor_mode"]
        self.set_output_gain_db(self.settings["output_gain_db"])
        self.limiter_gain = self.output_gain
        self.pcm_stream = LivePcmStream(self.stop)
        self.cast_devices = []
        self.local_output_muted = False
        self.progress_left, self.progress_right = 232, 560
        self.progress_top, self.progress_bottom = 177, 184
        self.colors = {
            "app": "#121212", "panel": "#181818", "panel_hover": "#282828",
            "muted": "#b3b3b3", "text": "#ffffff", "green": "#1ed760",
            "green_active": "#1fdf64", "outline": "#303030",
        }
        self.build()

    def _init_recognition_state(self):
        """Track, clock, lyrics, and background-work state (no Tk access).

        ``track_generation`` increments on every accepted track change; each
        background job carries the generation it was started for and its
        result is dropped if the generation moved on (stale-result rejection).
        """
        if not isinstance(getattr(self, "messages", None), queue.Queue):
            self.messages = queue.Queue()
        self.tasks = BackgroundTasks()
        self.track_arbiter = TrackArbiter()
        self.track_generation = 0
        self.last_match = None
        self.last_match_key = None
        self.match_started_at = None
        self.last_displayed_elapsed = 0.0
        self.track_duration = None
        self.lyrics_data = None
        self.lyrics_following = True
        self.lyrics_manual_center = None
        self.lyrics_scroll_position = None
        self.lyrics_manual_reason = None
        self.lyric_line_cache = {}
        self.lyrics_track_cache = None
        self.recognition_misses = 0
        self.demo_mode = False
        self.censor_intervals = ()
        self.censor_plan_mode = None
        self.artwork_source = None
        self.artwork_url = None
        self.artwork_requested_url = None
        self.enrichment_pending = False
        self.last_enrichment_request = 0.0
        self.audio_paused_at = None
        self.jitter_delay_seconds = .30
        self.now_playing_last = None
        self.spotify_last_track = None
        self.settings_dirty = False

    def _is_current_track(self, token):
        """Stale-result predicate for background jobs (any thread)."""
        return token == self.track_generation

    def build(self):
        """Build a responsive, album-backed Now Playing surface."""
        tk = self.tk
        root = self.root

        root.title("VYNL Now Playing")
        root.geometry("920x540")
        root.minsize(560, 520)
        root.configure(bg="systemTransparent" if sys.platform == "darwin"
                       else self.colors["app"])
        if sys.platform in ("darwin", "win32"):
            # Own the frame so the album-backed canvas reaches every edge;
            # the canvas supplies close/minimize/zoom and dragging.
            root.overrideredirect(True)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Key-l>", lambda _event: self.toggle_lyrics_page())
        root.bind("<Key-m>", lambda _event: self._toggle_nav_menu())
        root.bind("<Key-g>", lambda _event: self.cycle_output_gain())
        root.bind("<Key-s>", lambda _event: self.open_speakers())
        root.bind("<Escape>", self._close_overlay)
        root.bind("<Return>", self._return_key)
        root.bind("<KP_Enter>", self._return_key)
        # Pairing code entry: digits and Backspace (letters keep their shortcuts).
        root.bind("<Key>", self._pairing_key, add="+")
        root.bind("<Key-r>", self._speaker_refresh_key)
        root.bind("<Key-x>", self._speaker_stop_key)
        # bind_all keeps Follow reliable after wheel/canvas interaction changes
        # keyboard focus inside the borderless window.
        root.bind_all("<KeyPress-f>", self._follow_lyric_key, add="+")
        root.bind_all("<KeyPress-F>", self._follow_lyric_key, add="+")
        root.bind("<KeyPress-f>", self._follow_lyric_key, add="+")
        root.bind("<KeyPress-F>", self._follow_lyric_key, add="+")
        root.bind("<Up>", lambda _event: self._scroll_lyrics_steps(-1))
        root.bind("<Down>", lambda _event: self._scroll_lyrics_steps(1))
        root.bind("<Prior>", lambda _event: self._scroll_lyrics_steps(-3))
        root.bind("<Next>", lambda _event: self._scroll_lyrics_steps(3))
        root.bind("<MouseWheel>", self._scroll_lyrics, add="+")
        root.bind("<Button-4>", lambda _event: self._scroll_lyrics_steps(-1), add="+")
        root.bind("<Button-5>", lambda _event: self._scroll_lyrics_steps(1), add="+")

        self.hero = tk.Canvas(
            root, bg="systemTransparent" if sys.platform == "darwin" else self.colors["app"],
            highlightthickness=0, borderwidth=0, cursor="arrow", takefocus=1)
        self.hero.pack(fill="both", expand=True)
        self.hero.bind("<KeyPress-f>", self._follow_lyric_key, add="+")
        self.hero.bind("<KeyPress-F>", self._follow_lyric_key, add="+")
        self._load_ui_assets()
        if sys.platform == "darwin":
            self.root.after(0, self._configure_macos_glass)
        elif sys.platform == "win32":
            self.root.after(0, self._configure_windows_window)
        self.window_zoom_geometry = None
        self.window_gesture = None
        self.hero_backdrop_item = self.hero.create_image(0, 0, anchor="nw")
        self.brand = self.hero.create_text(32, 32, text="VYNL", anchor="nw", fill="#ffffff",
                                           font=("Helvetica", 24, "bold"), state="hidden")
        self.connection_badge = self.hero.create_rectangle(0, 0, 0, 0, fill="#24342b", outline="#5b7564")
        self.connection = self.hero.create_text(0, 0, text="● SEARCHING", fill="#9ee6af",
                                                font=("Helvetica", 9, "bold"), state="hidden")
        self.hero.itemconfigure(self.connection_badge, state="hidden")

        self.cover_shadow = self.hero.create_rectangle(0, 0, 0, 0, fill="#07070a", outline="")
        self.cover_placeholder = self.hero.create_rectangle(0, 0, 0, 0, fill="#29282d", outline="#6d6b72")
        self.cover_placeholder_icon = self.hero.create_text(0, 0, text="♪", fill="#d7d5dc",
                                                            font=("Helvetica", 72, "bold"))
        self.hero_cover_window = self.hero.create_image(0, 0, anchor="nw")
        self.now_playing_label = self.hero.create_text(0, 0, text="NOW PLAYING", anchor="w", fill="#d5d1da",
                                                        font=("Helvetica", 10, "bold"))
        self.title = self.hero.create_text(0, 0, text="Waiting for music", anchor="w",
                                           fill="#ffffff", font=("Helvetica", 28, "bold"))
        self.artist = self.hero.create_text(0, 0, text="Start the stream from VYNL", anchor="w",
                                            fill="#d7d2dc", font=("Helvetica", 14))
        self.progress_track = self.hero.create_rectangle(0, 0, 0, 0, fill="#9d98a3", outline="")
        self.progress_fill = self.hero.create_rectangle(0, 0, 0, 0, fill="#ffffff", outline="")
        self.elapsed_text = self.hero.create_text(0, 0, text="0:00", anchor="w",
                                                  fill="#eeebf2", font=("Menlo", 9))
        self.progress_text = self.hero.create_text(0, 0, text="--:--", anchor="e",
                                                    fill="#eeebf2", font=("Menlo", 9))

        self.control_items = {}
        self.transport_panel = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=24,
            fill="#dedce2", outline="#ffffff", width=1)
        self._create_control("transport", "play", "PLAY", self.toggle_stream)
        self._create_control("identify", "identify", "IDENTIFY", lambda: self.command("identify"))
        self._create_control("lyrics", "lyrics", "LYRICS", self.toggle_lyrics_page)
        self._create_control("speakers", "speakers", "SPEAKERS", self.open_speakers)
        self.auto_button = self.hero.create_text(
            0, 0, text=f"AUTO IDENTIFY  •  {'ON' if self.auto_identify else 'OFF'}", anchor="e",
            fill="#b9f5c7" if self.auto_identify else "#b8b2bd",
            font=("Helvetica", 9, "bold"), tags=("auto-control",), state="hidden")
        self.hero.tag_bind("auto-control", "<Button-1>", lambda _event: self.toggle_auto_identify())
        self.hero.tag_bind("auto-control", "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind("auto-control", "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        gain_sign = "+" if self.output_gain_db > 0 else ""
        self.gain_button = self.hero.create_text(0, 0, text=f"OUTPUT  {gain_sign}{self.output_gain_db:.0f} dB", anchor="e",
                                                 fill="#eeeaf1", font=("Helvetica", 9, "bold"),
                                                 tags=("gain-control",), state="hidden")
        self.hero.tag_bind("gain-control", "<Button-1>", lambda _event: self.cycle_output_gain())
        self.hero.tag_bind("gain-control", "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind("gain-control", "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        self.spotify_button = self.hero.create_text(
            0, 0, text=f"SPOTIFY SYNC  •  {'ON' if self.spotify_sync else 'OFF'}", anchor="e",
            fill="#b9f5c7" if self.spotify_sync else "#b8b2bd",
            font=("Helvetica", 9, "bold"), tags=("spotify-control",), state="hidden")
        self.hero.tag_bind("spotify-control", "<Button-1>", lambda _event: self.toggle_spotify_sync())
        self.hero.tag_bind("spotify-control", "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind("spotify-control", "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        self.lyrics = self.hero.create_text(0, 0, text="", fill="#f1edf4", justify="center",
                                            font=("Helvetica", 12), state="hidden")
        self.status = self.hero.create_text(0, 0, text="Listening for VYNL…", anchor="w",
                                            fill="#ffffff", font=("Helvetica", 10, "bold"))
        self.metrics = self.hero.create_text(0, 0, text="Receiver ready", anchor="w",
                                             fill="#c2bdc7", font=("Menlo", 9))
        main_page_items = [
            self.cover_shadow, self.cover_placeholder, self.cover_placeholder_icon,
            self.hero_cover_window, self.now_playing_label, self.title, self.artist,
            self.progress_track, self.progress_fill, self.elapsed_text,
            self.progress_text, self.lyrics, self.status, self.metrics,
            self.transport_panel,
        ]
        main_page_items.extend(self.control_items["transport"])
        for item in main_page_items:
            self.hero.addtag_withtag("main-page", item)
        self.lyrics_overlay = self.hero.create_rectangle(0, 0, 0, 0, fill="#121318",
                                                         outline="", width=0,
                                                         state="hidden", tags=("lyrics-page",))
        self.lyrics_gradient_item = self.hero.create_image(
            0, 0, anchor="nw", state="hidden", tags=("lyrics-page",))
        self.lyrics_outline = self.hero.create_rectangle(
            0, 0, 0, 0, fill="", outline="", width=0,
            state="hidden", tags=("lyrics-page",))
        self.lyrics_cover_item = self.hero.create_image(
            0, 0, anchor="nw", image=self.lyrics_placeholder_photo,
            state="hidden", tags=("lyrics-page",))
        self.lyrics_heading = self.hero.create_text(0, 0, text="LYRICS", anchor="nw",
                                                    fill="#ffffff", font=("Helvetica", 13, "bold"),
                                                    state="hidden", tags=("lyrics-page",))
        self.lyrics_track = self.hero.create_text(0, 0, text="", anchor="nw", fill="#aaa5af",
                                                  font=("Helvetica", 11), state="hidden",
                                                  tags=("lyrics-page", "lyrics-track"))
        self.lyrics_follow_button_bg = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=20,
            fill="#292b32", outline="#4b4d56", width=1,
            state="hidden", tags=("lyrics-page", "lyrics-follow"))
        self.lyrics_follow_button = self.hero.create_text(
            0, 0, text="FOLLOW LIVE   F", anchor="center", fill="#f4f3f6",
            font=("Helvetica", 9, "bold"), state="hidden",
            tags=("lyrics-page", "lyrics-follow"))
        self.hero.tag_bind("lyrics-follow", "<Button-1>",
                           lambda _event: self.follow_current_lyric())
        self.hero.tag_bind("lyrics-follow", "<Enter>",
                           lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind("lyrics-follow", "<Leave>",
                           lambda _event: self.hero.configure(cursor="arrow"))
        self.hero.tag_bind("lyrics-track", "<Button-1>", self._follow_from_status)
        self.hero.tag_bind("lyrics-track", "<Enter>", self._lyrics_status_hover)
        self.hero.tag_bind("lyrics-track", "<Leave>", self._lyrics_status_leave)
        self.lyric_line_items = [self.hero.create_text(
            0, 0, text="", anchor="w", fill="#8e8994", font=("Helvetica", 16),
            state="hidden", tags=("lyrics-page",)) for _ in range(7)]
        for index, item in enumerate(self.lyric_line_items):
            tag = f"lyric-line-{index}"
            self.hero.addtag_withtag(tag, item)
            self.hero.tag_bind(tag, "<Enter>",
                               lambda _event, target=item: self._hover_lyric(target))
            self.hero.tag_bind(tag, "<Leave>",
                               lambda _event, target=item: self._leave_lyric(target))
        self.lyric_word_items = [self.hero.create_text(
            0, 0, text="", anchor="w", fill="#ffffff", font=("Helvetica", 24, "bold"),
            state="hidden", tags=("lyrics-page",)) for _ in range(28)]
        self._build_speaker_page()
        self._build_settings_page()
        self._init_device_link()
        self._build_nav_menu()
        self._build_window_controls()
        self.hero.bind("<Configure>", self._on_hero_resize)
        self.hero.bind("<ButtonPress-1>", self._start_window_gesture, add="+")
        self.hero.bind("<B1-Motion>", self._continue_window_gesture, add="+")
        self.hero.bind("<ButtonRelease-1>", self._end_window_gesture, add="+")
        self.hero.bind("<Motion>", self._track_nav_pointer, add="+")

        self.stream = self._new_output_stream()
        self.stream.start()
        engine = self.create_receiver_engine()
        self.pairing_record = engine.pairing
        self._refresh_settings_labels()
        engine.start()
        self.recognition_thread = threading.Thread(target=self.recognition_loop, name="vynl-recognition", daemon=True)
        self.recognition_thread.start()
        self.root.after(100, self.poll)
        self.root.after(33, self.animate_ui)
        if self.launch_demo:
            self.root.after(650, self.start_lyrics_demo)

    def _load_ui_assets(self):
        """Load the original, optically aligned VYNL control artwork."""
        from PIL import Image, ImageDraw, ImageOps, ImageTk

        # One original icon family (vynl/ui/icons.py). Raster copies are
        # supersampled for Windows/Linux; macOS draws the same geometry as
        # vector canvas items so it stays sharp at the Retina backing scale.
        self.vector_icons = use_vector_icons()
        self.ui_icon_photos = {}
        self.ui_control_icon_photos = {}
        for name in MENU_ICONS:
            self.ui_icon_photos[name] = ImageTk.PhotoImage(
                render_icon(name, NAV_ICON_SIZE, (236, 234, 240, 255)))
            self.ui_control_icon_photos[name] = ImageTk.PhotoImage(
                render_icon(name, TRANSPORT_ICON_SIZE, (24, 25, 29, 255)))
        for name in TRANSPORT_ICONS:
            self.ui_control_icon_photos[name] = ImageTk.PhotoImage(
                render_icon(name, TRANSPORT_ICON_SIZE, (24, 25, 29, 255)))

        # Keep the lyrics header visually anchored before recognition. Real
        # album artwork replaces this VYNL tile as soon as it is available.
        placeholder = Image.open(bundled_asset("vynl-app-icon.png")).convert("RGBA")
        placeholder = ImageOps.fit(placeholder, (58, 58),
                                   method=Image.Resampling.LANCZOS)
        self.lyrics_placeholder_photo = ImageTk.PhotoImage(placeholder)

        def record_frame(progress, hovered):
            """Render the compact brand mark at 8x, then antialias it once."""
            size, scale = 40, 8
            image = Image.new("RGBA", (size * scale, size * scale))
            draw = ImageDraw.Draw(image)

            def box(cx, cy, radius):
                return tuple(round(value * scale) for value in
                             (cx - radius, cy - radius, cx + radius, cy + radius))

            center = 20.0
            if hovered:
                draw.ellipse(box(center, center, 19), outline=(255, 255, 255, 235),
                             width=scale)
            draw.ellipse(box(center, center, 15), fill=(18, 19, 24, 255),
                         outline=(246, 246, 248, 255), width=2 * scale)
            draw.ellipse(box(center, center, 11), outline=(108, 110, 118, 255),
                         width=scale)
            draw.ellipse(box(center, center, 8), outline=(69, 71, 78, 255),
                         width=scale)
            draw.ellipse(box(center, center, 5), fill=(245, 245, 247, 255))
            draw.ellipse(box(center, center, 1.5), fill=(23, 24, 29, 255))

            angle = progress * math.tau - math.pi / 2
            marker_x = center + math.cos(angle) * 10
            marker_y = center + math.sin(angle) * 10
            draw.ellipse(box(marker_x, marker_y, 1.5), fill=(245, 245, 247, 255))

            dip = math.sin(progress * math.pi) * 2.5
            arm = ((center + 12, center - 12),
                   (center + 10 - dip, center - 2),
                   (center + 7 - dip, center + 9))
            arm = [tuple(round(value * scale) for value in point) for point in arm]
            draw.line(arm, fill=(245, 245, 247, 255), width=2 * scale,
                      joint="curve")
            radius = scale
            for x, y in (arm[0], arm[-1]):
                draw.ellipse((x - radius, y - radius, x + radius, y + radius),
                             fill=(245, 245, 247, 255))
            return image.resize((size, size), Image.Resampling.LANCZOS)

        self.nav_logo_photos = []
        self.nav_logo_hover_photos = []
        for index in range(NAV_LOGO_FRAME_COUNT):
            progress = index / NAV_LOGO_FRAME_COUNT
            self.nav_logo_photos.append(ImageTk.PhotoImage(
                record_frame(progress, False)))
            self.nav_logo_hover_photos.append(ImageTk.PhotoImage(
                record_frame(progress, True)))

        self._apply_window_icon()

    def _apply_window_icon(self):
        """Title bar / taskbar / Dock icon from the same master as VYNL.icns."""
        from PIL import Image, ImageTk
        if sys.platform == "win32":
            set_windows_app_user_model_id()
            ico_file = bundled_asset("VYNL.ico")
            if os.path.exists(ico_file):
                try:
                    self.root.iconbitmap(default=ico_file)
                except Exception:
                    pass
        try:
            master = Image.open(bundled_asset("vynl-app-icon.png")).convert("RGBA")
            # Tk picks the closest size per use (title bar, Alt-Tab, Dock).
            sizes = (256, 64, 48, 32, 16) if sys.platform == "win32" else (512,)
            self.app_icon_photos = [
                ImageTk.PhotoImage(master.resize((size, size), Image.Resampling.LANCZOS))
                for size in sizes]
            self.root.iconphoto(True, *self.app_icon_photos)
        except Exception:
            pass

    def _active_page_tag(self):
        if self.lyrics_page_open:
            return "lyrics-page"
        if self.speaker_page_open:
            return "speaker-page"
        if self.settings_page_open:
            return "settings-page"
        return None

    def _set_active_page(self, tag=None):
        self.lyrics_page_open = tag == "lyrics-page"
        self.speaker_page_open = tag == "speaker-page"
        self.settings_page_open = tag == "settings-page"
        native_gradient = getattr(self, "macos_gradient_view", None)
        if native_gradient is not None and not self.lyrics_page_open:
            native_gradient.setHidden_(True)
        native_cover = getattr(self, "macos_lyrics_cover_view", None)
        if native_cover is not None:
            native_cover.setHidden_(not self.lyrics_page_open)

    def _set_main_page_visible(self, visible):
        state = "normal" if visible else "hidden"
        self.hero.itemconfigure("main-page", state=state)
        self._show_transport_glyph(state)
        if visible and self.artwork_source is not None:
            self.hero.itemconfigure(self.cover_placeholder, state="hidden")
            self.hero.itemconfigure(self.cover_placeholder_icon, state="hidden")

    def close_all_pages(self):
        if self.page_animating:
            return
        current = self._active_page_tag()
        if current:
            self._set_active_page()
            self._slide_overlay(current, opening=False)

    def _create_control(self, name, icon_name, caption, command):
        tag = f"control-{name}"
        circle = self.hero.create_oval(0, 0, 0, 0, fill="#f5f4f7", outline="",
                                       width=0, tags=(tag,))
        icon = self.hero.create_image(
            0, 0, image=self.ui_control_icon_photos[icon_name], tags=(tag,))
        label = self.hero.create_text(0, 0, text=caption, fill="#ddd8e2",
                                      font=("Helvetica", 8, "bold"), tags=(tag,),
                                      state="hidden")
        self.control_items[name] = (circle, icon, label)
        if name == "transport" and self.vector_icons:
            # Quartz-antialiased vector glyphs (sharp on Retina); the raster
            # image item stays as the hidden, test-visible fallback.
            self.transport_vector_glyphs = {
                glyph: create_canvas_icon(self.hero, glyph, TRANSPORT_ICON_SIZE,
                                          "#18191d", tags=(tag,))
                for glyph in TRANSPORT_ICONS}
        self.hero.tag_bind(tag, "<Button-1>", lambda _event: command())
        self.hero.tag_bind(tag, "<Enter>", lambda _event, n=name: self._control_hover(n, True))
        self.hero.tag_bind(tag, "<Leave>", lambda _event, n=name: self._control_hover(n, False))

    def _layout_transport(self, x, y, state):
        """Place the play/pause circle and its optically centred glyph."""
        circle, icon, label = self.control_items["transport"]
        self.hero.coords(circle, x - 22, y - 22, x + 22, y + 22)
        self.hero.coords(icon, x, y)
        self.hero.itemconfigure(circle, state=state)
        self.hero.itemconfigure(label, state="hidden")
        for glyph, items in (getattr(self, "transport_vector_glyphs", None) or {}).items():
            place_canvas_icon(self.hero, items, glyph, x, y, TRANSPORT_ICON_SIZE)
        self._show_transport_glyph(state)

    def _show_transport_glyph(self, state=None):
        """Show exactly one transport glyph (vector on macOS, raster elsewhere)."""
        circle, icon, _label = self.control_items["transport"]
        if state is None:
            state = self.hero.itemcget(circle, "state") or "normal"
        glyphs = getattr(self, "transport_vector_glyphs", None)
        self.hero.itemconfigure(icon, state="hidden" if glyphs else state)
        if glyphs:
            active = "pause" if self.ui_streaming else "play"
            for glyph, items in glyphs.items():
                for item in items:
                    self.hero.itemconfigure(
                        item, state=state if glyph == active else "hidden")

    def _control_hover(self, name, hovering):
        circle, _, _ = self.control_items[name]
        if hovering:
            fill = "#ffffff"
        elif name == "transport" and self.ui_streaming:
            fill = "#bfe8ca"
        else:
            fill = "#f5f4f7"
        self.hero.itemconfigure(circle, fill=fill)
        self.hero.configure(cursor="hand2" if hovering else "arrow")

    def _on_hero_resize(self, event):
        size = (event.width, event.height)
        if getattr(self, "last_layout_size", None) == size:
            return
        self.last_layout_size = size
        if not self.hero_resize_pending:
            self.hero_resize_pending = True
            self.root.after_idle(self._layout_hero)

    def _layout_hero(self):
        """Scale the full player without changing its visual hierarchy."""
        self.hero_resize_pending = False
        width = self.hero.winfo_width()
        height = self.hero.winfo_height()
        if width < 100 or height < 100:
            return
        # A native child window supplies the artwork/vibrancy behind Tk. Child
        # windows follow their parent when moved, but not on every resize, so
        # keep both frames identical here.
        native_window = getattr(self, "macos_window", None)
        background_window = getattr(self, "macos_background_window", None)
        if native_window is not None and background_window is not None:
            try:
                background_window.setFrame_display_(native_window.frame(), True)
            except Exception:
                pass
        # The rounded glass player is the window surface. Keeping it flush to
        # the canvas removes the second rectangular frame around the app.
        margin = 0

        compact = width < 720
        card_top = margin
        card_bottom = height - margin
        if compact:
            cover = min(184, max(132, int((height - 260) * .42)))
            cover_x = (width - cover) // 2
            cover_y = card_top + 30
            text_x = margin + 24
            text_y = cover_y + cover + 34
            right = width - margin - 24
            text_width = right - text_x
            controls_y = min(card_bottom - 68, text_y + 150)
        else:
            cover = min(270, max(200, int((card_bottom - card_top) * .72)))
            cover_x = margin + 34
            cover_y = card_top + (card_bottom - card_top - cover) // 2
            text_x = cover_x + cover + 48
            right = width - margin - 42
            text_width = max(220, right - text_x)
            text_y = cover_y + 28
            controls_y = min(card_bottom - 57, text_y + 205)

        self.hero.coords(self.cover_shadow, cover_x + 7, cover_y + 9,
                         cover_x + cover + 7, cover_y + cover + 9)
        self.hero.coords(self.cover_placeholder, cover_x, cover_y, cover_x + cover, cover_y + cover)
        self.hero.coords(self.cover_placeholder_icon, cover_x + cover / 2, cover_y + cover / 2)
        self.hero.coords(self.hero_cover_window, cover_x, cover_y)
        self.hero.coords(self.now_playing_label, text_x, text_y)
        self.hero.coords(self.title, text_x, text_y + 42)
        self.hero.coords(self.artist, text_x, text_y + 84)
        title_size = max(20, min(34, int(width / 28)))
        self.hero.itemconfigure(self.title, width=text_width,
                                font=("Helvetica", title_size, "bold"))
        self.hero.itemconfigure(self.artist, width=text_width,
                                font=("Helvetica", max(12, title_size // 2)))
        self.progress_left, self.progress_right = text_x, right
        self.progress_top, self.progress_bottom = text_y + 126, text_y + 128
        self.hero.coords(self.progress_track, self.progress_left, self.progress_top,
                         self.progress_right, self.progress_bottom)
        self.hero.coords(self.elapsed_text, self.progress_left, self.progress_bottom + 21)
        self.hero.coords(self.progress_text, self.progress_right, self.progress_bottom + 21)

        control_x = (text_x + right) / 2
        main_controls_state = ("normal" if self._active_page_tag() is None
                               else "hidden")
        # The two circular controls are the surface. A second enclosing capsule
        # made them look boxed-in and did not match the rest of the interface.
        self.hero.itemconfigure(self.transport_panel, state="hidden")
        self._layout_transport(control_x, controls_y, main_controls_state)
        for name in ("identify", "lyrics", "speakers"):
            for item in self.control_items[name]:
                self.hero.itemconfigure(item, state="hidden")
        for item in (self.auto_button, self.gain_button, self.spotify_button):
            self.hero.itemconfigure(item, state="hidden")

        footer_y = card_bottom - 24
        self.hero.coords(self.status, margin + 24, footer_y)
        self.hero.coords(self.metrics, width - margin - 24, footer_y)
        self.hero.itemconfigure(self.metrics, anchor="e")
        if compact:
            self.hero.coords(self.lyrics, width / 2, card_bottom - 64)
            lyrics_width = width - margin * 2 - 48
        else:
            self.hero.coords(self.lyrics, (text_x + right) / 2,
                             min(card_bottom - 62, controls_y + 78))
            lyrics_width = text_width
        self.hero.itemconfigure(self.lyrics, width=max(260, lyrics_width))
        self.card_bounds = (margin, card_top, width - margin, card_bottom)
        overlay_margin = 18
        # Page backgrounds run edge-to-edge and are clipped by the native
        # rounded window. Content retains its inset without an inner border.
        self.hero.coords(self.lyrics_overlay, 0, 0, width, height)
        self.hero.coords(self.lyrics_gradient_item, 0, 0)
        self.hero.coords(self.lyrics_outline, 0, 0, 0, 0)
        self.hero.coords(self.lyrics_cover_item, overlay_margin + 28, card_top + 56)
        native_cover = getattr(self, "macos_lyrics_cover_view", None)
        if native_cover is not None:
            native_cover.setFrame_(((overlay_margin + 28,
                                     height - (card_top + 56) - 58), (58, 58)))
        self.hero.coords(self.lyrics_heading, overlay_margin + 102, card_top + 63)
        self.hero.coords(self.lyrics_track, overlay_margin + 102, card_top + 91)
        follow_right = width - overlay_margin - 28
        self.hero.itemconfigure(
            self.lyrics_track,
            width=max(220, follow_right - (overlay_margin + 102)))
        self.hero.coords(self.lyrics_follow_button_bg, *rounded_rect_points(
            follow_right - 128, card_top + 56, follow_right, card_top + 88, 16))
        self.hero.coords(self.lyrics_follow_button, follow_right - 64, card_top + 72)
        lyric_x = overlay_margin + 28
        lyric_start_y = card_top + 154
        lyric_gap = max(40, min(54, (card_bottom - lyric_start_y - 40) // 6))
        self.lyric_x = lyric_x
        self.lyrics_text_width = width - overlay_margin * 2 - 56
        self.lyric_center_y = (lyric_start_y + card_bottom - 28) / 2
        self.lyric_gap = lyric_gap
        self.lyrics_bounds = (0, 0, width, height)
        for index, item in enumerate(self.lyric_line_items):
            self.hero.coords(item, lyric_x, self.lyric_center_y + (index - 3) * lyric_gap)
            self.hero.itemconfigure(item, width=self.lyrics_text_width)
        panel_left, panel_right = overlay_margin, width - overlay_margin
        panel_top, panel_bottom = card_top + 18, card_bottom - 18
        content_left, content_right = panel_left + 28, panel_right - 28
        self.hero.coords(self.speaker_background_item, 0, 0)
        self.hero.coords(self.speaker_overlay, 0, 0, width, height)
        self._layout_speakers(content_left, content_right, panel_top + 28)
        self._layout_settings(width, height)
        self._render_artwork(width, height, cover)
        if self.speaker_page_open:
            self._apply_speaker_theme()
        self.update_progress()
        self._layout_nav()
        self.hero.tag_raise("nav-logo")
        self.hero.tag_raise("window-control")

    def _render_artwork(self, width, height, cover):
        from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps, ImageTk
        if self.artwork_source is None:
            # The native NSVisualEffectView supplies real desktop blur here.
            self.hero.itemconfigure(self.hero_backdrop_item, image="")
            self.backdrop_photo = None
            native_backdrop = getattr(self, "macos_background_view", None)
            if native_backdrop is not None:
                native_backdrop.setHidden_(True)
        else:
            base = ImageOps.fit(self.artwork_source, (width, height)).filter(ImageFilter.GaussianBlur(24))
            base = ImageEnhance.Color(base).enhance(1.12)
            base = ImageEnhance.Brightness(base).enhance(.68).convert("RGBA")
        if self.artwork_source is None:
            return
        shade = Image.new("RGBA", (width, height), (7, 7, 10, 46))
        base = Image.alpha_composite(base, shade)
        glass = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(glass)
        for bounds in (self.card_bounds,):
            glass_alpha = 102 if self.artwork_source is None else 72
            draw.rounded_rectangle(bounds, radius=28, fill=(28, 28, 32, glass_alpha),
                                   outline=(255, 255, 255, 58), width=1)
            inset = (bounds[0] + 1, bounds[1] + 1, bounds[2] - 1, bounds[3] - 1)
            draw.rounded_rectangle(inset, radius=25, outline=(255, 255, 255, 22), width=1)
        base = Image.alpha_composite(base, glass)
        native_backdrop = getattr(self, "macos_background_view", None)
        native_rendered = False
        if native_backdrop is not None:
            try:
                import AppKit
                from Foundation import NSData
                encoded = io.BytesIO()
                base.convert("RGB").save(encoded, format="PNG")
                payload = encoded.getvalue()
                native_data = NSData.dataWithBytes_length_(payload, len(payload))
                native_image = AppKit.NSImage.alloc().initWithData_(native_data)
                native_backdrop.setImage_(native_image)
                native_backdrop.setHidden_(False)
                self.macos_background_image = native_image
                native_rendered = True
            except Exception as exc:
                print(f"VYNL native artwork background unavailable: {exc}", file=sys.stderr)
        # Keep a canvas copy even when the native child window is available.
        # On recent macOS releases a borderless child can briefly detach while
        # the parent is moved, resized, or restored, exposing a bright system
        # surface. The bitmap is static and cached until the artwork or window
        # size changes, so this fallback does not add per-frame image work.
        self.backdrop_photo = ImageTk.PhotoImage(base.convert("RGB"))
        # Recreate the full-window item when its bitmap changes. On Aqua Tk an
        # initially empty, canvas-sized image item could retain a transparent
        # native backing store even after itemconfigure(), while smaller cover
        # images rendered normally.
        old_backdrop = self.hero_backdrop_item
        self.hero_backdrop_item = self.hero.create_image(
            0, 0, anchor="nw", image=self.backdrop_photo)
        self.hero.tag_lower(self.hero_backdrop_item)
        self.hero.delete(old_backdrop)
        if self.artwork_source is not None:
            cover_image = ImageOps.fit(self.artwork_source, (cover, cover))
            self.photo = ImageTk.PhotoImage(cover_image)
            self.hero.itemconfigure(self.hero_cover_window, image=self.photo)
            lyric_cover = ImageOps.fit(self.artwork_source, (58, 58)).convert("RGBA")
            self.lyrics_cover_photo = ImageTk.PhotoImage(lyric_cover)
            native_cover = getattr(self, "macos_lyrics_cover_view", None)
            if native_cover is not None:
                try:
                    import AppKit
                    from Foundation import NSData
                    encoded_cover = io.BytesIO()
                    lyric_cover.save(encoded_cover, format="PNG")
                    cover_payload = encoded_cover.getvalue()
                    cover_data = NSData.dataWithBytes_length_(cover_payload,
                                                              len(cover_payload))
                    cover_image = AppKit.NSImage.alloc().initWithData_(cover_data)
                    native_cover.setImage_(cover_image)
                    native_cover.setHidden_(not self.lyrics_page_open)
                    self.macos_lyrics_cover_image = cover_image
                except Exception as exc:
                    print(f"VYNL native lyric cover unavailable: {exc}", file=sys.stderr)
            # Recreate the initially empty item. Aqua Tk can retain an empty
            # transparent backing store for image items created before their
            # first bitmap, especially over a native child-window backdrop.
            lyric_cover_position = self.hero.coords(self.lyrics_cover_item) or [46, 56]
            self.hero.delete(self.lyrics_cover_item)
            self.lyrics_cover_item = self.hero.create_image(
                lyric_cover_position[0], lyric_cover_position[1], anchor="nw",
                image=self.lyrics_cover_photo,
                state="normal" if self.lyrics_page_open else "hidden",
                tags=("lyrics-page",))
            self.hero.itemconfigure(self.cover_placeholder, state="hidden")
            self.hero.itemconfigure(self.cover_placeholder_icon, state="hidden")

    def toggle_auto_identify(self):
        self.auto_identify = not self.auto_identify
        self.hero.itemconfigure(self.auto_button,
                                text=f"AUTO IDENTIFY  •  {'ON' if self.auto_identify else 'OFF'}",
                                fill="#b9f5c7" if self.auto_identify else "#b8b2bd")
        if self.auto_identify:
            self.identify.set()
        self._save_settings()
        self._refresh_settings_labels()

    def cycle_output_gain(self):
        # Contract §7.1 steps -6..+6 dB, cycle 0 -> +3 -> +6 -> -3 -> -6 (settings.py).
        self.set_output_gain_db(next_gain_db(self.output_gain_db))
        sign = "+" if self.output_gain_db > 0 else ""
        self.hero.itemconfigure(self.gain_button,
                                text=f"OUTPUT  {sign}{self.output_gain_db:.0f} dB")
        self._save_settings()
        self._refresh_settings_labels()

    def toggle_spotify_sync(self):
        if self.spotify_sync:
            self.spotify_sync = False
            self.spotify_last_track = None
            self.hero.itemconfigure(self.spotify_button, text="SPOTIFY SYNC  •  OFF", fill="#b8b2bd")
            self.hero.itemconfigure(self.status, text="Spotify Sync off • VYNL audio unchanged")
            self._save_settings()
            self._refresh_settings_labels()
            return
        if self.spotify_syncing:
            return
        if not self.spotify.configured:
            self.hero.itemconfigure(self.status, text="Spotify setup is not complete yet")
            return
        self.spotify_syncing = True
        self.hero.itemconfigure(self.spotify_button, text="SPOTIFY  •  CONNECTING", fill="#d4ced9")
        if not self.tasks.submit(self.spotify.connect, on_result=self._spotify_connected,
                                 on_error=self._spotify_error):
            self._spotify_error("busy, try again")

    def _spotify_connected(self, result):
        if result.ok:
            self._spotify_ready()
        elif getattr(result, "skipped", False):
            self.spotify_syncing = False
            self.hero.itemconfigure(self.spotify_button, text="SPOTIFY SYNC  •  OFF",
                                    fill="#b8b2bd")
            self._spotify_skipped(result.reason)
        else:
            self._spotify_error(result.reason or "connection failed")

    def _spotify_ready(self):
        self.spotify_syncing = False
        self.spotify_sync = True
        # Enabling Sync mid-song must pulse the current match even
        # if it was seen during an earlier Sync session.
        self.spotify_last_track = None
        self.hero.itemconfigure(self.spotify_button, text="SPOTIFY SYNC  •  ON",
                                fill="#b9f5c7")
        self.hero.itemconfigure(
            self.status, text="Spotify Sync ready • matches use a brief silent pulse")
        self._save_settings()
        self._refresh_settings_labels()
        if self.last_match:
            self.spotify_play_match(*self.last_match)

    def _spotify_error(self, error):
        self.spotify_syncing = False
        self.hero.itemconfigure(self.spotify_button,
                                text="SPOTIFY SYNC  •  RETRY", fill="#f0bac0")
        self.hero.itemconfigure(self.status, text=f"Spotify: {error}")

    def _spotify_played(self, value):
        device, duration_ms = value
        if duration_ms and not self.track_duration:
            self.track_duration = duration_ms / 1000
        self.hero.itemconfigure(
            self.status, text=f"Spotify activity synced silently on {device}")

    def _spotify_skipped(self, reason):
        """A skip is a decision, not an error: neutral text, Sync stays on."""
        reason = (reason or "nothing to sync").strip()
        if reason.lower().startswith("skipped:"):
            reason = reason[len("skipped:"):].strip()
        self.hero.itemconfigure(self.status, text=f"Spotify Sync skipped • {reason}")

    def spotify_play_match(self, title, artist):
        identity = track_identity(title, artist)
        if not self.spotify_sync or identity == self.spotify_last_track:
            return
        self.spotify_last_track = identity
        position = self.current_track_position()

        def failed(exc):
            if self.spotify_last_track == identity:
                self.spotify_last_track = None
            self._spotify_error(exc)

        def done(result):
            if result.ok:
                self._spotify_played((result.device, result.duration_ms))
            elif result.skipped:
                self._spotify_skipped(result.reason)
            else:
                failed(result.reason or "sync failed")

        # The Spotify duration only applies to the track it was requested for.
        if not self.tasks.submit(self.spotify.sync_match, title, artist, position,
                                 on_result=done, on_error=failed,
                                 token=self.track_generation,
                                 is_current=self._is_current_track):
            self.spotify_last_track = None

    # ------------------------------------------------------------------
    # Recognition worker thread (never touches Tk)

    def _capture_recognition_window(self):
        """Copy the bounded capture window with minimal lock hold time.

        The audio callback only try-locks ``samples_lock`` and skips its
        recognition append when contended, so the critical section here is a
        pointer copy; the ~1.9 MB join happens after releasing the lock.
        """
        with self.samples_lock:
            blocks = tuple(self.samples)
            sample_blocks = self.sample_blocks
        return b"".join(blocks), sample_blocks

    def _recognize_once(self, pcm):
        """Blocking Shazam request (bounded by RECOGNITION_TIMEOUT)."""
        return recognize_pcm(pcm, CHANNELS, RATE)

    def recognition_loop(self):
        scheduler = RecognitionScheduler(self.recognition_interval, RECOGNITION_SECONDS)
        while not self.stop.wait(0.25):
            now = time.monotonic()
            scheduler.interval = float(self.recognition_interval)
            if not self.capture_has_audio:
                self.identify.clear()
                scheduler.defer(now, 2)
                continue
            force = self.identify.is_set()
            if not force and not self.auto_identify:
                continue
            if not scheduler.due(now, force):
                continue
            with self.samples_lock:
                ready = len(self.samples) >= RECOGNITION_BLOCKS
                sample_blocks = self.sample_blocks
            if not ready:
                # A manual or resume request stays pending until a full
                # window of fresh audio exists.
                scheduler.defer(now, 1 if force else 3)
                continue
            if (not force and
                    sample_blocks - self.last_recognition_block < MIN_NEW_RECOGNITION_BLOCKS):
                scheduler.defer(now, 2)
                continue
            pcm, sample_blocks = self._capture_recognition_window()
            captured_at = time.monotonic()
            self.identify.clear()
            self.last_recognition_block = sample_blocks
            scheduler.started(captured_at)
            try:
                match = self._recognize_once(pcm)
            except Exception as exc:
                delay = scheduler.failed(time.monotonic())
                self.messages.put(("status", f"Recognition unavailable: {exc or type(exc).__name__}"
                                             f" • retrying in {delay:.0f}s"))
                continue
            observed_at = time.monotonic()
            scheduler.succeeded(observed_at)
            if match:
                match["observed_at"] = observed_at
                if match.get("match_offset") is not None:
                    # The matched offset points at the beginning of the query.
                    # Advance through the 10-second window and request latency.
                    match["position"] = max(
                        0.0, match["match_offset"] + RECOGNITION_SECONDS
                        + (observed_at - captured_at))
                print(
                    "RECOGNITION "
                    f"title={match.get('title')!r} artist={match.get('artist')!r} "
                    f"offset={match.get('match_offset')} position={match.get('position')} "
                    f"duration={match.get('duration')}",
                    flush=True,
                )
            self.messages.put(("match", match))

    # ------------------------------------------------------------------
    # Tk-thread match handling. Nothing below may block: network, disk and
    # decoding work is submitted to self.tasks and applied on return only if
    # its track generation is still current.

    def _display_timed(self):
        data = self.lyrics_data or {}
        return data.get("display") or data.get("timed") or []

    def show_match(self, match):
        if not match:
            self.recognition_misses += 1
            timed = self._display_timed()
            if self.recognition_misses >= 2 and timed and self.match_started_at is not None:
                if self.lyrics_following:
                    current = self._current_lyric_index()
                    self.lyrics_manual_center = current
                    self.lyrics_scroll_position = float(current)
                self.lyrics_following = False
                self.lyrics_manual_reason = "lost"
                self.hero.itemconfigure(
                    self.status,
                    text="Lyric position lost • scroll freely • press F to follow")
            else:
                self.hero.itemconfigure(
                    self.status, text="No confident match yet • listening again")
            return
        identity = (match["title"], match["artist"])
        identity_key = track_identity(*identity)
        measured_position = match.get("position")
        observed_at = match.get("observed_at") or time.monotonic()
        predicted = (observed_at - self.match_started_at
                     if self.match_started_at is not None and self.last_match_key is not None
                     else None)
        decision = self.track_arbiter.decide(
            identity_key, measured_position, observed_at, predicted, self.track_duration,
            strong=offsets_strongly_agree(match.get("offsets")))
        if decision.kind == HOLD_SWITCH:
            # Possibly a wrong match: keep the confident track until a second
            # recognition agrees (see recognition/tracking.py).
            self.hero.itemconfigure(self.status, text="Possible new track • confirming…")
            return
        previous_manual_reason = self.lyrics_manual_reason
        self.recognition_misses = 0
        self.hero.itemconfigure(self.title, text=match["title"])
        self.hero.itemconfigure(self.artist, text=match["artist"])
        self.hero.itemconfigure(self.status, text="Recognized from your record")
        new_track = decision.kind == NEW_TRACK
        if new_track:
            self._begin_track(match, identity, identity_key, observed_at)
        else:
            if decision.kind == CORRECT:
                self.match_started_at -= decision.correction
            elif decision.kind in (REPOSITION, RESTART):
                self._resync_position(decision.position, observed_at,
                                      restart=decision.kind == RESTART)
            elif decision.kind == HOLD_JUMP:
                self.hero.itemconfigure(self.status,
                                        text="Position changed? confirming…")
            if (self.lyrics_data is None and not self.enrichment_pending and
                    time.monotonic() - self.last_enrichment_request >= 60):
                self._request_enrichment(match)
            # A fresh confident position can recover automatic following after
            # recognition loss. A user-selected manual scroll remains manual.
            if (previous_manual_reason == "lost" and
                    decision.kind in (CORRECT, REPOSITION, RESTART)):
                self._resume_lyric_following()
        if match.get("duration") and not self.track_duration:
            # Lock duration after the first valid lookup so different catalog
            # editions cannot make the progress bar jump on later matches.
            self.track_duration = match["duration"]
        lyric_lines = match.get("lyrics") or []
        self.hero.itemconfigure(self.lyrics, text="\n".join(lyric_lines[:3]),
                                state="normal" if lyric_lines else "hidden")
        self._request_artwork(match.get("artwork") or "", new_track)
        self.publish_now_playing(force=new_track)

    def _resume_lyric_following(self):
        self.lyrics_following = True
        self.lyrics_manual_center = None
        self.lyrics_scroll_position = None
        self.lyrics_manual_reason = None

    def _begin_track(self, match, identity, identity_key, observed_at):
        self.track_generation += 1
        measured_position = match.get("position")
        initial_position = (measured_position if isinstance(measured_position, (int, float))
                            else RECOGNITION_SECONDS)
        self.match_started_at = observed_at - initial_position
        # Recognition follows incoming capture, while the listener hears
        # audio after the jitter buffer. Seed the display from that same
        # playout clock so lyrics, progress, and censorship agree.
        self.last_displayed_elapsed = max(
            0.0, float(initial_position) - self.jitter_delay_seconds)
        self.track_duration = match.get("duration")
        # Never mute the new track with the previous track's word windows.
        self.censor_intervals = ()
        self.censor_plan_mode = None
        self.lyrics_data = None
        self.enrichment_pending = False
        self.last_match = identity
        self.last_match_key = identity_key
        self._resume_lyric_following()
        self.lyric_line_cache.clear()
        self.lyrics_track_cache = None
        self.artwork_requested_url = None
        if not self.demo_mode:
            self.spotify_play_match(*identity)
        self._request_enrichment(match)

    def _resync_position(self, position, observed_at, restart=False):
        """Apply a confirmed needle move or repeat; may move the clock backward."""
        self.match_started_at = observed_at - position
        self.last_displayed_elapsed = max(0.0, float(position) - self.jitter_delay_seconds)
        self.lyric_line_cache.clear()
        if restart or self.lyrics_manual_reason == "lost":
            self._resume_lyric_following()
        self.hero.itemconfigure(
            self.status, text="Playing again from the start" if restart
            else "Needle moved • position resynced")

    def _request_enrichment(self, match):
        """Resolve duration/lyrics/censor plan off the Tk thread for this track."""
        self.last_enrichment_request = time.monotonic()
        self.enrichment_pending = self.tasks.submit(
            enrich_track, match["title"], match["artist"], match.get("duration"),
            match.get("lyrics"), match.get("lyrics_data"), TRACK_CACHE,
            lookup_track_duration, lookup_lyrics,
            on_result=self._apply_enrichment, on_error=self._enrichment_failed,
            token=self.track_generation, is_current=self._is_current_track)

    def _apply_enrichment(self, result):
        self.enrichment_pending = False
        duration = result.get("duration")
        if duration and not self.track_duration:
            self.track_duration = duration
        lyrics = result.get("lyrics_data")
        current = self.lyrics_data
        if lyrics and (not current or (current.get("estimated") and
                                       not lyrics.get("estimated"))):
            self.lyrics_data = lyrics
            plan = lyrics.get("censor") or {}
            # Precomputed on the worker; a single tuple swap is atomic for the
            # PortAudio callback that reads censor_intervals.
            self.censor_intervals = tuple(plan.get("intervals") or ())
            self.censor_plan_mode = plan.get("mode")
            self.lyric_line_cache.clear()
            self.lyrics_track_cache = None

    def _enrichment_failed(self, _exc):
        self.enrichment_pending = False

    def _request_artwork(self, artwork_url, new_track):
        if new_track and not artwork_url:
            self.artwork_source = None
            self.artwork_url = None
            self.speaker_background_key = None
            self._layout_hero()
            return
        if (not artwork_url or artwork_url == self.artwork_requested_url or
                (artwork_url == self.artwork_url and self.artwork_source is not None)):
            return
        self.artwork_requested_url = artwork_url
        submitted = self.tasks.submit(
            load_artwork, artwork_url, bundled_asset,
            on_result=lambda result, url=artwork_url: self._apply_artwork(url, result),
            on_error=lambda exc, url=artwork_url: self._artwork_failed(url, exc),
            token=self.track_generation, is_current=self._is_current_track)
        if not submitted:
            self.artwork_requested_url = None

    def _apply_artwork(self, url, result):
        if url != self.artwork_requested_url:
            return
        image, palette = result
        self.artwork_source = image
        self.artwork_url = url
        self.lyrics_palette = palette
        self.lyrics_gradient_key = None
        self.lyrics_gradient_source = None
        self.speaker_background_key = None
        self._apply_speaker_theme()
        self._layout_hero()

    def _artwork_failed(self, url, exc):
        if url != self.artwork_requested_url:
            return
        self.artwork_requested_url = None
        if self.artwork_url != url and self.artwork_source is not None:
            # Don't leave the previous track's cover under the new title.
            self.artwork_source = None
            self.artwork_url = None
            self.speaker_background_key = None
            self._layout_hero()
        self.hero.itemconfigure(self.status, text=f"Matched; artwork unavailable: {exc}")

    @staticmethod
    def _album_palette(image):
        """Extract and gently enrich three distinct album-cover colors."""
        return album_palette(image)

    def poll(self):
        try:
            for _ in range(20):
                kind, value = self.messages.get_nowait()
                if kind == "match":
                    self.demo_mode = False
                    self.show_match(value)
                elif kind == "demo-match":
                    self.demo_mode = True
                    self.show_match(value)
                    self.hero.itemconfigure(self.status, text="Lyrics preview")
                    if not self.lyrics_page_open:
                        self.toggle_lyrics_page()
                elif kind == "status":
                    self.hero.itemconfigure(self.status, text=value)
                elif kind == "engine-event":
                    self._handle_engine_event(*value)
                elif kind == "ui-call":
                    function, args = value
                    if not getattr(self, "closing", False):
                        try:
                            function(*args)
                        except Exception as exc:  # keep the poll loop alive
                            print(f"VYNL UI update failed: {exc}", file=sys.stderr)
                elif kind == "pairing-progress":
                    self._pairing_progress(*value)
                elif kind == "speaker-result":
                    self._speaker_result_ready(*value)
                elif kind == "audio-silence":
                    if self.audio_paused_at is None:
                        self.last_displayed_elapsed = self.current_track_position()
                        self.audio_paused_at = value
                    # The next match may be a different record or side.
                    self.track_arbiter.mark_silence()
                    self.hero.itemconfigure(self.status,
                                            text="No audio signal • playback position paused")
                elif kind == "audio-active":
                    if self.audio_paused_at is not None and self.match_started_at is not None:
                        self.match_started_at += max(0.0, value - self.audio_paused_at)
                    self.audio_paused_at = None
                    # Recognize only audio captured after the resume; the
                    # callback try-locks, so this brief hold never blocks it.
                    with self.samples_lock:
                        self.samples.clear()
                    self.hero.itemconfigure(self.status, text="Audio signal detected • identifying")
                    self.identify.set()
        except queue.Empty:
            pass
        try:
            self.tasks.drain()
        except Exception as exc:
            print(f"VYNL background result failed: {exc}", file=sys.stderr)
        if not self.stop.is_set():
            try:
                # Every indicator follows the engine's derived state (contract §1.1).
                snap = self._refresh_link_status()
                jitter = snap.get("jitter") or {}
                self.jitter_delay_seconds = max(.0, jitter.get("buffer_ms", 0) / 1000.0)
                self._speaker_sync_tick(snap)
                self._diagnostics_tick()
                if self.match_started_at is not None:
                    # Cheap cadence check; the HTTP request runs on a worker lane.
                    self.publish_now_playing()
            except Exception as exc:  # keep the poll loop alive
                print(f"VYNL status update failed: {exc}", file=sys.stderr)
            self.root.after(100, self.poll)

    def animate_ui(self):
        """Run visual interpolation separately from networking and statistics."""
        if self.stop.is_set():
            return
        self.update_progress()
        self.update_lyrics_page()
        # A stable 30 FPS is smoother in Tk than asking the CPU-bound canvas
        # for 60 FPS while it composites a full-window translucent image.
        self.root.after(33, self.animate_ui)

    def _update_control_state(self):
        circle, icon, label = self.control_items["transport"]
        icon_name = "pause" if self.ui_streaming else "play"
        caption = "PAUSE" if self.ui_streaming else "PLAY"
        self.hero.itemconfigure(circle,
                                fill="#bfe8ca" if self.ui_streaming else "#f5f4f7")
        self.hero.itemconfigure(icon, image=self.ui_control_icon_photos[icon_name])
        self.hero.itemconfigure(label, text=caption)
        if getattr(self, "transport_vector_glyphs", None):
            self._show_transport_glyph()

    def publish_now_playing(self, force=False):
        """Share compact metadata with the OLED; never touches the audio socket.

        Sends per contract §5 cadence (track change, play/pause change, >1.5 s
        drift from the device's extrapolation, 15 s keep-alive). The request
        runs on a coalescing worker lane, so a hung device never blocks Tk and
        never accumulates threads.
        """
        if (self.demo_mode or not self.peer_ip or self.last_match is None or
                self.match_started_at is None):
            return False
        now = time.monotonic()
        position = self.current_track_position()
        playing = self.audio_paused_at is None
        duration = int(self.track_duration or 0)
        identity = (self.last_match_key, duration)
        if not force and not now_playing_publish_due(self.now_playing_last, identity,
                                                     playing, position, now):
            return False
        self.now_playing_last = (identity, playing, position, now)
        title, artist = self.last_match
        fields = {"title": title, "artist": artist, "duration": duration,
                  "elapsed": int(position), "position_ms": int(position * 1000),
                  "playing": 1 if playing else 0}
        self.tasks.submit_latest("now-playing", self._post_now_playing, self.peer_ip, fields)
        return True

    def _playout_track_position(self, now=None):
        """Position of the audio currently leaving the Mac output buffer."""
        if self.match_started_at is None:
            return 0.0
        clock = (self.audio_paused_at if self.audio_paused_at is not None
                 else (time.monotonic() if now is None else now))
        delay = (0.0 if getattr(self, "demo_mode", False)
                 else getattr(self, "jitter_delay_seconds", 0.0))
        return max(0.0, clock - self.match_started_at - delay)

    def current_track_position(self):
        """Return a bounded, monotonic position shared by UI, lyrics, and OLED."""
        if self.match_started_at is None:
            return 0.0
        measured = self._playout_track_position()
        if getattr(self, "demo_mode", False) and self.track_duration:
            # Preview mode is an endless fixture: wrap its shared clock so the
            # progress bar and lyrics restart together instead of freezing.
            self.last_displayed_elapsed = measured % float(self.track_duration)
            return self.last_displayed_elapsed
        self.last_displayed_elapsed = max(self.last_displayed_elapsed, measured)
        if self.track_duration:
            self.last_displayed_elapsed = min(self.last_displayed_elapsed,
                                              float(self.track_duration))
        return self.last_displayed_elapsed

    def update_progress(self):
        if self.match_started_at is None:
            return
        elapsed = int(self.current_track_position())
        if self.track_duration:
            total = int(self.track_duration)
            elapsed = min(elapsed, total)
            fraction = elapsed / total
            elapsed_label = f"{elapsed // 60}:{elapsed % 60:02d}"
            total_label = f"{total // 60}:{total % 60:02d}"
        else:
            fraction = 0.0
            elapsed_label = f"{elapsed // 60}:{elapsed % 60:02d}"
            total_label = "--:--"
        width = self.progress_right - self.progress_left
        self.hero.coords(self.progress_fill, self.progress_left, self.progress_top,
                         self.progress_left + max(2, int(width * fraction)), self.progress_bottom)
        self.hero.itemconfigure(self.elapsed_text, text=elapsed_label)
        self.hero.itemconfigure(self.progress_text, text=total_label)

    def _shutdown_workers(self):
        """Stop Cast, the receiver engine, the Cast HTTP server and PortAudio.

        Bounded: Cast shutdown waits at most 2 s, the engine join 1 s (its loop
        period is 50 ms), the Cast server/encoder ~1 s. All other workers are
        daemon threads that exit on ``self.stop``.
        """
        controller = getattr(self, "cast_controller", None)
        if controller is not None:
            try:
                controller.shutdown(2.0)
            except Exception:
                pass
        engine = getattr(self, "receiver_engine", None)
        if engine is not None:
            engine.stop(join_timeout=1.0)
        try:
            self.pcm_stream.close()
        except Exception:
            pass
        stream = getattr(self, "stream", None)
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.stop.set()
        session = self.pairing_session
        if session is not None:
            # Never block close on HTTP: just stop any knob wait on the lane.
            session._cancel.set()
        self.tasks.close()
        if self.settings_dirty:
            # Saves normally run on a worker lane; flush once at exit so the
            # last change cannot be lost with the daemon thread.
            try:
                from ..settings import save_app_settings
                save_app_settings(dict(self.settings))
            except OSError:
                pass
        # Stop every Tk callback before canvas teardown. On macOS 27, Tcl/Tk
        # can otherwise abort in Tk_FreeFont if a visual callback survives into
        # DestroyCanvas while a borderless window is closing.
        try:
            for job in self.root.tk.call("after", "info"):
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        except Exception:
            pass
        self._shutdown_workers()
        effect = getattr(self, "macos_glass_effect", None)
        backdrop = getattr(self, "macos_background_view", None)
        if backdrop is not None:
            try:
                backdrop.removeFromSuperview()
            except Exception:
                pass
        background_window = getattr(self, "macos_background_window", None)
        native_window = getattr(self, "macos_window", None)
        if background_window is not None:
            try:
                if native_window is not None:
                    native_window.removeChildWindow_(background_window)
                background_window.close()
            except Exception:
                pass
        if effect is not None:
            try:
                effect.removeFromSuperview()
            except Exception:
                pass
        try:
            self.root.withdraw()
            self.root.update_idletasks()
        except Exception:
            pass
        if sys.platform in ("darwin", "win32") and getattr(sys, "frozen", False):
            # All streams and native child windows are closed above. Exiting
            # without invoking the affected Tcl canvas destructor avoids the
            # platform crash while preserving normal application semantics.
            os._exit(0)
        self.root.destroy()

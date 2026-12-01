"""Synchronized lyrics overlay page and its animated gradient background."""
import io
import json
import math
import sys
import time

from ..assets import bundled_asset
from ..recognition.lyrics import GAP_MARKER, mask_explicit_words

# Lyrics-header labels for the active censorship timing source.
CENSOR_MODE_LABELS = {
    "verified": "CENSOR WORD-TIMED",
    "mixed": "CENSOR PARTLY ESTIMATED",
    "estimated": "CENSOR ESTIMATED",
}


def render_gradient_field(palette, size=(96, 54), start=(0.0, .15), end=(1.0, .85)):
    """Rasterize the lyrics album-color field as a small RGB image.

    Equivalent to the previous CAGradientLayer (stops c0, c1, c2, c0 at
    0/.33/.66/1, start/end in bottom-left unit space). Drawing it in PIL and
    showing it in an NSImageView avoids CGColor handles, which need
    pyobjc-framework-Quartz to bridge cleanly.
    """
    from PIL import Image
    colors = [tuple(int(color[index:index + 2], 16) for index in (1, 3, 5))
              for color in palette]
    stops = [(0.0, colors[0]), (.33, colors[1]), (.66, colors[2]), (1.0, colors[0])]
    width, height = size
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = dx * dx + dy * dy
    image = Image.new("RGB", size)
    pixels = []
    for row in range(height):
        v = 1.0 - (row + .5) / height  # Core Animation's y axis points up.
        for column in range(width):
            u = (column + .5) / width
            t = max(0.0, min(1.0, ((u - start[0]) * dx + (v - start[1]) * dy) / length))
            for index in range(len(stops) - 1):
                (left, first), (right, second) = stops[index], stops[index + 1]
                if t <= right:
                    mix = (t - left) / (right - left)
                    pixels.append(tuple(round(a + (b - a) * mix)
                                        for a, b in zip(first, second)))
                    break
    image.putdata(pixels)
    return image


class LyricsPageMixin:
    def toggle_lyrics_page(self):
        if self.page_animating:
            return
        if self.lyrics_page_open:
            self._set_active_page()
            self._slide_overlay("lyrics-page", opening=False)
        else:
            previous = self._active_page_tag()
            self._set_active_page("lyrics-page")
            self.update_lyrics_page()
            self._slide_overlay("lyrics-page", opening=True,
                                hide_tags=(previous,) if previous else (),
                                done=self._activate_lyrics_page)

    def _activate_lyrics_page(self):
        """Give lyric controls keyboard focus after the page transition."""
        self.hero.focus_force()
        self.update_lyrics_page()

    def _slide_overlay(self, tag, opening, done=None, hide_tags=()):
        """Crossfade page changes using the native window compositor."""
        if self.page_animating:
            return
        self.page_animating = True
        levels = (.88, .68, .48)

        def set_alpha(value):
            if sys.platform in ("darwin", "win32"):
                try:
                    self.root.attributes("-alpha", value)
                except Exception:
                    pass

        def fade_out(index=0):
            if index < len(levels):
                set_alpha(levels[index])
                self.root.after(10, lambda: fade_out(index + 1))
                return
            for old_tag in hide_tags:
                self.hero.itemconfigure(old_tag, state="hidden")
            self._set_main_page_visible(not opening)
            self.hero.itemconfigure(tag, state="normal" if opening else "hidden")
            if opening:
                self.hero.tag_raise(tag)
                self.hero.tag_raise("nav-logo")
                self.hero.tag_raise("window-control")
            fade_in(len(levels) - 1)

        def fade_in(index):
            if index >= 0:
                set_alpha(levels[index])
                self.root.after(10, lambda: fade_in(index - 1))
                return
            set_alpha(1.0)
            self.page_animating = False
            if done:
                done()

        if sys.platform in ("darwin", "win32"):
            fade_out()
        else:
            for old_tag in hide_tags:
                self.hero.itemconfigure(old_tag, state="hidden")
            self.hero.itemconfigure(tag, state="normal" if opening else "hidden")
            if opening:
                self.hero.tag_raise(tag)
                self.hero.tag_raise("window-control")
            self.page_animating = False
            if done:
                done()

    def start_lyrics_demo(self):
        """Load the packaged fixture without depending on network services."""
        try:
            with open(bundled_asset("demo-static-lyrics.json"),
                      encoding="utf-8") as handle:
                lyrics = json.load(handle)
            self.messages.put(("demo-match", {
                "title": "Static",
                "artist": "Steve Lacy",
                "artwork": "asset:demo-static-cover.jpg",
                "duration": 156.538,
                # The first masked line arrives within a few seconds.
                "position": 29.5,
                "lyrics": [],
                "lyrics_data": lyrics,
            }))
        except Exception as exc:
            self.messages.put(("status", f"Demo unavailable: {exc}"))

    def _current_lyric_index(self):
        """Return the line at the stable playback clock without changing UI state."""
        timed = self._display_timed()
        if not timed or self.match_started_at is None:
            return 0
        elapsed = self.current_track_position()
        return max((index for index, line in enumerate(timed) if line[0] <= elapsed),
                   default=0)

    def follow_current_lyric(self):
        """Resume automatic lyric following after the user has scrolled."""
        if not self.lyrics_page_open:
            return
        self.lyrics_following = True
        self.lyrics_manual_center = None
        self.lyrics_scroll_position = None
        self.lyrics_manual_reason = None
        self.hero.focus_force()
        self.update_lyrics_page()

    def _follow_lyric_key(self, _event=None):
        """Keyboard adapter that consumes F only while lyrics are visible."""
        if not self.lyrics_page_open:
            return None
        self.follow_current_lyric()
        return "break"

    def _follow_from_status(self, _event=None):
        """Turn the inline manual-status action back into live following."""
        if self.lyrics_page_open and not self.lyrics_following:
            self.follow_current_lyric()
            return "break"
        return None

    def _lyrics_status_hover(self, _event=None):
        if not self.lyrics_following:
            self.hero.itemconfigure(self.lyrics_track, fill="#ffffff")
            self.hero.configure(cursor="hand2")

    def _lyrics_status_leave(self, _event=None):
        self.hero.configure(cursor="arrow")
        if self.lyrics_following:
            self.hero.itemconfigure(self.lyrics_track, fill="#aaa5af")

    def _hover_lyric(self, item):
        self.lyric_hover_item = item
        self.hero.configure(cursor="hand2")
        self.lyric_line_cache.pop(item, None)
        self.update_lyrics_page()

    def _leave_lyric(self, item):
        if self.lyric_hover_item == item:
            self.lyric_hover_item = None
        self.hero.configure(cursor="arrow")
        self.lyric_line_cache.pop(item, None)
        self.update_lyrics_page()

    def _display_lyric_text(self, text):
        """Apply the saved censorship preference to visual lyrics."""
        return mask_explicit_words(text) if self.censor_mode else text

    def _scroll_lyrics(self, event):
        """Translate a platform mouse-wheel event into one lyric-line step."""
        if not self.lyrics_page_open:
            return None
        delta = getattr(event, "delta", 0)
        if delta:
            self._scroll_lyrics_steps(-1 if delta > 0 else 1)
        return "break"

    def _scroll_lyrics_steps(self, steps):
        """Enter manual mode and move a bounded target with smooth interpolation."""
        if not self.lyrics_page_open:
            return None
        timed = self._display_timed()
        if not timed:
            return "break"
        # Tk can return focus to the desktop after a trackpad scroll in a
        # borderless window. Reclaim it so the documented F shortcut works
        # immediately, without requiring a separate click.
        self.root.focus_force()
        self.hero.focus_force()
        if self.lyrics_manual_center is None:
            current = self._current_lyric_index()
            self.lyrics_manual_center = current
            self.lyrics_scroll_position = float(current)
        self.lyrics_following = False
        self.lyrics_manual_reason = "user"
        self.lyrics_manual_center = max(
            0, min(len(timed) - 1, self.lyrics_manual_center + int(steps)))
        self.update_lyrics_page()
        return "break"

    def update_lyrics_page(self):
        if not self.lyrics_page_open:
            return
        self._animate_lyrics_background()
        cover_photo = (self.lyrics_cover_photo
                       if self.artwork_source is not None and
                       self.lyrics_cover_photo is not None
                       else self.lyrics_placeholder_photo)
        self.hero.itemconfigure(self.lyrics_cover_item,
                                image=cover_photo, state="normal")
        self.hero.tag_raise(self.lyrics_cover_item)
        self.hero.tag_raise(self.lyrics_heading)
        self.hero.tag_raise(self.lyrics_track)
        native_cover = getattr(self, "macos_lyrics_cover_view", None)
        if native_cover is not None:
            if self.artwork_source is None:
                placeholder_image = getattr(
                    self, "macos_lyrics_placeholder_image", None)
                if placeholder_image is not None:
                    native_cover.setImage_(placeholder_image)
            native_cover.setHidden_(False)
        title, artist = self.last_match or ("Waiting for music", "")
        source = (self.lyrics_data or {}).get("provider")
        timing = "ESTIMATED SYNC" if (self.lyrics_data or {}).get("estimated") else "SYNCED"
        suffix = f"  •  {source} {timing}" if source else ""
        if source and self.censor_mode:
            # Subtle indicator of how muted word windows were timed.
            suffix += "  •  " + CENSOR_MODE_LABELS.get(
                getattr(self, "censor_plan_mode", None), "CENSOR TEXT ONLY")
        mode_suffix = ""
        if not self.lyrics_following:
            mode_suffix = ("  •  POSITION LOST  •  SCROLL FREELY  •  FOLLOW LIVE (F)"
                           if self.lyrics_manual_reason == "lost"
                           else "  •  MANUAL SCROLL  •  FOLLOW LIVE (F)")
        # Follow Live belongs beside the manual state where the user looks for
        # it; the old detached top-right pill duplicated the same information.
        self.hero.itemconfigure(self.lyrics_follow_button_bg, state="hidden")
        self.hero.itemconfigure(self.lyrics_follow_button, state="hidden")
        track_style = (f"{title}  •  {artist}{suffix}{mode_suffix}".strip(" •"),
                       "#ffffff" if not self.lyrics_following else "#aaa5af")
        if track_style != self.lyrics_track_cache:
            self.hero.itemconfigure(self.lyrics_track, text=track_style[0],
                                    fill=track_style[1])
            self.lyrics_track_cache = track_style
        timed = self._display_timed()
        if timed and self.match_started_at is not None:
            elapsed = self.current_track_position()
            current = self._current_lyric_index()
            line_start = timed[current][0]
            line_end = (timed[current + 1][0] if current + 1 < len(timed)
                        else line_start + 4.0)
            line_progress = max(0.0, min(1.0,
                                (elapsed - line_start) / max(.5, line_end - line_start)))
            if self.lyrics_following:
                # Move continuously for most of the line. This avoids the old
                # end-of-line jump while keeping the active line near center.
                transition = max(0.0, min(1.0, (line_progress - .10) / .82))
                transition = transition * transition * (3.0 - 2.0 * transition)
                scroll_position = current + transition
                self.lyrics_scroll_position = scroll_position
                focus_index = current
            else:
                target = float(self.lyrics_manual_center
                               if self.lyrics_manual_center is not None else current)
                if self.lyrics_scroll_position is None:
                    self.lyrics_scroll_position = target
                difference = target - self.lyrics_scroll_position
                self.lyrics_scroll_position = (target if abs(difference) < .015 else
                                               self.lyrics_scroll_position + difference * .24)
                scroll_position = self.lyrics_scroll_position
                focus_index = int(round(scroll_position))
            start = max(0, min(max(0, len(timed) - 7), int(round(scroll_position)) - 3))
            visible = list(enumerate(timed[start:start + 7], start))
            window_center = max(3.0, min(max(3.0, len(timed) - 4.0), scroll_position))
            for item, (index, line) in zip(self.lyric_line_items, visible):
                self.hero.coords(item, self.lyric_x,
                                 self.lyric_center_y + (index - window_center) * self.lyric_gap)
                display_line = self._display_lyric_text(line[1])
                if self.lyrics_following:
                    is_current = index == focus_index
                    distance_from_focus = abs(index - focus_index)
                    color = ("#ffffff" if is_current else
                             "#b7b3bc" if distance_from_focus == 1 else "#77737d")
                    font = ("Helvetica", 25 if is_current else 17,
                            "bold" if is_current else "normal")
                    if line[1] == GAP_MARKER and is_current:
                        # Instrumental break: a neutral marker instead of
                        # holding the previous sung line highlighted.
                        color = "#b7b3bc"
                        font = ("Helvetica", 25, "normal")
                else:
                    # Manual and lost-sync modes are a readable lyric sheet;
                    # playback no longer changes selection underneath the user.
                    color = "#ffffff"
                    font = ("Helvetica", 19, "normal")
                if item == self.lyric_hover_item:
                    color = "#ffffff"
                style = (display_line, color, font)
                if self.lyric_line_cache.get(item) != style:
                    self.hero.itemconfigure(item, text=display_line, fill=color, font=font)
                    self.lyric_line_cache[item] = style
            for item in self.lyric_line_items[len(visible):]:
                if self.lyric_line_cache.get(item) != ("",):
                    self.hero.itemconfigure(item, text="")
                    self.lyric_line_cache[item] = ("",)
            self._clear_active_words()
            return
        self._clear_active_words()
        plain = (self.lyrics_data or {}).get("plain") or []
        message = plain[:7] if plain else ["Lyrics are not available for this recording yet."]
        message = [self._display_lyric_text(line) for line in message]
        for index, item in enumerate(self.lyric_line_items):
            hovered = item == self.lyric_hover_item
            style = (message[index] if index < len(message) else "",
                     "#ffffff" if index == 0 or hovered else "#85818a",
                     ("Helvetica", 16, "bold" if index == 0 else "normal"))
            if self.lyric_line_cache.get(item) != style:
                self.hero.itemconfigure(item, text=style[0], fill=style[1], font=style[2])
                self.lyric_line_cache[item] = style

    def _clear_active_words(self):
        if not self.active_words_visible:
            return
        for item in self.lyric_word_items:
            self.hero.itemconfigure(item, text="")
        self.active_words_visible = False

    def _render_active_words(self, line, y, progress):
        """Render lightweight word-level karaoke timing for the active line."""
        import tkinter.font as tkfont

        line = self._display_lyric_text(line)
        words = line.split()
        if not words:
            self._clear_active_words()
            return
        self.active_words_visible = True
        words = words[:len(self.lyric_word_items)]
        size = 25
        while size > 15:
            font = self.lyric_font_cache.get(size)
            if font is None:
                font = tkfont.Font(family="Helvetica", size=size, weight="bold")
                self.lyric_font_cache[size] = font
            if font.measure(" ".join(words)) <= self.lyrics_text_width:
                break
            size -= 1
        word_position = min(len(words) - .001, progress * len(words))
        active = int(word_position)
        active_mix = word_position - active
        font = self.lyric_font_cache[size]
        x = self.lyric_x
        for index, item in enumerate(self.lyric_word_items):
            if index >= len(words):
                self.hero.itemconfigure(item, text="")
                continue
            word = words[index]
            if index < active:
                brightness = 255
            elif index == active:
                brightness = round(165 + 90 * active_mix)
            else:
                brightness = 165
            color = f"#{brightness:02x}{brightness:02x}{min(255, brightness + 5):02x}"
            self.hero.coords(item, x, y)
            self.hero.itemconfigure(item, text=word, fill=color,
                                    font=("Helvetica", size, "bold"))
            x += font.measure(word + " ")

    def _update_native_lyrics_gradient(self):
        """Show the album colors in a static native image view behind Tk."""
        view = getattr(self, "macos_gradient_view", None)
        if view is None:
            return False
        if self.macos_gradient_palette != self.lyrics_palette:
            import AppKit
            from Foundation import NSData
            encoded = io.BytesIO()
            render_gradient_field(self.lyrics_palette).save(encoded, format="PNG")
            payload = encoded.getvalue()
            image = AppKit.NSImage.alloc().initWithData_(
                NSData.dataWithBytes_length_(payload, len(payload)))
            view.setImage_(image)
            # Static on purpose: animated Core Animation stop arrays bridged
            # through PyObjC aborted QuartzCore during commit.
            self.macos_gradient_image = image
            self.macos_gradient_palette = self.lyrics_palette
        view.setHidden_(False)
        self.hero.itemconfigure(self.lyrics_overlay, fill="")
        self.hero.itemconfigure(self.lyrics_gradient_item, image="")
        return True

    def _animate_lyrics_background(self):
        if (not hasattr(self, "lyrics_bounds") or self.page_animating or
                self.window_gesture is not None):
            return
        if self._update_native_lyrics_gradient():
            return
        now = time.monotonic()
        if now - self.last_gradient_frame < .048:
            return
        self.last_gradient_frame = now
        from PIL import Image, ImageEnhance, ImageFilter, ImageTk

        left, top, right, bottom = self.lyrics_bounds
        width, height = max(1, int(right - left)), max(1, int(bottom - top))
        # Keep one oversized Tk image and pan its canvas coordinates. Uploading
        # a new full-window PhotoImage on every frame made dragging, lyrics,
        # and hover input contend with image conversion on the Tk thread.
        render_width = width
        render_height = height
        key = (render_width, render_height, self.lyrics_palette)
        if key != self.lyrics_gradient_key:
            # Tk redraws the full image when it moves. A 1.35x field retains a
            # visible sweep while avoiding the 3.24x pixel cost of a 1.8x field.
            source_width = int(render_width * 1.35)
            source_height = int(render_height * 1.35)
            # Construct the diagonal field at quarter resolution and upscale
            # once. Building and rotating a screen-sized square here caused a
            # visible freeze each time the Lyrics page changed size.
            work_width = max(320, source_width // 4)
            work_height = max(180, source_height // 4)
            diagonal = int(math.hypot(work_width, work_height) * 1.25)
            colors = [tuple(int(color[offset:offset + 2], 16)
                            for offset in (1, 3, 5)) for color in self.lyrics_palette]
            pixels = []
            for position in range(diagonal):
                ratio = position / max(1, diagonal - 1)
                # Repeat the three stops across the oversized source. Every
                # viewport therefore contains multiple album colors instead
                # of panning through a nearly single-color patch.
                position_in_cycle = ratio * 5.0
                segment = int(position_in_cycle) % 3
                local = position_in_cycle - int(position_in_cycle)
                next_segment = (segment + 1) % 3
                pixels.append(tuple(round(colors[segment][channel] * (1 - local) +
                                          colors[next_segment][channel] * local)
                                    for channel in range(3)))
            strip = Image.new("RGB", (diagonal, 1))
            strip.putdata(pixels)
            field = strip.resize((diagonal, diagonal), Image.Resampling.BILINEAR)
            field = field.rotate(60, resample=Image.Resampling.BICUBIC)
            x0 = (diagonal - work_width) // 2
            y0 = (diagonal - work_height) // 2
            source = field.crop((x0, y0, x0 + work_width, y0 + work_height))
            source = source.resize((source_width, source_height), Image.Resampling.BILINEAR)
            source = ImageEnhance.Color(source).enhance(1.18)
            source = Image.blend(source, Image.new("RGB", source.size, "#08090d"), .54)
            self.lyrics_gradient_source = source.filter(ImageFilter.GaussianBlur(10))
            self.lyrics_gradient_photo = ImageTk.PhotoImage(self.lyrics_gradient_source)
            self.hero.itemconfigure(self.lyrics_gradient_item,
                                    image=self.lyrics_gradient_photo)
            self.lyrics_gradient_key = key

        source = self.lyrics_gradient_source
        # A quicker seven-second sweep keeps the background visibly alive.
        progress = (1.0 - math.cos(2.0 * math.pi *
                                  (now % 7.0) / 7.0)) / 2.0
        crop_left = (source.width - render_width) * progress
        crop_top = (source.height - render_height) / 2
        self.hero.coords(self.lyrics_gradient_item,
                         left - crop_left, top - crop_top)

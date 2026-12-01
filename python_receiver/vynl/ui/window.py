"""Borderless window chrome: native glass, minimize/zoom, and drag gestures."""
import sys

from ..assets import bundled_asset

# Groups every VYNL window under one taskbar button with VYNL's own icon
# instead of python.exe/pythonw.exe. Must match nothing else on the system.
WINDOWS_APP_USER_MODEL_ID = "VYNL.Receiver.NowPlaying"


def set_windows_app_user_model_id():
    """Set the process AppUserModelID (Windows only; harmless elsewhere)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            WINDOWS_APP_USER_MODEL_ID)
        return True
    except Exception:
        return False


class WindowChromeMixin:
    def _build_window_controls(self):
        for x, color, tag, command in (
                (22, "#ff5f57", "window-close", self.close),
                (46, "#febc2e", "window-minimize", self._minimize_window),
                (70, "#28c840", "window-zoom", self._toggle_window_zoom)):
            self.hero.create_oval(
                x - 6, 16, x + 6, 28, fill=color, outline="", width=0,
                tags=("window-control", tag))
            self.hero.tag_bind(tag, "<Button-1>", lambda _event, fn=command: fn())
            self.hero.tag_bind(tag, "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
            self.hero.tag_bind(tag, "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))

    def _configure_macos_glass(self, attempt=0):
        """Install native vibrancy and rounded clipping behind the Tk canvas."""
        try:
            import AppKit

            window = next((candidate for candidate in AppKit.NSApp().windows()
                           if candidate.title() == "VYNL Now Playing"), None)
            if window is None:
                if attempt < 20:
                    self.root.after(50, lambda: self._configure_macos_glass(attempt + 1))
                return
            window.setOpaque_(False)
            window.setBackgroundColor_(AppKit.NSColor.clearColor())
            window.setHasShadow_(True)
            tk_content = window.contentView()
            tk_content.setWantsLayer_(True)
            content_layer = tk_content.layer()
            content_layer.setCornerRadius_(28.0)
            content_layer.setMasksToBounds_(True)
            content_layer.setAllowsEdgeAntialiasing_(True)
            content_layer.setContentsScale_(window.backingScaleFactor())
            if content_layer.respondsToSelector_("setCornerCurve:"):
                content_layer.setCornerCurve_("continuous")
            # Tk draws directly into TKContentView (it has no child view that a
            # visual-effect view can sit beneath). Use a borderless child
            # window behind Tk instead; this preserves Tk's responder/KVO
            # ownership while giving transparent pixels true vibrancy.
            background_window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                window.frame(), AppKit.NSWindowStyleMaskBorderless,
                AppKit.NSBackingStoreBuffered, False)
            background_window.setOpaque_(False)
            background_window.setBackgroundColor_(AppKit.NSColor.clearColor())
            background_window.setIgnoresMouseEvents_(True)
            background_window.setHasShadow_(False)
            effect = AppKit.NSVisualEffectView.alloc().initWithFrame_(
                ((0, 0), (window.frame().size.width, window.frame().size.height)))
            effect.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
            effect.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
            effect.setMaterial_(AppKit.NSVisualEffectMaterialUnderWindowBackground)
            effect.setState_(AppKit.NSVisualEffectStateActive)
            effect.setWantsLayer_(True)
            effect_layer = effect.layer()
            effect_layer.setCornerRadius_(28.0)
            effect_layer.setMasksToBounds_(True)
            effect_layer.setAllowsEdgeAntialiasing_(True)
            effect_layer.setContentsScale_(window.backingScaleFactor())
            if effect_layer.respondsToSelector_("setCornerCurve:"):
                effect_layer.setCornerCurve_("continuous")
            background_window.setContentView_(effect)
            backdrop = AppKit.NSImageView.alloc().initWithFrame_(effect.bounds())
            backdrop.setAutoresizingMask_(AppKit.NSViewWidthSizable |
                                           AppKit.NSViewHeightSizable)
            backdrop.setImageScaling_(AppKit.NSImageScaleAxesIndependently)
            backdrop.setHidden_(True)
            effect.addSubview_(backdrop)
            # The lyrics album-color field is a pre-rendered bitmap in an image
            # view (see lyrics_page.render_gradient_field). A CAGradientLayer
            # needs CGColor handles, which PyObjC only bridges cleanly with
            # pyobjc-framework-Quartz installed.
            gradient_view = AppKit.NSImageView.alloc().initWithFrame_(effect.bounds())
            gradient_view.setAutoresizingMask_(AppKit.NSViewWidthSizable |
                                                 AppKit.NSViewHeightSizable)
            gradient_view.setImageScaling_(AppKit.NSImageScaleAxesIndependently)
            gradient_view.setAlphaValue_(0.62)
            gradient_view.setHidden_(True)
            effect.addSubview_(gradient_view)
            lyrics_cover_view = AppKit.NSImageView.alloc().initWithFrame_(
                ((46, 56), (58, 58)))
            lyrics_cover_view.setImageScaling_(AppKit.NSImageScaleAxesIndependently)
            placeholder_image = AppKit.NSImage.alloc().initWithContentsOfFile_(
                bundled_asset("vynl-app-icon.png"))
            lyrics_cover_view.setImage_(placeholder_image)
            lyrics_cover_view.setHidden_(True)
            effect.addSubview_(lyrics_cover_view)
            window.addChildWindow_ordered_(background_window, AppKit.NSWindowBelow)
            background_window.orderFront_(None)
            self.macos_window = window
            self.macos_tk_content = tk_content
            self.macos_background_window = background_window
            self.macos_glass_effect = effect
            self.macos_background_view = backdrop
            self.macos_gradient_view = gradient_view
            self.macos_gradient_palette = None
            self.macos_lyrics_cover_view = lyrics_cover_view
            self.macos_lyrics_placeholder_image = placeholder_image
            # The native child view is created after Tk's first layout pass.
            # Run one layout now so the cover uses the top-left header position
            # instead of AppKit's default bottom-left coordinate.
            self._layout_hero()
        except Exception as exc:
            # Visual polish must never prevent the audio receiver from opening.
            self.macos_glass_effect = None
            print(f"VYNL glass unavailable: {exc}", file=sys.stderr)

    def _configure_windows_window(self):
        """Configure native Windows taskbar integration, dark mode, and Win11 rounded corners."""
        if sys.platform != "win32":
            return
        try:
            import ctypes

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            if not hwnd:
                hwnd = self.root.winfo_id()

            # Ensure borderless window appears in Windows Taskbar
            GWL_EXSTYLE = -20
            WS_EX_APPWINDOW = 0x00040000
            WS_EX_TOOLWINDOW = 0x00000080
            ex_style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ex_style = (ex_style | WS_EX_APPWINDOW) & ~WS_EX_TOOLWINDOW
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style)

            # Immersive Dark Mode
            DWMWA_USE_IMMERSIVE_DARK_MODE = 20
            dark = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(dark), ctypes.sizeof(dark))

            # Windows 11 rounded window corners
            DWMWA_WINDOW_CORNER_PREFERENCE = 33
            DWMWCP_ROUND = 2
            corner = ctypes.c_int(DWMWCP_ROUND)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_WINDOW_CORNER_PREFERENCE,
                ctypes.byref(corner), ctypes.sizeof(corner))
        except Exception:
            pass

    def _minimize_window(self):
        if sys.platform == "win32":
            try:
                import ctypes
                hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
                # SW_MINIMIZE = 6
                ctypes.windll.user32.ShowWindow(hwnd, 6)
                return
            except Exception:
                pass
        if sys.platform not in ("darwin", "win32"):
            self.root.iconify()
            return
        self.root.overrideredirect(False)
        self.root.iconify()

        def restore_borderless(_event=None):
            if self.root.state() == "normal":
                self.root.overrideredirect(True)
                self.root.unbind("<Map>", binding)

        binding = self.root.bind("<Map>", restore_borderless, add="+")

    def _toggle_window_zoom(self):
        if self.window_zoom_geometry is None:
            self.window_zoom_geometry = self.root.geometry()
            width = self.root.winfo_screenwidth()
            if sys.platform == "darwin":
                height = self.root.winfo_screenheight() - 28
                self.root.geometry(f"{width}x{height}+0+28")
            elif sys.platform == "win32":
                height = self.root.winfo_screenheight() - 48
                self.root.geometry(f"{width}x{height}+0+0")
            else:
                height = self.root.winfo_screenheight()
                self.root.geometry(f"{width}x{height}+0+0")
        else:
            self.root.geometry(self.window_zoom_geometry)
            self.window_zoom_geometry = None

    def _start_window_gesture(self, event):
        # A borderless Tk window can be frontmost without owning keyboard
        # focus. Reclaim it on every click so F-to-follow is dependable.
        self.hero.focus_force()
        width, height = self.hero.winfo_width(), self.hero.winfo_height()
        if event.x >= width - 16 and event.y >= height - 16:
            mode = "resize"
        elif event.y <= 38 and event.x > 88:
            mode = "move"
        else:
            return
        self.window_gesture = (
            mode, event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y(),
            width, height)

    def _continue_window_gesture(self, event):
        if self.window_gesture is None:
            return
        mode, start_x, start_y, window_x, window_y, width, height = self.window_gesture
        dx, dy = event.x_root - start_x, event.y_root - start_y
        if mode == "move":
            self.root.geometry(f"+{window_x + dx}+{window_y + dy}")
        else:
            self.root.geometry(f"{max(560, width + dx)}x{max(520, height + dy)}")

    def _end_window_gesture(self, _event):
        self.window_gesture = None

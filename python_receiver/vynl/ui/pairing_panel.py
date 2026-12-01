"""Settings > Pair with VYNL: code entry, knob confirmation, forget, HA token.

The flow follows contract §2.3 through :mod:`vynl.core.pairing`. Every
blocking step (``start_pairing``, ``PairingSession.confirm``, ``cancel``,
``forget_pairing``) runs on the ``"pairing"`` worker lane or the background
pool; results come back through ``tasks.drain`` / ``messages`` on the Tk
thread. Each attempt carries a token so a cancelled or superseded attempt can
never update the panel. Only the pairing fingerprint is ever shown; the Home
Assistant bearer goes to the clipboard and nowhere else.
"""
import time

from ..core.pairing import MESSAGES, default_pairing_path, forget_pairing, start_pairing
from ..integrations.device_api import DeviceApi
from .drawing import rounded_rect_points

CODE_LENGTH = 6
FORGET_CONFIRM_S = 4.0
PAIRING_TERMINAL = ("paired", "failed")

STEP_TEXT = {
    "intro": ("On VYNL open Settings > Pairing > Pair Receiver.\n"
              "When the display shows PAIRING, click Start pairing."),
    "connecting": "Contacting VYNL…",
    "enter_code": "Type the 6-digit code shown on the VYNL display.",
    "confirming": "Checking the code…",
    "awaiting_button": "Press the knob on VYNL to confirm.",
}
PRIMARY_LABEL = {"intro": "START PAIRING", "enter_code": "CONFIRM CODE",
                 "paired": "DONE", "failed": "TRY AGAIN"}


class PairingPanelMixin:
    pairing_step = None
    pairing_session = None
    pairing_token = None
    pairing_code = ""
    pairing_message = ""
    forget_armed_until = 0.0

    # ---- build / layout --------------------------------------------------
    def _build_pairing_panel(self):
        tag = ("pairing-panel",)
        hidden = {"state": "hidden", "tags": tag}
        self.pairing_card = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=24,
            fill="#25262b", outline="#3d3e45", width=1, **hidden)
        self.pairing_title = self.hero.create_text(
            0, 0, text="PAIR WITH VYNL", anchor="nw", fill="#ffffff",
            font=("Helvetica", 10, "bold"), **hidden)
        self.pairing_body = self.hero.create_text(
            0, 0, text="", anchor="nw", fill="#d7d4dc", font=("Helvetica", 11), **hidden)
        self.pairing_boxes = []
        for _ in range(CODE_LENGTH):
            box = self.hero.create_polygon(
                rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=16,
                fill="#202127", outline="#414249", width=1, **hidden)
            digit = self.hero.create_text(0, 0, text="", fill="#ffffff",
                                          font=("Helvetica", 22, "bold"), **hidden)
            self.pairing_boxes.append((box, digit))
        self.pairing_status_item = self.hero.create_text(
            0, 0, text="", anchor="nw", fill="#aaa6af", font=("Helvetica", 10), **hidden)
        self.pairing_buttons = {}
        self._pairing_button("primary", self._pairing_primary, accent=True)
        self._pairing_button("secondary", self.cancel_pairing)

    def _pairing_button(self, name, command, accent=False):
        button_tag = f"pairing-action-{name}"
        rectangle = self.hero.create_polygon(
            rounded_rect_points(0, 0, 1, 1, 0), smooth=True, splinesteps=18,
            fill="#ecebf0" if accent else "#2e2f36",
            outline="#ecebf0" if accent else "#4a4b53", width=1, state="hidden",
            tags=("pairing-panel", button_tag))
        label = self.hero.create_text(
            0, 0, text="", fill="#17181d" if accent else "#f5f3f7",
            font=("Helvetica", 9, "bold"), state="hidden", tags=("pairing-panel", button_tag))
        self.hero.tag_bind(button_tag, "<Button-1>", lambda _event: command())
        self.hero.tag_bind(button_tag, "<Enter>", lambda _event: self.hero.configure(cursor="hand2"))
        self.hero.tag_bind(button_tag, "<Leave>", lambda _event: self.hero.configure(cursor="arrow"))
        self.pairing_buttons[name] = (rectangle, label)

    def _layout_pairing_panel(self, left, top, right, bottom):
        # The card hugs its content (instructions, code, status, actions)
        # instead of stretching over the whole settings area.
        bottom = min(bottom, top + 290)
        self.hero.coords(self.pairing_card, *rounded_rect_points(left, top, right, bottom, 18))
        inner = left + 22
        self.hero.coords(self.pairing_title, inner, top + 20)
        self.hero.coords(self.pairing_body, inner, top + 46)
        self.hero.itemconfigure(self.pairing_body, width=max(200, right - left - 44))
        size, gap = 44, 10
        total = CODE_LENGTH * size + (CODE_LENGTH - 1) * gap
        start = (left + right - total) / 2
        box_top = top + 104
        for index, (box, digit) in enumerate(self.pairing_boxes):
            x = start + index * (size + gap)
            self.hero.coords(box, *rounded_rect_points(x, box_top, x + size, box_top + 52, 12))
            self.hero.coords(digit, x + size / 2, box_top + 26)
        self.hero.coords(self.pairing_status_item, inner, box_top + 68)
        self.hero.itemconfigure(self.pairing_status_item, width=max(200, right - left - 44))
        button_bottom = bottom - 20
        button_top = button_bottom - 34
        width, gap = 150, 10
        self._place_pairing_button("primary", right - 22 - width, button_top, right - 22,
                                   button_bottom)
        self._place_pairing_button("secondary", right - 22 - 2 * width - gap, button_top,
                                   right - 22 - width - gap, button_bottom)

    def _place_pairing_button(self, name, left, top, right, bottom):
        rectangle, label = self.pairing_buttons[name]
        self.hero.coords(rectangle, *rounded_rect_points(left, top, right, bottom, 12))
        self.hero.coords(label, (left + right) / 2, (top + bottom) / 2)

    # ---- rendering -----------------------------------------------------------
    def _pairing_panel_visible(self):
        return self.pairing_step is not None and getattr(self, "settings_page_open", False)

    def _render_pairing_panel(self):
        if not hasattr(self, "pairing_card"):
            return
        if getattr(self, "page_animating", False):
            return  # re-rendered when the settings transition finishes
        visible = self._pairing_panel_visible()
        rows_state = "hidden" if visible else (
            "normal" if getattr(self, "settings_page_open", False) else "hidden")
        self.hero.itemconfigure("settings-rows", state=rows_state)
        if not visible:
            self.hero.itemconfigure("pairing-panel", state="hidden")
            return
        step = self.pairing_step
        for item in (self.pairing_card, self.pairing_title, self.pairing_body,
                     self.pairing_status_item):
            self.hero.itemconfigure(item, state="normal")
        if step == "paired":
            fingerprint = self.pairing_record.fingerprint if self.pairing_record else "?"
            body = (f"Paired. Fingerprint {fingerprint}\n"
                    "VYNL now streams only to receivers paired with it.")
        elif step == "failed":
            body = self.pairing_message or MESSAGES["failed"]
        else:
            body = STEP_TEXT.get(step, "")
        self.hero.itemconfigure(self.pairing_body, text=body,
                                fill="#f0bac0" if step == "failed" else "#d7d4dc")
        show_code = step in ("enter_code", "confirming", "awaiting_button")
        for index, (box, digit) in enumerate(self.pairing_boxes):
            state = "normal" if show_code else "hidden"
            active = step == "enter_code" and index == len(self.pairing_code)
            self.hero.itemconfigure(box, state=state,
                                    outline="#b9f5c7" if active else "#414249")
            text = self.pairing_code[index] if index < len(self.pairing_code) else ""
            self.hero.itemconfigure(digit, state=state, text=text,
                                    fill="#aaa6af" if step == "awaiting_button" else "#ffffff")
        self.hero.itemconfigure(self.pairing_status_item, text=self.pairing_message
                                if step not in ("failed",) else "")
        primary = PRIMARY_LABEL.get(step)
        rectangle, label = self.pairing_buttons["primary"]
        self.hero.itemconfigure(rectangle, state="normal" if primary else "hidden")
        self.hero.itemconfigure(label, state="normal" if primary else "hidden", text=primary or "")
        rectangle, label = self.pairing_buttons["secondary"]
        secondary = None if step == "paired" else ("CLOSE" if step == "failed" else "CANCEL")
        self.hero.itemconfigure(rectangle, state="normal" if secondary else "hidden")
        self.hero.itemconfigure(label, state="normal" if secondary else "hidden",
                                text=secondary or "")
        self.hero.tag_raise("pairing-panel")

    def _set_pairing_step(self, step, message=""):
        self.pairing_step = step
        self.pairing_message = message
        self._render_pairing_panel()

    # ---- flow (Tk thread) ------------------------------------------------------
    def pairing_path(self):
        engine = getattr(self, "receiver_engine", None)
        return getattr(engine, "pairing_path", None) or default_pairing_path()

    def open_pairing(self):
        """Settings > Pair with VYNL: show the instructions step."""
        if self.pairing_step not in (None, "paired", "failed"):
            return
        if not getattr(self, "settings_page_open", False):
            self.open_settings()
        self.pairing_code = ""
        self._set_pairing_step("intro")

    def _pairing_primary(self):
        step = self.pairing_step
        if step in ("intro", "failed"):
            self.start_pairing_session()
        elif step == "enter_code":
            self.submit_pairing_code()
        elif step == "paired":
            self.close_pairing()

    def pairing_device_ip(self):
        """Where to pair/forget: the engine's peer, else a VYNL that answered
        but no longer accepts this Mac (Forget All / paired elsewhere), else
        the last known IP from pairing.json, else ``--device``."""
        ip = getattr(self, "peer_ip", None)
        if ip:
            return ip
        engine = getattr(self, "receiver_engine", None)
        if engine is not None:
            try:
                ip = engine.device_ip_hint()
            except Exception:
                ip = None
            if ip:
                return ip
        record = getattr(self, "pairing_record", None)
        return (record.last_ip if record is not None else None) or getattr(self, "device", None)

    def start_pairing_session(self):
        ip = self.pairing_device_ip()
        if not ip:
            self._set_pairing_step("failed", "VYNL not found yet. Make sure it is on and "
                                             "connected to this network, then try again.")
            return
        token = object()
        self.pairing_token = token
        self.pairing_session = None
        self.pairing_code = ""
        self._set_pairing_step("connecting")
        submitted = self.tasks.submit_latest(
            "pairing", start_pairing, self._http_host(ip), None, self.pairing_path(),
            on_result=lambda session, t=token: self._pairing_started(t, session),
            on_error=lambda _exc, t=token: self._pairing_failed(t, MESSAGES["failed"]))
        if not submitted:
            self._set_pairing_step("failed", MESSAGES["failed"])

    def _pairing_started(self, token, session):
        if token is not self.pairing_token:
            if session.step == "enter_code":
                self.tasks.submit(session.cancel)   # superseded: close the device window
            return
        self.pairing_session = session
        if session.step == "enter_code":
            self._set_pairing_step("enter_code")
        else:
            self._set_pairing_step("failed", session.message or MESSAGES["failed"])

    def _pairing_failed(self, token, message):
        if token is self.pairing_token:
            self._set_pairing_step("failed", message)

    def pairing_type(self, char):
        """Keyboard digit (or a pasted code) during code entry."""
        if self.pairing_step != "enter_code":
            return False
        for value in str(char):
            if value.isdigit() and len(self.pairing_code) < CODE_LENGTH:
                self.pairing_code += value
        self.pairing_message = ""
        self._render_pairing_panel()
        if len(self.pairing_code) == CODE_LENGTH:
            self.submit_pairing_code()
        return True

    def pairing_backspace(self):
        if self.pairing_step != "enter_code":
            return False
        self.pairing_code = self.pairing_code[:-1]
        self._render_pairing_panel()
        return True

    def submit_pairing_code(self):
        if self.pairing_step != "enter_code" or self.pairing_session is None:
            return
        if len(self.pairing_code) != CODE_LENGTH:
            self._set_pairing_step("enter_code", MESSAGES["bad_code"])
            return
        session, token, code = self.pairing_session, self.pairing_token, self.pairing_code
        self._set_pairing_step("confirming")

        def awaiting_button(result, t=token):
            # Worker thread: hand the progress step to the Tk poll loop.
            self.messages.put(("pairing-progress", (t, result.message)))

        submitted = self.tasks.submit_latest(
            "pairing", session.confirm, code, awaiting_button,
            on_result=lambda result, t=token: self._pairing_finished(t, result),
            on_error=lambda _exc, t=token: self._pairing_failed(t, MESSAGES["failed"]))
        if not submitted:
            self._set_pairing_step("failed", MESSAGES["failed"])

    def _pairing_progress(self, token, _message):
        if token is self.pairing_token and self.pairing_step == "confirming":
            self._set_pairing_step("awaiting_button")

    def _pairing_finished(self, token, result):
        if token is not self.pairing_token:
            return
        session = self.pairing_session
        if result.error == "bad_code" and session is not None and session.step == "enter_code":
            self.pairing_code = ""
            self._set_pairing_step("enter_code", result.message)
            return
        record = session.record if session is not None else None
        if result.state == "paired" and record is not None:
            self._apply_pairing(record)
            note = "" if result.ok else result.message   # e.g. save_failed
            self._set_pairing_step("paired", note)
            self.hero.itemconfigure(self.status,
                                    text=f"Paired with VYNL • fingerprint {record.fingerprint}")
            return
        self._set_pairing_step("failed", result.message or MESSAGES["failed"])

    def _apply_pairing(self, record):
        self.pairing_record = record
        engine = getattr(self, "receiver_engine", None)
        if engine is not None:
            engine.set_pairing(record)
        if hasattr(self, "speakers_applied"):
            self.speakers_applied.clear()
            self.speakers_dirty = True
        self._refresh_settings_labels()

    def cancel_pairing(self):
        """Cancel/close from any step; the device window is closed off-thread."""
        session = self.pairing_session
        self.pairing_token = None
        self.pairing_session = None
        if session is not None and session.step not in ("paired", "failed", "cancelled"):
            if not self.tasks.submit(session.cancel):
                session._cancel.set()  # pool full: at least stop the knob wait
        self.close_pairing()

    def close_pairing(self):
        self.pairing_step = None
        self.pairing_code = ""
        self.pairing_message = ""
        self._render_pairing_panel()
        self._refresh_settings_labels()

    def _pairing_key(self, event):
        if self.pairing_step != "enter_code":
            return None
        if event.keysym in ("BackSpace", "Delete"):
            self.pairing_backspace()
            return "break"
        if event.keysym == "KP_Enter":
            self.submit_pairing_code()
            return "break"
        if event.char and event.char.isdigit():
            self.pairing_type(event.char)
            return "break"
        return None

    # ---- forget / Home Assistant token -------------------------------------------
    def forget_pairing_clicked(self):
        record = self.pairing_record
        if record is None:
            self.hero.itemconfigure(self.status, text="This Mac is not paired with VYNL")
            return
        now = time.monotonic()
        if now >= self.forget_armed_until:
            # Destructive: require a second click within a few seconds.
            self.forget_armed_until = now + FORGET_CONFIRM_S
            self._refresh_settings_labels()
            self.root.after(int(FORGET_CONFIRM_S * 1000) + 50, self._refresh_settings_labels)
            return
        self.forget_armed_until = 0.0
        host = self._http_host(self.pairing_device_ip())
        api = DeviceApi(host, record.bearer) if host else None
        self._apply_pairing(None)
        self.hero.itemconfigure(self.status, text="Forgetting pairing…")
        if not self.tasks.submit(forget_pairing, self.pairing_path(), api,
                                 on_result=self._pairing_forgotten,
                                 on_error=lambda exc: self.hero.itemconfigure(
                                     self.status, text=f"Could not remove pairing file: {exc}")):
            self.hero.itemconfigure(self.status, text="Busy • try Forget pairing again")

    def _pairing_forgotten(self, outcome):
        _removed, device_result = outcome
        if device_result is not None and device_result.ok:
            text = "Pairing forgotten • VYNL removed this Mac"
        elif device_result is not None:
            text = ("Pairing forgotten on this Mac • VYNL did not confirm "
                    "(use Forget All on VYNL if needed)")
        else:
            text = "Pairing forgotten on this Mac"
        self.hero.itemconfigure(self.status, text=text)
        self._refresh_settings_labels()

    def copy_home_assistant_token(self):
        record = self.pairing_record
        if record is None:
            self.hero.itemconfigure(self.status,
                                    text="Pair with VYNL first to get a Home Assistant token")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(record.bearer)
        except Exception:
            self.hero.itemconfigure(self.status, text="Could not access the clipboard")
            return
        self.hero.itemconfigure(
            self.status, text=f"Home Assistant token copied • fingerprint {record.fingerprint}")

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import customtkinter as ctk
from customtkinter.windows.widgets.appearance_mode.appearance_mode_tracker import AppearanceModeTracker

from ctk_app import CARD, INK, PAPER, SIDE, InterpreterWindow
from interpreter import HistoryStore


class SystemAppearanceTests(unittest.TestCase):
    def test_dark_and_light_follow_system_without_recreating_the_view(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("ctk_app.sd.query_devices", return_value=[]),
            patch("ctk_app.keyring.get_password", return_value=None),
            patch("customtkinter.windows.widgets.appearance_mode.appearance_mode_tracker.darkdetect.theme",
                  return_value="Light") as theme,
        ):
            AppearanceModeTracker.init_appearance_mode()
            store = HistoryStore(Path(directory) / "fixture.sqlite3")
            store.set_preference("overlay", "1")
            sid = store.begin("fixture")
            store.append(sid, 100, 105, "Testing dark and light", "深色与浅色")
            store.end(sid)
            app = InterpreterWindow(store)
            try:
                app.update()
                app.select_session(sid)
                app.toggle_settings()
                app.update()
                transcript = app.transcript
                settings_page = app.settings_page
                for mode, dark in (("Light", False), ("Dark", True), ("Light", False)):
                    theme.return_value = mode
                    AppearanceModeTracker.init_appearance_mode()
                    app._refresh_system_theme()
                    app.update_idletasks()
                    self.assertEqual(ctk.get_appearance_mode(), mode)
                    self.assertEqual(app.cget("bg"), PAPER[dark])
                    self.assertEqual(transcript.cget("background"), PAPER[dark])
                    self.assertEqual(transcript.tag_cget("translation", "foreground"), INK[dark])
                    self.assertEqual(app.orb.cget("background"), PAPER[dark])
                    self.assertEqual(app.side._apply_appearance_mode(app.side.cget("fg_color")), SIDE[dark])
                    self.assertEqual(app.overlay_caption.body.cget("background"), CARD[dark])
                    if app.title_strip is not None:
                        self.assertEqual(app.title_strip.cget("background"), app.title_strip.BACKGROUND[dark])
                    self.assertIs(app.transcript, transcript)
                    self.assertIs(app.settings_page, settings_page)
                    self.assertEqual(app.view_id, sid)
                    self.assertIn("深色与浅色", transcript.get("1.0", "end"))
            finally:
                for callback in app.tk.splitlist(app.tk.call("after", "info")):
                    app.after_cancel(callback)
                app.destroy()

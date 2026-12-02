import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

from ctk_app import FONT, InterpreterWindow, monitor_work_area
from interpreter import HistoryStore


class OverlayCaptionTests(unittest.TestCase):
    def test_wrapped_segment_and_persistent_right_click_visibility(self):
        with tempfile.TemporaryDirectory() as folder, patch("ctk_app.sd.query_devices", return_value=[]):
            store = HistoryStore(Path(folder) / "test.db")
            app = InterpreterWindow(store)
            try:
                app.update()
                orb = app.float_canvas
                caption = app.overlay_caption
                self.assertFalse(caption.winfo_ismapped())

                def caption_action(index=0):
                    orb.event_generate("<ButtonRelease-3>", x=10, y=10,
                                       rootx=orb.winfo_rootx() + 10, rooty=orb.winfo_rooty() + 10)
                    app.update()
                    card, = app.overlay_menu.winfo_children()
                    return [button for button in card.winfo_children() if hasattr(button, "invoke")][index]

                def click_caption_action(action, *, move_focus=False):
                    menu = app.overlay_menu
                    if move_focus:
                        app.focus_force()
                        app.update()
                    self.assertIs(app.overlay_menu, menu)
                    # Click the row away from its text, even if the grab targets the popup itself.
                    x = action.winfo_rootx() + action.winfo_width() - 12
                    y = action.winfo_rooty() + action.winfo_height() // 2
                    menu.event_generate("<ButtonRelease-1>", rootx=x, rooty=y)
                    self.assertIsNone(app.overlay_menu)

                segment = "This sentence tests subtitle wrapping. " * 14 + "The complete translation stays in one card."
                app._show_overlay_translation(segment)
                app.update()
                body = caption.body
                self.assertEqual(body.cget("text"), segment)
                self.assertGreater(body.winfo_height(), 2 * round(caption.FONT_SIZE * caption.scale))
                self.assertEqual(body.cget("font"), f"{{{FONT}}} {-round(caption.FONT_SIZE * caption.scale)}")
                self.assertEqual(body.winfo_height(), body.winfo_reqheight())
                self.assertTrue(
                    caption.winfo_rooty() >= orb.winfo_rooty() + orb.winfo_height()
                    or caption.winfo_rooty() + caption.winfo_height() <= orb.winfo_rooty()
                )
                left, top, right, bottom = monitor_work_area(app, app.ball_position)
                self.assertGreaterEqual(app.overlay.winfo_rootx(), left)
                self.assertGreaterEqual(app.overlay.winfo_rooty(), top)
                self.assertLessEqual(app.overlay.winfo_rootx() + app.overlay.winfo_width(), right)
                self.assertLessEqual(app.overlay.winfo_rooty() + app.overlay.winfo_height(), bottom)

                action = caption_action()
                self.assertEqual(action.cget("text"), "隐藏字幕")
                click_caption_action(action, move_focus=True)
                app.update()
                self.assertFalse(caption.winfo_ismapped())
                self.assertTrue(orb.winfo_ismapped())
                self.assertEqual(store.preference("overlay_caption", "1"), "0")

                app._show_overlay_translation("Next translation", "下一段原文")
                app.update()
                self.assertFalse(caption.winfo_ismapped())
                action = caption_action()
                self.assertEqual(action.cget("text"), "显示字幕")
                click_caption_action(action)
                app.update()
                self.assertTrue(caption.winfo_ismapped())
                self.assertEqual(body.cget("text"), "Next translation")
                self.assertEqual(store.preference("overlay_caption", "0"), "1")

                action = caption_action(1)
                self.assertEqual(action.cget("text"), "切换到中文字幕")
                click_caption_action(action)
                app.update()
                self.assertEqual(body.cget("text"), "下一段原文")
                self.assertEqual(store.preference("overlay_caption_language", "en"), "zh")

                app._show_overlay_translation("这是下一段译文", "This is the next original segment.")
                self.assertEqual(body.cget("text"), "这是下一段译文")
                action = caption_action(1)
                self.assertEqual(action.cget("text"), "切换到英文字幕")
                click_caption_action(action)
                app.update()
                self.assertEqual(body.cget("text"), "This is the next original segment.")

                app._show_overlay_translation("")
                app.update()
                self.assertFalse(caption.winfo_ismapped())
            finally:
                app.close_overlay()
                for callback in app.tk.splitlist(app.tk.call("after", "info")):
                    app.after_cancel(callback)
                app.destroy()


    def test_caption_width_follows_text_and_wraps_without_moving_the_ball(self):
        with tempfile.TemporaryDirectory() as folder, patch("ctk_app.sd.query_devices", return_value=[]):
            store = HistoryStore(Path(folder) / "test.db")
            app = InterpreterWindow(store)
            try:
                app.update()
                orb, caption = app.float_canvas, app.overlay_caption
                origin = (orb.winfo_rootx(), orb.winfo_rooty())
                app._show_overlay_translation("", "谢谢。", transcript_only=True)
                app.update()
                short_width, short_height = caption.winfo_width(), caption.winfo_height()
                self.assertLess(short_width, round(110 * caption.scale))
                self.assertEqual(int(caption.body.cget("wraplength")), 0)
                self.assertEqual((orb.winfo_rootx(), orb.winfo_rooty()), origin)

                text = "This caption should increase its height and wrap before it gets too wide. " * 4
                app._show_overlay_translation("", text, transcript_only=True)
                app.update()
                self.assertEqual(caption.body.cget("text"), text.strip())
                self.assertLessEqual(caption.winfo_width(), round(caption.MAX_WIDTH * caption.scale) + 1)
                self.assertGreater(caption.winfo_height(), 3 * short_height)
                self.assertEqual((orb.winfo_rootx(), orb.winfo_rooty()), origin)

                left, top, right, bottom = monitor_work_area(app, app.ball_position)
                anchor = (right - orb.winfo_width() - 8, bottom - orb.winfo_height() - 8)
                app.ball_position = app._place_overlay(*anchor)
                app.update()
                self.assertEqual((orb.winfo_rootx(), orb.winfo_rooty()), anchor)
                self.assertLessEqual(caption.winfo_rooty() + caption.winfo_height(), anchor[1])
                self.assertGreaterEqual(caption.winfo_rooty(), top)
                self.assertGreaterEqual(caption.winfo_rootx(), left)
                self.assertLessEqual(caption.winfo_rootx() + caption.winfo_width(), right)
            finally:
                app.close_overlay()
                for callback in app.tk.splitlist(app.tk.call("after", "info")):
                    app.after_cancel(callback)
                app.destroy()

    def test_popup_recording_controls_share_main_window_preferences(self):
        with tempfile.TemporaryDirectory() as folder, patch("ctk_app.sd.query_devices", return_value=[]):
            store = HistoryStore(Path(folder) / "test.db")
            app = InterpreterWindow(store)
            try:
                app.update()
                orb = app.float_canvas
                orb.event_generate("<ButtonRelease-3>", x=10, y=10,
                                   rootx=orb.winfo_rootx() + 10, rooty=orb.winfo_rooty() + 10)
                app.update()
                menu = app.overlay_menu
                sources, translation = app.overlay_recording_controls

                def click_via_grab(control):
                    x = control.winfo_rootx() + control.winfo_width() // 2
                    y = control.winfo_rooty() + control.winfo_height() // 2
                    menu.event_generate("<ButtonRelease-1>", rootx=x, rooty=y)
                    self.assertIs(app.overlay_menu, menu)

                self.assertEqual(sources.get(), app.source_control.get())
                system = next((item for item in sources.grid_slaves(row=0) if item.cget("text") == "系统声音"),
                              None)
                if system is not None:
                    click_via_grab(system)
                    self.assertEqual(app.source_control.get(), "系统声音")
                    self.assertEqual(store.preference("capture_source", ""), "system")
                    microphone = next(item for item in app.source_control.grid_slaves(row=0)
                                      if item.cget("text") == "麦克风")
                    microphone.invoke()
                    self.assertEqual(sources.get(), "麦克风")

                on_icon = app.translation_icons[True]
                off_icon = app.translation_icons[False]
                self.assertIs(translation.cget("image"), on_icon)
                self.assertEqual(on_icon.cget("size"), (36, 18))
                self.assertEqual(off_icon.cget("size"), (36, 18))
                on_image = on_icon.cget("light_image")
                off_image = off_icon.cget("light_image")
                self.assertEqual(on_image.getpixel((107, 35)), (51, 135, 111, 255))
                self.assertEqual(on_image.getpixel((35, 35)), (220, 239, 232, 255))
                self.assertEqual(off_image.getpixel((107, 35)), (233, 237, 242, 255))
                self.assertEqual(off_image.getpixel((35, 35)), (255, 255, 255, 255))
                # A native click on the label must toggle only once, even with the menu grab.
                toggle_label = next(child for child in translation.winfo_children()
                                    if child.winfo_class() == "Label")
                toggle_label.event_generate("<ButtonRelease-1>", x=1, y=1,
                                            rootx=toggle_label.winfo_rootx() + 1,
                                            rooty=toggle_label.winfo_rooty() + 1)
                self.assertIs(app.mode_control.cget("image"), off_icon)
                self.assertIs(translation.cget("image"), off_icon)
                self.assertFalse(app.translate_recording)
                self.assertEqual(store.preference("translate_recording", ""), "0")
                click_via_grab(translation)
                self.assertIs(app.mode_control.cget("image"), on_icon)
                self.assertIs(translation.cget("image"), on_icon)
                self.assertTrue(app.translate_recording)

                app.recording = True
                app._dock_state()
                self.assertEqual(sources.cget("state"), "normal")
                self.assertEqual(translation.cget("state"), "normal")
                app.recording = False
                app.start_request = SimpleNamespace(cancelled=Event())
                app._dock_state()
                self.assertEqual(sources.cget("state"), "disabled")
                self.assertEqual(translation.cget("state"), "disabled")
                click_via_grab(translation)
                self.assertIs(app.mode_control.cget("image"), on_icon)
                self.assertIs(translation.cget("image"), on_icon)
            finally:
                app.close_overlay()
                for callback in app.tk.splitlist(app.tk.call("after", "info")):
                    app.after_cancel(callback)
                app.destroy()

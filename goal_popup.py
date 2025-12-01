"""
Daily Goals Pop‑up (lower‑right) with reminders and AI planning help

Platform: Windows 10/11 (works cross‑platform, but positioning is tuned for Windows)

Quick start
-----------
1) Install Python 3.10+.
2) In a terminal:
   pip install PySide6 python-dateutil
   # Optional AI support:
   pip install openai
3) Save this file as goal_popup.py and run:
   python goal_popup.py

Optional: To run on login (Windows)
-----------------------------------
- Press Win+R → type `shell:startup` → press Enter.
- Create a shortcut in that folder pointing to:
python "C:\\path\\to\\goal_popup.py"
  (Add `--tray` at the end if you always want it to start hidden.)

Notes
-----
- Settings are stored in a local JSON file `goal_popup_config.json` next to the script.
- AI suggestions use OpenAI if `OPENAI_API_KEY` is set and the `openai` package is installed; otherwise it falls back to a local heuristic.
- All times are interpreted in your local system time. Use 24‑hour format (e.g., 07:30, 13:05).
- NEW: You can start minimized to the tray by default (checkbox in Settings) or with a `--tray` flag.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import re
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from datetime import datetime, timedelta, time as dtime
from typing import List, Optional

try:
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import Qt
except Exception as e:
    print("PySide6 is required: pip install PySide6")
    raise

# Optional: OpenAI for AI suggestions
OPENAI_AVAILABLE = False
try:
    import openai  # type: ignore
    OPENAI_AVAILABLE = True
except Exception:
    OPENAI_AVAILABLE = False

APP_NAME = "Daily Goals Pop‑up"
APP_KEY = "daily-goals-popup-singleton"
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "goal_popup_config.json")
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "goal_popup.log")
CLOCK_PNG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clock.png")


DEFAULT_CONFIG = {
    "goals_text": "",
    "reminder_times": ["12:00", "16:00"],
    "start_minimized": True,             # NEW: default to tray at launch
    "goals": [],  # list of {"text": str, "done": bool}
    "templates": {},  # name -> list of goal strings
    
}


def load_config() -> dict:
    if not os.path.exists(CONFIG_FILE):
        save_config(DEFAULT_CONFIG)
        return DEFAULT_CONFIG.copy()
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Backfill defaults
        for k, v in DEFAULT_CONFIG.items():
            data.setdefault(k, v)
        if not data.get("goals") and data.get("goals_text"):
            data["goals"] = [{"text": s.strip(" -\t•"), "done": False}
                     for s in data["goals_text"].splitlines() if s.strip()]
        # Migrate from old plain-text goals if needed
        if not data.get("goals") and data.get("goals_text"):
            data["goals"] = [{"text": s.strip(" -\t•"), "done": False}
                             for s in data["goals_text"].splitlines() if s.strip()]
        return data
    except Exception:
        return DEFAULT_CONFIG.copy()


def save_config(cfg: dict) -> None:
    try:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)  # atomic on Windows
    except Exception as e:
        log(f"Failed to save config: {e}")


def log(msg: str) -> None:
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
        if os.path.getsize(LOG_FILE) > 100_000:
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                lines = f.readlines()[-1000:]
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                f.writelines(lines)
    except Exception:
        pass


class PopupWindow(QtWidgets.QWidget):
    dismissed = QtCore.Signal()

    def __init__(self, goals_text: str, title: str = APP_NAME):
        super().__init__()
        self.setWindowFlags(
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground)

        # Card container
        card = QtWidgets.QFrame()
        card.setObjectName("card")
        card.setStyleSheet(
            """
            QFrame#card {
                background: #111315; border-radius: 14px; border: 1px solid #2a2f36;
            }
            QLabel#title { color: #e6e8ea; font-size: 14pt; font-weight: 600; }
            QTextEdit { background: #0c0e11; color: #e6e8ea; border: 1px solid #2a2f36; border-radius: 8px; }
            QPushButton { background: #1e293b; color: #dbe2ea; border: 1px solid #334155; border-radius: 8px; padding: 6px 10px; }
            QPushButton:hover { background: #0f172a; }
            QPushButton#dismiss { background: #374151; }
            """
        )

        layout = QtWidgets.QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        header = QtWidgets.QHBoxLayout()
        lbl = QtWidgets.QLabel(title)
        lbl.setObjectName("title")
        header.addWidget(lbl)
        header.addStretch()
        close_btn = QtWidgets.QPushButton("✕")
        close_btn.setFixedSize(28, 28)
        close_btn.clicked.connect(self._on_dismiss)
        header.addWidget(close_btn)
        layout.addLayout(header)

        self.text = QtWidgets.QTextEdit()
        self.text.setReadOnly(True)
        self.text.setPlainText(goals_text.strip() or "No goals set. Open settings to add goals.")
        self.text.setFixedWidth(360)
        self.text.setFixedHeight(140)
        layout.addWidget(self.text)

        btn_row = QtWidgets.QHBoxLayout()
        self.snooze5 = QtWidgets.QPushButton("Snooze 5m")
        self.snooze15 = QtWidgets.QPushButton("Snooze 15m")
        self.dismiss_btn = QtWidgets.QPushButton("Dismiss")
        self.dismiss_btn.setObjectName("dismiss")
        btn_row.addWidget(self.snooze5)
        btn_row.addWidget(self.snooze15)
        btn_row.addStretch()
        btn_row.addWidget(self.dismiss_btn)
        layout.addLayout(btn_row)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(card)

        self.snooze5.clicked.connect(lambda: self._snooze(minutes=5))
        self.snooze15.clicked.connect(lambda: self._snooze(minutes=15))
        self.dismiss_btn.clicked.connect(self._on_dismiss)

    def _snooze(self, minutes: int):
        self.hide()
        self.dismissed.emit()
        QtCore.QTimer.singleShot(minutes * 60 * 1000, self.show_in_corner)

    def _on_dismiss(self):
        self.hide()
        self.dismissed.emit()

    def show_in_corner(self):
        self._position_lower_right()
        self.show()

    def _position_lower_right(self):
        pos = QtGui.QCursor.pos()
        screen = QtGui.QGuiApplication.screenAt(pos) or QtGui.QGuiApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        self.adjustSize()
        x = geo.x() + geo.width() - self.width() - 20
        y = geo.y() + geo.height() - self.height() - 20
        self.move(x, y)

class FocusBanner(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        # Accept mouse input explicitly (important on Windows)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self.setWindowFlag(Qt.WindowTransparentForInput, False)
        self._user_hidden = False   # track if user dismissed during current session

        # Solid, bordered banner with white text
        self.setObjectName("focusBanner")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAutoFillBackground(True)
        self.setStyleSheet(
            "QWidget#focusBanner{background-color:#0c0e11;"
            "border:1px solid #2a2f36;border-radius:12px;}"
            "QLabel{color:#ffffff;font-size:22pt;font-weight:700;}"
        )
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        self.lbl = QtWidgets.QLabel()
        self.lbl.setTextFormat(Qt.RichText)
        self.lbl.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.lbl)
        # Clicking anywhere on the banner or label hides it for this session
        self.lbl.mousePressEvent = lambda e: (setattr(self, "_user_hidden", True), self.hide(), e.accept())

    def mousePressEvent(self, e: QtGui.QMouseEvent):
        self._user_hidden = True
        self.hide()
        e.accept()

    def set_text(self, text: str):
        self.lbl.setText(text)
        self.adjustSize()
        screen = QtGui.QGuiApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            self.move(geo.right() - self.width() - 20, geo.top() + 20)


class PlannerAI:
    @staticmethod
    def suggest(goals_text: str) -> str:
        goals = [g.strip(" -•\n\t") for g in goals_text.splitlines() if g.strip()]
        if not goals:
            return "Add 1–5 clear goals first; then click ‘Suggest plan’."

        # Try OpenAI if available
        if OPENAI_AVAILABLE and os.environ.get("OPENAI_API_KEY"):
            try:
                openai.api_key = os.environ["OPENAI_API_KEY"]
                prompt = (
                    "You are a pragmatic productivity coach. Turn each goal into a concise, stepwise plan "
                    "(≤4 steps each) using 90-minute focus blocks, with clear definitions of done. "
                    "Group related goals and propose a realistic day schedule. Goals:\n- "
                    + "\n- ".join(goals)
                )
                # Using chat.completions for broad compatibility
                resp = openai.chat.completions.create(
                    model="gpt-4o-mini",  # economical default; change as desired
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.4,
                )
                return resp.choices[0].message.content.strip()
            except Exception:
                pass  # Fall back to local heuristic

        # Heuristic suggestion if OpenAI is unavailable
        blocks = []
        start = datetime.now().replace(second=0, microsecond=0) + timedelta(minutes=5)
        for i, g in enumerate(goals, start=1):
            block_start = start + timedelta(minutes=90 * (i - 1))
            block_end = block_start + timedelta(minutes=90)
            blocks.append(f"{block_start:%H:%M}–{block_end:%H:%M}  Focus: {g}")
        plan = [
            "Execution plan (heuristic):",
            *blocks,
            "\nFor each goal: Define ‘done’, list 3 actions, remove blockers first (email, files, calendar).",
        ]
        return "\n".join(plan)


TIME_RE = re.compile(r'^\s*(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*$', re.I)

def parse_time_auto(s: str) -> Optional[dtime]:
    m = TIME_RE.match(s or '')
    if not m:
        return None
    h = int(m.group(1))
    mnt = int(m.group(2) or '0')
    ap = (m.group(3) or '').lower()
    if ap:
        if not (1 <= h <= 12):
            return None
        if ap == 'pm' and h != 12:
            h += 12
        if ap == 'am' and h == 12:
            h = 0
    if not (0 <= h <= 23 and 0 <= mnt <= 59):
        return None
    return dtime(h, mnt)

def format_hhmm(t: dtime) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, cfg: Optional[dict] = None):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setMinimumWidth(640)
        self.cfg = cfg or load_config()

        central = QtWidgets.QWidget()
        self.setCentralWidget(central)

        # Layouts
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        # Header row (no manual time field)
        hdr = QtWidgets.QHBoxLayout()

        # live clock (keep if you like it)
        self.clock_lbl = QtWidgets.QLabel(datetime.now().strftime("%H:%M:%S"))
        hdr.addWidget(self.clock_lbl)
        hdr.addSpacing(12)
        self.clock_timer = QtCore.QTimer(self)
        self.clock_timer.timeout.connect(lambda: self.clock_lbl.setText(datetime.now().strftime("%H:%M:%S")))
        self.clock_timer.start(1000)

        hdr.addStretch()

        root.addLayout(hdr)

        # Goals (checklist)
        goals_lbl = QtWidgets.QLabel("Today’s goals:")
        self.goals_list = QtWidgets.QListWidget()
        self.goals_list.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        for g in self.cfg.get("goals", []):
            it = QtWidgets.QListWidgetItem(g["text"])
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if g.get("done") else Qt.Unchecked)
            self.goals_list.addItem(it)
        self.goals_list.itemChanged.connect(lambda _item: self.save_only(False))

        g_row = QtWidgets.QHBoxLayout()
        self.goal_input = QtWidgets.QLineEdit()
        self.goal_input.setPlaceholderText("Add a goal and press +")
        g_add = QtWidgets.QPushButton("+");  g_add.clicked.connect(self.add_goal)
        g_del = QtWidgets.QPushButton("Remove selected");  g_del.clicked.connect(self.remove_selected_goals)
        g_row.addWidget(self.goal_input); g_row.addWidget(g_add); g_row.addWidget(g_del)

        root.addWidget(goals_lbl)
        root.addWidget(self.goals_list)
        root.addLayout(g_row)


    # Reminder times list
        rem_row = QtWidgets.QHBoxLayout()
        rem_col_left = QtWidgets.QVBoxLayout()
        rem_col_right = QtWidgets.QVBoxLayout()

        rem_lbl = QtWidgets.QLabel("Extra reminders (HH:MM):")
        self.rem_list = QtWidgets.QListWidget()
        for t in self.cfg.get("reminder_times", []):
            self.rem_list.addItem(t)
        rem_input_row = QtWidgets.QHBoxLayout()
        self.rem_input = QtWidgets.QLineEdit()
        self.rem_input.setPlaceholderText("13:30")
        self.rem_input.setFixedWidth(90)
        add_btn = QtWidgets.QPushButton("Add")
        add_btn.clicked.connect(self.add_reminder)
        del_btn = QtWidgets.QPushButton("Remove Selected")
        del_btn.clicked.connect(self.remove_selected_reminder)
        rem_input_row.addWidget(self.rem_input)
        rem_input_row.addWidget(add_btn)
        rem_input_row.addWidget(del_btn)
        rem_col_left.addWidget(rem_lbl)
        rem_col_left.addWidget(self.rem_list)
        rem_col_left.addLayout(rem_input_row)

        # AI panel
        ai_lbl = QtWidgets.QLabel("AI suggestions:")
        self.ai_out = QtWidgets.QTextEdit()
        self.ai_out.setReadOnly(True)
        self.ai_out.setPlaceholderText("Click ‘Suggest plan’ to generate a stepwise plan.")
        ai_btn = QtWidgets.QPushButton("Suggest plan")
        ai_btn.clicked.connect(self.run_ai)
        tpl_row = QtWidgets.QHBoxLayout()
        self.tpl_name = QtWidgets.QLineEdit(); self.tpl_name.setPlaceholderText("Template name")
        tpl_save = QtWidgets.QPushButton("Save template"); tpl_apply = QtWidgets.QPushButton("Apply template")
        tpl_save.clicked.connect(self.save_template); tpl_apply.clicked.connect(self.apply_template)
        tpl_row.addWidget(self.tpl_name); tpl_row.addWidget(tpl_save); tpl_row.addWidget(tpl_apply)
        rem_col_right.addLayout(tpl_row)
        rem_col_right.addWidget(ai_lbl)
        rem_col_right.addWidget(self.ai_out)
        rem_col_right.addWidget(ai_btn)

        # Focus timer controls (starts the big top-right countdown)
        ft_row = QtWidgets.QHBoxLayout()
        ft_row.addWidget(QtWidgets.QLabel("Focus timer:"))
        for mins in (25, 50, 90):
            b = QtWidgets.QPushButton(f"{mins}m")
            b.clicked.connect(lambda _=None, m=mins: self.start_focus(m))
            ft_row.addWidget(b)
        ft_row.addStretch()
        rem_col_right.addLayout(ft_row)


        rem_row.addLayout(rem_col_left, 1)
        rem_row.addLayout(rem_col_right, 2)
        root.addLayout(rem_row)

        # Bottom actions
        bottom = QtWidgets.QHBoxLayout()
        save_btn = QtWidgets.QPushButton("Save"); save_btn.clicked.connect(self.save_only)
        test_btn = QtWidgets.QPushButton("Test pop-up now"); test_btn.clicked.connect(self.test_popup)
        arch_btn = QtWidgets.QPushButton("Archive day"); arch_btn.clicked.connect(self.archive_today)
        bottom.addStretch()
        bottom.addWidget(save_btn)
        bottom.addWidget(test_btn)
        bottom.addWidget(arch_btn)
        root.addLayout(bottom)
        
        # somewhere near the end of __init__ after other widgets are set up:
        self.focus_banner = FocusBanner()   # NEW

        
    def save_template(self):
        name = self.tpl_name.text().strip()
        if not name:
            QtWidgets.QMessageBox.warning(self, APP_NAME, "Enter a template name."); return
        # Prefer the checklist (current UI); fall back to text area if present
        lines: List[str] = []
        if hasattr(self, "goals_list"):
            for i in range(self.goals_list.count()):
                txt = self.goals_list.item(i).text().strip()
                if txt:
                    lines.append(txt)
        elif hasattr(self, "goals_edit"):
            lines = [s.strip(" -\t•") for s in self.goals_edit.toPlainText().splitlines() if s.strip()]
        self.cfg.setdefault("templates", {})[name] = lines
        save_config(self.cfg)
        QtWidgets.QMessageBox.information(self, APP_NAME, f"Saved template '{name}'")

    def apply_template(self):
        name = self.tpl_name.text().strip()
        goals = self.cfg.get("templates", {}).get(name)
        if goals is None:
            QtWidgets.QMessageBox.warning(self, APP_NAME, "No template by that name."); return
        # Apply into the checklist if available; otherwise into text area
        if hasattr(self, "goals_list"):
            self.goals_list.clear()
            for g in goals:
                it = QtWidgets.QListWidgetItem(g)
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(Qt.Unchecked)
                self.goals_list.addItem(it)
        elif hasattr(self, "goals_edit"):
            self.goals_edit.setPlainText("\n".join(goals))


    def _goals_as_text(self) -> str:
        lines = []
        for i in range(self.goals_list.count()):
            it = self.goals_list.item(i)
            prefix = "[x]" if it.checkState() == Qt.Checked else "[ ]"
            lines.append(f"{prefix} {it.text()}")
        return "\n".join(lines)

    def add_goal(self):
        t = self.goal_input.text().strip()
        if not t:
            return
        it = QtWidgets.QListWidgetItem(t)
        it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
        it.setCheckState(Qt.Unchecked)
        self.goals_list.addItem(it)
        self.goal_input.clear()

    def remove_selected_goals(self):
        for it in self.goals_list.selectedItems():
            self.goals_list.takeItem(self.goals_list.row(it))


    # --- System tray (inside __init__) ---
        if QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QtWidgets.QSystemTrayIcon(self)
            icon = self.style().standardIcon(QtWidgets.QStyle.SP_ComputerIcon)
            if icon.isNull():
                pix = QtGui.QPixmap(16, 16); pix.fill(QtGui.QColor("#4caf50"))
                icon = QtGui.QIcon(pix)
            self.tray.setIcon(icon)
            self.tray.setToolTip(APP_NAME)

            tray_menu = QtWidgets.QMenu(self)
            tray_menu.addAction("Open settings", self.showNormal)
            tray_menu.addAction("Test pop-up", self.test_popup)
            tray_menu.addAction("Archive day", self.archive_today)  # NEW
            tray_menu.addSeparator()
            tray_menu.addAction("Quit (exit app)", QtWidgets.QApplication.quit)  # clearer label
            self.tray.setContextMenu(tray_menu)
            self.tray.show()


            # startup toast
            QtCore.QTimer.singleShot(
                600,
                lambda: self.tray.showMessage(
                    APP_NAME,
                    "Running in the tray — click the ^ arrow near the clock if you don’t see the icon.",
                    QtWidgets.QSystemTrayIcon.Information,
                    4000,
                ),
            )
        else:
            QtWidgets.QMessageBox.warning(
                self, APP_NAME,
                "System tray is not available. Opening the window instead."
            )
            self.show()


            # Scheduler
            self.daily_timer = QtCore.QTimer(self)
            self.daily_timer.setSingleShot(True)
            self.daily_timer.timeout.connect(self.show_daily_popup)

            self.reminder_timers: List[QtCore.QTimer] = []

            # Initial schedule
            self.reschedule_all()
            self._last_awake_check = datetime.now()
            self._wake_timer = QtCore.QTimer(self)
            self._wake_timer.setInterval(30_000)  # every 30s
            self._wake_timer.timeout.connect(self._check_wake)
            self._wake_timer.start()


            # Style
            self.setStyleSheet(
                """
                QWidget { color: #e6e8ea; background: #0b0e11; font-size: 12pt; }
                QLineEdit, QTextEdit, QListWidget {
                    background: #0c0e11; color: #e6e8ea; border: 1px solid #2a2f36; border-radius: 8px;
                }
                QPushButton { background: #1e293b; color: #dbe2ea; border: 1px solid #334155; border-radius: 10px; padding: 8px 12px; }
                QPushButton:hover { background: #0f172a; }
                QLabel { color: #cdd5df; }
                """
            )


            self._last_fired_min = None
            self.clock_scheduler = QtCore.QTimer(self)
            self.clock_scheduler.setInterval(1000)  # check once per second
            self.clock_scheduler.timeout.connect(self._clock_check)
            self.clock_scheduler.start()
      
      
    def archive_today(self):
        os.makedirs("archive", exist_ok=True)
        path = os.path.join("archive", datetime.now().strftime("%Y-%m-%d") + ".md")
        completed, remaining = [], []
        for i in range(self.goals_list.count()):
            it = self.goals_list.item(i)
            (completed if it.checkState() == Qt.Checked else remaining).append(it.text())
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"# {datetime.now():%Y-%m-%d}\n\n## Completed\n")
            for x in completed:
                f.write(f"- {x}\n")
            f.write("\n## Remaining\n")
            for x in remaining:
                f.write(f"- {x}\n")
            f.write("\n")
        QtWidgets.QMessageBox.information(self, APP_NAME, f"Archived to {path}")
  
          
    def _clock_check(self):
        now = datetime.now()
        minute_key = now.strftime("%Y-%m-%d %H:%M")
        if self._last_fired_min == minute_key:
            return

        hhmm = now.strftime("%H:%M")
        reminders = [self.rem_list.item(i).text() for i in range(self.rem_list.count())]

        if hhmm in reminders:
            self._last_fired_min = minute_key
            # Show popup with current checklist state
            self.show_popup_with_text(self._goals_as_text())

        
        
    def _check_wake(self):
        now = datetime.now()
        gap = now - self._last_awake_check
        if gap > timedelta(minutes=5):
            window_start = now - timedelta(minutes=10)
            times = self._validated_sorted_reminders() 
            for tstr in times:
                t = self.parse_hhmm(tstr)
                if not t:
                    continue
                candidate = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
                if window_start <= candidate <= now:
                    self.show_daily_popup()
                    break
        self._last_awake_check = now

    def archive_today(self):
        os.makedirs("archive", exist_ok=True)
        path = os.path.join("archive", datetime.now().strftime("%Y-%m-%d") + ".md")
        completed, remaining = [], []
        for i in range(self.goals_list.count()):
            it = self.goals_list.item(i)
            (completed if it.checkState() == Qt.Checked else remaining).append(it.text())
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"# {datetime.now():%Y-%m-%d}\n\n## Completed\n")
            for x in completed:
                f.write(f"- {x}\n")
            f.write("\n## Remaining\n")
            for x in remaining:
                f.write(f"- {x}\n")
            f.write("\n")
        QtWidgets.QMessageBox.information(self, APP_NAME, f"Archived to {path}")


    # --- Scheduling logic ---
    def parse_hhmm(self, s: str) -> Optional[dtime]:
        try:
            parts = s.strip().split(":")
            if len(parts) != 2:
                return None
            h, m = int(parts[0]), int(parts[1])
            if not (0 <= h < 24 and 0 <= m < 60):
                return None
            return dtime(hour=h, minute=m)
        except Exception:
            return None

    def next_occurrence(self, t: dtime) -> datetime:
        now = datetime.now()
        candidate = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    def ms_until(self, dt: datetime) -> int:
        delta = dt - datetime.now()
        ms = max(0, int(delta.total_seconds() * 1000))
        return ms

    def reschedule_all(self):
        # stop old timers
        for tm in getattr(self, "reminder_timers", []):
            try: tm.stop()
            except Exception: pass
        self.reminder_timers = []

        now = datetime.now()
        for s in self._validated_sorted_reminders():
            t = self.parse_hhmm(s)
            if not t:
                continue
            # next occurrence of this HH:MM
            candidate = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)

            tm = QtCore.QTimer(self)
            tm.setSingleShot(True)
            tm.timeout.connect(lambda s=s: self._on_reminder_fired(s))
            tm.start(self.ms_until(candidate))
            self.reminder_timers.append(tm)


    def start_focus(self, minutes: int):
        self._focus_end = datetime.now() + timedelta(minutes=minutes)
        # User may have hidden a previous session's banner; reset for a new session
        if hasattr(self, "focus_banner"):
            self.focus_banner._user_hidden = False
        if not hasattr(self, "_focus_timer"):
            self._focus_timer = QtCore.QTimer(self)
            self._focus_timer.timeout.connect(self._tick_focus)
        self._tick_focus()            # draw immediately
        self._focus_timer.start(1000) # tick each second
        if hasattr(self, "tray"):
            self.tray.showMessage(APP_NAME, f"Focus started: {minutes} min",
                                  QtWidgets.QSystemTrayIcon.Information, 2500)


    def _tick_focus(self):
        remaining = int((self._focus_end - datetime.now()).total_seconds())
        if remaining <= 0:
            self._focus_timer.stop()
            self.focus_banner.hide()
            ...
            return
        m, s = divmod(remaining, 60)
        self.focus_banner.set_text(f"{m:02d}:{s:02d}")
        # If user dismissed the banner this session, don't re-show it
        if not getattr(self.focus_banner, "_user_hidden", False):
            self.focus_banner.raise_()
            self.focus_banner.show()



    # --- Actions ---
    def save_only(self, show_toast: bool = True):
        # persist checklist state
        self.cfg["goals"] = [
            {"text": self.goals_list.item(i).text(),
             "done": self.goals_list.item(i).checkState() == Qt.Checked}
            for i in range(self.goals_list.count())
        ]
        # compatibility text dump (optional)
        self.cfg["goals_text"] = "\n".join(self.goals_list.item(i).text() for i in range(self.goals_list.count()))

        # reminders + settings
        self.cfg["reminder_times"] = self._validated_sorted_reminders()
        if hasattr(self, "start_min_cb"):
            self.cfg["start_minimized"] = bool(self.start_min_cb.isChecked())

        save_config(self.cfg)
        self.reschedule_all()
        if show_toast:
            QtWidgets.QMessageBox.information(self, APP_NAME, "Saved.")



    def save_and_reschedule(self):
            self.save_only()
            self.reschedule_all()

    def add_reminder(self):
            s = self.rem_input.text().strip()
            t = self.parse_hhmm(s)
            if not t:
                QtWidgets.QMessageBox.warning(self, APP_NAME, "Please use HH:MM (24-hour). Example: 13:45")
                return
            hhmm = f"{t.hour:02d}:{t.minute:02d}"
            if hhmm not in [self.rem_list.item(i).text() for i in range(self.rem_list.count())]:
                self.rem_list.addItem(hhmm)
            self.rem_input.clear()
            self.reschedule_all()   # <-- schedule right away

    def remove_selected_reminder(self):
            for it in self.rem_list.selectedItems():
                self.rem_list.takeItem(self.rem_list.row(it))
            self.reschedule_all()   # <-- re-schedule after removal

    def _on_reminder_fired(self, s: str):
        # show the popup
        self.show_popup_with_text(self._goals_as_text())

        # schedule this specific reminder for tomorrow
        t = self.parse_hhmm(s)
        if not t:
            return
        next_dt = self.next_occurrence(t)
        tm = QtCore.QTimer(self)
        tm.setSingleShot(True)
        tm.timeout.connect(lambda s=s: self._on_reminder_fired(s))
        tm.start(self.ms_until(next_dt))
        self.reminder_timers.append(tm)


    def run_ai(self):
    # Collect just the goal texts (ignoring checked/unchecked state for AI)
        lines = [self.goals_list.item(i).text() for i in range(self.goals_list.count())]
        goals_text = "\n".join(lines)
        self.ai_out.setPlainText("Thinking…")


        def work():
            plan = PlannerAI.suggest(goals_text)
            QtCore.QMetaObject.invokeMethod(
                self.ai_out, "setPlainText",
                QtCore.Qt.QueuedConnection,
                QtCore.Q_ARG(str, plan)
            )

        threading.Thread(target=work, daemon=True).start()


    def test_popup(self):
        self.show_popup_with_text(self._goals_as_text())

    def show_daily_popup(self):
        # Ensure we persist any recent edits for display
        self.cfg["goals"] = [
            {"text": self.goals_list.item(i).text(),
             "done": self.goals_list.item(i).checkState() == Qt.Checked}
            for i in range(self.goals_list.count())
        ]
        save_config(self.cfg)
        self.show_popup_with_text(self._goals_as_text())
        t = self.parse_hhmm(self.cfg.get("daily_popup_time", "09:00"))
        if t:
            self.daily_timer.start(self.ms_until(self.next_occurrence(t)))


    def show_popup_with_text(self, goals_text: str):
        self.popup = PopupWindow(goals_text)
        self.popup.dismissed.connect(lambda: None)
        self.popup.show_in_corner()
        
    def _validated_sorted_reminders(self) -> List[str]:
        times = set()
        for i in range(self.rem_list.count()):
            t = self.parse_hhmm(self.rem_list.item(i).text())
            if t:
                times.add(f"{t.hour:02d}:{t.minute:02d}")
        return sorted(times)

from PySide6.QtNetwork import QLocalServer, QLocalSocket

class SingleInstance(QtCore.QObject):
    """Robust single-instance helper using QLocalServer.

    - If another instance is running, .is_primary is False.
    - If no instance is running but a stale server exists, we remove it and listen.
    - Primary instance exposes a newConnection hook to bring window to front.
    """
    def __init__(self, key: str):
        super().__init__()
        self.key = key
        self.server = QLocalServer()

        # Probe: is someone already listening?
        probe = QLocalSocket()
        probe.connectToServer(key)
        if probe.waitForConnected(150):
            # A real primary exists
            probe.disconnectFromServer()
            self.is_primary = False
            return

        # No one listening → clear any stale pipe and listen
        QLocalServer.removeServer(key)
        if self.server.listen(key):
            self.is_primary = True
        else:
            # As a last resort, still allow running on a unique key
            # (prevents silent exit if OS refuses original name)
            self.is_primary = True
            self.server.listen(f"{key}-{os.getpid()}")

    def attach_window(self, window: QtWidgets.QWidget):
        """When a second instance pings us, show/raise the window."""
        if not self.is_primary:
            return
        def _bring_to_front():
            conn = self.server.nextPendingConnection()
            if conn:
                conn.close()
            window.showNormal()
            window.raise_()
            window.activateWindow()
        self.server.newConnection.connect(_bring_to_front)

    @staticmethod
    def ping_primary_and_exit(key: str):
        """Ask the running instance to show its window, then exit."""
        s = QLocalSocket()
        s.connectToServer(key)
        if s.waitForConnected(200):
            s.write(b"show")
            s.flush()
            s.waitForBytesWritten(200)
            s.disconnectFromServer()
        sys.exit(0)

def main():
    # 1) Create the Qt application BEFORE any QWidget
    app = QtWidgets.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.aboutToQuit.connect(lambda: [w.hide() for w in app.topLevelWidgets()])


    # --- Single-instance: if another instance is running, ask it to show and exit ---
    probe = QLocalSocket()
    probe.connectToServer(APP_KEY)
    if probe.waitForConnected(150):
        probe.write(b"show")
        probe.flush()
        probe.waitForBytesWritten(150)
        probe.disconnectFromServer()
        sys.exit(0)

    # 2) Create your window
    cfg = load_config()
    w = MainWindow(cfg)


    # Primary instance: listen for 'show' pings and bring the window to front
    server = QLocalServer()
    QLocalServer.removeServer(APP_KEY)  # clear any stale endpoint
    if server.listen(APP_KEY):
        def _bring_to_front():
            conn = server.nextPendingConnection()
            if conn:
                conn.close()
            w.showNormal()
            w.raise_()
            w.activateWindow()
        server.newConnection.connect(_bring_to_front)
        w._single_server = server  # keep a reference so it's not GC'ed

    # 3) Show it (comment this out if you want to start hidden to tray)
    w.show()

    # 4) Enter the event loop
    sys.exit(app.exec())

if __name__ == "__main__":
    main()

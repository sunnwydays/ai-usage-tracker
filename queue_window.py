"""Task queue window for the Windows usage overlay."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import re
import time
import tkinter as tk
from tkinter import filedialog, messagebox

from task_queue import LOCAL_START_FORMAT, select_worker


BG = "#0F1117"
CARD = "#161A22"
FIELD = "#1E2430"
ACTIVE = "#2B3344"
TEXT = "#F1F5F9"
MUTED = "#A4AEBF"
GREEN = "#34D399"
FONT = "Segoe UI"

WORKERS = {"Codex": "codex", "Claude": "claude", "Gemini": "gemini"}
MODES = {"Write": "direct", "Write in work tree": "write", "Plan": "review"}
IN_MINUTES, AT_TIME = "In x min", "At x o'clock"
SCHEDULES = {
    IN_MINUTES: "once",
    AT_TIME: "once",
    "When quota allows": "available",
    "Next 5h reset": "reset",
    "After task succeeds": "after",
    "After chat finishes": "chat",
}
SCHEDULE_NAMES = {
    "available": "When quota allows", "once": "Start once", "reset": "Next 5h reset",
    "every_reset": "Every 5h reset", "daily": "Daily", "after": "After task succeeds",
    "chat": "After chat finishes",
}
ACTIVE_STATUSES = {"waiting", "queued", "running"}


def _parse_minutes(text: str) -> int:
    """Turn '90', '45m', '2h' or '1h30m' into whole minutes."""
    text = text.strip().lower().replace(" ", "")
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m?)?", text) if text else None
    if not match or not any(match.groups()):
        raise ValueError("Enter how long to wait, like 45, 90m, 2h or 1h30m.")
    minutes = int(match.group(1) or 0) * 60 + int(match.group(2) or 0)
    if not 0 < minutes <= 999999:
        raise ValueError("Enter a wait of at least one minute.")
    return minutes


def _parse_clock(text: str, now: float) -> str:
    """Accept 'YYYY-MM-DD HH:MM' or a bare 'HH:MM' (today, else tomorrow)."""
    text = text.strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if not match:
        return text
    local = datetime.fromtimestamp(now).replace(
        hour=int(match.group(1)), minute=int(match.group(2)), second=0, microsecond=0)
    if local.timestamp() <= now:
        local += timedelta(days=1)
    return local.strftime(LOCAL_START_FORMAT)


def _local_time(timestamp: int | None) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%b %d, %H:%M") if timestamp else "—"


class QueueWindow(tk.Toplevel):
    def __init__(self, parent, queue, get_pools, *, on_change=None, get_sessions=lambda: []):
        super().__init__(parent, background=BG)
        self.title("AI Usage Tracker · Task queue")
        self.queue = queue
        self.get_pools = get_pools
        self.on_change = on_change
        self.get_sessions = get_sessions
        self.chats = {}
        self.chat_choice = tk.StringVar(self, "Select a running chat")
        self.scale = max(1.0, float(self.tk.call("tk", "scaling")) / (96 / 72))
        self.minsize(self._px(640), self._px(640))
        self.geometry(f"{self._px(780)}x{self._px(700)}")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=3)
        self.rowconfigure(4, weight=2)

        self.cwd = tk.StringVar(self)
        self.worker = tk.StringVar(self, "Codex")
        self.mode = tk.StringVar(self, "Plan")
        self.model = tk.StringVar(self)
        self.schedule = tk.StringVar(self, "When quota allows")
        self.start_at = tk.StringVar(self)
        self.delay = tk.StringVar(self, "2h")
        self.after_task = tk.StringVar(self)
        self.five = tk.StringVar(self)
        self.weekly = tk.StringVar(self)
        self.paused = False
        self.tasks = []
        self.history = []
        self.all_tasks = {}
        self.pools = {}
        self.quota_labels = {}
        self.saved_reserves = None

        self._build_header()
        self._build_composer()
        self._build_settings()
        self._build_activity()
        self._update_schedule()
        self._update_mode()
        self.refresh()
        self.refresh_job = self.after(3000, self._poll)
        self.protocol("WM_DELETE_WINDOW", self.destroy)

    def destroy(self):
        if getattr(self, "refresh_job", None) is not None:
            self.after_cancel(self.refresh_job)
            self.refresh_job = None
        super().destroy()

    def _px(self, value):
        return round(value * self.scale)

    def _card(self, row, sticky="ew"):
        card = tk.Frame(self, bg=CARD, padx=self._px(12), pady=self._px(9))
        card.grid(row=row, column=0, sticky=sticky, padx=self._px(14), pady=(0, self._px(8)))
        return card

    def _label(self, parent, text, *, color=MUTED, size=9, bold=False):
        font = (FONT, size, "bold") if bold else (FONT, size)
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color, font=font, anchor="w")

    def _button(self, parent, text, command, *, primary=False):
        return tk.Button(
            parent, text=text, command=command, relief="flat", borderwidth=0,
            bg=GREEN if primary else FIELD, fg=BG if primary else TEXT,
            activebackground="#6EE7B7" if primary else ACTIVE,
            activeforeground=BG if primary else TEXT, disabledforeground=MUTED,
            padx=self._px(9), pady=self._px(3), cursor="hand2", font=(FONT, 9),
        )

    def _entry(self, parent, variable, width=None):
        return tk.Entry(
            parent, textvariable=variable, width=width, bg=FIELD, fg=TEXT,
            insertbackground=TEXT, selectbackground=ACTIVE, relief="flat",
            highlightthickness=1, highlightbackground=FIELD, highlightcolor=GREEN, font=(FONT, 10),
        )

    def _choice(self, parent, variable, values, command, width):
        widget = tk.OptionMenu(parent, variable, *values, command=command)
        widget.configure(
            width=width, anchor="w", bg=FIELD, fg=TEXT, activebackground=ACTIVE,
            activeforeground=TEXT, highlightthickness=0, relief="flat", indicatoron=True,
            borderwidth=0, font=(FONT, 9), cursor="hand2",
        )
        widget["menu"].configure(bg=FIELD, fg=TEXT, activebackground=ACTIVE, activeforeground=TEXT,
                                 relief="flat", borderwidth=0, font=(FONT, 9))
        return widget

    def _text(self, parent, height):
        return tk.Text(
            parent, height=height, wrap="word", bg=FIELD, fg=TEXT, insertbackground=TEXT,
            selectbackground=ACTIVE, relief="flat", borderwidth=0, font=(FONT, 10),
            padx=self._px(7), pady=self._px(4), highlightthickness=1,
            highlightbackground=FIELD, highlightcolor=GREEN,
        )

    def _build_header(self):
        header = tk.Frame(self, bg=BG)
        header.grid(row=0, column=0, sticky="ew", padx=self._px(15), pady=self._px(10))
        header.columnconfigure(0, weight=1)
        self._label(header, "Task queue", color=TEXT, size=18, bold=True).grid(row=0, column=0, sticky="w")
        self.pause_button = self._button(header, "Pause queue", self._toggle_pause)
        self.pause_button.grid(row=0, column=1, padx=(0, self._px(6)))
        self._button(header, "Refresh", self.refresh).grid(row=0, column=2)

    def _build_composer(self):
        card = self._card(1)
        card.columnconfigure(1, weight=1)
        gap = self._px(6)
        self._label(card, "New task", color=TEXT, size=11, bold=True).grid(row=0, column=0, sticky="w")
        self._label(card, "Project folder").grid(row=1, column=0, sticky="w", padx=(0, gap))
        self._entry(card, self.cwd).grid(row=1, column=1, sticky="ew")
        self._button(card, "Browse…", self._choose_folder).grid(row=1, column=2, padx=(gap, 0), sticky="e")

        options = tk.Frame(card, bg=CARD)
        options.grid(row=2, column=0, columnspan=3, sticky="ew", pady=gap)
        options.columnconfigure(2, weight=1)
        for column, label in enumerate(("Worker", "Mode", "Model (optional)", "Schedule")):
            self._label(options, label).grid(row=0, column=column, sticky="w")
        self._choice(options, self.worker, ["Auto", *WORKERS], self._update_worker, 7).grid(
            row=1, column=0, padx=(0, gap), sticky="w")
        self._choice(options, self.mode, MODES, self._update_mode, 13).grid(row=1, column=1, padx=(0, gap), sticky="w")
        self.model_entry = self._entry(options, self.model, 11)
        self.model_entry.grid(row=1, column=2, padx=(0, gap), sticky="ew")
        self._choice(options, self.schedule, SCHEDULES, self._update_schedule, 19).grid(row=1, column=3, sticky="e")
        self.schedule_extra = tk.Frame(card, bg=CARD)
        self.schedule_extra.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(0, gap))
        self.extra_label = self._label(self.schedule_extra, "")
        self.extra_label.pack(side="left", padx=(0, gap))
        self.delay_input = self._entry(self.schedule_extra, self.delay, 10)
        self.start_input = self._entry(self.schedule_extra, self.start_at, 18)
        self.after_input = self._entry(self.schedule_extra, self.after_task, 7)
        self.chat_input = self._choice(self.schedule_extra, self.chat_choice, [""], None, 50)

        self._label(card, "Task prompt").grid(row=4, column=0, sticky="w")
        self._button(card, "Load Markdown…", self._load_prompt).grid(row=4, column=2, sticky="e")
        self.prompt = self._text(card, 4)
        self.prompt.grid(row=5, column=0, columnspan=3, pady=(gap, gap), sticky="ew")
        self.mode_hint = self._label(card, "")
        self.mode_hint.grid(row=6, column=0, columnspan=2, sticky="w")
        self._button(card, "Queue task", self._add_task, primary=True).grid(row=6, column=2, sticky="e")

    def _build_settings(self):
        card = self._card(2)
        gap = self._px(6)
        self._label(card, "Quota reserves", color=TEXT, size=10, bold=True).grid(row=0, column=0, sticky="w")
        controls = tk.Frame(card, bg=CARD)
        controls.grid(row=0, column=1, sticky="w", padx=(gap, 0))
        for label, variable in (("5h %", self.five), ("7d %", self.weekly)):
            self._label(controls, label).pack(side="left", padx=(gap, gap))
            self._entry(controls, variable, 5).pack(side="left")
        self._button(controls, "Save", self._save_reserves).pack(side="left", padx=(gap, 0))

        quotas = tk.Frame(card, bg=CARD)
        quotas.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(gap, 0))
        self._label(quotas, "Remaining (5h / 7d)").grid(
            row=0, column=0, sticky="w", padx=(0, self._px(12)),
        )
        for index, (name, worker) in enumerate(WORKERS.items(), start=1):
            label = self._label(quotas, name)
            label.grid(row=0, column=index, sticky="w", padx=(0, self._px(13)))
            self.quota_labels[worker] = (name, label)

    def _build_activity(self):
        card = self._card(3, "nsew")
        card.columnconfigure((0, 1), weight=1, uniform="activity")
        card.rowconfigure(1, weight=1)
        for column, title in enumerate(("Tasks", "Run history")):
            panel = tk.Frame(card, bg=CARD)
            panel.grid(row=0, column=column, rowspan=2, sticky="nsew",
                       padx=(0, self._px(5)) if column == 0 else (self._px(5), 0))
            panel.rowconfigure(1, weight=1)
            panel.columnconfigure(0, weight=1)
            self._label(panel, title, color=TEXT, size=10, bold=True).grid(row=0, column=0, sticky="w")
            items = tk.Listbox(
                panel, bg=FIELD, fg=TEXT, selectbackground=ACTIVE, selectforeground=TEXT,
                relief="flat", borderwidth=0, highlightthickness=1, highlightbackground=FIELD,
                highlightcolor=GREEN, height=4, exportselection=False, font=(FONT, 9),
            )
            items.grid(row=1, column=0, sticky="nsew")
            scrollbar = tk.Scrollbar(panel, command=items.yview)
            scrollbar.grid(row=1, column=1, sticky="ns")
            items.configure(yscrollcommand=scrollbar.set)
            items.bind("<<ListboxSelect>>", self._select_record)
            if column == 0:
                self.task_list = items
            else:
                self.history_list = items

        result_card = self._card(4, "nsew")
        result_card.columnconfigure(0, weight=1)
        result_card.rowconfigure(1, weight=1)
        self.result_label = self._label(result_card, "Task details", color=TEXT, size=10, bold=True)
        self.result_label.grid(row=0, column=0, sticky="w")
        actions = tk.Frame(result_card, bg=CARD)
        actions.grid(row=0, column=1, sticky="e")
        self.reschedule_button = self._button(actions, "Reschedule…", self._reschedule)
        self.reschedule_button.pack(side="left", padx=self._px(5))
        self.cancel_button = self._button(actions, "Cancel task", self._cancel_task)
        self.cancel_button.pack(side="left")
        self.result = self._text(result_card, 4)
        self.result.grid(row=1, column=0, sticky="nsew")
        scrollbar = tk.Scrollbar(result_card, command=self.result.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        self.result.configure(yscrollcommand=scrollbar.set, state="disabled")

    def _choose_folder(self):
        folder = filedialog.askdirectory(parent=self, initialdir=self.cwd.get() or None)
        if folder:
            self.cwd.set(folder)

    def _load_prompt(self):
        path = filedialog.askopenfilename(
            parent=self, initialdir=self.cwd.get() or None,
            filetypes=[("Markdown", "*.md *.markdown"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            prompt = Path(path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            messagebox.showerror("Unable to load prompt", str(exc), parent=self)
            return
        self.prompt.delete("1.0", "end")
        self.prompt.insert("1.0", prompt)

    def _update_schedule(self, _value=None):
        self.delay_input.pack_forget()
        self.start_input.pack_forget()
        self.after_input.pack_forget()
        self.chat_input.pack_forget()
        schedule = SCHEDULES[self.schedule.get()]
        if self.schedule.get() == IN_MINUTES:
            self.extra_label.configure(text="Start in (e.g. 45, 90m, 2h, 1h30m)")
            self.delay_input.pack(side="left")
        elif self.schedule.get() == AT_TIME:
            self.extra_label.configure(text="Local time (YYYY-MM-DD HH:MM, or HH:MM)")
            self.start_at.set(datetime.now().strftime(LOCAL_START_FORMAT))
            self.start_input.pack(side="left")
        elif schedule == "after":
            self.extra_label.configure(text="Predecessor task ID")
            self.after_input.pack(side="left")
        elif schedule == "chat":
            self.extra_label.configure(text="Wait for")
            self._refresh_chats()
            self.chat_input.pack(side="left", fill="x", expand=True)
        else:
            self.schedule_extra.grid_remove()
            return
        self.schedule_extra.grid()

    def _refresh_chats(self):
        chats = {}
        for session in self.get_sessions():
            if session["status"] not in ("working", "needs_input"):
                continue
            provider = {"claude_code": "Claude", "codex": "Codex"}.get(session["provider"], "Antigravity")
            title = session.get("title") or session["project"]
            label = f'{provider} · {session["project"]} · {session["session_id"][:8]}'
            if title != session["project"]:
                label += f" · {title[:55]}"
            chats[label] = dict(session, label=label)
        if chats == self.chats and chats:
            return
        menu = self.chat_input["menu"]
        menu.delete(0, "end")
        for label in chats:
            menu.add_command(label=label, command=lambda value=label: self.chat_choice.set(value))
        if self.chat_choice.get() not in chats:
            self.chat_choice.set("Select a running chat" if chats else "No active chats detected")
        self.chat_input.configure(state="normal" if chats else "disabled")
        self.chats = chats

    def _update_worker(self, worker):
        self.model_entry.configure(state="disabled" if worker == "Auto" else "normal")
        if worker == "Auto":
            self.model.set("")

    def _update_mode(self, _value=None):
        self.mode_hint.configure(text={
            "review": "Plan uses the worker’s read-only or planning mode.",
            "write": "Changes run in an isolated Git worktree.",
            "direct": "Changes go straight into the project folder, without a worktree.",
        }[MODES[self.mode.get()]])

    def _add_task(self):
        schedule = SCHEDULES[self.schedule.get()]
        cwd = Path(self.cwd.get().strip())
        if not cwd.is_absolute() or not cwd.is_dir():
            messagebox.showerror("Unable to queue task", "Choose an existing project folder.", parent=self)
            return
        try:
            after_id = int(self.after_task.get()) if schedule == "after" else None
        except ValueError:
            messagebox.showerror("Unable to queue task", "Enter the predecessor task ID.", parent=self)
            return
        now = int(time.time())
        start_at = ""
        try:
            if self.schedule.get() == IN_MINUTES:
                start_at = f"+{_parse_minutes(self.delay.get())}m"
            elif self.schedule.get() == AT_TIME:
                start_at = _parse_clock(self.start_at.get(), now)
        except ValueError as exc:
            messagebox.showerror("Unable to queue task", str(exc), parent=self)
            return
        try:
            task_id = self.queue.add(
                cwd=str(cwd), prompt=self.prompt.get("1.0", "end-1c").strip(),
                worker=self.worker.get().lower(), mode=MODES[self.mode.get()],
                model=self.model.get().strip(), schedule=schedule, after_id=after_id,
                chat=self.chats.get(self.chat_choice.get()) if schedule == "chat" else None,
                start_at=start_at, pools=self.get_pools(), now=now,
            )
            if schedule == "chat":
                self.queue.observe_completions(self.get_sessions())
        except (OSError, OverflowError, ValueError) as exc:
            messagebox.showerror("Unable to queue task", str(exc), parent=self)
            return
        self.prompt.delete("1.0", "end")
        if self.on_change:
            self.on_change()
        self.refresh()
        for index, task in enumerate(self.tasks):
            if task["id"] == task_id:
                self.task_list.selection_clear(0, "end")
                self.task_list.selection_set(index)
                self.task_list.see(index)
                self._select_list(self.task_list)
                break

    def _toggle_pause(self):
        self.queue.set_paused(not self.paused)
        if self.paused and self.on_change:
            self.on_change()
        self.refresh()

    def _save_reserves(self):
        try:
            self.queue.set_reserves(int(self.five.get()), int(self.weekly.get()))
        except (OSError, ValueError) as exc:
            messagebox.showerror("Unable to save reserves", str(exc), parent=self)
            return
        self.saved_reserves = None
        if self.on_change:
            self.on_change()
        self.refresh()

    def _reschedule(self):
        task = self._selected_task()
        if not task:
            return
        if self.prompt.get("1.0", "end-1c").strip() and not messagebox.askyesno(
            "Reschedule task", "Replace the current draft with the selected task?", parent=self
        ):
            return
        self.cwd.set(task["cwd"])
        self.worker.set(task["worker"].capitalize())
        self._update_worker(self.worker.get())
        self.model.set(task["model"])
        self.mode.set(next(label for label, value in MODES.items() if value == task["mode"]))
        self._update_mode()
        self.prompt.delete("1.0", "end")
        self.prompt.insert("1.0", task["prompt"])
        self.schedule.set(IN_MINUTES)
        self.delay.set("2h")
        self._update_schedule()

    def _cancel_task(self):
        task = self._selected_task()
        if task is None:
            return
        try:
            self.queue.cancel(task["id"])
        except (OSError, ValueError) as exc:
            messagebox.showerror("Unable to cancel task", str(exc), parent=self)
        self.refresh()

    def _select_record(self, event):
        self._select_list(event.widget)

    def _select_list(self, widget):
        other = self.history_list if widget is self.task_list else self.task_list
        other.selection_clear(0, "end")
        self._show_result()

    @staticmethod
    def _selected_record(widget, records):
        selection = widget.curselection()
        return records[selection[0]] if selection else None

    def _selected_task(self):
        task = self._selected_record(self.task_list, self.tasks)
        if task:
            return task
        run = self._selected_record(self.history_list, self.history)
        return self.all_tasks.get(run["task_id"]) if run else None

    def _waiting_reason(self, task):
        if task["status"] == "waiting":
            return "Waiting for the selected chat to finish"
        if task["status"] != "queued":
            return ""
        if self.paused:
            return "Queue paused"
        if not self.pools:
            return "Waiting for a successful usage refresh"
        pool = self.pools.get(task["worker"], {})
        if task["schedule"] in {"reset", "every_reset"} and task["due_at"] is None:
            return "Waiting for the 5h reset time"
        if task["after_id"] and not any(
            run["task_id"] == task["after_id"] and run["status"] == "done" for run in self.history
        ):
            return "Waiting for the predecessor to succeed"
        if task["due_at"] and task["due_at"] > time.time():
            return "Waiting for the scheduled time"
        if task["worker"] == "auto":
            choice = select_worker("auto", self.pools, *self.saved_reserves, int(time.time()))
            if choice:
                return f"Auto currently favors {choice.capitalize()}"
            return "Waiting for an installed worker with quota above both reserves"
        five, weekly = pool.get("rem_5h"), pool.get("rem_7d")
        if five is None or weekly is None:
            return "Waiting for quota data"
        five_reserve, weekly_reserve = self.saved_reserves
        if five <= five_reserve or weekly <= weekly_reserve:
            return "Quota must rise above each reserve"
        return "Ready when the queue next checks quota"

    def _task_details(self, task, *, live):
        schedule = SCHEDULE_NAMES[task["schedule"]]
        timing = ""
        if task.get("chat_label"):
            timing = f' · {task["chat_label"]}'
        if task.get("after_id"):
            timing = f' · Task #{task["after_id"]}'
        elif task.get("daily_time"):
            timing = f' · {task["daily_time"]} local'
        if task.get("due_at"):
            timing += f' · Due {_local_time(task["due_at"])}'
        if live:
            reason = "Cancellation requested" if task.get("cancel_requested") else self._waiting_reason(task)
            if reason:
                timing += f"\n{reason}"
        model = f' · {task["model"]}' if task.get("model") else ""
        mode = next(label for label, value in MODES.items() if value == task["mode"])
        return (
            f'{task["worker"].capitalize()} · {mode}{model}\n'
            f'{schedule}{timing}\n{task["cwd"]}\n\n{task["prompt"]}'
        )

    def _show_result(self):
        task = self._selected_record(self.task_list, self.tasks)
        run = self._selected_record(self.history_list, self.history)
        owner = task or (self.all_tasks.get(run["task_id"]) if run else None)
        self.reschedule_button.configure(
            state="normal" if owner and owner["status"] not in ACTIVE_STATUSES else "disabled"
        )
        self.cancel_button.configure(
            state="normal" if task and task["status"] in ACTIVE_STATUSES
            and not task.get("cancel_requested") else "disabled",
        )
        title = "Task details"
        if task:
            title = f'Task #{task["id"]} · {task["status"].capitalize()}'
            result = self._task_details(task, live=True)
            if task.get("result"):
                result += f'\n\n{task["result"]}'
        elif run:
            title = f'Task #{run["task_id"]} · {run["status"].capitalize()} · {_local_time(run["finished_at"])}'
            result = self._task_details(owner, live=False) if owner else ""
            result += ("\n\n" if result else "") + (run.get("result") or "No output recorded.")
        else:
            result = "Select a task or run to see its details."
        self.result_label.configure(text=title)
        if self.result.get("1.0", "end-1c") != result:
            self.result.configure(state="normal")
            self.result.delete("1.0", "end")
            self.result.insert("1.0", result)
            self.result.configure(state="disabled")

    def _update_list(self, widget, old, new, key, format_row):
        old_rows = [format_row(record) for record in old]
        new_rows = [format_row(record) for record in new]
        if new_rows == old_rows:
            return
        selected = self._selected_record(widget, old)
        scroll = widget.yview()[0]
        widget.delete(0, "end")
        if new_rows:
            widget.insert("end", *new_rows)
        if selected:
            for index, record in enumerate(new):
                if key(record) == key(selected):
                    widget.selection_set(index)
                    break
        widget.yview_moveto(scroll)

    def _prompt_line(self, task_id):
        task = self.all_tasks.get(task_id)
        return " ".join(task["prompt"].split()) if task else ""

    def refresh(self):
        if SCHEDULES[self.schedule.get()] == "chat":
            self._refresh_chats()
        settings = self.queue.settings()
        self.paused = settings["paused"]
        self.pause_button.configure(text="Resume queue" if self.paused else "Pause queue")
        reserves = settings["five"], settings["weekly"]
        if reserves != self.saved_reserves:
            self.five.set(f"{reserves[0]:g}")
            self.weekly.set(f"{reserves[1]:g}")
            self.saved_reserves = reserves
        self.pools = self.get_pools()
        for worker, (name, label) in self.quota_labels.items():
            pool = self.pools.get(worker, {})
            five, weekly = pool.get("rem_5h"), pool.get("rem_7d")
            five_text = f"{round(five)}%" if five is not None else "—"
            weekly_text = f"{round(weekly)}%" if weekly is not None else "—"
            label.configure(text=f"{name}  {five_text} / {weekly_text}")

        all_tasks = self.queue.tasks()
        self.all_tasks = {task["id"]: task for task in all_tasks}
        tasks = [task for task in all_tasks if task["status"] in ACTIVE_STATUSES]
        history = self.queue.history()
        self._update_list(
            self.task_list, self.tasks, tasks, lambda task: task["id"],
            lambda task: f'#{task["id"]}  {task["worker"].capitalize()}  ·  {task["status"].capitalize()}'
                         f'  ·  {" ".join(task["prompt"].split())}',
        )
        self._update_list(
            self.history_list, self.history, history,
            lambda run: (run["task_id"], run["finished_at"], run["status"]),
            lambda run: f'#{run["task_id"]}  {run["status"].capitalize()}  ·  {_local_time(run["finished_at"])}'
                        f'  ·  {self._prompt_line(run["task_id"])}',
        )
        self.tasks = tasks
        self.history = history
        self._show_result()

    def _poll(self):
        try:
            self.refresh()
        finally:
            self.refresh_job = self.after(3000, self._poll)

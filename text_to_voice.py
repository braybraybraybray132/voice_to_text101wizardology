"""
Text To Voice Studio
--------------------
A desktop text-to-speech app with 300+ voices.

Engines:
  * Online Neural  - ~300 natural-sounding Microsoft neural voices in 70+ languages
                     (needs an internet connection, uses the free edge-tts service)
  * Offline Windows - the voices installed on this PC (works with no internet)

Shortcuts:  Ctrl+Enter = speak   Esc = stop   Space (outside text box) = pause/resume
"""

import asyncio
import ctypes
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import edge_tts
except ImportError:  # app still works offline without it
    edge_tts = None

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
TEMP_DIR = os.path.join(tempfile.gettempdir(), "text_to_voice_studio")
os.makedirs(TEMP_DIR, exist_ok=True)

SAMPLE_TEXT = (
    "Hello! This is Text To Voice Studio. Type anything you like in this box, "
    "pick a voice from the list, play with the sliders, and press Speak."
)

# name: (rate %, pitch Hz, volume %)
PRESETS = {
    "Normal": (0, 0, 0),
    "Chipmunk": (25, 50, 0),
    "Deep Voice": (-10, -40, 0),
    "Giant / Monster": (-35, -50, 10),
    "Slow & Calm": (-30, -5, -10),
    "Fast Talker": (60, 0, 0),
    "Auctioneer": (100, 5, 10),
    "Robot": (-5, -25, 0),
    "Excited Kid": (20, 35, 10),
    "Narrator": (-10, -10, 0),
    "Whisper Quiet": (-15, 0, -50),
    "Sleepy": (-45, -15, -20),
}

# ---------------------------------------------------------------- audio player
class Player:
    """Plays MP3/WAV files using the built-in Windows MCI API (no extra libs)."""

    ALIAS = "ttsplayer"

    def __init__(self):
        self._mci = ctypes.windll.winmm.mciSendStringW
        self.is_open = False

    def _send(self, cmd):
        buf = ctypes.create_unicode_buffer(256)
        err = self._mci(cmd, buf, 255, 0)
        return err, buf.value

    def load(self, path):
        self.close()
        err, _ = self._send(f'open "{path}" type mpegvideo alias {self.ALIAS}')
        if err:
            raise RuntimeError(f"Could not open audio (MCI error {err})")
        self._send(f"set {self.ALIAS} time format milliseconds")
        self.is_open = True

    def play(self, start_ms=0):
        if self.is_open:
            self._send(f"play {self.ALIAS} from {int(start_ms)}")

    def pause(self):
        if self.is_open:
            self._send(f"pause {self.ALIAS}")

    def resume(self):
        if self.is_open:
            self._send(f"resume {self.ALIAS}")

    def stop(self):
        if self.is_open:
            self._send(f"stop {self.ALIAS}")

    def close(self):
        if self.is_open:
            self._send(f"close {self.ALIAS}")
            self.is_open = False

    def set_volume(self, pct):  # 0-100
        if self.is_open:
            self._send(f"setaudio {self.ALIAS} volume to {int(pct * 10)}")

    def mode(self):
        if not self.is_open:
            return "closed"
        return self._send(f"status {self.ALIAS} mode")[1]

    def position(self):
        if not self.is_open:
            return 0
        try:
            return int(self._send(f"status {self.ALIAS} position")[1] or 0)
        except ValueError:
            return 0

    def length(self):
        if not self.is_open:
            return 0
        try:
            return int(self._send(f"status {self.ALIAS} length")[1] or 0)
        except ValueError:
            return 0


class Recorder:
    """Records the default microphone to a WAV file using Windows MCI."""

    ALIAS = "ttsrecorder"

    def __init__(self):
        self._mci = ctypes.windll.winmm.mciSendStringW
        self.recording = False
        self.started = 0.0

    def _send(self, cmd):
        buf = ctypes.create_unicode_buffer(256)
        err = self._mci(cmd, buf, 255, 0)
        if err:
            ebuf = ctypes.create_unicode_buffer(256)
            ctypes.windll.winmm.mciGetErrorStringW(err, ebuf, 255)
            raise RuntimeError(ebuf.value or f"MCI error {err}")
        return buf.value

    def start(self):
        self._mci(f"close {self.ALIAS}", None, 0, 0)
        self._send(f"open new type waveaudio alias {self.ALIAS}")
        try:
            self._send(f"set {self.ALIAS} bitspersample 16 samplespersec 44100 channels 1 "
                       f"alignment 2 bytespersec 88200")
        except RuntimeError:
            pass  # fall back to device defaults
        self._send(f"record {self.ALIAS}")
        self.recording = True
        self.started = time.time()

    def stop(self, out_path):
        if not self.recording:
            return
        self.recording = False
        try:
            self._send(f"stop {self.ALIAS}")
            self._send(f'save {self.ALIAS} "{out_path}"')
        finally:
            self._mci(f"close {self.ALIAS}", None, 0, 0)

    def cancel(self):
        if self.recording:
            self.recording = False
            self._mci(f"close {self.ALIAS}", None, 0, 0)

    def elapsed(self):
        return time.time() - self.started if self.recording else 0


def transcribe_wav(path):
    """Speech-to-text on a WAV file with the built-in Windows recogniser (offline)."""
    ps = (
        "Add-Type -AssemblyName System.Speech;"
        "$r=New-Object System.Speech.Recognition.SpeechRecognitionEngine;"
        "$r.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar));"
        f"$r.SetInputToWaveFile('{path}');"
        "$out=@();while($true){$x=$r.Recognize();if($x -eq $null){break};$out+=$x.Text};"
        "$r.Dispose();[Console]::OutputEncoding=[Text.Encoding]::UTF8;$out -join ' '"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True, text=True, encoding="utf-8", timeout=600,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "Transcription failed")
    return res.stdout.strip()


# ---------------------------------------------------------------- engines
def load_online_voices():
    if edge_tts is None:
        return []
    voices = asyncio.run(edge_tts.list_voices())
    out = []
    for v in voices:
        tag = v.get("VoiceTag") or {}
        short = v["ShortName"]
        nice = short.split("-", 2)[-1].replace("Neural", "")
        out.append({
            "id": short,
            "name": nice,
            "gender": v.get("Gender", ""),
            "locale": v.get("Locale", ""),
            "language": v.get("LocaleName") or v.get("FriendlyName", "").split(" - ")[-1],
            "style": ", ".join(tag.get("VoicePersonalities", []) or tag.get("ContentCategories", [])),
            "engine": "online",
        })
    out.sort(key=lambda d: (d["language"], d["name"]))
    return out


def load_offline_voices():
    ps = (
        "Add-Type -AssemblyName System.Speech;"
        "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        "$s.GetInstalledVoices()|%{$i=$_.VoiceInfo;"
        "\"$($i.Name)|$($i.Gender)|$($i.Culture.Name)|$($i.Culture.DisplayName)|$($i.Age)\"}"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception:
        return []
    out = []
    for line in res.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 5:
            continue
        name, gender, locale, lang, age = parts
        out.append({
            "id": name,
            "name": name.replace("Microsoft ", "").replace(" Desktop", ""),
            "gender": gender,
            "locale": locale,
            "language": lang,
            "style": f"Offline, {age}",
            "engine": "offline",
        })
    return out


def synth_online(text, voice, rate, pitch, volume, out_path):
    """Returns list of word timings [(start_ms, end_ms, word)] and SRT text."""
    comm = edge_tts.Communicate(
        text, voice,
        rate=f"{rate:+d}%", pitch=f"{pitch:+d}Hz", volume=f"{volume:+d}%",
        boundary="WordBoundary",
    )
    words = []
    sub = edge_tts.SubMaker()

    async def run():
        with open(out_path, "wb") as f:
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
                    sub.feed(chunk)
                    start = chunk["offset"] / 10000
                    words.append((start, start + chunk["duration"] / 10000, chunk["text"]))

    asyncio.run(run())
    try:
        srt = sub.get_srt()
    except Exception:
        srt = ""
    return words, srt


def synth_offline(text, voice, rate, volume, out_path):
    """Uses Windows System.Speech via PowerShell to write a WAV file."""
    txt_path = out_path + ".txt"
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(text)
    sapi_rate = max(-10, min(10, round(rate / 10)))        # -10..10
    sapi_vol = max(0, min(100, 100 + volume))              # 0..100
    ps = (
        "Add-Type -AssemblyName System.Speech;"
        "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"$s.SelectVoice('{voice.replace(chr(39), chr(39) * 2)}');"
        f"$s.Rate={sapi_rate};$s.Volume={sapi_vol};"
        f"$s.SetOutputToWaveFile('{out_path}');"
        f"$s.Speak([IO.File]::ReadAllText('{txt_path}',[Text.Encoding]::UTF8));"
        "$s.Dispose()"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True, text=True, timeout=600,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        os.remove(txt_path)
    except OSError:
        pass
    if res.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError(res.stderr.strip() or "Offline speech failed")
    return [], ""


# ---------------------------------------------------------------- app
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Text To Voice Studio")
        self.geometry("1180x760")
        self.minsize(980, 620)

        self.player = Player()
        self.recorder = Recorder()
        self.recording_path = None
        self.settings = self._load_settings()
        self.favorites = set(self.settings.get("favorites", []))
        self.all_voices = []
        self.filtered = []
        self.words = []
        self.word_spans = []
        self.last_audio = None
        self.last_srt = ""
        self.last_key = None
        self.busy = False
        self.paused = False

        self._build_style()
        self._build_ui()
        self._bind_keys()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.status("Loading voices...")
        threading.Thread(target=self._load_voices_thread, daemon=True).start()
        self.after(100, self._tick)

    # ---------- settings
    def _load_settings(self):
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_settings(self):
        sel = self._selected_voice()
        data = {
            "favorites": sorted(self.favorites),
            "voice": sel["id"] if sel else self.settings.get("voice"),
            "rate": self.rate.get(), "pitch": self.pitch.get(),
            "volume": self.volume.get(), "playvol": self.playvol.get(),
            "engine": self.engine.get(), "theme": self.theme.get(),
            "highlight": self.highlight.get(),
            "text": self.text.get("1.0", "end-1c")[:20000],
        }
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError:
            pass

    # ---------- look
    THEMES = {
        "Dark": dict(bg="#1e1f26", panel="#272934", fg="#e8e8f0", sub="#9a9cb0",
                     accent="#7c6cff", entry="#14151b", hl="#ffd166", hlfg="#111"),
        "Light": dict(bg="#f3f4f8", panel="#ffffff", fg="#1c1d24", sub="#5d6070",
                      accent="#5a48f0", entry="#ffffff", hl="#ffe08a", hlfg="#111"),
        "Ocean": dict(bg="#0f2230", panel="#163246", fg="#e0f2ff", sub="#8fb7cf",
                      accent="#2bb3c0", entry="#0b1a25", hl="#ffb703", hlfg="#111"),
        "Sunset": dict(bg="#2b1a24", panel="#3a2330", fg="#ffe9e0", sub="#d1a3a8",
                       accent="#ff7a59", entry="#1f1219", hl="#ffd23f", hlfg="#111"),
    }

    def _build_style(self):
        self.style = ttk.Style(self)
        self.style.theme_use("clam")
        self.theme = tk.StringVar(value=self.settings.get("theme", "Dark"))

    def apply_theme(self, *_):
        c = self.THEMES.get(self.theme.get(), self.THEMES["Dark"])
        s = self.style
        self.configure(bg=c["bg"])
        s.configure(".", background=c["bg"], foreground=c["fg"], fieldbackground=c["entry"],
                    bordercolor=c["panel"], font=("Segoe UI", 10))
        s.configure("TFrame", background=c["bg"])
        s.configure("Panel.TFrame", background=c["panel"])
        s.configure("TLabel", background=c["bg"], foreground=c["fg"])
        s.configure("Panel.TLabel", background=c["panel"], foreground=c["fg"])
        s.configure("Sub.TLabel", background=c["panel"], foreground=c["sub"], font=("Segoe UI", 9))
        s.configure("Title.TLabel", background=c["bg"], foreground=c["fg"], font=("Segoe UI Semibold", 16))
        s.configure("H.TLabel", background=c["panel"], foreground=c["fg"], font=("Segoe UI Semibold", 11))
        s.configure("Status.TLabel", background=c["panel"], foreground=c["sub"], padding=(10, 4))
        s.configure("TButton", background=c["panel"], foreground=c["fg"], padding=(10, 6), borderwidth=0)
        s.map("TButton", background=[("active", c["accent"]), ("disabled", c["bg"])],
              foreground=[("disabled", c["sub"])])
        s.configure("Accent.TButton", background=c["accent"], foreground="#fff",
                    font=("Segoe UI Semibold", 11), padding=(16, 8))
        s.map("Accent.TButton", background=[("active", c["fg"]), ("disabled", c["sub"])],
              foreground=[("active", c["bg"])])
        s.configure("TCheckbutton", background=c["panel"], foreground=c["fg"])
        s.map("TCheckbutton", background=[("active", c["panel"])])
        s.configure("TRadiobutton", background=c["panel"], foreground=c["fg"])
        s.map("TRadiobutton", background=[("active", c["panel"])])
        s.configure("Horizontal.TScale", background=c["panel"], troughcolor=c["entry"])
        s.configure("TCombobox", fieldbackground=c["entry"], foreground=c["fg"],
                    background=c["panel"], arrowcolor=c["fg"])
        s.map("TCombobox", fieldbackground=[("readonly", c["entry"])],
              foreground=[("readonly", c["fg"])])
        s.configure("TEntry", fieldbackground=c["entry"], foreground=c["fg"], insertcolor=c["fg"])
        s.configure("Treeview", background=c["entry"], fieldbackground=c["entry"],
                    foreground=c["fg"], rowheight=24, borderwidth=0)
        s.map("Treeview", background=[("selected", c["accent"])], foreground=[("selected", "#fff")])
        s.configure("Treeview.Heading", background=c["panel"], foreground=c["sub"],
                    font=("Segoe UI Semibold", 9), borderwidth=0)
        s.configure("Horizontal.TProgressbar", background=c["accent"], troughcolor=c["entry"])
        self.option_add("*TCombobox*Listbox.background", c["entry"])
        self.option_add("*TCombobox*Listbox.foreground", c["fg"])
        if hasattr(self, "text"):
            self.text.configure(bg=c["entry"], fg=c["fg"], insertbackground=c["fg"],
                                selectbackground=c["accent"])
            self.text.tag_configure("speaking", background=c["hl"], foreground=c["hlfg"])

    # ---------- layout
    def _build_ui(self):
        top = ttk.Frame(self, padding=(14, 10, 14, 4))
        top.pack(fill="x")
        ttk.Label(top, text="🔊  Text To Voice Studio", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="Theme").pack(side="right")
        th = ttk.Combobox(top, textvariable=self.theme, values=list(self.THEMES), width=8, state="readonly")
        th.pack(side="right", padx=6)
        th.bind("<<ComboboxSelected>>", self.apply_theme)

        body = ttk.Frame(self, padding=(14, 6))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(0, weight=1)

        # ----- left: text + controls
        left = ttk.Frame(body, style="Panel.TFrame", padding=12)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.rowconfigure(1, weight=1)
        left.columnconfigure(0, weight=1)

        hdr = ttk.Frame(left, style="Panel.TFrame")
        hdr.grid(row=0, column=0, sticky="ew")
        ttk.Label(hdr, text="Your text", style="H.TLabel").pack(side="left")
        self.count_lbl = ttk.Label(hdr, text="", style="Sub.TLabel")
        self.count_lbl.pack(side="right")

        tf = ttk.Frame(left, style="Panel.TFrame")
        tf.grid(row=1, column=0, sticky="nsew", pady=6)
        tf.rowconfigure(0, weight=1)
        tf.columnconfigure(0, weight=1)
        self.text = tk.Text(tf, wrap="word", font=("Segoe UI", 12), relief="flat",
                            padx=10, pady=10, undo=True, borderwidth=0)
        self.text.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(tf, command=self.text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.text.configure(yscrollcommand=sb.set)
        self.text.insert("1.0", self.settings.get("text") or SAMPLE_TEXT)
        self.text.bind("<<Modified>>", self._on_text_change)

        tools = ttk.Frame(left, style="Panel.TFrame")
        tools.grid(row=2, column=0, sticky="ew")
        for label, cmd in [("📂 Open .txt", self.open_file), ("📋 Paste", self.paste),
                           ("🧹 Clear", self.clear_text), ("✨ Sample", self.sample_text),
                           ("🔠 UPPER/lower", self.toggle_case)]:
            ttk.Button(tools, text=label, command=cmd).pack(side="left", padx=(0, 6))

        # sliders
        sl = ttk.Frame(left, style="Panel.TFrame")
        sl.grid(row=3, column=0, sticky="ew", pady=(12, 4))
        sl.columnconfigure(1, weight=1)
        self.rate = tk.IntVar(value=self.settings.get("rate", 0))
        self.pitch = tk.IntVar(value=self.settings.get("pitch", 0))
        self.volume = tk.IntVar(value=self.settings.get("volume", 0))
        self.playvol = tk.IntVar(value=self.settings.get("playvol", 100))
        self.pitch_scale = None
        rows = [("Speed", self.rate, -50, 100, "%"),
                ("Pitch", self.pitch, -50, 50, " Hz"),
                ("Voice volume", self.volume, -50, 50, "%"),
                ("Playback volume", self.playvol, 0, 100, "%")]
        self.slider_lbls = {}
        for i, (name, var, lo, hi, unit) in enumerate(rows):
            ttk.Label(sl, text=name, style="Panel.TLabel", width=15).grid(row=i, column=0, sticky="w", pady=2)
            sc = ttk.Scale(sl, from_=lo, to=hi, variable=var, orient="horizontal",
                           command=lambda v, var=var: var.set(round(float(v))))
            sc.grid(row=i, column=1, sticky="ew", padx=8)
            if name == "Pitch":
                self.pitch_scale = sc
            lbl = ttk.Label(sl, text="", style="Sub.TLabel", width=8)
            lbl.grid(row=i, column=2, sticky="e")
            self.slider_lbls[name] = (lbl, var, unit)
            var.trace_add("write", lambda *_: self._update_slider_labels())
        self.playvol.trace_add("write", lambda *_: self.player.set_volume(self.playvol.get()))
        self._update_slider_labels()

        pr = ttk.Frame(left, style="Panel.TFrame")
        pr.grid(row=4, column=0, sticky="ew", pady=(6, 2))
        ttk.Label(pr, text="Preset", style="Panel.TLabel").pack(side="left")
        self.preset = tk.StringVar(value="Normal")
        pc = ttk.Combobox(pr, textvariable=self.preset, values=list(PRESETS), width=16, state="readonly")
        pc.pack(side="left", padx=8)
        pc.bind("<<ComboboxSelected>>", self.apply_preset)
        ttk.Button(pr, text="↺ Reset", command=lambda: self.apply_preset(name="Normal")).pack(side="left")
        self.highlight = tk.BooleanVar(value=self.settings.get("highlight", True))
        ttk.Checkbutton(pr, text="Highlight words while speaking", variable=self.highlight).pack(side="right")

        # transport
        tr = ttk.Frame(left, style="Panel.TFrame")
        tr.grid(row=5, column=0, sticky="ew", pady=(10, 0))
        self.speak_btn = ttk.Button(tr, text="▶  Speak", style="Accent.TButton", command=self.speak)
        self.speak_btn.pack(side="left")
        self.pause_btn = ttk.Button(tr, text="⏸ Pause", command=self.toggle_pause)
        self.pause_btn.pack(side="left", padx=6)
        ttk.Button(tr, text="⏹ Stop", command=self.stop).pack(side="left")
        ttk.Button(tr, text="🔁 Replay", command=self.replay).pack(side="left", padx=6)
        ttk.Button(tr, text="🗣 Speak selection", command=lambda: self.speak(selection=True)).pack(side="left")
        ttk.Button(tr, text="💾 Save audio", command=self.save_audio).pack(side="right")

        pg = ttk.Frame(left, style="Panel.TFrame")
        pg.grid(row=6, column=0, sticky="ew", pady=(10, 0))
        pg.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(pg, mode="determinate", maximum=1000)
        self.progress.grid(row=0, column=0, sticky="ew")
        self.time_lbl = ttk.Label(pg, text="0:00 / 0:00", style="Sub.TLabel", width=12, anchor="e")
        self.time_lbl.grid(row=0, column=1, padx=(8, 0))

        # recorder
        rc = ttk.Frame(left, style="Panel.TFrame")
        rc.grid(row=7, column=0, sticky="ew", pady=(12, 0))
        ttk.Label(rc, text="🎙 Record", style="H.TLabel").pack(side="left", padx=(0, 10))
        self.rec_btn = ttk.Button(rc, text="⏺ Record mic", command=self.toggle_record)
        self.rec_btn.pack(side="left")
        self.rec_play_btn = ttk.Button(rc, text="▶ Play", command=self.play_recording)
        self.rec_play_btn.pack(side="left", padx=6)
        self.rec_save_btn = ttk.Button(rc, text="💾 Save", command=self.save_recording)
        self.rec_save_btn.pack(side="left")
        self.rec_tx_btn = ttk.Button(rc, text="📝 To text", command=self.transcribe_recording)
        self.rec_tx_btn.pack(side="left", padx=6)
        self.rec_lbl = ttk.Label(rc, text="No recording yet", style="Sub.TLabel")
        self.rec_lbl.pack(side="left", padx=(6, 0))
        for b in (self.rec_play_btn, self.rec_save_btn, self.rec_tx_btn):
            b.state(["disabled"])

        # ----- right: voices
        right = ttk.Frame(body, style="Panel.TFrame", padding=12)
        right.grid(row=0, column=1, sticky="nsew")
        right.rowconfigure(4, weight=1)
        right.columnconfigure(0, weight=1)

        ttk.Label(right, text="Voices", style="H.TLabel").grid(row=0, column=0, sticky="w")
        eng = ttk.Frame(right, style="Panel.TFrame")
        eng.grid(row=1, column=0, sticky="ew", pady=4)
        self.engine = tk.StringVar(value=self.settings.get("engine", "all"))
        for txt, val in [("All", "all"), ("Online neural", "online"), ("Offline (this PC)", "offline")]:
            ttk.Radiobutton(eng, text=txt, value=val, variable=self.engine,
                            command=self.refilter).pack(side="left", padx=(0, 10))

        flt = ttk.Frame(right, style="Panel.TFrame")
        flt.grid(row=2, column=0, sticky="ew", pady=4)
        flt.columnconfigure(1, weight=1)
        ttk.Label(flt, text="🔎", style="Panel.TLabel").grid(row=0, column=0)
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self.refilter())
        ttk.Entry(flt, textvariable=self.search).grid(row=0, column=1, sticky="ew", padx=6)
        self.gender = tk.StringVar(value="Any gender")
        g = ttk.Combobox(flt, textvariable=self.gender, values=["Any gender", "Female", "Male"],
                         width=11, state="readonly")
        g.grid(row=0, column=2)
        g.bind("<<ComboboxSelected>>", lambda e: self.refilter())

        flt2 = ttk.Frame(right, style="Panel.TFrame")
        flt2.grid(row=3, column=0, sticky="ew", pady=4)
        flt2.columnconfigure(0, weight=1)
        self.language = tk.StringVar(value="All languages")
        self.lang_box = ttk.Combobox(flt2, textvariable=self.language, state="readonly")
        self.lang_box.grid(row=0, column=0, sticky="ew")
        self.lang_box.bind("<<ComboboxSelected>>", lambda e: self.refilter())
        self.fav_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(flt2, text="★ Favourites only", variable=self.fav_only,
                        command=self.refilter).grid(row=0, column=1, padx=(8, 0))

        lf = ttk.Frame(right, style="Panel.TFrame")
        lf.grid(row=4, column=0, sticky="nsew", pady=6)
        lf.rowconfigure(0, weight=1)
        lf.columnconfigure(0, weight=1)
        cols = ("fav", "name", "gender", "language", "style")
        self.tree = ttk.Treeview(lf, columns=cols, show="headings", selectmode="browse")
        for col, w, t in [("fav", 30, "★"), ("name", 120, "Voice"), ("gender", 65, "Gender"),
                          ("language", 170, "Language"), ("style", 140, "Personality")]:
            self.tree.heading(col, text=t, command=lambda c=col: self.sort_by(c))
            self.tree.column(col, width=w, minwidth=w if col == "fav" else 50,
                             stretch=col not in ("fav", "gender"), anchor="center" if col == "fav" else "w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(lf, command=self.tree.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_voice_select)
        self.tree.bind("<Double-1>", lambda e: self.preview_voice())

        vb = ttk.Frame(right, style="Panel.TFrame")
        vb.grid(row=5, column=0, sticky="ew")
        ttk.Button(vb, text="👂 Preview", command=self.preview_voice).pack(side="left")
        ttk.Button(vb, text="★ Favourite", command=self.toggle_fav).pack(side="left", padx=6)
        ttk.Button(vb, text="🎲 Random", command=self.random_voice).pack(side="left")
        ttk.Button(vb, text="🎭 Voice roulette", command=self.voice_roulette).pack(side="left", padx=6)
        self.voice_lbl = ttk.Label(right, text="", style="Sub.TLabel")
        self.voice_lbl.grid(row=6, column=0, sticky="w", pady=(6, 0))

        # status bar
        self.status_lbl = ttk.Label(self, text="", style="Status.TLabel", anchor="w")
        self.status_lbl.pack(fill="x", side="bottom")

        self.apply_theme()
        self._update_count()

    def _bind_keys(self):
        self.bind("<Control-Return>", lambda e: (self.speak(), "break")[1])
        self.bind("<Escape>", lambda e: self.stop())
        self.bind("<Control-s>", lambda e: self.save_audio())
        self.bind("<Control-o>", lambda e: self.open_file())
        self.bind("<Control-r>", lambda e: self.toggle_record())

        def space(e):
            if e.widget is not self.text and not isinstance(e.widget, (ttk.Entry, tk.Entry)):
                self.toggle_pause()
        self.bind("<space>", space)

    # ---------- helpers
    def status(self, msg):
        self.status_lbl.configure(text=msg)

    def _update_slider_labels(self):
        for name, (lbl, var, unit) in self.slider_lbls.items():
            try:
                v = var.get()
            except tk.TclError:
                continue
            sign = "+" if v > 0 and name != "Playback volume" else ""
            lbl.configure(text=f"{sign}{v}{unit}")

    def _on_text_change(self, _=None):
        self.text.edit_modified(False)
        self._update_count()

    def _update_count(self):
        t = self.text.get("1.0", "end-1c")
        words = len(t.split())
        mins = words / 150 / max(0.3, 1 + self.rate.get() / 100) if hasattr(self, "rate") else words / 150
        self.count_lbl.configure(
            text=f"{len(t):,} chars · {words:,} words · ~{int(mins)}m {int(mins * 60) % 60:02d}s to read")

    def apply_preset(self, _=None, name=None):
        name = name or self.preset.get()
        self.preset.set(name)
        r, p, v = PRESETS[name]
        self.rate.set(r)
        self.pitch.set(p)
        self.volume.set(v)
        self.status(f"Preset: {name}")

    # ---------- text tools
    def open_file(self):
        path = filedialog.askopenfilename(filetypes=[("Text files", "*.txt *.md *.srt"), ("All files", "*.*")])
        if not path:
            return
        for enc in ("utf-8", "utf-16", "cp1252"):
            try:
                with open(path, encoding=enc) as f:
                    data = f.read()
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
        else:
            messagebox.showerror("Open", "Could not read that file.")
            return
        self.text.delete("1.0", "end")
        self.text.insert("1.0", data)
        self.status(f"Loaded {os.path.basename(path)}")

    def paste(self):
        try:
            self.text.insert("insert", self.clipboard_get())
        except tk.TclError:
            pass

    def clear_text(self):
        self.text.delete("1.0", "end")

    def sample_text(self):
        self.text.delete("1.0", "end")
        self.text.insert("1.0", SAMPLE_TEXT)

    def toggle_case(self):
        t = self.text.get("1.0", "end-1c")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", t.lower() if t.isupper() else t.upper())

    # ---------- voices
    def _load_voices_thread(self):
        offline = load_offline_voices()
        try:
            online = load_online_voices()
            err = None
        except Exception as e:
            online, err = [], e
        self.after(0, lambda: self._voices_loaded(online + offline, err))

    def _voices_loaded(self, voices, err):
        self.all_voices = voices
        langs = sorted({v["language"] for v in voices if v["language"]})
        self.lang_box.configure(values=["All languages"] + langs)
        # default to English-ish if user has no saved voice
        self.refilter()
        saved = self.settings.get("voice")
        target = saved or "en-AU-NatashaNeural"
        if not self.select_voice_id(target):
            self.select_voice_id("en-US-AriaNeural") or (self.filtered and self.select_voice_id(self.filtered[0]["id"]))
        n_on = sum(v["engine"] == "online" for v in voices)
        n_off = len(voices) - n_on
        msg = f"Ready · {n_on} online neural voices + {n_off} offline voices in {len(langs)} languages"
        if err:
            msg = f"Online voices unavailable ({err}). Using {n_off} offline voices."
        self.status(msg)

    def refilter(self):
        q = self.search.get().lower().strip()
        eng = self.engine.get()
        gen = self.gender.get()
        lang = self.language.get()
        out = []
        for v in self.all_voices:
            if eng != "all" and v["engine"] != eng:
                continue
            if gen != "Any gender" and v["gender"] != gen:
                continue
            if lang != "All languages" and v["language"] != lang:
                continue
            if self.fav_only.get() and v["id"] not in self.favorites:
                continue
            if q and q not in " ".join([v["name"], v["language"], v["locale"], v["style"], v["id"]]).lower():
                continue
            out.append(v)
        self.filtered = out
        self._fill_tree()

    def _fill_tree(self):
        sel = self._selected_voice()
        self.tree.delete(*self.tree.get_children())
        for v in self.filtered:
            self.tree.insert("", "end", iid=v["id"], values=(
                "★" if v["id"] in self.favorites else "",
                v["name"] + ("" if v["engine"] == "online" else "  (offline)"),
                v["gender"], v["language"], v["style"]))
        if sel and self.tree.exists(sel["id"]):
            self.tree.selection_set(sel["id"])
            self.tree.see(sel["id"])
        self.voice_lbl.configure(text=f"Showing {len(self.filtered)} of {len(self.all_voices)} voices")

    def sort_by(self, col):
        key = {"fav": lambda v: v["id"] not in self.favorites, "name": lambda v: v["name"],
               "gender": lambda v: v["gender"], "language": lambda v: v["language"],
               "style": lambda v: v["style"]}[col]
        rev = getattr(self, "_sort_rev", False) and getattr(self, "_sort_col", None) == col
        self.filtered.sort(key=key, reverse=rev)
        self._sort_col, self._sort_rev = col, not rev
        self._fill_tree()

    def _voice_by_id(self, vid):
        return next((v for v in self.all_voices if v["id"] == vid), None)

    def _selected_voice(self):
        if not hasattr(self, "tree"):
            return None
        s = self.tree.selection()
        return self._voice_by_id(s[0]) if s else None

    def select_voice_id(self, vid):
        if self.tree.exists(vid):
            self.tree.selection_set(vid)
            self.tree.see(vid)
            return True
        return False

    def _on_voice_select(self, _=None):
        v = self._selected_voice()
        if not v:
            return
        offline = v["engine"] == "offline"
        if self.pitch_scale is not None:
            self.pitch_scale.state(["disabled"] if offline else ["!disabled"])
        extra = "  (pitch not supported offline)" if offline else ""
        self.status(f"Voice: {v['name']} · {v['gender']} · {v['language']}{extra}")

    def toggle_fav(self):
        v = self._selected_voice()
        if not v:
            return
        if v["id"] in self.favorites:
            self.favorites.discard(v["id"])
            self.status(f"Removed {v['name']} from favourites")
        else:
            self.favorites.add(v["id"])
            self.status(f"Added {v['name']} to favourites ★")
        self.tree.set(v["id"], "fav", "★" if v["id"] in self.favorites else "")
        self._save_settings()

    def random_voice(self):
        if self.filtered:
            v = random.choice(self.filtered)
            self.select_voice_id(v["id"])
            self.preview_voice()

    def voice_roulette(self):
        """Speak the text with a different random voice + random preset."""
        if not self.filtered:
            return
        v = random.choice(self.filtered)
        self.select_voice_id(v["id"])
        self.apply_preset(name=random.choice(list(PRESETS)))
        self.speak()

    def preview_voice(self):
        v = self._selected_voice()
        if not v:
            return
        first = v["name"].split()[0]
        self._synthesize(f"Hi, I'm {first}. This is what my voice sounds like.", v, highlight=False)

    # ---------- speech
    def _current_text(self, selection=False):
        if selection:
            try:
                return self.text.get("sel.first", "sel.last"), self.text.index("sel.first")
            except tk.TclError:
                messagebox.showinfo("Speak selection", "Highlight some text first.")
                return None, None
        return self.text.get("1.0", "end-1c"), "1.0"

    def speak(self, selection=False):
        v = self._selected_voice()
        if not v:
            messagebox.showinfo("Speak", "Pick a voice first.")
            return
        text, start = self._current_text(selection)
        if text is None:
            return
        if not text.strip():
            self.status("Nothing to say - type some text first.")
            return
        self._synthesize(text, v, highlight=True, text_start=start)

    def _synthesize(self, text, voice, highlight=True, text_start="1.0", save_to=None, done=None):
        if self.busy:
            self.status("Still working on the last one...")
            return
        rate, pitch, vol = self.rate.get(), self.pitch.get(), self.volume.get()
        key = (text, voice["id"], rate, pitch, vol)
        if save_to is None and key == self.last_key and self.last_audio and os.path.exists(self.last_audio):
            self._start_playback(self.last_audio, text, text_start, highlight)
            return
        self.stop()
        self.busy = True
        self.speak_btn.state(["disabled"])
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status(f"Generating speech with {voice['name']}...")
        ext = ".mp3" if voice["engine"] == "online" else ".wav"
        out = os.path.join(TEMP_DIR, f"tts_{int(time.time() * 1000)}{ext}")

        def work():
            try:
                if voice["engine"] == "online":
                    words, srt = synth_online(text, voice["id"], rate, pitch, vol, out)
                else:
                    words, srt = synth_offline(text, voice["id"], rate, vol, out)
                self.after(0, lambda: self._synth_done(out, words, srt, text, text_start, highlight, key))
            except Exception as e:
                self.after(0, lambda e=e: self._synth_failed(e))

        threading.Thread(target=work, daemon=True).start()

    def _synth_failed(self, e):
        self.busy = False
        self.speak_btn.state(["!disabled"])
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        msg = str(e)
        if "Cannot connect" in msg or "getaddrinfo" in msg or "ClientConnector" in type(e).__name__:
            msg = "No internet connection. Online voices need internet - try an offline voice instead."
        self.status("Error: " + msg)
        messagebox.showerror("Speech failed", msg)

    def _synth_done(self, path, words, srt, text, text_start, highlight, key):
        self.busy = False
        self.speak_btn.state(["!disabled"])
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        old = self.last_audio
        self.last_audio, self.last_srt, self.last_key = path, srt, key
        self.words = words
        self._start_playback(path, text, text_start, highlight)
        if old and old != path:
            try:
                os.remove(old)
            except OSError:
                pass

    def _start_playback(self, path, text, text_start, highlight):
        # map word timings -> text positions for highlighting
        self.word_spans = []
        if highlight and self.words:
            pos = 0
            for start, end, w in self.words:
                i = text.find(w, pos)
                if i < 0:
                    continue
                self.word_spans.append((start, end, f"{text_start}+{i}c", f"{text_start}+{i + len(w)}c"))
                pos = i + len(w)
        try:
            self.player.load(path)
        except RuntimeError as e:
            messagebox.showerror("Playback", str(e))
            return
        self.player.set_volume(self.playvol.get())
        self.player.play()
        self.paused = False
        self.pause_btn.configure(text="⏸ Pause")
        self.status("Speaking... (Esc to stop)")

    def toggle_pause(self):
        m = self.player.mode()
        if m == "playing":
            self.player.pause()
            self.paused = True
            self.pause_btn.configure(text="▶ Resume")
            self.status("Paused")
        elif m == "paused":
            self.player.resume()
            self.paused = False
            self.pause_btn.configure(text="⏸ Pause")
            self.status("Speaking...")

    def stop(self):
        self.player.stop()
        self.paused = False
        self.pause_btn.configure(text="⏸ Pause")
        self.text.tag_remove("speaking", "1.0", "end")
        self.progress.configure(value=0)

    def replay(self):
        if self.player.is_open:
            self.player.play(0)
            self.pause_btn.configure(text="⏸ Pause")
            self.status("Replaying...")
        else:
            self.speak()

    def save_audio(self):
        v = self._selected_voice()
        if not v:
            messagebox.showinfo("Save", "Pick a voice first.")
            return
        text = self.text.get("1.0", "end-1c")
        if not text.strip():
            messagebox.showinfo("Save", "There is no text to save.")
            return
        ext = ".mp3" if v["engine"] == "online" else ".wav"
        path = filedialog.asksaveasfilename(
            defaultextension=ext, initialfile=f"speech_{v['name'].split()[0]}{ext}",
            filetypes=[("MP3 audio", "*.mp3")] if ext == ".mp3" else [("WAV audio", "*.wav")])
        if not path:
            return
        want_srt = v["engine"] == "online" and messagebox.askyesno(
            "Subtitles", "Also save a subtitle file (.srt) with timings?")
        rate, pitch, vol = self.rate.get(), self.pitch.get(), self.volume.get()
        self.status("Saving audio...")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)

        def work():
            try:
                if v["engine"] == "online":
                    _, srt = synth_online(text, v["id"], rate, pitch, vol, path)
                    if want_srt and srt:
                        with open(os.path.splitext(path)[0] + ".srt", "w", encoding="utf-8") as f:
                            f.write(srt)
                else:
                    synth_offline(text, v["id"], rate, vol, path)
                self.after(0, lambda: self._saved(path))
            except Exception as e:
                self.after(0, lambda e=e: self._synth_failed(e))

        threading.Thread(target=work, daemon=True).start()

    def _saved(self, path):
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.status(f"Saved to {path}")
        if messagebox.askyesno("Saved", f"Saved:\n{path}\n\nOpen the folder?"):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])

    # ---------- microphone recording
    def toggle_record(self):
        if self.recorder.recording:
            path = os.path.join(TEMP_DIR, f"rec_{int(time.time() * 1000)}.wav")
            secs = self.recorder.elapsed()
            try:
                self.recorder.stop(path)
            except RuntimeError as e:
                self._rec_reset_btn()
                messagebox.showerror("Recording", f"Could not save the recording:\n{e}")
                return
            self._rec_reset_btn()
            if self.recording_path and os.path.exists(self.recording_path):
                try:
                    os.remove(self.recording_path)
                except OSError:
                    pass
            self.recording_path = path
            for b in (self.rec_play_btn, self.rec_save_btn, self.rec_tx_btn):
                b.state(["!disabled"])
            self.rec_lbl.configure(text=f"Recorded {self._fmt(secs * 1000)}")
            self.status("Recording finished - Play it, Save it, or turn it into text")
        else:
            self.stop()
            if self.player.is_open and self.player.mode() == "playing":
                self.player.stop()
            try:
                self.recorder.start()
            except RuntimeError as e:
                messagebox.showerror(
                    "Recording", f"Could not start recording:\n{e}\n\n"
                    "Check a microphone is plugged in and that Windows allows apps to use it "
                    "(Settings > Privacy & security > Microphone).")
                return
            self.rec_btn.configure(text="⏹ Stop recording")
            self.status("Recording from microphone... press Stop recording (or Ctrl+R) when done")

    def _rec_reset_btn(self):
        self.rec_btn.configure(text="⏺ Record mic")

    def play_recording(self):
        if not self.recording_path or self.recorder.recording:
            return
        self.stop()
        self.word_spans = []
        self.last_key = None
        try:
            self.player.load(self.recording_path)
        except RuntimeError as e:
            messagebox.showerror("Playback", str(e))
            return
        self.player.set_volume(self.playvol.get())
        self.player.play()
        self.pause_btn.configure(text="⏸ Pause")
        self.status("Speaking... (playing your recording)")

    def save_recording(self):
        if not self.recording_path:
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".wav", initialfile=f"recording_{time.strftime('%Y%m%d_%H%M%S')}.wav",
            filetypes=[("WAV audio", "*.wav")])
        if not path:
            return
        import shutil
        shutil.copyfile(self.recording_path, path)
        self._saved(path)

    def transcribe_recording(self):
        if not self.recording_path:
            return
        self.rec_tx_btn.state(["disabled"])
        self.status("Turning your recording into text (offline, English)...")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        src = self.recording_path

        def work():
            try:
                txt = transcribe_wav(src)
                self.after(0, lambda: self._transcribed(txt, None))
            except Exception as e:
                self.after(0, lambda e=e: self._transcribed(None, e))

        threading.Thread(target=work, daemon=True).start()

    def _transcribed(self, txt, err):
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.rec_tx_btn.state(["!disabled"])
        if err:
            self.status("Transcription failed")
            messagebox.showerror("To text", str(err))
            return
        if not txt:
            self.status("Couldn't make out any words in the recording")
            messagebox.showinfo("To text", "No words were recognised. Try speaking closer to the mic.")
            return
        cur = self.text.get("1.0", "end-1c").strip()
        if cur and messagebox.askyesno("To text", f"Recognised:\n\n{txt}\n\nReplace the current text?\n"
                                       "(No = add it to the end)"):
            self.text.delete("1.0", "end")
            cur = ""
        self.text.insert("end", ("\n" if cur else "") + txt)
        self.status("Recording converted to text ✔ - now pick any voice and press Speak")

    # ---------- loop
    def _tick(self):
        if self.recorder.recording:
            secs = self.recorder.elapsed()
            dot = "🔴" if int(secs * 2) % 2 == 0 else "⚪"
            self.rec_lbl.configure(text=f"{dot} Recording {self._fmt(secs * 1000)}")
        if self.player.is_open and not self.busy:
            mode = self.player.mode()
            pos, length = self.player.position(), self.player.length()
            if length:
                self.progress.configure(value=pos / length * 1000)
                self.time_lbl.configure(text=f"{self._fmt(pos)} / {self._fmt(length)}")
            if mode == "playing" and self.highlight.get() and self.word_spans:
                self.text.tag_remove("speaking", "1.0", "end")
                for start, end, a, b in self.word_spans:
                    if start <= pos < max(end, start + 120):
                        self.text.tag_add("speaking", a, b)
                        self.text.see(a)
                        break
            elif mode == "stopped":
                self.text.tag_remove("speaking", "1.0", "end")
                if self.status_lbl.cget("text").startswith(("Speaking", "Replaying")):
                    self.status("Done ✔")
        self.after(60, self._tick)

    @staticmethod
    def _fmt(ms):
        s = int(ms / 1000)
        return f"{s // 60}:{s % 60:02d}"

    def on_close(self):
        if self.recorder.recording and not messagebox.askyesno(
                "Quit", "You're still recording. Quit and throw the recording away?"):
            return
        self.recorder.cancel()
        self._save_settings()
        self.player.close()
        for f in os.listdir(TEMP_DIR):
            try:
                os.remove(os.path.join(TEMP_DIR, f))
            except OSError:
                pass
        self.destroy()


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()

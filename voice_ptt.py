"""
Voice PTT - "voice automático" para jogos.

Escuta o microfone e, quando detecta voz, SEGURA a tecla de push-to-talk do jogo.
Quando você para de falar (depois de um tempo de "soltura"), solta a tecla.

Requisitos:  pip install -r requirements.txt
Rodar:       python voice_ptt.py
Gerar .exe:  .\build.ps1
"""

import ctypes
import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from tkinter import ttk, messagebox

import customtkinter as ctk
import numpy as np
import pystray
import sounddevice as sd
from PIL import Image, ImageDraw

try:
    import onnxruntime as ort      # detector de fala por IA (Silero VAD)
except Exception:
    ort = None

CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "VoicePTT")
os.makedirs(CONFIG_DIR, exist_ok=True)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


def make_icon(color):
    """Desenha um microfone simples na cor indicada (para a bandeja e a janela)."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=color)
    d.rounded_rectangle((24, 12, 40, 38), radius=8, fill="white")
    d.arc((18, 20, 46, 46), start=0, end=180, fill="white", width=4)
    d.line((32, 46, 32, 53), fill="white", width=4)
    d.line((24, 53, 40, 53), fill="white", width=4)
    return img


def make_power_icon(size=96, color="white"):
    """Símbolo de ligar desenhado (não depende de fonte)."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    w = max(3, size // 11)
    pad = size // 6
    d.arc((pad, pad, size - pad, size - pad), start=-60, end=240, fill=color, width=w)
    d.line((size // 2, pad - w // 2, size // 2, size // 2), fill=color, width=w)
    return img


ICON_COLORS = {"off": "#666666", "listening": "#2563eb", "talking": "#16a34a"}

# --------------------------------------------------------------------------------------
# Envio de teclas via SendInput (scancode) -> funciona na maioria dos jogos (DirectInput)
# --------------------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
XBUTTON1, XBUTTON2 = 0x0001, 0x0002
MAPVK_VK_TO_VSC_EX = 4
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
user32.MapVirtualKeyW.restype = wintypes.UINT

# Botões do mouse que podem ser usados como PTT
MOUSE_BINDS = {
    "Mouse 4 (lateral trás)": ("x", XBUTTON1),
    "Mouse 5 (lateral frente)": ("x", XBUTTON2),
    "Botão do meio": ("mid", 0),
}

# keysym do Tk -> VK específico (Tk não diferencia esquerda/direita pelo keycode)
SIDED_VK = {"Control_L": 0xA2, "Control_R": 0xA3, "Shift_L": 0xA0, "Shift_R": 0xA1,
            "Alt_L": 0xA4, "Alt_R": 0xA5}


def _send(inp):
    if user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) != 1:
        raise ctypes.WinError(ctypes.get_last_error())


# Marca colocada em toda tecla/clique que o PRÓPRIO programa envia. Os hooks ignoram só
# o que tem essa marca; teclas simuladas por outros programas (ex.: software do mouse
# que transforma um botão em tecla) continuam sendo reconhecidas.
VPTT_TAG = 0x56505454


def send_bind(bind, down):
    """bind = {"kind": "key", "vk": int} ou {"kind": "mouse", "name": str}"""
    inp = INPUT()
    if bind["kind"] == "key":
        sc = user32.MapVirtualKeyW(bind["vk"], MAPVK_VK_TO_VSC_EX)
        flags = KEYEVENTF_SCANCODE
        if (sc >> 8) in (0xE0, 0xE1):
            flags |= KEYEVENTF_EXTENDEDKEY
        if not down:
            flags |= KEYEVENTF_KEYUP
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(0, sc & 0xFF, flags, 0, VPTT_TAG)
    else:
        kind, data = MOUSE_BINDS[bind["name"]]
        inp.type = INPUT_MOUSE
        if kind == "x":
            inp.mi = MOUSEINPUT(0, 0, data, MOUSEEVENTF_XDOWN if down else MOUSEEVENTF_XUP, 0, VPTT_TAG)
        else:
            inp.mi = MOUSEINPUT(0, 0, 0, MOUSEEVENTF_MIDDLEDOWN if down else MOUSEEVENTF_MIDDLEUP, 0, VPTT_TAG)
    _send(inp)


# --------------------------------------------------------------------------------------
# Detector de voz (energia na faixa de voz + supressão de ruído + ataque/soltura)
# --------------------------------------------------------------------------------------
# Níveis de supressão: (fator de subtração do ruído, limite de "planura" espectral)
#  - subtração: aprende o ruído constante (ventilador, ar-condicionado, PC) e desconta
#  - planura: voz tem harmônicos (espectro "pontudo"); teclado/cliques/chiado são
#    "planos". Frames planos demais não contam como voz.
NOISE_LEVELS = {
    "Desligada": (0.0, None),
    "Leve": (1.5, None),
    "Média": (2.5, 0.45),
    "Forte": (4.0, 0.35),
}


class SpeechDetector:
    """Detecção de fala por IA (Silero VAD, rede neural pequena, como a do Discord).
    Dá a probabilidade de ter fala humana a cada 32 ms; ignora teclado, mouse,
    ventilador, música etc. Roda com o áudio convertido para 16 kHz."""
    SR = 16000
    CHUNK = 512           # 32 ms
    CTX = 64

    def __init__(self, model_path):
        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(model_path, so, providers=["CPUExecutionProvider"])
        self._sr = np.array(self.SR, np.int64)
        self.reset()

    def reset(self):
        self._state = np.zeros((2, 1, 128), np.float32)
        self._ctx = np.zeros(self.CTX, np.float32)
        self._buf = np.zeros(0, np.float32)

    def feed(self, x, sr):
        """Recebe áudio na taxa do mic e devolve as probabilidades de fala (uma a cada 32 ms)."""
        if sr % self.SR == 0:
            f = sr // self.SR
            n = len(x) // f * f
            y = x[:n].reshape(-1, f).mean(axis=1)
        else:
            n_out = int(round(len(x) * self.SR / sr))
            y = np.interp(np.linspace(0, len(x) - 1, n_out), np.arange(len(x)), x)
        self._buf = np.concatenate([self._buf, y.astype(np.float32)])
        out = []
        while len(self._buf) >= self.CHUNK:
            ch, self._buf = self._buf[:self.CHUNK], self._buf[self.CHUNK:]
            inp = np.concatenate([self._ctx, ch])[None]
            p, self._state = self.sess.run(None, {"input": inp, "state": self._state, "sr": self._sr})
            self._ctx = ch[-self.CTX:]
            out.append(float(p[0, 0]))
        return out


TAB_LABELS = {"main": "🎙  Principal", "ov": "🖥  Overlay"}
DETECT_LABELS = {"ia": "🤖  Fala (IA)", "nivel": "📊  Volume"}


class VoiceGate:
    BLOCK_MS = 20
    NOISE_ADAPT = 0.97       # frames sem voz: aprende o ruído em ~0,7 s
    NOISE_ADAPT_VOICE = 0.998  # frames acima do limiar: aprende devagar (~10 s), evita travar ligado
    NOISE_LIKE_FLAT = 0.3      # mic aberto: só aprende o que tem espectro plano (ruído, não voz)

    def __init__(self, on_change):
        self.on_change = on_change          # callback(talking: bool)
        self.threshold_db = -40.0
        self.attack_ms = 60                 # tempo falando antes de apertar (evita cliques/ruídos)
        self.release_ms = 500               # tempo em silêncio antes de soltar
        self.level_db = -100.0
        self.talking = False
        self._above_ms = 0
        self._below_ms = 0
        self._stream = None
        self._calib = None
        self.noise_level = "Média"
        self._noise = None
        self.detection = "nivel"           # "ia" (Silero) ou "nivel" (volume)
        self.vad = None                    # SpeechDetector, se a IA estiver disponível
        self.speech_prob = 0.0
    VAD_ON = 0.5                           # IA: abre com 50% de certeza de fala...
    VAD_OFF = 0.35                         # ...e só conta como silêncio abaixo de 35%

    def start(self, device_index):
        self.stop()
        info = sd.query_devices(device_index, "input")
        sr = int(info["default_samplerate"])
        self._block = int(sr * self.BLOCK_MS / 1000)
        freqs = np.fft.rfftfreq(self._block, 1 / sr)
        self._band = (freqs >= 250) & (freqs <= 3800)   # faixa principal da voz humana
        self._window = np.hanning(self._block).astype(np.float32)
        self._noise = None
        self._sr = sr
        self.speech_prob = 0.0
        if self.vad is not None:
            self.vad.reset()
        self._stream = sd.InputStream(device=device_index, channels=1, samplerate=sr,
                                      blocksize=self._block, dtype="float32",
                                      callback=self._callback)
        self._stream.start()

    def stop(self):
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        self._set_talking(False)
        self.level_db = -100.0

    def calibrate(self, seconds=2.0):
        """Mede o ruído de fundo (fique em silêncio) e retorna o nível médio em dB."""
        self._calib = []
        time.sleep(seconds)
        vals, self._calib = self._calib, None
        if not vals:
            return None
        return float(np.percentile(vals, 90))

    def _callback(self, indata, frames, t, status):
        x = indata[:, 0]
        if len(x) != self._block:
            return
        p = (np.abs(np.fft.rfft(x * self._window)) ** 2)[self._band]
        oversub, flat_limit = NOISE_LEVELS.get(self.noise_level, (0.0, None))

        if self._noise is None:
            self._noise = p.copy()

        clean = np.maximum(p - oversub * self._noise, 0.0) if oversub else p
        db = 10 * np.log10(clean.sum() / (self._block ** 2) * 4 + 1e-12)
        self.level_db = db
        if self._calib is not None:
            self._calib.append(db)
            return

        is_voice = db >= self.threshold_db
        if is_voice and flat_limit is not None:
            flatness = np.exp(np.mean(np.log(p + 1e-20))) / (np.mean(p) + 1e-20)
            is_voice = flatness < flat_limit

        # estimativa contínua do espectro do ruído de fundo
        # com o mic aberto e som com cara de voz (espectro com harmônicos, nada plano),
        # não aprende: senão a própria voz vira "ruído", o nível cai no meio da fala
        # e a tecla é solta antes de você parar de falar
        raw_flat = np.exp(np.mean(np.log(p + 1e-20))) / (np.mean(p) + 1e-20)
        if self.talking and raw_flat < self.NOISE_LIKE_FLAT:
            a = 1.0
        else:
            a = self.NOISE_ADAPT_VOICE if db >= self.threshold_db else self.NOISE_ADAPT
        self._noise = a * self._noise + (1 - a) * p

        if self.detection == "ia" and self.vad is not None:
            for prob in self.vad.feed(x, self._sr):
                self.speech_prob = prob
                self._step(prob >= (self.VAD_OFF if self.talking else self.VAD_ON),
                           self.vad.CHUNK * 1000 // self.vad.SR)
            return
        self._step(is_voice, self.BLOCK_MS)

    def _step(self, is_voice, ms):
        if is_voice:
            self._above_ms += ms
            self._below_ms = 0
            if not self.talking and self._above_ms >= self.attack_ms:
                self._set_talking(True)
        else:
            self._below_ms += ms
            self._above_ms = 0
            if self.talking and self._below_ms >= self.release_ms:
                self._set_talking(False)

    def _set_talking(self, value):
        if value != self.talking:
            self.talking = value
            self.on_change(value)


# --------------------------------------------------------------------------------------
# Modo "por tecla": a tecla do jogo vira liga/desliga (toggle)
# --------------------------------------------------------------------------------------
# Um hook global de teclado/mouse intercepta a tecla FÍSICA e não deixa ela chegar ao
# jogo; o programa então segura (ou solta) a tecla de forma contínua. Assim a mesma tecla
# do jogo pode ser usada como interruptor sem que soltar o dedo feche o mic.
WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
WM_MBUTTONDOWN, WM_MBUTTONUP, WM_XBUTTONDOWN, WM_XBUTTONUP = 0x0207, 0x0208, 0x020B, 0x020C
WM_QUIT = 0x0012
LLKHF_INJECTED, LLMHF_INJECTED = 0x10, 0x01
LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD)
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)


class KeyToggle:
    def __init__(self, on_change):
        self.on_change = on_change      # callback(active: bool)
        self.active = False
        self._thread = None
        self._tid = None
        self._held = False              # tecla física está pressionada (ignora auto-repeat)

    def start(self, bind):
        self.stop()
        self.bind = bind
        self._held = False
        self._error = None
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,), daemon=True)
        self._thread.start()
        ready.wait(2)
        if self._error:
            raise self._error

    def stop(self):
        if self._thread is not None:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            self._thread.join(2)
            self._thread = None
        self.set_active(False, wait=True)   # solta a tecla antes de sair

    def set_active(self, value, wait=False):
        if value != self.active:
            self.active = value
            if wait:
                self.on_change(value)
            else:   # fora do hook: o hook precisa retornar rápido
                threading.Thread(target=self.on_change, args=(value,), daemon=True).start()

    def _physical(self, down):
        """Chamado para cada evento físico da tecla escolhida."""
        if down and not self._held:
            self._held = True
            self.set_active(not self.active)
        elif not down:
            self._held = False

    def _run(self, ready):
        self._tid = kernel32.GetCurrentThreadId()
        b = self.bind

        if b["kind"] == "key":
            def proc(n, wp, lp):
                if n == 0:
                    k = ctypes.cast(lp, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if k.vkCode == b["vk"] and k.dwExtraInfo != VPTT_TAG:
                        self._physical(wp in (WM_KEYDOWN, WM_SYSKEYDOWN))
                        return 1    # engole a tecla física
                return user32.CallNextHookEx(None, n, wp, lp)
            hook_type = WH_KEYBOARD_LL
        else:
            kind, xbtn = MOUSE_BINDS[b["name"]]

            def proc(n, wp, lp):
                if n == 0:
                    m = ctypes.cast(lp, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    if m.dwExtraInfo != VPTT_TAG:
                        if kind == "x" and wp in (WM_XBUTTONDOWN, WM_XBUTTONUP) and (m.mouseData >> 16) == xbtn:
                            self._physical(wp == WM_XBUTTONDOWN)
                            return 1
                        if kind == "mid" and wp in (WM_MBUTTONDOWN, WM_MBUTTONUP):
                            self._physical(wp == WM_MBUTTONDOWN)
                            return 1
                return user32.CallNextHookEx(None, n, wp, lp)
            hook_type = WH_MOUSE_LL

        self._proc = HOOKPROC(proc)     # mantém referência viva
        hook = user32.SetWindowsHookExW(hook_type, self._proc, kernel32.GetModuleHandleW(None), 0)
        if not hook:
            self._error = ctypes.WinError(ctypes.get_last_error())
            ready.set()
            return
        ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        user32.UnhookWindowsHookEx(hook)


# --------------------------------------------------------------------------------------
# Interface
# --------------------------------------------------------------------------------------
class KeyCapture:
    """Lê globalmente a próxima tecla do teclado ou botão do mouse (meio / laterais)."""

    def __init__(self):
        self.busy = False
        self._result = None
        self._lock = threading.Lock()

    def start(self):
        self.busy = True
        self._result = None
        threading.Thread(target=self._run, daemon=True).start()

    def take(self):
        with self._lock:
            r, self._result = self._result, None
        return r

    def _finish(self, value):
        with self._lock:
            self._result = value
        self.busy = False
        user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)

    def _run(self):
        self._tid = kernel32.GetCurrentThreadId()
        done = [False]

        def kproc(n, wp, lp):
            if n == 0 and not done[0]:
                k = ctypes.cast(lp, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if k.dwExtraInfo != VPTT_TAG and wp in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    done[0] = True
                    if k.vkCode == 0x1B:   # Esc cancela
                        self._finish("cancel")
                    else:
                        self._finish({"kind": "key", "vk": k.vkCode,
                                      "label": key_name(k.vkCode, k.scanCode, k.flags & 1)})
                    return 1
            return user32.CallNextHookEx(None, n, wp, lp)

        def mproc(n, wp, lp):
            if n == 0 and not done[0]:
                m = ctypes.cast(lp, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                name = None
                if m.dwExtraInfo != VPTT_TAG:
                    if wp == WM_XBUTTONDOWN:
                        name = {XBUTTON1: "Mouse 4 (lateral trás)",
                                XBUTTON2: "Mouse 5 (lateral frente)"}.get(m.mouseData >> 16)
                    elif wp == WM_MBUTTONDOWN:
                        name = "Botão do meio"
                if name:
                    done[0] = True
                    self._finish({"kind": "mouse", "name": name, "label": name})
                    return 1
            return user32.CallNextHookEx(None, n, wp, lp)

        kp, mp = HOOKPROC(kproc), HOOKPROC(mproc)
        hmod = kernel32.GetModuleHandleW(None)
        h1 = user32.SetWindowsHookExW(WH_KEYBOARD_LL, kp, hmod, 0)
        h2 = user32.SetWindowsHookExW(WH_MOUSE_LL, mp, hmod, 0)
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        user32.UnhookWindowsHookEx(h1)
        user32.UnhookWindowsHookEx(h2)


user32.GetKeyNameTextW.argtypes = (wintypes.LONG, wintypes.LPWSTR, ctypes.c_int)


def key_name(vk, scan, extended):
    if 0x7C <= vk <= 0x87:              # F13–F24: o Windows não tem nome para elas
        return f"F{vk - 0x6F}"
    buf = ctypes.create_unicode_buffer(64)
    if not scan:
        scan = user32.MapVirtualKeyW(vk, 0)
    if user32.GetKeyNameTextW((scan << 16) | (int(bool(extended)) << 24), buf, 64) > 0:
        return buf.value.upper() if len(buf.value) == 1 else buf.value
    return f"Tecla {vk}"


class BeepPlayer:
    """Toca bips num stream de saída que fica sempre aberto.

    Abrir o dispositivo de som a cada bip corta o começo do som (ou falha) em muitos
    PCs; com o stream aberto o bip sai inteiro e sem atraso.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._open_lock = threading.Lock()
        self._buf = np.zeros((0,), dtype=np.float32)
        self._stream = None
        self._sr = 48000
        self.device = None          # None = saída padrão do Windows

    def set_device(self, device):
        self.close()
        self.device = device

    def _ensure(self):
        with self._open_lock:
            self._open()

    def _open(self):
        if self._stream is not None:
            return
        info = sd.query_devices(self.device if self.device is not None else sd.default.device[1], "output")
        self._sr = int(info["default_samplerate"])
        ch = max(1, min(2, int(info["max_output_channels"])))
        self._stream = sd.OutputStream(device=self.device, samplerate=self._sr, channels=ch,
                                       dtype="float32", latency="low", callback=self._callback)
        self._stream.start()

    def _callback(self, outdata, frames, t, status):
        with self._lock:
            n = min(frames, len(self._buf))
            chunk, self._buf = self._buf[:n], self._buf[n:]
        outdata[:] = 0
        if n:
            outdata[:n] = chunk[:, None]

    def play(self, freq, volume):
        if volume <= 0:
            return
        self._ensure()
        sr = self._sr
        n = int(sr * 0.12)
        t = np.arange(n) / sr
        tone = np.sin(2 * np.pi * freq * t) * ((volume / 100) ** 2) * 0.9
        fade = int(sr * 0.008)
        tone[:fade] *= np.linspace(0, 1, fade)
        tone[-fade:] *= np.linspace(1, 0, fade)
        with self._lock:
            self._buf = tone.astype(np.float32)   # um bip novo substitui o anterior

    def close(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


BEEP_DEFAULT_OUT = "Padrão do Windows"

# ---------- paleta da interface ----------
C_BG = "#0f1117"
C_CARD = "#171a23"
C_CARD2 = "#1f2330"
C_BORDER = "#2a2f3d"
C_TEXT = "#e8eaf0"
C_MUTED = "#8a91a5"
C_BLUE = "#3b82f6"
C_BLUE_H = "#2563eb"
C_GREEN = "#22c55e"
C_GREEN_H = "#16a34a"
C_OFF = "#2a2f3d"
C_OFF_H = "#353b4c"
C_RED = "#f87171"
C_YELLOW = "#facc15"

MODE_LABELS = {"voz": "🎙  Por voz", "tecla": "⌨  Por tecla"}
NOISE_HELP = {
    "Desligada": "Sem filtro: qualquer som acima da linha ativa.",
    "Leve": "Ignora ruído constante (ventilador, PC).",
    "Média": "Ignora ruído constante, teclado e cliques. Recomendado.",
    "Forte": "Corta mais ruído, mas pode não pegar voz muito baixa.",
}


# ======================================================================================
# Atalho global (tecla ou combinação) para ligar/desligar o programa
# ======================================================================================
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
WM_HOTKEY = 0x0312
MODIFIER_VKS = {0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}
# teclas que precisam da marca "estendida" para o Windows dar o nome certo
EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x6F, 0x90, 0x2C}


def hotkey_label(mods, vk):
    parts = []
    if mods & MOD_CONTROL:
        parts.append("Ctrl")
    if mods & MOD_SHIFT:
        parts.append("Shift")
    if mods & MOD_ALT:
        parts.append("Alt")
    if mods & MOD_WIN:
        parts.append("Win")
    parts.append(key_name(vk, 0, vk in EXTENDED_VKS))
    return " + ".join(parts)


def current_mods():
    """Modificadores segurados agora (lidos direto do Windows)."""
    st = lambda vk: bool(user32.GetAsyncKeyState(vk) & 0x8000)
    return ((MOD_CONTROL if st(0x11) else 0) | (MOD_SHIFT if st(0x10) else 0) |
            (MOD_ALT if st(0x12) else 0) | (MOD_WIN if st(0x5B) or st(0x5C) else 0))


class GlobalHotkey:
    """Registra o atalho no Windows (RegisterHotKey): funciona com qualquer janela em foco,
    inclusive com o jogo aberto. Roda numa thread própria com fila de mensagens."""

    def __init__(self, on_press):
        self.on_press = on_press
        self._thread = None
        self._tid = None
        self.error = None

    def start(self, mods, vk):
        self.stop()
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(mods, vk, ready), daemon=True)
        self._thread.start()
        ready.wait(2)
        return self.error is None

    def stop(self):
        if self._thread is not None:
            if self._tid:
                user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            self._thread.join(2)
            self._thread = None
            self._tid = None

    def _run(self, mods, vk, ready):
        self._tid = kernel32.GetCurrentThreadId()
        if not user32.RegisterHotKey(None, 1, mods | MOD_NOREPEAT, vk):
            self.error = "Esse atalho já está sendo usado por outro programa."
            ready.set()
            return
        self.error = None
        ready.set()
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    try:
                        self.on_press()
                    except Exception as err:
                        print("Erro no atalho:", err)
        finally:
            user32.UnregisterHotKey(None, 1)


# ======================================================================================
# Overlay: status num canto da tela enquanto o programa está na bandeja
# ======================================================================================
class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


def list_monitors():
    """[(nome, (esq, topo, dir, baixo) da área útil)], o principal primeiro."""
    mons = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC,
                                         ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def cb(hmon, hdc, rect, data):
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            w = mi.rcWork
            full = mi.rcMonitor
            mons.append((bool(mi.dwFlags & 1), (w.left, w.top, w.right, w.bottom),
                         (full.right - full.left, full.bottom - full.top)))
        return 1

    try:
        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(cb), 0)
    except Exception:
        pass
    mons.sort(key=lambda m: (not m[0], m[1][0], m[1][1]))
    out = []
    for i, (primary, work, (w, h)) in enumerate(mons, 1):
        out.append((f"Monitor {i}" + (" (principal)" if primary else "") + f" – {w}x{h}", work))
    return out or [("Monitor 1 (principal)", (0, 0, user32.GetSystemMetrics(0),
                                              user32.GetSystemMetrics(1)))]


OVERLAY_CORNERS = {"tl": "↖  Sup. esq.", "tr": "↗  Sup. dir.",
                   "bl": "↙  Inf. esq.", "br": "↘  Inf. dir."}


class Overlay:
    """Janelinha sempre por cima, sem foco e que deixa o clique passar (não atrapalha o jogo).
    Obs.: aparece sobre jogos em janela/tela cheia sem borda; tela cheia exclusiva cobre tudo."""
    KEY = "#010203"            # cor que vira transparente (cantos arredondados)

    def __init__(self, root):
        self.win = tk.Toplevel(root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.configure(bg=self.KEY)
        self.win.attributes("-topmost", True)
        self.win.attributes("-transparentcolor", self.KEY)
        self.win.attributes("-alpha", 0.92)
        self.c = tk.Canvas(self.win, bg=self.KEY, highlightthickness=0, bd=0)
        self.c.pack()
        self.visible = False
        self._state = None
        self._pos = None
        self._styled = False

    def _make_clickthrough(self):
        if self._styled:
            return
        self.win.update_idletasks()
        hwnd = user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
        GWL_EXSTYLE = -20
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style |= 0x80000 | 0x20 | 0x80 | 0x08000000   # LAYERED | TRANSPARENT | TOOLWINDOW | NOACTIVATE
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        self._hwnd = hwnd
        self._styled = True

    def update(self, color, text, corner, work):
        state = (color, text, corner, work)
        if state == self._state and self.visible:
            return
        self._state = state
        c = self.c
        c.delete("all")
        f = ("Segoe UI Semibold", 11)
        tid = c.create_text(0, 0, text=text, font=f, anchor="w", fill=C_TEXT)
        bx = c.bbox(tid)
        tw, th = bx[2] - bx[0], bx[3] - bx[1]
        h = th + 16
        dot = 10
        w = 14 + dot + 10 + tw + 16
        c.config(width=w, height=h)
        r = h // 2
        fill, edge = C_CARD, C_BORDER
        for x0, y0, x1, y1 in ((0, 0, h, h), (w - h, 0, w, h)):
            c.create_oval(x0, y0, x1 - 1, y1 - 1, fill=fill, outline=edge)
        c.create_rectangle(r, 0, w - r, h - 1, fill=fill, outline="")
        c.create_line(r, 0, w - r, 0, fill=edge)
        c.create_line(r, h - 1, w - r, h - 1, fill=edge)
        cy = h // 2
        c.create_oval(14, cy - dot // 2, 14 + dot, cy + dot // 2, fill=color, outline="")
        c.coords(tid, 14 + dot + 10, cy)
        c.tag_raise(tid)
        m = 16
        L, T, R, B = work
        x = L + m if corner in ("tl", "bl") else R - w - m
        y = T + m if corner in ("tl", "tr") else B - h - m
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.show()

    def show(self):
        if not self.visible:
            self.win.deiconify()
            self._make_clickthrough()
            self.visible = True
        self.keep_on_top()

    def keep_on_top(self):
        if self._styled:
            # HWND_TOPMOST, sem mover/redimensionar/ativar
            user32.SetWindowPos(self._hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    def hide(self):
        if self.visible:
            self.win.withdraw()
            self.visible = False


def resource_path(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


class PowerButton(tk.Canvas):
    """Botão redondo de ligar/desligar desenhado num Canvas (círculo perfeito)."""

    def __init__(self, parent, root, size, command):
        try:
            scale = root._get_window_scaling()
        except Exception:
            scale = 1
        self.px = int(size * scale)
        super().__init__(parent, width=self.px, height=self.px, bg=C_CARD,
                         highlightthickness=0, bd=0, cursor="hand2")
        from PIL import ImageTk
        icon = make_power_icon(int(self.px * 0.42))
        self._icon = ImageTk.PhotoImage(icon)
        self._colors = (C_OFF, C_OFF_H)
        self._hover = False
        self._command = command
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<Button-1>", lambda _e: self._command())
        self._draw()

    def _set_hover(self, value):
        self._hover = value
        self._draw()

    def configure(self, fg_color=None, hover_color=None, **kw):
        if fg_color is not None:
            self._colors = (fg_color, hover_color or fg_color)
            self._draw()
        if kw:
            super().configure(**kw)

    def _draw(self):
        self.delete("all")
        p = self.px
        col = self._colors[1] if self._hover else self._colors[0]
        ring = max(3, p // 30)
        self.create_oval(1, 1, p - 1, p - 1, fill=C_CARD2, outline="")
        self.create_oval(ring, ring, p - ring, p - ring, fill=col, outline="")
        self.create_image(p // 2, p // 2, image=self._icon)


class App:
    def __init__(self, root):
        self.root = root
        root.title("Voice PTT")
        root.resizable(False, False)
        root.configure(fg_color=C_BG)
        self.bind = {"kind": "key", "vk": 0x56, "label": "V"}
        self.capturer = KeyCapture()
        self._was_running = False
        self.running = False
        self.gate = VoiceGate(self._on_talk_change)
        if ort is not None:
            try:
                self.gate.vad = SpeechDetector(resource_path("silero_vad.onnx"))
            except Exception as err:
                print("IA de fala indisponível:", err)
        self.keytoggle = KeyToggle(self._on_talk_change)
        self._hook_bind = None
        self._hook_error = None
        self.beeper = BeepPlayer()
        self._send_lock = threading.Lock()
        self.hotkey = None                 # {"mods", "vk", "label"} ou None
        self.hk = GlobalHotkey(lambda: self._ui_calls.put(self._on_hotkey))
        self._hk_capturing = False
        self._overlay_preview_until = 0.0
        self._last_topmost = 0.0

        self._mode, self._beep_on, self._beep_vol = "voz", True, 50
        self._icons = {k: make_icon(c) for k, c in ICON_COLORS.items()}
        self._icon_state = None
        self._ui_state = None
        self._notified = False
        self._window_icon = None
        self._calibrating = False
        self._ui_calls = queue.SimpleQueue()
        self._closed = False   # ações vindas de outras threads (bandeja, calibração)
        self._build()
        self.overlay = Overlay(root)
        self._load_config()
        root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)
        self._setup_tray()
        self._fit_window()
        self._tick()
        if self._auto_start:
            self._toggle()

    # ================================================================== UI
    def _font(self, size, bold=False):
        return ctk.CTkFont(family="Segoe UI", size=size, weight="bold" if bold else "normal")

    def _card(self, parent, title=None):
        card = ctk.CTkFrame(parent, fg_color=C_CARD, corner_radius=14,
                            border_width=1, border_color=C_BORDER)
        card.pack(fill="x", pady=(0, 12))
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="x", padx=16, pady=14)
        if title:
            ctk.CTkLabel(inner, text=title, font=self._font(13, True), text_color=C_TEXT,
                         anchor="w").pack(fill="x", pady=(0, 8))
        return inner

    def _muted(self, parent, text, size=11, **kw):
        return ctk.CTkLabel(parent, text=text, font=self._font(size), text_color=C_MUTED,
                            anchor="w", justify="left", **kw)

    def _build(self):
        W = 440
        main = ctk.CTkFrame(self.root, fg_color="transparent")
        main.pack(padx=20, pady=(18, 14))

        # ---------- cabeçalho ----------
        head = ctk.CTkFrame(main, fg_color="transparent")
        head.pack(fill="x", pady=(0, 14))
        self._logo = ctk.CTkImage(make_icon(C_BLUE), size=(38, 38))
        ctk.CTkLabel(head, image=self._logo, text="").pack(side="left")
        ht = ctk.CTkFrame(head, fg_color="transparent")
        ht.pack(side="left", padx=(12, 0))
        ctk.CTkLabel(ht, text="Voice PTT", font=self._font(20, True), text_color=C_TEXT,
                     anchor="w").pack(fill="x")
        self._muted(ht, "Push-to-talk automático para jogos").pack(fill="x")

        # ---------- abas ----------
        self.tab_seg = ctk.CTkSegmentedButton(
            main, values=list(TAB_LABELS.values()), height=34, font=self._font(12, True),
            corner_radius=10, fg_color=C_CARD, selected_color=C_CARD2,
            selected_hover_color=C_BORDER, unselected_color=C_CARD,
            unselected_hover_color=C_CARD2, text_color=C_TEXT, command=self._on_tab)
        self.tab_seg.pack(fill="x", pady=(0, 12))
        self.tab_seg.set(TAB_LABELS["main"])
        outer = main
        self.tab_ov = ctk.CTkFrame(outer, fg_color="transparent")
        self._build_overlay_tab(self.tab_ov, W)
        self.tab_main = ctk.CTkFrame(outer, fg_color="transparent")
        self.tab_main.pack(fill="x")
        main = self.tab_main

        # ---------- botão principal ----------
        hero = ctk.CTkFrame(main, fg_color=C_CARD, corner_radius=18, border_width=1,
                            border_color=C_BORDER, width=W)
        hero.pack(fill="x", pady=(0, 12))
        self.power_btn = PowerButton(hero, self.root, size=104, command=self._toggle)
        self.power_btn.pack(pady=(16, 8))
        self.status_title = ctk.CTkLabel(hero, text="Desligado", font=self._font(18, True),
                                         text_color=C_TEXT)
        self.status_title.pack()
        self.status_sub = ctk.CTkLabel(hero, text="Clique no botão para ligar", font=self._font(12),
                                       text_color=C_MUTED, wraplength=W - 40)
        self.status_sub.pack(pady=(0, 14))

        # ---------- atalho ligar/desligar ----------
        self._build_hotkey_card(main, W)

        # ---------- modo ----------
        self.mode_var = tk.StringVar(value="voz")
        self.mode_seg = ctk.CTkSegmentedButton(
            main, values=list(MODE_LABELS.values()), height=38, font=self._font(13, True),
            corner_radius=10, fg_color=C_CARD, selected_color=C_BLUE,
            selected_hover_color=C_BLUE_H, unselected_color=C_CARD,
            unselected_hover_color=C_CARD2, text_color=C_TEXT,
            command=self._on_mode_seg)
        self.mode_seg.pack(fill="x", pady=(0, 12))
        self.mode_seg.set(MODE_LABELS["voz"])

        # ---------- tecla do jogo ----------
        kc = self._card(main, "Tecla do push-to-talk")
        self.key_btn = ctk.CTkButton(kc, text="", height=46, corner_radius=10,
                                     font=self._font(15, True), fg_color=C_CARD2,
                                     hover_color=C_BORDER, border_width=2, border_color=C_BORDER,
                                     text_color=C_TEXT, command=self._capture_key)
        self.key_btn.pack(fill="x")
        self.key_hint = self._muted(kc, "Clique e aperte qualquer tecla ou botão do mouse. "
                                        "Configure a mesma no push-to-talk do jogo.",
                                    wraplength=W - 40)
        self.key_hint.pack(fill="x", pady=(8, 0))

        # área que troca conforme o modo
        self.mode_area = ctk.CTkFrame(main, fg_color="transparent")
        self.mode_area.pack(fill="x")
        self._build_voice_panel(self.mode_area, W)
        self._build_key_panel(self.mode_area, W)

        # ---------- rodapé ----------
        foot = ctk.CTkFrame(outer, fg_color="transparent")
        foot.pack(fill="x", pady=(2, 0))
        self.foot = foot
        self._muted(foot, "Fechar no X mantém o programa na bandeja.").pack(side="left")
        ctk.CTkButton(foot, text="Sair", width=60, height=28, corner_radius=8,
                      fg_color="transparent", hover_color=C_CARD2, text_color=C_RED,
                      font=self._font(12, True), command=self._quit).pack(side="right")

    def _build_hotkey_card(self, parent, W):
        gc = self._card(parent)
        hr = ctk.CTkFrame(gc, fg_color="transparent")
        hr.pack(fill="x")
        ctk.CTkLabel(hr, text="Atalho ligar / desligar", font=self._font(12, True),
                     text_color=C_TEXT).pack(side="left")
        self.hk_clear = ctk.CTkButton(hr, text="✕", width=30, height=30, corner_radius=8,
                                      fg_color=C_CARD2, hover_color=C_BORDER, text_color=C_MUTED,
                                      font=self._font(12, True), command=self._clear_hotkey)
        self.hk_clear.pack(side="right")
        self.hk_btn = ctk.CTkButton(hr, text="", width=230, height=30, corner_radius=8,
                                    fg_color=C_CARD2, hover_color=C_BORDER, border_width=1,
                                    border_color=C_BORDER, text_color=C_TEXT,
                                    font=self._font(12, True), command=self._capture_hotkey)
        self.hk_btn.pack(side="right", padx=(0, 6))
        self.hk_hint = self._muted(gc, "", wraplength=W - 40)
        self.hk_hint.pack(fill="x", pady=(6, 0))

    def _build_overlay_tab(self, parent, W):
        gc = self._card(parent, "Overlay na tela")
        self.ov_var = tk.BooleanVar(value=False)
        ctk.CTkSwitch(gc, text="Mostrar quando o programa estiver na bandeja",
                      variable=self.ov_var, font=self._font(12), text_color=C_TEXT,
                      progress_color=C_BLUE, button_color=C_TEXT, button_hover_color="white",
                      command=self._overlay_changed).pack(fill="x", pady=(0, 12))

        self.ov_corner = tk.StringVar(value="tr")
        self.monitors = list_monitors()
        self.ov_mon = tk.StringVar(value=self.monitors[0][0])
        try:
            scale = self.root._get_window_scaling()
        except Exception:
            scale = 1
        self._pv_scale = scale
        self._pv_hover = None
        self._pv_key = None
        self.pv = tk.Canvas(gc, width=int((W - 40) * scale), height=int(270 * scale), bg=C_CARD,
                            highlightthickness=0, bd=0, cursor="hand2")
        self.pv.pack()
        self.pv.bind("<Button-1>", self._pv_click)
        self.pv.bind("<Motion>", self._pv_motion)
        self.pv.bind("<Leave>", lambda _e: self._pv_set_hover(None))
        self.pv_caption = ctk.CTkLabel(gc, text="", font=self._font(12, True), text_color=C_TEXT)
        self.pv_caption.pack(fill="x", pady=(8, 0))
        ctk.CTkLabel(gc, text="Clique num canto da tela acima para escolher onde ele aparece.",
                     font=self._font(11), text_color=C_MUTED, wraplength=W - 40).pack(fill="x")

        self._muted(gc, "Monitor", 12).pack(fill="x", pady=(14, 4))
        ctk.CTkOptionMenu(gc, values=[n for n, _ in self.monitors], variable=self.ov_mon,
                          height=34, corner_radius=8, fg_color=C_CARD2, button_color=C_BORDER,
                          button_hover_color=C_OFF_H, dropdown_fg_color=C_CARD2,
                          font=self._font(12), dynamic_resizing=False, width=W - 40,
                          command=lambda _v: self._overlay_changed()).pack(fill="x")
        self.pv_test = ctk.CTkButton(gc, text="👁  Ver na tela por 3 segundos", height=36,
                                     corner_radius=8, fg_color=C_CARD2, hover_color=C_BORDER,
                                     text_color=C_TEXT, font=self._font(12, True),
                                     command=self._overlay_test)
        self.pv_test.pack(fill="x", pady=(12, 0))

        ic = self._card(parent, "Como funciona")
        for line in ("● Mostra se o mic está aberto: verde = falando, azul = ouvindo, "
                     "cinza = desligado.",
                     "● Não atrapalha: o clique passa por ele e ele não tira o foco do jogo.",
                     "● Aparece em jogos em janela ou tela cheia sem borda (como o do Discord)."):
            self._muted(ic, line, 12, wraplength=W - 40).pack(fill="x", pady=(0, 4))

    # ---------- prévia do monitor ----------
    def _pv_geom(self):
        """Retângulos (em pixels do canvas) da moldura, da tela e da área útil."""
        k = self._pv_scale
        cw = int(self.pv.cget("width"))
        name = self.ov_mon.get()
        m = re.search(r"(\d+)x(\d+)", name)
        aspect = (int(m.group(2)) / int(m.group(1))) if m else 9 / 16
        bw = cw - int(24 * k)                         # largura da moldura
        bez = int(9 * k)
        sw = bw - 2 * bez
        sh = int(sw * aspect)
        bx0 = (cw - bw) // 2
        by0 = int(4 * k)
        screen = (bx0 + bez, by0 + bez, bx0 + bez + sw, by0 + bez + sh)
        bezel = (bx0, by0, bx0 + bw, screen[3] + bez + int(6 * k))
        tb = int(13 * k)
        work = (screen[0], screen[1], screen[2], screen[3] - tb)
        return bezel, screen, work, tb

    def _pv_wallpaper(self, w, h):
        """Papel de parede: degradê com manchas de luz desfocadas (gerado uma vez)."""
        if getattr(self, "_pv_wall_size", None) == (w, h):
            return self._pv_wall
        from PIL import ImageFilter, ImageTk
        top, bot = (14, 20, 38), (24, 36, 70)
        img = Image.new("RGB", (w, h))
        px = ImageDraw.Draw(img)
        for y in range(h):
            t = y / max(1, h - 1)
            px.line([(0, y), (w, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(top, bot)))
        glow = Image.new("RGB", (w, h), (0, 0, 0))
        g = ImageDraw.Draw(glow)
        for cx, cy, r, col in ((0.78, 0.12, 0.42, (59, 90, 190)), (0.12, 0.95, 0.40, (95, 60, 170)),
                               (0.50, 0.55, 0.28, (30, 70, 140))):
            g.ellipse([(cx - r) * w, cy * h - r * w, (cx + r) * w, cy * h + r * w], fill=col)
        glow = glow.filter(ImageFilter.GaussianBlur(w / 9))
        img = Image.blend(img, glow, 0.45)
        self._pv_wall = ImageTk.PhotoImage(img)
        self._pv_wall_size = (w, h)
        return self._pv_wall

    def _pv_rr(self, x0, y0, x1, y1, r, **kw):
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
               x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        return self.pv.create_polygon(pts, smooth=True, **kw)

    def _pv_pill(self, corner, work, k):
        """Tamanho e posição da etiqueta (proporcional ao canto da área útil)."""
        color, text = self._overlay_status()
        f = ("Segoe UI Semibold", 8)
        tid = self.pv.create_text(0, 0, text=text, font=f)
        bx = self.pv.bbox(tid)
        self.pv.delete(tid)
        h = int(20 * k)
        w = int(8 * k) + int(7 * k) + int(6 * k) + (bx[2] - bx[0]) + int(9 * k)
        m = int(7 * k)
        L, T, R, B = work
        x = L + m if corner in ("tl", "bl") else R - w - m
        y = T + m if corner in ("tl", "tr") else B - h - m
        return x, y, w, h, color, text, f

    def _draw_preview(self, force=False):
        on = bool(self.ov_var.get())
        color, text = self._overlay_status()
        key = (on, color, text, self.ov_corner.get(), self.ov_mon.get(), self._pv_hover)
        if key == self._pv_key and not force:
            return
        self._pv_key = key
        c, k = self.pv, self._pv_scale
        c.delete("all")
        bezel, screen, work, tb = self._pv_geom()
        cw = int(c.cget("width"))
        # base e pescoço do monitor
        cx = cw // 2
        nk_top, nk_bot = bezel[3] - 2, bezel[3] + int(26 * k)
        c.create_polygon(cx - int(22 * k), nk_top, cx + int(22 * k), nk_top,
                         cx + int(30 * k), nk_bot, cx - int(30 * k), nk_bot, fill="#232838", outline="")
        self._pv_rr(cx - int(78 * k), nk_bot - 2, cx + int(78 * k), nk_bot + int(9 * k), int(5 * k),
                    fill="#2b3142", outline="")
        # moldura
        self._pv_rr(*bezel, int(12 * k), fill="#07080c", outline=C_BORDER)
        c.create_oval(cx - 2, bezel[3] - int(5 * k) - 2, cx + 2, bezel[3] - int(5 * k) + 2,
                      fill=C_GREEN if on else "#3a4152", outline="")
        # tela: "papel de parede"
        x0, y0, x1, y1 = screen
        c.create_image(x0, y0, image=self._pv_wallpaper(x1 - x0, y1 - y0), anchor="nw")
        # janela "do jogo" no meio
        gx0, gy0 = x0 + (x1 - x0) * 0.24, y0 + (y1 - y0) * 0.17
        gx1, gy1 = x1 - (x1 - x0) * 0.24, work[3] - (y1 - y0) * 0.17
        c.create_rectangle(gx0, gy0, gx1, gy1, fill="#0e1424", outline="#2a3654")
        c.create_rectangle(gx0, gy0, gx1, gy0 + int(9 * k), fill="#1b2338", outline="")
        for i, col in enumerate(("#f87171", "#facc15", "#22c55e")):
            px = gx1 - int(8 * k) - i * int(8 * k)
            c.create_oval(px - 2, gy0 + int(4.5 * k) - 2, px + 2, gy0 + int(4.5 * k) + 2, fill=col, outline="")
        c.create_text((gx0 + gx1) / 2, (gy0 + gy1) / 2 + int(4 * k), text="🎮  seu jogo",
                      fill="#3d4a6b", font=("Segoe UI Semibold", 9))
        # barra de tarefas
        c.create_rectangle(x0, y1 - tb, x1, y1, fill="#0b0f1a", outline="")
        mid = (x0 + x1) / 2
        for i in range(-3, 4):
            ix = mid + i * int(11 * k)
            c.create_rectangle(ix - int(3.5 * k), y1 - tb / 2 - int(3.5 * k), ix + int(3.5 * k),
                               y1 - tb / 2 + int(3.5 * k),
                               fill=C_BLUE if i == 0 else "#2a3247", outline="")
        # cantos clicáveis
        sel = self.ov_corner.get()
        for corner in OVERLAY_CORNERS:
            px, py, pw, ph, col, txt, f = self._pv_pill(corner, work, k)
            if corner == sel:
                continue
            hov = corner == self._pv_hover
            self._pv_rr(px, py, px + pw, py + ph, ph // 2, fill="#1b2950" if hov else "",
                        outline=C_BLUE if hov else "#3a4766", dash=(3, 3), width=1)
            c.create_text(px + pw / 2, py + ph / 2, text="+", fill=C_BLUE if hov else "#4a587c",
                          font=("Segoe UI Semibold", 10))
        # etiqueta escolhida (prévia ao vivo)
        px, py, pw, ph, col, txt, f = self._pv_pill(sel, work, k)
        if on:
            self._pv_rr(px - 3, py - 3, px + pw + 3, py + ph + 3, (ph + 6) // 2, fill="",
                        outline=C_BLUE, width=1)
        self._pv_rr(px, py, px + pw, py + ph, ph // 2, fill=C_CARD if on else "#141821",
                    outline=C_BORDER)
        d = int(7 * k)
        dx = px + int(8 * k)
        c.create_oval(dx, py + (ph - d) / 2, dx + d, py + (ph + d) / 2,
                      fill=col if on else "#4b5263", outline="")
        c.create_text(dx + d + int(6 * k), py + ph / 2, text=txt, anchor="w", font=f,
                      fill=C_TEXT if on else "#5d6577")
        names = {"tl": "superior esquerdo", "tr": "superior direito",
                 "bl": "inferior esquerdo", "br": "inferior direito"}
        self.pv_caption.configure(
            text=(f"Canto {names[sel]}" if on else "Overlay desligado – ligue acima"),
            text_color=C_TEXT if on else C_MUTED)
        self.pv_test.configure(state="normal" if on else "disabled")

    def _pv_corner_at(self, x, y):
        _b, screen, _w, _tb = self._pv_geom()
        x0, y0, x1, y1 = screen
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            return None
        return ("t" if y < (y0 + y1) / 2 else "b") + ("l" if x < (x0 + x1) / 2 else "r")

    def _pv_motion(self, e):
        self._pv_set_hover(self._pv_corner_at(e.x, e.y))

    def _pv_set_hover(self, corner):
        if corner != self._pv_hover:
            self._pv_hover = corner
            self._draw_preview()

    def _pv_click(self, e):
        corner = self._pv_corner_at(e.x, e.y)
        if corner:
            self.ov_corner.set(corner)
            if not self.ov_var.get():
                self.ov_var.set(True)
            self._overlay_changed()

    def _overlay_test(self):
        self._overlay_preview_until = time.time() + 3

    def _on_tab(self, label):
        key = next(k for k, v in TAB_LABELS.items() if v == label)
        self.tab_main.pack_forget()
        self.tab_ov.pack_forget()
        (self.tab_main if key == "main" else self.tab_ov).pack(fill="x", before=self.foot)
        if key == "ov":
            self._draw_preview(force=True)

    def _build_voice_panel(self, parent, W):
        self.voice_panel = ctk.CTkFrame(parent, fg_color="transparent")
        mc = self._card(self.voice_panel, "Microfone")

        self.devices = [(i, d["name"]) for i, d in enumerate(sd.query_devices())
                        if d["max_input_channels"] > 0 and
                        sd.query_hostapis(d["hostapi"])["name"] == "MME"]
        names = [n for _, n in self.devices] or ["Nenhum microfone encontrado"]
        self.dev_var = tk.StringVar(value=names[0])
        if self.devices:
            default_in = sd.default.device[0]
            for i, n in self.devices:
                if i == default_in:
                    self.dev_var.set(n)
        ctk.CTkOptionMenu(mc, values=names, variable=self.dev_var, height=34, corner_radius=8,
                          fg_color=C_CARD2, button_color=C_BORDER, button_hover_color=C_OFF_H,
                          dropdown_fg_color=C_CARD2, font=self._font(12),
                          dynamic_resizing=False, width=W - 40,
                          command=lambda _v: self._restart_voice()).pack(fill="x")

        self._muted(mc, "Como detectar", 12).pack(fill="x", pady=(12, 4))
        self.detect_var = tk.StringVar(value="ia" if self.gate.vad is not None else "nivel")
        self.detect_seg = ctk.CTkSegmentedButton(
            mc, values=list(DETECT_LABELS.values()), font=self._font(12, True), height=34,
            selected_color=C_BLUE, selected_hover_color=C_BLUE_H, unselected_color=C_CARD2,
            unselected_hover_color=C_BORDER, fg_color=C_CARD2, command=self._on_detect_seg)
        self.detect_seg.pack(fill="x")
        if self.gate.vad is None:
            self.detect_seg.configure(state="disabled")

        lvl = ctk.CTkFrame(mc, fg_color="transparent")
        lvl.pack(fill="x", pady=(14, 4))
        ctk.CTkLabel(lvl, text="Nível da voz", font=self._font(12, True), text_color=C_TEXT).pack(side="left")
        self.thr_label = self._muted(lvl, "", 12)
        self.thr_label.pack(side="right")
        try:
            scale = self.root._get_window_scaling()
        except Exception:
            scale = 1
        self.meter = tk.Canvas(mc, height=int(22 * scale), bg=C_CARD, highlightthickness=0, bd=0,
                               cursor="hand2")
        self.meter.pack(fill="x")
        self.meter.bind("<Button-1>", self._meter_click)
        self.meter.bind("<B1-Motion>", self._meter_click)

        self.ia_box = ctk.CTkFrame(mc, fg_color="transparent")
        self._muted(self.ia_box, "A IA reconhece fala humana, como no Discord: abre o mic só quando "
                                 "você fala e ignora teclado, mouse, ventilador e música. "
                                 "Não precisa ajustar nada.", wraplength=W - 40).pack(fill="x", pady=(6, 0))

        self.level_box = ctk.CTkFrame(mc, fg_color="transparent")
        self._muted(self.level_box, "Fale normalmente: a barra deve passar da linha amarela só quando você fala. "
                        "Arraste a linha ou o controle abaixo.", wraplength=W - 40).pack(fill="x", pady=(6, 8))

        self.thr_var = tk.DoubleVar(value=-40)
        sr = ctk.CTkFrame(self.level_box, fg_color="transparent")
        sr.pack(fill="x")
        self._muted(sr, "Menos sensível", 11).pack(side="left")
        self._muted(sr, "Mais sensível", 11).pack(side="right")
        # slider invertido visualmente: direita = mais sensível (limiar mais baixo)
        self.sens_var = tk.DoubleVar(value=40)
        ctk.CTkSlider(self.level_box, from_=5, to=80, number_of_steps=75, variable=self.sens_var,
                      button_color=C_BLUE, button_hover_color=C_BLUE_H, progress_color=C_BLUE,
                      fg_color=C_CARD2, command=lambda v: self.thr_var.set(-round(v))).pack(fill="x", pady=(2, 10))

        self.calib_btn = ctk.CTkButton(self.level_box, text="✨  Ajustar automaticamente", height=36, corner_radius=8,
                                       fg_color=C_CARD2, hover_color=C_BORDER, text_color=C_TEXT,
                                       font=self._font(12, True), command=self._calibrate)
        self.calib_btn.pack(fill="x")

        # avançado (recolhível)
        self.adv_open = False
        self.adv_btn = ctk.CTkButton(mc, text="▸  Ajustes avançados", height=28, anchor="w",
                                     fg_color="transparent", hover_color=C_CARD2, text_color=C_MUTED,
                                     font=self._font(12, True), command=self._toggle_advanced)
        self.adv_btn.pack(fill="x", pady=(10, 0))
        self.adv = ctk.CTkFrame(mc, fg_color="transparent")

        self._muted(self.adv, "Filtro de ruído", 12).pack(fill="x", pady=(6, 4))
        self.noise_var = tk.StringVar(value="Média")
        ctk.CTkSegmentedButton(self.adv, values=list(NOISE_LEVELS), variable=self.noise_var,
                               font=self._font(12), selected_color=C_BLUE,
                               selected_hover_color=C_BLUE_H, unselected_color=C_CARD2,
                               unselected_hover_color=C_BORDER, fg_color=C_CARD2,
                               command=lambda _v: self._update_noise_help()).pack(fill="x")
        self.noise_help = self._muted(self.adv, "", 11, wraplength=W - 40)
        self.noise_help.pack(fill="x", pady=(4, 8))

        self.attack_var = tk.IntVar(value=60)
        self.release_var = tk.IntVar(value=500)
        self.attack_lbl = self._slider_row(self.adv, "Tempo para ativar", self.attack_var, 0, 300)
        self.release_lbl = self._slider_row(self.adv, "Tempo para soltar", self.release_var, 100, 2000)

    def _slider_row(self, parent, text, var, lo, hi):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=(4, 0))
        self._muted(row, text, 12).pack(side="left")
        lbl = ctk.CTkLabel(row, text="", font=self._font(12, True), text_color=C_TEXT)
        lbl.pack(side="right")
        ctk.CTkSlider(parent, from_=lo, to=hi, number_of_steps=(hi - lo) // 10, variable=var,
                      button_color=C_BLUE, button_hover_color=C_BLUE_H, progress_color=C_BLUE,
                      fg_color=C_CARD2).pack(fill="x", pady=(2, 4))
        return lbl

    def _build_key_panel(self, parent, W):
        self.key_panel = ctk.CTkFrame(parent, fg_color="transparent")
        bc = self._card(self.key_panel, "Bip de aviso")
        self.beep_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(bc, text="Tocar bip ao abrir e fechar o mic", variable=self.beep_var,
                      font=self._font(12), text_color=C_TEXT, progress_color=C_BLUE,
                      button_color=C_TEXT, button_hover_color="white").pack(fill="x")

        vr = ctk.CTkFrame(bc, fg_color="transparent")
        vr.pack(fill="x", pady=(12, 0))
        self._muted(vr, "Volume", 12).pack(side="left")
        ctk.CTkButton(vr, text="▶ Testar", width=76, height=26, corner_radius=8,
                      fg_color=C_CARD2, hover_color=C_BORDER, text_color=C_TEXT,
                      font=self._font(11, True), command=self._test_beep).pack(side="right")
        self.vol_lbl = ctk.CTkLabel(vr, text="", font=self._font(12, True), text_color=C_TEXT)
        self.vol_lbl.pack(side="right", padx=(0, 10))
        self.beep_vol_var = tk.IntVar(value=50)
        ctk.CTkSlider(bc, from_=0, to=100, number_of_steps=20, variable=self.beep_vol_var,
                      button_color=C_BLUE, button_hover_color=C_BLUE_H, progress_color=C_BLUE,
                      fg_color=C_CARD2).pack(fill="x", pady=(4, 10))

        self._muted(bc, "Tocar o bip em", 12).pack(fill="x", pady=(0, 4))
        self.out_devices = [(i, d["name"]) for i, d in enumerate(sd.query_devices())
                            if d["max_output_channels"] > 0 and
                            sd.query_hostapis(d["hostapi"])["name"] == "MME"
                            and "Mapper" not in d["name"] and "Mapeador" not in d["name"]]
        self.beep_out_var = tk.StringVar(value=BEEP_DEFAULT_OUT)
        ctk.CTkOptionMenu(bc, values=[BEEP_DEFAULT_OUT] + [n for _, n in self.out_devices],
                          variable=self.beep_out_var, height=34, corner_radius=8,
                          fg_color=C_CARD2, button_color=C_BORDER, button_hover_color=C_OFF_H,
                          dropdown_fg_color=C_CARD2, font=self._font(12),
                          dynamic_resizing=False, width=W - 40,
                          command=lambda _v: (self._apply_beep_device(), self._test_beep())).pack(fill="x")

    # ---------- interações ----------
    def _toggle_advanced(self):
        self.adv_open = not self.adv_open
        if self.adv_open:
            self.adv.pack(fill="x")
            self.adv_btn.configure(text="▾  Ajustes avançados")
        else:
            self.adv.pack_forget()
            self.adv_btn.configure(text="▸  Ajustes avançados")

    def _on_detect_seg(self, label):
        key = next(k for k, v in DETECT_LABELS.items() if v == label)
        self.detect_var.set(key)
        self._show_detect()
        self._apply_params()
        self._save_config()

    def _show_detect(self):
        ia = self.detect_var.get() == "ia"
        self.detect_seg.set(DETECT_LABELS[self.detect_var.get()])
        self.ia_box.pack_forget()
        self.level_box.pack_forget()
        (self.ia_box if ia else self.level_box).pack(fill="x", before=self.adv_btn)

    # ---------- atalho global ----------
    def _update_hotkey_label(self):
        if self._hk_capturing:
            return
        if self.hotkey:
            self.hk_btn.configure(text=self.hotkey["label"], border_color=C_BORDER)
        else:
            self.hk_btn.configure(text="Nenhum – clique para definir", border_color=C_BORDER)
        if self.hk.error:
            self.hk_hint.configure(text="⚠ " + self.hk.error + " Escolha outro.", text_color=C_RED)
        else:
            self.hk_hint.configure(text="Funciona com o jogo em foco. Use algo que o jogo não usa.",
                                   text_color=C_MUTED)

    def _capture_hotkey(self):
        if self._hk_capturing:
            return
        self._hk_capturing = True
        self.hk.stop()                 # libera o atalho atual para poder ser capturado
        self.hk_btn.configure(text="Aperte o atalho…  (Esc cancela)", border_color=C_BLUE)
        self.root.focus_force()
        self.root.bind("<KeyPress>", self._on_hotkey_key)

    def _on_hotkey_key(self, e):
        vk = e.keycode
        if vk in MODIFIER_VKS:
            mods = current_mods()
            if mods:
                self.hk_btn.configure(text=hotkey_label(mods, 0).rsplit(" + ", 1)[0] + " + …")
            return "break"
        self.root.unbind("<KeyPress>")
        self._hk_capturing = False
        if vk == 0x1B:                 # Esc: cancela
            self._apply_hotkey()
            return "break"
        mods = current_mods()
        if vk in (0x08, 0x2E) and not mods:    # Backspace/Delete: remove
            self._clear_hotkey()
            return "break"
        if (self.bind.get("kind") == "key" and not mods and vk == self.bind.get("vk")):
            self._apply_hotkey()
            self.hk_hint.configure(text="⚠ Essa é a tecla do push-to-talk. Escolha outra "
                                        "(ou use uma combinação, ex.: Ctrl + Shift + F9).",
                                   text_color=C_RED)
            return "break"
        self.hotkey = {"mods": mods, "vk": vk, "label": hotkey_label(mods, vk)}
        self._apply_hotkey()
        self._save_config()
        return "break"

    def _clear_hotkey(self):
        if self._hk_capturing:
            self.root.unbind("<KeyPress>")
            self._hk_capturing = False
        self.hotkey = None
        self._apply_hotkey()
        self._save_config()

    def _apply_hotkey(self):
        self.hk.stop()
        self.hk.error = None
        if self.hotkey:
            self.hk.start(self.hotkey["mods"], self.hotkey["vk"])
        self._update_hotkey_label()

    def _on_hotkey(self):
        if self._closed:
            return
        self._toggle()
        if self.beep_var.get():
            try:
                self.beeper.play(900 if self.running else 450, int(self.beep_vol_var.get()))
            except Exception:
                pass
        self._overlay_preview_until = time.time() + 2.5   # mostra o estado mesmo com a janela aberta

    # ---------- overlay ----------
    def _overlay_changed(self):
        on = bool(self.ov_var.get())
        # mostra na tela de verdade por 3 s para ver onde ficou
        self._overlay_preview_until = time.time() + 3 if on else 0
        self._draw_preview()
        self._save_config()

    def _overlay_status(self):
        voice = self.mode_var.get() == "voz"
        if not self.running:
            return C_MUTED, "Voice PTT  ·  Desligado"
        if self._is_active():
            return C_GREEN, "Falando" if voice else "Mic aberto"
        return C_BLUE, "Ouvindo" if voice else "Mic fechado"

    def _update_overlay(self):
        hidden = self.root.state() in ("withdrawn", "iconic")
        want = self.ov_var.get() and (hidden or time.time() < self._overlay_preview_until)
        if not want:
            self.overlay.hide()
            return
        name = self.ov_mon.get()
        work = next((w for n, w in self.monitors if n == name), self.monitors[0][1])
        color, text = self._overlay_status()
        self.overlay.update(color, text, self.ov_corner.get(), work)
        now = time.time()
        if now - self._last_topmost > 1.0:     # outro programa pode ter ficado por cima
            self._last_topmost = now
            self.overlay.keep_on_top()

    def _update_noise_help(self):
        self.noise_help.configure(text=NOISE_HELP.get(self.noise_var.get(), ""))

    def _on_mode_seg(self, label):
        mode = next(k for k, v in MODE_LABELS.items() if v == label)
        if mode != self.mode_var.get():
            self.mode_var.set(mode)
            self._mode_changed()

    def _restart_voice(self):
        if self.running and self.mode_var.get() == "voz":
            self._toggle()
            self._toggle()
        self._save_config()

    def _update_key_label(self):
        self.key_btn.configure(text=self.bind["label"], border_color=C_BORDER)

    def _capture_key(self):
        """Lê a próxima tecla do teclado OU botão do mouse (meio, Mouse 4, Mouse 5)."""
        if self.capturer.busy:
            return
        self._was_running = self.running
        if self.running:
            self._toggle()      # desliga enquanto lê a tecla nova
        self.key_btn.configure(text="Aperte uma tecla ou botão do mouse…", border_color=C_BLUE)
        self.key_hint.configure(text="Esc cancela.")
        self.capturer.start()
        self._sync_keyhook()        # para de escutar a tecla antiga enquanto lê a nova

    def _poll_capture(self):
        new = self.capturer.take()
        if new is None:
            return
        if new != "cancel":
            self.bind = new
            self._save_config()
        self._update_key_label()
        self.key_hint.configure(text="Clique e aperte qualquer tecla ou botão do mouse. "
                                     "Configure a mesma no push-to-talk do jogo.")
        self._ui_state = None
        self._sync_keyhook()
        if self._was_running:
            self._toggle()

    def _meter_click(self, e):
        w = max(1, self.meter.winfo_width())
        db = -80 + (e.x / w) * 75
        db = round(max(-80, min(-5, db)))
        self.thr_var.set(db)
        self.sens_var.set(-db)

    def _apply_beep_device(self):
        name = self.beep_out_var.get()
        dev = next((i for i, n in self.out_devices if n == name), None)
        self.beeper.set_device(dev)
        self._save_config()

    def _test_beep(self):
        try:
            self.beeper.play(1200, self.beep_vol_var.get())
        except Exception as err:
            messagebox.showerror("Bip", f"Não foi possível tocar o bip nessa saída:\n{err}")

    def _mode_changed(self):
        was_running = self.running
        if was_running:
            self._toggle()
        voice = self.mode_var.get() == "voz"
        self.mode_seg.set(MODE_LABELS[self.mode_var.get()])
        self.voice_panel.pack_forget()
        self.key_panel.pack_forget()
        (self.voice_panel if voice else self.key_panel).pack(fill="x")
        self._ui_state = None
        self._sync_keyhook()
        if was_running:
            self._toggle()
        self._save_config()

    def _is_active(self):
        if self.mode_var.get() == "voz":
            return self.gate.talking
        return self.keytoggle.active

    # ================================================================== lógica
    def _on_talk_change(self, talking):
        if talking and not self.running and self._mode == "tecla" and not self._closed:
            self.running = True                     # a tecla liga o programa e abre o mic
            self._ui_calls.put(self._save_config)
        # um único "pressionado" ao abrir: a tecla fica segurada (sem repetição)
        # até o único "soltar" ao fechar
        with self._send_lock:
            try:
                send_bind(self.bind, talking)
            except OSError as err:
                print("Falha ao enviar tecla:", err)
        # roda fora da thread da janela: usa só cópias simples (nunca variáveis do Tk aqui)
        if self._mode == "tecla" and self._beep_on and self.running:
            try:
                self.beeper.play(1200 if talking else 600, self._beep_vol)
            except Exception as err:
                print("Falha ao tocar bip:", err)

    def _apply_params(self):
        self.gate.threshold_db = float(self.thr_var.get())
        self.gate.attack_ms = int(self.attack_var.get())
        self.gate.release_ms = int(self.release_var.get())
        self.gate.noise_level = self.noise_var.get()
        self.gate.detection = self.detect_var.get()
        self._mode = self.mode_var.get()
        self._beep_on = bool(self.beep_var.get())
        self._beep_vol = int(self.beep_vol_var.get())

    def _device_index(self):
        name = self.dev_var.get()
        return next((i for i, n in self.devices if n == name), self.devices[0][0])

    def _sync_keyhook(self):
        """No modo por tecla, a tecla fica sempre escutando enquanto o programa está aberto
        (mesmo "Desligado": apertar liga e já abre o mic). No modo voz, não escuta."""
        want = (self.mode_var.get() == "tecla" and not self.capturer.busy and not self._closed)
        if want and self._hook_bind != self.bind:
            try:
                self.keytoggle.start(self.bind)
                self._hook_bind = dict(self.bind)
                self._hook_error = None
            except Exception as err:
                self._hook_bind = None
                self._hook_error = err
        elif not want and self._hook_bind is not None:
            self.keytoggle.stop()
            self._hook_bind = None

    def _toggle(self):
        if self.running:
            self.running = False
            self.gate.stop()
            self.keytoggle.set_active(False, wait=True)   # solta a tecla; continua escutando
            return
        self._apply_params()
        if self.mode_var.get() == "tecla":
            self._sync_keyhook()
            if self._hook_bind is None:
                messagebox.showerror("Erro", f"Não foi possível capturar a tecla: {self._hook_error}")
                return
            if self.beep_var.get():
                try:
                    self.beeper._ensure()   # já deixa o som pronto p/ o 1º bip sair inteiro
                except Exception:
                    pass
            self.running = True
            self._save_config()
            return
        if not self.devices:
            messagebox.showerror("Erro", "Nenhum microfone encontrado.")
            return
        try:
            self.gate.start(self._device_index())
        except Exception as err:
            messagebox.showerror("Erro ao abrir microfone", str(err))
            return
        self.running = True
        self._save_config()

    def _calibrate(self):
        if self._calibrating or not self.devices:
            return
        self._calibrating = True
        self.calib_btn.configure(text="🤫  Fique em silêncio… medindo o ruído", state="disabled")
        temp = not self.running
        dev = self._device_index()

        def work():
            noise = None
            try:
                if temp:
                    self.gate.start(dev)
                    time.sleep(0.4)
                noise = self.gate.calibrate(2.0)
            except Exception:
                pass
            finally:
                if temp:
                    self.gate.stop()
            self._ui_calls.put(lambda: self._calibrate_done(noise))
        threading.Thread(target=work, daemon=True).start()

    def _calibrate_done(self, noise):
        self._calibrating = False
        self.calib_btn.configure(text="✨  Ajustar automaticamente", state="normal")
        if noise is not None:
            thr = round(max(-70, min(-5, noise + 12)))
            self.thr_var.set(thr)
            self.sens_var.set(-thr)
            self._save_config()

    def _draw_meter(self):
        c = self.meter
        w = max(10, c.winfo_width())
        h = max(10, c.winfo_height())
        c.delete("all")
        voice = self.mode_var.get() == "voz"
        lvl = self.gate.level_db if (self.running or self._calibrating) else -100
        r = h // 2
        # trilho
        c.create_rectangle(r, 0, w - r, h, fill=C_CARD2, width=0)
        c.create_oval(0, 0, h, h, fill=C_CARD2, width=0)
        c.create_oval(w - h, 0, w, h, fill=C_CARD2, width=0)
        # nível
        frac = max(0.0, min(1.0, (lvl + 80) / 75))
        if frac > 0 and voice:
            x = max(h, frac * w)
            col = C_GREEN if self.gate.talking else C_BLUE
            c.create_rectangle(r, 0, x - r, h, fill=col, width=0)
            c.create_oval(0, 0, h, h, fill=col, width=0)
            c.create_oval(x - h, 0, x, h, fill=col, width=0)
        if self.detect_var.get() == "ia":
            return                      # na IA não existe linha de sensibilidade
        # linha da sensibilidade
        tx = (self.thr_var.get() + 80) / 75 * w
        c.create_line(tx, 0, tx, h, fill=C_YELLOW, width=3)

    def _refresh_status(self):
        voice = self.mode_var.get() == "voz"
        active = self._is_active()
        if not self.running:
            st = ("off",)
        else:
            st = ("on", active)
        st = st + (voice, self.bind["label"], self._calibrating)
        if st == self._ui_state:
            return
        self._ui_state = st
        key = self.bind["label"].split(" (")[0]     # "Mouse 4 (lateral trás)" -> "Mouse 4"
        if not self.running:
            self.power_btn.configure(fg_color=C_OFF, hover_color=C_OFF_H)
            self.status_title.configure(text="Desligado", text_color=C_TEXT)
            self.status_sub.configure(text="Clique no botão para ligar" if voice else
                                      f"Clique no botão ou aperte {key} para abrir o mic")
        elif active:
            self.power_btn.configure(fg_color=C_GREEN, hover_color=C_GREEN_H)
            self.status_title.configure(text="🎙  Falando" if voice else "🎙  Mic aberto",
                                        text_color=C_GREEN)
            self.status_sub.configure(text=f"Segurando {key} no jogo" if voice else
                                      f"Aperte {key} de novo para fechar")
        else:
            self.power_btn.configure(fg_color=C_BLUE, hover_color=C_BLUE_H)
            self.status_title.configure(text="Ouvindo…" if voice else "Mic fechado", text_color=C_TEXT)
            self.status_sub.configure(text="Fale e o mic do jogo abre sozinho" if voice else
                                      f"Aperte {key} para abrir o mic")

    def _tick(self):
        while True:
            try:
                self._ui_calls.get_nowait()()
            except queue.Empty:
                break
        if self._closed:
            return
        self._poll_capture()
        self._apply_params()
        if self.detect_var.get() == "ia":
            prob = self.gate.speech_prob if self.running else 0.0
            self.thr_label.configure(text=f"fala {int(round(prob * 100))}%")
        else:
            self.thr_label.configure(text=f"sensibilidade {int(-self.thr_var.get())}")
        self.attack_lbl.configure(text=f"{int(self.attack_var.get())} ms")
        self.release_lbl.configure(text=f"{int(self.release_var.get())} ms")
        self.vol_lbl.configure(text=f"{int(self.beep_vol_var.get())}%")
        if self.mode_var.get() == "voz":
            self._draw_meter()
        self._refresh_status()
        self._update_tray()
        self._update_overlay()
        if self.tab_ov.winfo_ismapped():
            self._draw_preview()
        self.root.after(40, self._tick)

    # ================================================================== config
    def _save_config(self):
        cfg = {"bind": self.bind, "threshold": self.thr_var.get(), "attack": self.attack_var.get(),
               "release": self.release_var.get(), "device": self.dev_var.get(),
               "auto_start": self.running, "noise": self.noise_var.get(),
               "detection": self.detect_var.get(),
               "hotkey": self.hotkey, "overlay": self.ov_var.get(),
               "overlay_corner": self.ov_corner.get(), "overlay_monitor": self.ov_mon.get(),
               "mode": self.mode_var.get(), "beep": self.beep_var.get(),
               "beep_volume": self.beep_vol_var.get(),
               "beep_device": self.beep_out_var.get()}
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as fp:
                json.dump(cfg, fp, indent=2, ensure_ascii=False)
        except OSError:
            pass

    def _load_config(self):
        self._auto_start = False
        try:
            with open(CONFIG_PATH, encoding="utf-8") as fp:
                cfg = json.load(fp)
            self.bind = cfg.get("bind", self.bind)
            self.thr_var.set(cfg.get("threshold", -40))
            self.attack_var.set(cfg.get("attack", 60))
            self.release_var.set(cfg.get("release", 500))
            self._auto_start = bool(cfg.get("auto_start", False))
            if cfg.get("mode") in ("voz", "tecla"):
                self.mode_var.set(cfg["mode"])
            self.beep_var.set(bool(cfg.get("beep", True)))
            self.beep_vol_var.set(int(cfg.get("beep_volume", 50)))
            if cfg.get("beep_device") in [n for _, n in self.out_devices]:
                self.beep_out_var.set(cfg["beep_device"])
            if cfg.get("detection") in DETECT_LABELS and self.gate.vad is not None:
                self.detect_var.set(cfg["detection"])
            hk = cfg.get("hotkey")
            if isinstance(hk, dict) and "vk" in hk:
                self.hotkey = {"mods": int(hk.get("mods", 0)), "vk": int(hk["vk"]),
                               "label": hotkey_label(int(hk.get("mods", 0)), int(hk["vk"]))}
            self.ov_var.set(bool(cfg.get("overlay", False)))
            if cfg.get("overlay_corner") in OVERLAY_CORNERS:
                self.ov_corner.set(cfg["overlay_corner"])
            if cfg.get("overlay_monitor") in [n for n, _ in self.monitors]:
                self.ov_mon.set(cfg["overlay_monitor"])
            if cfg.get("noise") in NOISE_LEVELS:
                self.noise_var.set(cfg["noise"])
            if cfg.get("device") in [n for _, n in self.devices]:
                self.dev_var.set(cfg["device"])
            elif cfg.get("device"):
                # o Windows muda o número ("2- USB..." vira "6- USB...") ao reconectar o USB
                norm = lambda n: re.sub(r"\(\d+- ", "(", n)
                hit = next((n for _, n in self.devices if norm(n) == norm(cfg["device"])), None)
                if hit:
                    self.dev_var.set(hit)
        except (OSError, ValueError):
            pass
        self.sens_var.set(-float(self.thr_var.get()))
        self._update_noise_help()
        self._show_detect()
        self._apply_hotkey()
        self._draw_preview(force=True)
        self._update_key_label()
        name = self.beep_out_var.get()
        self.beeper.device = next((i for i, n in self.out_devices if n == name), None)
        running, self.running = self.running, False
        self._mode_changed()
        self.running = running

    # ================================================================== bandeja
    def _setup_tray(self):
        try:
            from PIL import ImageTk
            self._window_icon = ImageTk.PhotoImage(self._icons["listening"])
            # o CustomTkinter troca o ícone logo após abrir; reaplica o nosso depois
            self.root.after(300, lambda: self.root.iconphoto(True, self._window_icon))
            ico = resource_path("icon.ico")
            if os.path.exists(ico):
                self.root.after(300, lambda: self.root.iconbitmap(ico))
        except Exception:
            pass
        menu = pystray.Menu(
            pystray.MenuItem("Abrir", lambda: self._ui_calls.put(self._show_window), default=True),
            pystray.MenuItem(lambda _i: "Desligar" if self.running else "Ligar",
                             lambda: self._ui_calls.put(self._toggle)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Sair", lambda: self._ui_calls.put(self._quit)),
        )
        self.tray = pystray.Icon("VoicePTT", self._icons["off"], "Voice PTT", menu)
        self.tray.run_detached()

    def _update_tray(self):
        state = "off" if not self.running else ("talking" if self._is_active() else "listening")
        if state != self._icon_state:
            self._icon_state = state
            self.tray.icon = self._icons[state]
            self.tray.title = {"off": "Voice PTT - desligado", "listening": "Voice PTT - ligado",
                               "talking": "Voice PTT - mic aberto"}[state]
            self.tray.update_menu()

    def _hide_to_tray(self):
        self._save_config()
        self.root.withdraw()
        if not self._notified:
            self._notified = True
            try:
                self.tray.notify("Continua rodando na bandeja. Clique com o botão direito "
                                 "no ícone para abrir ou sair.", "Voice PTT")
            except Exception:
                pass

    def _fit_window(self):
        """Abre a janela no topo da área útil do monitor principal, para caber inteira."""
        try:
            self.root.update_idletasks()
            L, T, R, B = list_monitors()[0][1]
            h = self.root.winfo_reqheight()
            w = self.root.winfo_reqwidth()
            x = max(L, (L + R - w) // 2)
            y = T + max(0, min(40, (B - T - h - 40) // 2))
            self.root.geometry(f"+{x}+{y}")
        except Exception:
            pass

    def _show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _quit(self):
        if self._closed:
            return
        self._closed = True
        self._save_config()
        self.running = False
        self.gate.stop()   # garante que a tecla é solta
        self.keytoggle.stop()
        self.hk.stop()
        self.overlay.hide()
        self.beeper.close()
        try:
            self.tray.stop()
        except Exception:
            pass
        self.root.destroy()


if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    root = ctk.CTk()
    App(root)
    root.mainloop()

"""Wiadomości głosowe między tabletami przez Home Assistant (domofon).

Wysyłanie: nagranie (AAC w MP4, do MAX_SECONDS s) trafia do katalogu multimediów HA
(POST /api/media_source/local_source/upload) jako kiosk_glos_<tablet>.m4a - każdy
tablet nadpisuje swój jeden plik. Potem encja STATE_ENTITY dostaje nowy stan (id
wiadomości) i atrybuty: od kogo, nazwa pliku, czas, długość.

Odbiór: każdy tablet co POLL_SECONDS s czyta STATE_ENTITY; nowa wiadomość od innego
tabletu (nie starsza niż MAX_AGE s) jest pobierana (GET /media/local/<plik>) i
odtwarzana po zapowiedzi "Nowa wiadomość głosowa" (gong + głos).
Wiadomość może też przyjść z karty "kiosk-voice-card" na dashboardzie HA (nagranie
z przeglądarki, .webm albo .m4a).

Komunikaty tekstowe: TEXT_ENTITY (input_text, ustawiany przez script.kiosk_komunikat
z automatyzacji albo z karty) - tablet zamienia tekst na mowę (TTS_ENGINE w HA)
i odtwarza po zapowiedzi.

Android: jeden MediaRecorder i jeden MediaPlayer na całe życie aplikacji (pyjnius) -
każde nowe obiekty Javy na głównym wątku zostawiałyby odwołania JNI.
Uprawnienie RECORD_AUDIO pytane przy pierwszym otwarciu okna nagrywania.

Format nagrania zależy od tabletu (Recorder.PROFILES): Android 10+ nagrywa Opus w OGG,
starsze AAC w MP4, oba 48 kHz z mikrofonu w trybie rozmowy (systemowe tłumienie szumu
i echa). Gdy tablet odrzuci ustawienia, nagrywa po staremu (zwykły mikrofon, 22 kHz).
Bez połączenia z centrum zawsze AAC - nagranie przez HA trafia do tabletów bez obróbki.
Centrum dostaje w hello listę formatów, które tablet odtworzy (playable_formats), i sam
odszumia nagranie, wyrównuje głośność i koduje je w formacie odbiorcy.
"""
import threading
from collections import deque
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
from kivy.clock import Clock
from kivy.logger import Logger
from kivy.utils import platform

ANDROID = platform == "android"
MAX_SECONDS = 30
MIN_SECONDS = 0.7                   # krótsze nagranie to przypadkowe dotknięcie
POLL_SECONDS = 3
MAX_AGE = 300                       # s - starszych wiadomości nie odtwarzamy (np. po starcie)
STATE_ENTITY = "sensor.kiosk_wiadomosc_glosowa"
TEXT_ENTITY = "input_text.kiosk_komunikat"      # komunikat tekstowy z HA (script.kiosk_komunikat)
TTS_ENGINE = "tts.home_assistant_cloud"         # Nabu Casa - polski głos
TTS_LANGUAGE = "pl-PL"
INTRO = Path(__file__).resolve().parent.parent / "assets" / "sounds" / "message_intro.ogg"
# sam gong przed wiadomością (pierwsze 2,6 s z message_intro.ogg, bez "Nowa wiadomość głosowa")
GONG = Path(__file__).resolve().parent.parent / "assets" / "sounds" / "message_gong.ogg"
STREAM_MUSIC = 3
CENTER_TAG = "_centrum"             # pliki z centrum: już odszumione i wyrównane, bez wzmacniacza
MIME = {".m4a": "audio/mp4", ".ogg": "audio/ogg"}


def android_sdk() -> int:
    """Poziom API Androida (0 na komputerze albo przy błędzie)."""
    if not ANDROID:
        return 0
    try:
        from jnius import autoclass
        return int(autoclass("android.os.Build$VERSION").SDK_INT)
    except Exception:               # noqa: BLE001
        return 0


def playable_formats() -> list:
    """Formaty dźwięku, które ten tablet odtworzy, od najlepszego - dla Kiosk Center.
    AAC, MP3 i Vorbis odtwarza każdy Android; Opus w OGG dopiero Android 10 (API 29)."""
    formats = ["m4a", "mp3", "ogg"]
    if android_sdk() >= 29:
        formats.append("opus")
    return formats


def mime_for(path) -> str:
    return MIME.get(Path(path).suffix.lower(), "audio/mp4")


def safe_id(name: str) -> str:
    """Nazwa tabletu -> fragment nazwy pliku (ASCII)."""
    table = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ ", "acelnoszzACELNOSZZ_")
    return "".join(c for c in name.translate(table).lower() if c.isalnum() or c == "_") or "tablet"


def cache_dir() -> str:
    """Katalog na nagrania: dane aplikacji; gdy niedostępny (komputer bez ~/.config) - tmp."""
    try:
        from kivy.app import App
        return App.get_running_app().user_data_dir
    except (OSError, AttributeError):
        import tempfile
        return tempfile.gettempdir()


def ensure_mic_permission(callback):
    """callback(granted: bool) - na komputerze zawsze False (brak nagrywania)."""
    if not ANDROID:
        callback(False)
        return
    try:
        from android.permissions import Permission, check_permission, request_permissions
        if check_permission(Permission.RECORD_AUDIO):
            callback(True)
            return

        def done(_perms, results):
            Clock.schedule_once(lambda _dt: callback(bool(results and all(results))))
        request_permissions([Permission.RECORD_AUDIO], done)
    except Exception as e:          # noqa: BLE001
        Logger.warning(f"Głos: uprawnienie mikrofonu: {e}")
        callback(False)


# --- nagrywanie -----------------------------------------------------------------------
class Recorder:
    # (opis, minimalne API, źródło, format pliku, koder, Hz, bit/s, rozszerzenie, zgodny)
    # źródło: 7 VOICE_COMMUNICATION (tłumienie szumu i echa), 1 MIC
    # format: 11 OGG, 2 MPEG_4; koder: 7 OPUS, 3 AAC
    # zgodny: odtworzy go każdy tablet (potrzebne, gdy nagranie idzie przez HA bez centrum)
    PROFILES = (
        ("Opus 48 kHz", 29, 7, 11, 7, 48000, 64000, ".ogg", False),
        ("AAC 48 kHz", 0, 7, 2, 3, 48000, 96000, ".m4a", True),
        ("AAC 22 kHz, zwykły mikrofon", 0, 1, 2, 3, 22050, 48000, ".m4a", True),
    )

    def __init__(self):
        self._rec = None
        self._started = None
        self.path = None
        self.profile = None             # opis profilu ostatniego nagrania

    def start(self, path: str, compatible: bool = False):
        """Nagrywa do path (rozszerzenie zmienia się na właściwe dla formatu). Pierwszy
        profil, który tablet przyjmie; compatible=True - tylko formaty dla każdego tabletu."""
        if not ANDROID:
            raise RuntimeError("nagrywanie działa tylko na tablecie")
        if self._rec is None:
            from jnius import autoclass
            self._rec = autoclass("android.media.MediaRecorder")()
        rec = self._rec
        sdk = android_sdk()
        error = None
        for name, min_api, source, fmt, enc, rate, bitrate, ext, common in self.PROFILES:
            if sdk < min_api or (compatible and not common):
                continue
            out = str(Path(path).with_suffix(ext))
            try:
                rec.reset()
                rec.setAudioSource(source)
                rec.setOutputFormat(fmt)
                rec.setAudioEncoder(enc)
                rec.setAudioChannels(1)
                rec.setAudioSamplingRate(rate)
                rec.setAudioEncodingBitRate(bitrate)
                rec.setMaxDuration(MAX_SECONDS * 1000 + 500)
                rec.setOutputFile(out)
                rec.prepare()
                rec.start()
            except Exception as e:      # noqa: BLE001 - tablet nie obsługuje profilu: następny
                Logger.info(f"Głos: profil {name} niedostępny: {e}")
                error = e
                continue
            if self.profile != name:
                Logger.info(f"Głos: nagrywanie {name} (API {sdk})")
            self.profile = name
            self.path = out
            self._started = time.monotonic()
            return
        rec.reset()
        raise RuntimeError(str(error) if error else "brak profilu nagrywania")

    def stop(self) -> float:
        """Kończy nagrywanie; zwraca długość w sekundach (0 = błąd albo za krótko)."""
        if self._started is None:
            return 0.0
        length = time.monotonic() - self._started
        self._started = None
        try:
            self._rec.stop()
        except Exception as e:      # noqa: BLE001 - stop() zaraz po start() rzuca wyjątek
            Logger.info(f"Głos: nagranie przerwane: {e}")
            self._rec.reset()
            return 0.0
        self._rec.reset()
        return min(length, MAX_SECONDS)

    @property
    def recording(self) -> bool:
        return self._started is not None


# --- odtwarzanie ----------------------------------------------------------------------
class Player:
    """Kolejka komunikatów: wszystko, co aplikacja chce powiedzieć (zapowiedź i wiadomość
    głosowa, ogłoszenie godziny, komunikat pory dnia), gra po kolei na jednym MediaPlayerze.
    Nowy komunikat nie przerywa bieżącego, tylko czeka na swoją kolej.

    Nagrania z mikrofonu tabletu (.m4a) są ciche - przy ich odtwarzaniu działa wzmacniacz
    Androida LoudnessEnhancer (+BOOST_MB milibeli, z ogranicznikiem, bez przesterowania).
    Zapowiedź, nagrania z karty HA (.wav, znormalizowane w przeglądarce) i wszystko, co
    przyszło przez Kiosk Center (nazwa z CENTER_TAG, głośność wyrównana w centrum) idą
    bez wzmocnienia.

    Wzmacniacz jest włączany raz i zostaje włączony - zmienia się tylko jego wzmocnienie.
    Włączenie efektu w chwili startu odtwarzania wyciszało ok. 2 s początku nagrania
    (ogranicznik startuje od pełnego tłumienia)."""
    BOOST_MB = 1500                     # +15 dB
    NO_BOOST = (".wav", ".ogg", ".mp3")  # pliki już znormalizowane
    GAP = 0.3                           # s przerwy między komunikatami
    MAX_QUEUE = 12                      # zabezpieczenie przed zaległościami

    def __init__(self):
        self._player = None
        self._enhancer = None
        self._next = None               # zaplanowane przejście do kolejnego komunikatu
        self._sound = None
        self._queue = deque()

    def play(self, paths):
        """Dopisuje pliki na koniec kolejki (w podanej kolejności) i startuje, jeśli cisza."""
        for p in paths:
            if p and Path(p).exists():
                if len(self._queue) >= self.MAX_QUEUE:
                    Logger.warning(f"Głos: kolejka pełna, pomijam {Path(p).name}")
                    continue
                self._queue.append(str(p))
        if self._next is None:
            self._play_next()

    def _play_next(self, _dt=None):
        self._next = None
        if self._still_playing():       # czas trwania był niedoszacowany - poczekaj
            self._next = Clock.schedule_once(self._play_next, 0.2)
            return
        while self._queue:
            path = self._queue.popleft()
            p = Path(path)
            boost = (p != INTRO and p.suffix.lower() not in self.NO_BOOST
                     and CENTER_TAG not in p.stem)
            try:
                seconds = self._play_one(path, boost=boost)
            except Exception as e:      # noqa: BLE001
                Logger.warning(f"Głos: błąd odtwarzania {path}: {e}")
                continue
            self._next = Clock.schedule_once(self._play_next, max(seconds, 0.5) + self.GAP)
            return

    def _still_playing(self) -> bool:
        try:
            if ANDROID and self._player is not None:
                return bool(self._player.isPlaying())
            return self._sound is not None and self._sound.state == "play"
        except Exception:               # noqa: BLE001
            return False
    def _play_one(self, path: str, boost: bool) -> float:
        if ANDROID:
            if self._player is None:
                from jnius import autoclass
                self._player = autoclass("android.media.MediaPlayer")()
            p = self._player
            p.reset()
            p.setAudioStreamType(STREAM_MUSIC)
            p.setDataSource(path)
            p.prepare()
            self._set_boost(boost)
            p.start()
            return max(p.getDuration(), 0) / 1000
        from kivy.core.audio import SoundLoader
        if self._sound is not None:
            self._sound.stop()
        self._sound = SoundLoader.load(path)
        if self._sound is None:
            return 0
        self._sound.play()
        return self._sound.length or 0

    def _set_boost(self, enabled: bool):
        """LoudnessEnhancer na sesji audio odtwarzacza (jeden obiekt, stale włączony).
        Android 7 (tablet w holu): efekt podpięty do odtwarzacza wycisza każdy kolejny
        plik po reset(), więc słychać tylko pierwszy dźwięk (zapowiedź). Na Androidzie
        starszym niż 8 bez wzmacniacza - głośność wyrównuje Kiosk Center."""
        if self._enhancer is False:
            return
        if self._enhancer is None and android_sdk() < 26:
            Logger.info("Głos: Android < 8 - bez wzmacniacza głośności")
            self._enhancer = False
            return
        try:
            if self._enhancer is None:
                from jnius import autoclass
                enhancer_cls = autoclass("android.media.audiofx.LoudnessEnhancer")
                self._enhancer = enhancer_cls(self._player.getAudioSessionId())
                self._enhancer.setTargetGain(0)
                self._enhancer.setEnabled(True)
            self._enhancer.setTargetGain(self.BOOST_MB if enabled else 0)
        except Exception as e:      # noqa: BLE001 - brak efektu na urządzeniu: gramy bez wzmocnienia
            Logger.warning(f"Głos: wzmacniacz niedostępny: {e}")
            self._enhancer = False

# --- wysyłanie i odbiór: Kiosk Center (gdy działa), w przeciwnym razie przez HA ----------
class VoiceLink:
    """Wiadomości głosowe i komunikaty. Gdy tablet jest połączony z Kiosk Center
    (kiosk/center.py), nagrania i komunikaty idą przez centrum (bez HA, mowa i format
    dźwięku przygotowane w centrum); bez centrum - jak dotąd przez encje HA."""
    def __init__(self, settings: dict, name: str, cache_dir: str, on_message=None, app="kiosk"):
        """on_message(info, path) - w wątku UI po pobraniu nowej wiadomości."""
        self.base = settings["url"].rstrip("/")
        self.headers = {"Authorization": f"Bearer {settings['token']}"}
        self.name = name
        self.file_name = f"kiosk_glos_{safe_id(name)}.m4a"
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.on_message = on_message
        self.last = None                # ostatnia odebrana wiadomość (info, ścieżka)
        self._seen = None
        self._text_seen = None
        self._text_first = True
        self._first = True
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="ha-voice", daemon=True)
        from kiosk.center import CenterLink
        self.center = CenterLink(name, app, settings, formats=playable_formats())
        self.center.on("voice", self._center_voice)
        self.center.on("text", self._center_text)

    def start(self):
        self._thread.start()
        self.center.start()

    def stop(self):
        self._stop.set()
        self.center.stop()

    # wysyłanie (wątek w tle, callback w wątku UI)
    def send(self, path: str, seconds: float, callback):
        if self.center.connected:
            self._send_center(path, seconds, callback)
            return

        file_name = Path(self.file_name).with_suffix(Path(path).suffix or ".m4a").name

        def work():
            try:
                with open(path, "rb") as f:
                    files = {"file": (file_name, f, mime_for(path))}
                    data = {"media_content_id": "media-source://media_source/local/."}
                    r = requests.post(f"{self.base}/api/media_source/local_source/upload",
                                      headers=self.headers, files=files, data=data, timeout=30)
                r.raise_for_status()
                msg_id = uuid.uuid4().hex[:12]
                self._seen = msg_id             # własnej wiadomości nie odtwarzamy
                r = requests.post(f"{self.base}/api/states/{STATE_ENTITY}", headers=self.headers,
                                  json={"state": msg_id, "attributes": {
                                      "friendly_name": "Wiadomość głosowa (tablety)",
                                      "icon": "mdi:phone-message",
                                      "from": self.name, "file": file_name,
                                      "time": datetime.now(timezone.utc).isoformat(),
                                      "duration": round(seconds, 1)}}, timeout=15)
                r.raise_for_status()
                Logger.info(f"Głos: wysłano {seconds:.1f} s ({file_name})")
                Clock.schedule_once(lambda _dt: callback(True, ""))
            except Exception as e:      # noqa: BLE001
                Logger.warning(f"Głos: błąd wysyłania: {e}")
                Clock.schedule_once(lambda _dt, err=str(e): callback(False, err))
        threading.Thread(target=work, name="ha-voice-send", daemon=True).start()

    def _send_center(self, path: str, seconds: float, callback):
        """Nagranie (Opus w OGG albo AAC w MP4) do centrum - centrum je odszumia, wyrównuje
        głośność i rozsyła w formacie każdego tabletu."""
        try:
            data = Path(path).read_bytes()
        except OSError as e:
            callback(False, str(e))
            return

        def done(reply):
            if reply is None:
                callback(False, "Centrum nie odpowiedziało")
            elif reply.get("sent"):
                Logger.info(f"Głos: wysłano {seconds:.1f} s przez centrum do {reply['sent']}")
                callback(True, "")
            else:
                why = "; ".join(f"{n}: {r}" for n, r in reply.get("skipped", []))
                callback(False, "Nikt nie odebrał" + (f" ({why})" if why else ""))
        if not self.center.request({"type": "voice", "mime": mime_for(path),
                                    "duration": round(seconds, 1)}, data, done, timeout=90):
            callback(False, "Brak połączenia z centrum")

    # odbiór z centrum (wątek UI)
    def _center_voice(self, header: dict, data):
        if not data:
            return
        path = self.cache / (f"odebrana{CENTER_TAG}." + header.get("format", "m4a"))
        path.write_bytes(data)
        info = {"from": header.get("from", "?"), "duration": header.get("duration"),
                "time": datetime.now().strftime("%H:%M")}
        Logger.info(f"Głos: wiadomość od {info['from']} ({info['duration']} s) przez centrum")
        self._deliver(info, path)

    def _center_text(self, header: dict, data):
        text = str(header.get("text", "")).strip()
        info = {"from": header.get("from", "Home Assistant"), "text": text, "duration": None,
                "time": datetime.now().strftime("%H:%M")}
        Logger.info(f"Głos: komunikat przez centrum: {text[:60]}")
        if data:
            path = self.cache / (f"komunikat{CENTER_TAG}." + header.get("format", "mp3"))
            path.write_bytes(data)
            self._deliver(info, path)
        elif text:                      # centrum bez mowy - mowa z HA, jak dotąd
            def work():
                try:
                    self._deliver(info, self._tts(text))
                except Exception as e:  # noqa: BLE001
                    Logger.warning(f"Głos: mowa komunikatu: {e}")
            threading.Thread(target=work, name="ha-tts", daemon=True).start()

    # odbiór przez HA
    def _run(self):
        while not self._stop.is_set():
            if self.center.connected:
                # wiadomości idą przez centrum; po rozłączeniu - tylko nowsze niż ten moment
                self._first = self._text_first = True
            else:
                for poll in (self._poll_voice, self._poll_text):
                    try:
                        poll()
                    except Exception as e:  # noqa: BLE001
                        Logger.debug(f"Głos: odczyt ({poll.__name__}): {e}")
            self._stop.wait(POLL_SECONDS)

    def _deliver(self, info: dict, path: Path):
        self.last = (info, str(path))
        if self.on_message:
            Clock.schedule_once(lambda _dt: self.on_message(info, str(path)))

    def _poll_voice(self):
        """Nagranie z innego tabletu albo z karty na dashboardzie HA."""
        r = requests.get(f"{self.base}/api/states/{STATE_ENTITY}", headers=self.headers, timeout=10)
        if r.status_code == 404:
            self._first = False
            return
        r.raise_for_status()
        st = r.json()
        msg_id, attrs = st.get("state"), st.get("attributes", {})
        if msg_id == self._seen:
            return
        self._seen = msg_id
        if self._first:                 # wiadomość sprzed startu - tylko zapamiętujemy
            self._first = False
            return
        if attrs.get("from") == self.name or not attrs.get("file"):
            return
        try:
            sent = datetime.fromisoformat(attrs["time"])
            if (datetime.now(timezone.utc) - sent).total_seconds() > MAX_AGE:
                return
        except (KeyError, ValueError):
            pass
        media = requests.get(f"{self.base}/media/local/{attrs['file']}", headers=self.headers,
                             timeout=30)
        media.raise_for_status()
        # rozszerzenie jak u nadawcy: tablet .m4a, przeglądarka .webm albo .m4a
        path = self.cache / ("odebrana" + (Path(attrs["file"]).suffix or ".m4a"))
        path.write_bytes(media.content)
        info = {"from": attrs.get("from", "?"), "duration": attrs.get("duration"),
                "time": datetime.now().strftime("%H:%M")}
        Logger.info(f"Głos: wiadomość od {info['from']} ({info['duration']} s)")
        self._deliver(info, path)

    def _poll_text(self):
        """Komunikat tekstowy z HA (skrypt / automatyzacja / karta): TEXT_ENTITY -> mowa
        z silnika TTS_ENGINE (POST /api/tts_get_url) -> odtworzenie po zapowiedzi."""
        r = requests.get(f"{self.base}/api/states/{TEXT_ENTITY}", headers=self.headers, timeout=10)
        if r.status_code == 404:
            self._text_first = False
            return
        r.raise_for_status()
        st = r.json()
        text, changed = (st.get("state") or "").strip(), st.get("last_changed")
        if changed == self._text_seen:
            return
        self._text_seen = changed
        if self._text_first:
            self._text_first = False
            return
        if not text or text in ("unknown", "unavailable"):
            return
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(changed)).total_seconds() > MAX_AGE:
                return
        except (TypeError, ValueError):
            pass
        path = self._tts(text)
        info = {"from": "Home Assistant", "text": text, "duration": None,
                "time": datetime.now().strftime("%H:%M")}
        Logger.info(f"Głos: komunikat z HA: {text[:60]}")
        self._deliver(info, path)

    def _tts(self, text: str) -> Path:
        """Mowa z silnika TTS w HA -> plik komunikat.mp3 (wątek w tle)."""
        r = requests.post(f"{self.base}/api/tts_get_url", headers=self.headers, timeout=30,
                          json={"engine_id": TTS_ENGINE, "message": text, "language": TTS_LANGUAGE})
        r.raise_for_status()
        url = r.json()["url"]
        if url.startswith("/"):
            url = self.base + url
        audio = requests.get(url, headers=self.headers, timeout=30)
        audio.raise_for_status()
        path = self.cache / "komunikat.mp3"
        path.write_bytes(audio.content)
        return path

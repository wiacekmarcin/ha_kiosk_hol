"""Odbiór obrazu z telefonu - ekran "cast" (aplikacja na telefon: ekran_na_tablety).

Telefon udostępnia ekran bez dźwięku (dźwięk zostaje w telefonie, np. na głośniku
Bluetooth) jako wideo H.264 ze sprzętowego kodera i co sekundę rozgłasza się w sieci
lokalnej (UDP broadcast na BEACON_PORT, JSON {"app": "ekran", "name", "port", "codec"}),
także w sieci hotspotu telefonu.

Tablet nasłuchuje dopiero po wejściu na ekran "Odbiór obrazu" i przestaje po wyjściu.
Gdy rozgłoszenie nie dociera (sieć blokuje broadcast), co PROBE_SECONDS próbuje bramy
sieci Wi-Fi - w hotspocie bramą jest telefon. Wideo dekoduje i wyświetla sprzętowo klasa
Java pl.mieszkanie.kiosk.H264Player (kiosk/java, android.add_src w buildozer.spec) - na
pełnym ekranie nad oknem Kivy; Python odpytuje jej stan co POLL_SECONDS.

W trakcie odbioru dotyk jest ignorowany (wychodzi się klawiszem Wstecz tabletu), jasność
stoi na stałym poziomie (device.hold_brightness), a wygaszacz nie działa. Dopiero gdy obrazu
nie ma od TOUCH_AFTER_SECONDS, ekran oczekiwania zamyka też dotknięcie.
Na komputerze (bez Androida) ekran pokazuje tylko, że telefon został znaleziony.
"""
import json
import socket
import threading
import time

from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.logger import Logger
from kivy.properties import BooleanProperty, StringProperty
from kivy.uix.screenmanager import Screen
from kivy.utils import platform

BEACON_PORT = 47800
BEACON_APP = "ekran"
DEFAULT_PORT = 8090
PROBE_SECONDS = 3.0             # co ile próba bramy sieci, gdy brak rozgłoszenia
POLL_SECONDS = 0.25             # co ile stan odtwarzacza
MIN_BRIGHTNESS = 50             # % - jasność podglądu: bieżąca, ale nie mniej niż tyle
TOUCH_AFTER_SECONDS = 3.0       # tyle po końcu obrazu dotyk jest jeszcze ignorowany
KEY_BACK = 27
NO_VIDEO_SECONDS = 12.0         # połączono, ale bez obrazu - ponowne szukanie telefonu


def _activity():
    from jnius import autoclass
    return autoclass("org.kivy.android.PythonActivity").mActivity


def _gateway() -> str:
    """Brama sieci Wi-Fi tabletu (Android) albo ""."""
    if platform != "android":
        return ""
    try:
        from jnius import autoclass
        Context = autoclass("android.content.Context")
        wifi = _activity().getApplicationContext().getSystemService(Context.WIFI_SERVICE)
        gw = wifi.getDhcpInfo().gateway & 0xFFFFFFFF
        if not gw:
            return ""
        return ".".join(str((gw >> s) & 0xFF) for s in (0, 8, 16, 24))
    except Exception as e:          # noqa: BLE001
        Logger.debug(f"Odbiór obrazu: brama: {e}")
        return ""


class _MulticastLock:
    """Android gubi rozgłoszenia UDP w trybie oszczędzania Wi-Fi bez tej blokady."""
    def __init__(self):
        self._lock = None

    def acquire(self):
        if platform != "android" or self._lock is not None:
            return
        try:
            from jnius import autoclass
            Context = autoclass("android.content.Context")
            wifi = _activity().getApplicationContext().getSystemService(Context.WIFI_SERVICE)
            self._lock = wifi.createMulticastLock("odbior_obrazu")
            self._lock.setReferenceCounted(False)
            self._lock.acquire()
        except Exception as e:      # noqa: BLE001 - bez blokady: przez bramę sieci
            Logger.warning(f"Odbiór obrazu: bez blokady multicast: {e}")
            self._lock = None

    def release(self):
        if self._lock is not None:
            try:
                self._lock.release()
            except Exception:       # noqa: BLE001
                pass
            self._lock = None


class Finder:
    """Szukanie telefonu w tle: rozgłoszenie UDP albo brama sieci. on_found(host, port,
    nazwa) - raz, w wątku interfejsu; potem szukanie stoi do kolejnego search()."""
    def __init__(self, on_found):
        self.on_found = on_found
        self._stop = threading.Event()
        self._searching = threading.Event()
        self._sock = None
        self._mcast = _MulticastLock()

    def start(self):
        self._stop.clear()
        self._searching.set()
        self._mcast.acquire()
        threading.Thread(target=self._run, name="cast-szukanie", daemon=True).start()

    def search(self):
        self._searching.set()

    def stop(self):
        self._stop.set()
        self._mcast.release()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass

    def _run(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", BEACON_PORT))
            sock.settimeout(1.0)
            self._sock = sock
        except OSError as e:
            Logger.warning(f"Odbiór obrazu: port {BEACON_PORT}: {e}")
            sock = None
        last_probe = 0.0
        while not self._stop.is_set():
            if not self._searching.is_set():
                # zaległe rozgłoszenia do kosza - inaczej po końcu udostępniania tablet
                # czytałby je jeszcze minutami i łączył się z telefonem, który już nie nadaje
                try:
                    if sock is None:
                        self._stop.wait(0.3)
                    else:
                        sock.recvfrom(2048)
                except OSError:
                    self._stop.wait(0.05)
                continue
            found = None
            if sock is not None:
                try:
                    data, addr = sock.recvfrom(2048)
                    msg = json.loads(data.decode("utf-8", "replace"))
                    if msg.get("app") == BEACON_APP:
                        found = (addr[0], int(msg.get("port", DEFAULT_PORT)),
                                 str(msg.get("name") or "Telefon"))
                except socket.timeout:
                    pass
                except (OSError, ValueError, TypeError, AttributeError):
                    if self._stop.is_set():
                        break
            else:
                self._stop.wait(1.0)
            now = time.monotonic()
            if found is None and now - last_probe >= PROBE_SECONDS:
                last_probe = now
                gw = _gateway()
                if gw and self._reachable(gw, DEFAULT_PORT):
                    found = (gw, DEFAULT_PORT, "Telefon")
            if found and not self._stop.is_set():
                self._searching.clear()
                Clock.schedule_once(lambda _dt, f=found: self.on_found(*f))
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    @staticmethod
    def _reachable(host, port) -> bool:
        try:
            with socket.create_connection((host, port), timeout=0.6):
                return True
        except OSError:
            return False


class CastScreen(Screen):
    status = StringProperty("")
    receiving = BooleanProperty(False)
    exit_target = StringProperty("start")       # dokąd wraca dotknięcie ekranu

    WAITING = ("Czekam na obraz z telefonu\n\n"
               "Na telefonie otwórz aplikację „Ekran na tablety”\n"
               "i naciśnij „Udostępniaj”.\n"
               "Telefon i tablet muszą być w tej samej sieci Wi-Fi.\n\n"
               "Aby wrócić, naciśnij Wstecz albo dotknij ekranu.")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._finder = None
        self._player = None
        self._poll = None
        self._phone = ""
        self._connected_at = 0.0
        self._ended_at = 0.0
        self.status = self.WAITING

    # --- wejście i wyjście -----------------------------------------------------------------
    def on_enter(self, *_):
        self.receiving = False
        self._ended_at = 0.0
        self.status = self.WAITING
        Window.bind(on_key_down=self._on_key)       # ostatnio dodane dostaje klawisz pierwsze
        self._finder = Finder(self._on_found)
        self._finder.start()
        Logger.info("Odbiór obrazu: nasłuch włączony")

    def on_leave(self, *_):
        Window.unbind(on_key_down=self._on_key)
        self._stop_player()
        if self._finder is not None:
            self._finder.stop()
            self._finder = None
            Logger.info("Odbiór obrazu: nasłuch wyłączony")
        self.receiving = False

    def on_touch_down(self, touch):
        if not self.collide_point(*touch.pos):
            return super().on_touch_down(touch)
        if not self.receiving and self._player_idle() \
                and time.monotonic() - self._ended_at > TOUCH_AFTER_SECONDS:
            self.leave()
        return True

    def _player_idle(self) -> bool:
        return self._poll is None

    def _on_key(self, _window, key, *_args):
        if key != KEY_BACK:
            return False
        Logger.info("Odbiór obrazu: Wstecz")
        self.leave()
        return True

    def on_receiving(self, *_):
        """Podgląd: stała jasność i bez wygaszania; koniec obrazu - wszystko po staremu."""
        from kiosk import device
        saver = getattr(App.get_running_app(), "screensaver", None)
        if saver is not None:
            saver.inhibit = self.receiving
            saver.activity()
        device.hold_brightness(max(device.brightness(), MIN_BRIGHTNESS) if self.receiving else None)
        if not self.receiving:
            self._ended_at = time.monotonic()

    def leave(self):
        App.get_running_app().nav(self.exit_target)

    # --- telefon znaleziony -> odtwarzacz -----------------------------------------------------
    def _on_found(self, host, port, name):
        if self._finder is None:
            return                      # ekran już zamknięty
        self._phone = name
        Logger.info(f"Odbiór obrazu: telefon {name} ({host}:{port})")
        if platform != "android":
            self.status = f"Znaleziono telefon: {name}\n\nObraz wyświetla się tylko na tablecie."
            return
        try:
            from jnius import autoclass
            if self._player is None:
                self._player = autoclass("pl.mieszkanie.kiosk.H264Player")(_activity())
            self._player.start(host, int(port))
        except Exception as e:          # noqa: BLE001
            Logger.warning(f"Odbiór obrazu: odtwarzacz: {e}")
            self.status = f"Nie udało się uruchomić odtwarzacza wideo\n{e}"
            return
        self.status = f"Łączę z: {name}"
        self._connected_at = time.monotonic()
        if self._poll is None:
            self._poll = Clock.schedule_interval(self._check_player, POLL_SECONDS)

    def _check_player(self, _dt):
        p = self._player
        if p is None:
            return
        state = p.getState()
        frames = p.getFrames()
        now = time.monotonic()
        if state == "playing":
            self.receiving = True
            self.status = f"Obraz z: {self._phone}"
        elif state == "ended" or (state != "playing" and now - self._connected_at > NO_VIDEO_SECONDS):
            Logger.info(f"Odbiór obrazu: koniec ({state}, klatek {frames})")
            self._stop_player()
            self.receiving = False
            self.status = "Telefon przestał udostępniać obraz\n\n" + self.WAITING
            if self._finder is not None:
                self._finder.search()

    def _stop_player(self):
        if self._poll is not None:
            self._poll.cancel()
            self._poll = None
        if self._player is not None:
            try:
                self._player.stop()
            except Exception as e:      # noqa: BLE001
                Logger.debug(f"Odbiór obrazu: stop: {e}")

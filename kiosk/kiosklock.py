"""Tryb kiosku: blokada aplikacji na ekranie (Android "lock task") - tylko na tablecie,
na którym aplikacja jest właścicielem urządzenia:

    adb shell dpm set-device-owner pl.mieszkanie.hakiosk/.AdminReceiver

Wtedy przypięcie jest ciche (bez okna "Przypiąć aplikację?"), gesty ekranu głównego,
listy aplikacji i centrum sterowania nie wyprowadzają z aplikacji, a aplikacja jest stałym
ekranem głównym. Bez właściciela urządzenia (hol, kuchnia, sypialnia) moduł nic nie robi.

Wyjście: Ustawienia -> "Zamknij aplikację" -> leave(): zdjęcie blokady i zwykły ekran główny
tabletu; przycisk Home (albo restart) wraca do kiosku i blokada wraca po RELOCK_SECONDS.
Awaryjnie: plik RELEASE_FLAG w katalogu plików aplikacji (adb push) - przy następnym starcie
aplikacja przestaje być właścicielem urządzenia, a tablet wraca do zwykłego trybu.
Na podstawie dzieci/kiosklock.py z Kiosku dzieci.
"""
import os

from kivy.clock import Clock
from kivy.logger import Logger
from kivy.utils import platform

RELOCK_SECONDS = 2.0            # po powrocie do aplikacji blokada wraca po chwili
RELEASE_FLAG = "zwolnij_kiosk"  # plik w katalogu plików aplikacji: koniec właściciela urządzenia
ANDROID = platform == "android"
_state = {"locked": False, "leaving": False, "owner": False}


def _activity():
    from jnius import autoclass
    return autoclass("org.kivy.android.PythonActivity").mActivity


def _on_ui(fn):
    """Wywołanie w wątku interfejsu Androida (startLockTask tego wymaga)."""
    from android.runnable import run_on_ui_thread
    run_on_ui_thread(fn)()


def _owner_setup(activity) -> bool:
    """Właściciel urządzenia: zezwolenie na ciche przypięcie i aplikacja jako stały ekran
    główny. Plik RELEASE_FLAG zwalnia właściciela urządzenia. False - aplikacja nie jest
    właścicielem urządzenia (wtedy blokady nie ma)."""
    try:
        from jnius import autoclass
        Context = autoclass("android.content.Context")
        ComponentName = autoclass("android.content.ComponentName")
        Intent = autoclass("android.content.Intent")
        IntentFilter = autoclass("android.content.IntentFilter")
        dpm = activity.getSystemService(Context.DEVICE_POLICY_SERVICE)
        pkg = activity.getPackageName()
        if not dpm.isDeviceOwnerApp(pkg):
            return False
        admin = ComponentName(pkg, pkg + ".AdminReceiver")
        ext = activity.getExternalFilesDir(None)
        if ext is not None and os.path.exists(os.path.join(ext.getAbsolutePath(), RELEASE_FLAG)):
            Logger.warning("Blokada: plik zwolnienia - aplikacja przestaje być właścicielem urządzenia")
            dpm.clearPackagePersistentPreferredActivities(admin, pkg)
            dpm.setLockTaskPackages(admin, [])
            dpm.clearDeviceOwnerApp(pkg)
            _state["owner"] = False
            return False
        if not _state["owner"]:
            dpm.setLockTaskPackages(admin, [pkg])
            home = IntentFilter(Intent.ACTION_MAIN)
            home.addCategory(Intent.CATEGORY_HOME)
            home.addCategory(Intent.CATEGORY_DEFAULT)
            dpm.addPersistentPreferredActivity(
                admin, home, ComponentName(pkg, "org.kivy.android.PythonActivity"))
            _state["owner"] = True
        return True
    except Exception as e:          # noqa: BLE001
        Logger.warning(f"Blokada: właściciel urządzenia: {e}")
        return False


def active() -> bool:
    """Tryb kiosku działa (aplikacja jest właścicielem urządzenia)."""
    return _state["owner"]


def lock():
    """Ciche przypięcie aplikacji - tylko przy właścicielu urządzenia (bez skutku na PC)."""
    _state["leaving"] = False
    if not ANDROID or _state["locked"]:
        return

    def work():
        try:
            activity = _activity()
            if not _owner_setup(activity):
                return                  # bez właściciela urządzenia: bez blokady i bez pytań
            activity.startLockTask()
            _state["locked"] = True
            Logger.info("Blokada: tryb kiosku (właściciel urządzenia)")
        except Exception as e:      # noqa: BLE001
            Logger.warning(f"Blokada: startLockTask: {e}")
    _on_ui(work)


def relock_later():
    """Po powrocie do aplikacji (on_resume) - ponowne przypięcie, chyba że wychodzimy."""
    _state["locked"] = False
    if ANDROID and not _state["leaving"]:
        Clock.schedule_once(lambda _dt: lock(), RELOCK_SECONDS)


def leave():
    """Wyjście z trybu kiosku: zdjęcie blokady i przejście do zwykłego ekranu głównego
    tabletu (inna aplikacja "Home" niż ta - ta jest stałym ekranem głównym)."""
    _state["leaving"] = True
    if not ANDROID:
        return

    def work():
        activity = _activity()
        try:
            activity.stopLockTask()
        except Exception as e:      # noqa: BLE001
            Logger.warning(f"Blokada: stopLockTask: {e}")
        _state["locked"] = False
        try:
            from jnius import autoclass
            Intent = autoclass("android.content.Intent")
            home = Intent(Intent.ACTION_MAIN)
            home.addCategory(Intent.CATEGORY_HOME)
            own = activity.getPackageName()
            for info in activity.getPackageManager().queryIntentActivities(home, 0).toArray():
                pkg = info.activityInfo.packageName
                if pkg != own and pkg != "com.android.settings":
                    home.setClassName(pkg, info.activityInfo.name)
                    home.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    activity.startActivity(home)
                    return
            activity.moveTaskToBack(True)
        except Exception as e:      # noqa: BLE001
            Logger.warning(f"Blokada: ekran główny: {e}")
            activity.moveTaskToBack(True)
    _on_ui(work)

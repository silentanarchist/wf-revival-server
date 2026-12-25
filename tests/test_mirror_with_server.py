"""The data mirror under the real server code: sign-ins and saves while the data drive fails.

    python tests/test_mirror_with_server.py

Starts the server's PlayFab emulator on temporary folders with "dataMirror" set, signs a player in, then makes the
data drive misbehave as on 2026-12-24 (writes read back as zeros; files "missing") and signs the same player in again.
The player must keep their data; the server must be on the mirror; after a restart it must still be.
"""
import builtins
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import logging  # noqa: E402
logging.basicConfig(level=logging.CRITICAL)
import data_mirror as dm  # noqa: E402
import playfab_emu  # noqa: E402
from test_data_mirror import Drive  # noqa: E402  (runs that file's tests too)

tmp = tempfile.mkdtemp(prefix="mirror-server-")
try:
    server = os.path.join(tmp, "D", "server")
    data, content, logs = os.path.join(server, "data"), os.path.join(server, "content"), os.path.join(server, "logs")
    mirror = os.path.join(tmp, "C", "mirror")
    shutil.copytree(os.path.join(ROOT, "content"), content)
    os.makedirs(data)
    os.makedirs(os.path.join(content, "files"), exist_ok=True)
    settings_path = os.path.join(content, "files", "revival-settings.json")
    settings = {}
    if os.path.isfile(settings_path):
        settings = json.load(builtins.open(settings_path, encoding="utf-8"))
    settings["dataMirror"] = mirror
    json.dump(settings, builtins.open(settings_path, "w", encoding="utf-8"))
    dm._mode, dm._primary, dm._mirror = "off", None, None
    dm.raw = dm._Raw()

    emu = playfab_emu.PlayFabEmulator(data, content, logs)
    assert dm.mode() == "normal", dm.status()
    player, ticket, created = emu.store.get_or_create("steam", "76561190000000001", "Tester")
    assert created
    pid = player["PlayFabId"]
    player["UserData"]["decks"] = {"Value": "three decks"}
    player["VirtualCurrency"]["GD"] = 1234
    emu.store.save(player)
    files = sorted(n for n in os.listdir(os.path.join(mirror, "players")))
    assert files == [pid + ".json"], files
    assert builtins.open(os.path.join(mirror, "sessions.json")).read() == builtins.open(os.path.join(data, "sessions.json")).read()
    print("ok    normal running: the player file and the sessions are in both folders")

    drive = Drive(os.path.join(tmp, "D"))
    drive.install()
    drive.fault = "zeros"
    again, ticket2, created2 = emu.store.get_or_create("steam", "76561190000000001", "Tester")
    assert not created2, "the player must not be made anew"
    assert again["VirtualCurrency"].get("GD") == 1234 and again["UserData"]["decks"]["Value"] == "three decks", again
    assert dm.mode() == "failover", dm.status()
    print("ok    zeros on the data drive: the sign-in kept the player's data and the server switched to the mirror")
    drive.fault = "missing"
    third, _, created3 = emu.store.get_or_create("steam", "76561190000000001", "Tester")
    assert not created3 and third["VirtualCurrency"].get("GD") == 1234
    assert emu.store.load(pid)["VirtualCurrency"]["GD"] == 1234
    print("ok    files 'missing' on the data drive: still the same player")
    saved = json.load(builtins.open(os.path.join(mirror, "players", pid + ".json"), encoding="utf-8"))
    assert saved["VirtualCurrency"]["GD"] == 1234 and saved["LastLogin"] == third["LastLogin"]

    # restart on a healthy drive: still the mirror, until resync
    dm.raw = dm._Raw()
    dm._mode, dm._primary, dm._mirror = "off", None, None
    emu2 = playfab_emu.PlayFabEmulator(data, content, logs)
    assert dm.mode() == "failover"
    assert emu2.store.load(pid)["LastLogin"] == third["LastLogin"]
    assert emu2.store.session_player(ticket2) == pid if hasattr(emu2.store, "session_player") else True
    print("ok    after a restart the server is still on the mirror and has the newest save")
    print("\nserver tests passed")
finally:
    dm.raw = dm._Raw()
    shutil.rmtree(tmp, ignore_errors=True)
